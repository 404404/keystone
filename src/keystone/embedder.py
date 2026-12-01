"""768-dim CLIP ViT-L/14 ONNX embedder (with auto-download) + optional Ollama text embedder."""

from __future__ import annotations

import asyncio
import logging
import math
import urllib.request
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol

import aiohttp
import numpy as np
from PIL import Image

from .brand import USER_AGENT
from .config import EmbeddingsConfig

LOG = logging.getLogger(__name__)

CLIP_MODEL_NAME = "clip-ViT-L-14"
CLIP_DIM = 768
_CLIP_CONTEXT = 77
_CLIP_SIZE = 224
_CLIP_MEAN = np.array((0.48145466, 0.4578275, 0.40821073), dtype=np.float32)
_CLIP_STD = np.array((0.26862954, 0.26130258, 0.27577711), dtype=np.float32)

_CLIP_FILES = (
    "tokenizer.json",
    "onnx/text_model.onnx",
    "onnx/vision_model.onnx",
)


class Embedder(Protocol):
    model_name: str
    dimensions: int

    async def prepare(self) -> None: ...
    async def embed_text(self, text: str) -> list[float]: ...
    async def embed_image_crops(
        self, image_bytes: bytes, regions: list[tuple[float, float, float, float]]
    ) -> list[list[float]]: ...
    async def close(self) -> None: ...


def l2_normalize(values: Any, expected_dim: int = CLIP_DIM) -> list[float]:
    arr = [float(v) for v in values]
    if len(arr) != expected_dim:
        raise ValueError(f"Expected {expected_dim}-dim vector, got {len(arr)}")
    if any(not math.isfinite(v) for v in arr):
        raise ValueError("Embedding contains non-finite values")
    norm = math.sqrt(math.fsum(v * v for v in arr))
    if not math.isfinite(norm) or norm <= 0.0:
        raise ValueError("Embedding has zero norm")
    return [v / norm for v in arr]


def preprocess_clip_image(img: Image.Image) -> np.ndarray:
    """CLIP ViT-L/14 preprocessing: shortest side 224 bicubic, center crop, normalize CHW."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    scale = _CLIP_SIZE / min(w, h)
    rgb = rgb.resize(
        (max(_CLIP_SIZE, round(w * scale)), max(_CLIP_SIZE, round(h * scale))),
        Image.Resampling.BICUBIC,
    )
    rw, rh = rgb.size
    left = (rw - _CLIP_SIZE) // 2
    top = (rh - _CLIP_SIZE) // 2
    rgb = rgb.crop((left, top, left + _CLIP_SIZE, top + _CLIP_SIZE))
    pixels = np.asarray(rgb, dtype=np.float32) / 255.0
    pixels = (pixels - _CLIP_MEAN) / _CLIP_STD
    return pixels.transpose(2, 0, 1)


def _download_file(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    LOG.info("Downloading %s -> %s", url, dest)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=600) as resp, tmp.open("wb") as out:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
    tmp.replace(dest)


class ClipOnnxEmbedder:
    """Local CLIP ViT-L/14 ONNX embedder (768-dim joint image+text space)."""

    model_name = CLIP_MODEL_NAME
    dimensions = CLIP_DIM

    def __init__(self, config: EmbeddingsConfig) -> None:
        self.config = config
        self.model_dir = Path(config.model_dir)
        self._text_sess: Any = None
        self._vision_sess: Any = None
        self._tokenizer: Any = None
        self._lock = asyncio.Lock()
        self._ready = False
        self.active_provider: str = "unloaded"

    async def prepare(self) -> None:
        async with self._lock:
            if self._ready:
                return
            await asyncio.to_thread(self._ensure_and_load_sync)
            self._ready = True

    def _ensure_and_load_sync(self) -> None:
        for rel in _CLIP_FILES:
            target = self.model_dir / rel
            if not target.is_file():
                if not self.config.auto_download:
                    raise FileNotFoundError(f"Missing CLIP model file: {target}")
                url = f"https://huggingface.co/{self.config.hf_repo}/resolve/main/{rel}"
                _download_file(url, target)

        import onnxruntime as ort
        from tokenizers import Tokenizer

        available = ort.get_available_providers()
        preferred = [
            p
            for p in ("OpenVINOExecutionProvider", "CUDAExecutionProvider", "CPUExecutionProvider")
            if p in available
        ]
        if not preferred:
            preferred = ["CPUExecutionProvider"]

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = max(1, int(self.config.threads))
        opts.log_severity_level = 3

        self._text_sess = ort.InferenceSession(
            str(self.model_dir / "onnx" / "text_model.onnx"),
            opts,
            providers=preferred,
        )
        self._vision_sess = ort.InferenceSession(
            str(self.model_dir / "onnx" / "vision_model.onnx"),
            opts,
            providers=preferred,
        )
        self.active_provider = self._vision_sess.get_providers()[0]
        self._tokenizer = Tokenizer.from_file(str(self.model_dir / "tokenizer.json"))
        self._tokenizer.no_padding()
        self._tokenizer.enable_truncation(_CLIP_CONTEXT)
        LOG.info(
            "Loaded CLIP ViT-L/14 ONNX from %s (provider=%s, threads=%d)",
            self.model_dir,
            self.active_provider,
            self.config.threads,
        )

    def _encode_text_sync(self, text: str) -> list[float]:
        ids = np.array([self._tokenizer.encode(text.lower()).ids], dtype=np.int64)
        inputs = {"input_ids": ids}
        input_names = {inp.name for inp in self._text_sess.get_inputs()}
        if "attention_mask" in input_names:
            inputs["attention_mask"] = np.ones_like(ids, dtype=np.int64)
        out = self._text_sess.run(["text_embeds"], inputs)[0][0]
        return l2_normalize(out.tolist(), CLIP_DIM)

    def _encode_image_crops_sync(
        self, image_bytes: bytes, regions: list[tuple[float, float, float, float]]
    ) -> list[list[float]]:
        with Image.open(BytesIO(image_bytes)) as img:
            img.load()
            w, h = img.size
            tensors = []
            for x1, y1, x2, y2 in regions or [(0.0, 0.0, 1.0, 1.0)]:
                left = max(0, min(w - 1, int(x1 * w)))
                top = max(0, min(h - 1, int(y1 * h)))
                right = max(left + 1, min(w, round(x2 * w)))
                bottom = max(top + 1, min(h, round(y2 * h)))
                tensors.append(preprocess_clip_image(img.crop((left, top, right, bottom))))
        batch = np.stack(tensors).astype(np.float32)
        embeds = self._vision_sess.run(["image_embeds"], {"pixel_values": batch})[0]
        return [l2_normalize(row.tolist(), CLIP_DIM) for row in embeds]

    async def embed_text(self, text: str) -> list[float]:
        await self.prepare()
        return await asyncio.to_thread(self._encode_text_sync, text)

    async def embed_image_crops(
        self, image_bytes: bytes, regions: list[tuple[float, float, float, float]]
    ) -> list[list[float]]:
        await self.prepare()
        return await asyncio.to_thread(self._encode_image_crops_sync, image_bytes, regions)

    async def close(self) -> None:
        self._text_sess = None
        self._vision_sess = None
        self._tokenizer = None
        self._ready = False


class OllamaTextEmbedder:
    """Optional zero-download 768-dim embedder backed by Ollama (e.g., nomic-embed-text)."""

    model_name = CLIP_MODEL_NAME  # Protect basic Find Anything expects this model label for 768-dim
    dimensions = CLIP_DIM

    def __init__(self, config: EmbeddingsConfig) -> None:
        self.config = config
        self._session: aiohttp.ClientSession | None = None
        self.active_provider = f"ollama:{config.ollama_model}"

    async def prepare(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30),
                headers={"User-Agent": USER_AGENT},
            )

    async def embed_text(self, text: str) -> list[float]:
        await self.prepare()
        assert self._session is not None
        base = self.config.ollama_base_url.rstrip("/")
        url = f"{base}/embed" if base.endswith("/api") else f"{base}/api/embed"
        async with self._session.post(
            url, json={"model": self.config.ollama_model, "input": text}
        ) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Ollama embed HTTP {resp.status}")
            data = await resp.json()
        embeddings = data.get("embeddings") or []
        if not embeddings:
            raise RuntimeError("Ollama returned no embeddings")
        return l2_normalize(embeddings[0], CLIP_DIM)

    async def embed_image_crops(
        self, image_bytes: bytes, regions: list[tuple[float, float, float, float]]
    ) -> list[list[float]]:
        raise NotImplementedError(
            "Ollama text embedder cannot directly embed raw images; use backend='clip' for image crops."
        )

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None


def create_embedder(config: EmbeddingsConfig) -> Embedder:
    backend = config.backend.lower()
    if backend == "clip":
        return ClipOnnxEmbedder(config)
    if backend == "ollama":
        return OllamaTextEmbedder(config)
    raise ValueError(f"Unsupported embeddings backend: {config.backend!r}")

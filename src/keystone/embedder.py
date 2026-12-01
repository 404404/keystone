"""768-dim CLIP ViT-L/14 ONNX embedder (with auto-download) + optional Ollama text embedder."""

from __future__ import annotations

import asyncio
import logging
import math
import time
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

# embeddings.quantization -> ONNX filename suffix in the Xenova/clip-vit-large-patch14 repo.
# Benchmarked on onnxruntime CPUExecutionProvider (see README "Resource tuning"):
#   fp32  - reference weights (vision 1160 MB + text 472 MB on disk)
#   fp16  - numerically ~identical, but the CPU EP upcasts it: MORE RAM and slower than fp32;
#           only worth it on a GPU execution provider
#   int8  - ~4x smaller, ~74% less RSS, same CPU latency, ranks stay compatible with fp32 vectors
#   uint8 - same size as int8 but noticeably less faithful; prefer int8
#   q4 / q4f16 - smallest vision weights, ~4x slower vision inference on CPU
CLIP_QUANTIZATIONS: dict[str, str] = {
    "fp32": "",
    "fp16": "_fp16",
    "int8": "_int8",
    "uint8": "_uint8",
    "q4": "_q4",
    "q4f16": "_q4f16",
}
_QUANTIZATION_ALIASES = {"float32": "fp32", "float16": "fp16", "": "fp32"}


def normalize_quantization(value: str) -> str:
    """Return the canonical embeddings.quantization name or raise ValueError."""
    key = str(value or "").strip().lower()
    key = _QUANTIZATION_ALIASES.get(key, key)
    if key not in CLIP_QUANTIZATIONS:
        raise ValueError(
            f"Unsupported embeddings.quantization {value!r}; "
            f"choose one of {', '.join(CLIP_QUANTIZATIONS)}"
        )
    return key


def clip_model_files(quantization: str) -> tuple[str, str, str]:
    """Relative repo paths (tokenizer, text model, vision model) for a quantization mode."""
    suffix = CLIP_QUANTIZATIONS[normalize_quantization(quantization)]
    return (
        "tokenizer.json",
        f"onnx/text_model{suffix}.onnx",
        f"onnx/vision_model{suffix}.onnx",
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
    """Local CLIP ViT-L/14 ONNX embedder (768-dim joint image+text space).

    The vision encoder and tokenizer load in prepare(). With embeddings.lazy_text_model the
    text encoder is only loaded on the first embed_text() call (Find Anything NL_PARSE or the
    first reverification job) and can be unloaded again after
    embeddings.text_model_idle_unload_seconds of inactivity. All model files, including the text
    encoder, are still downloaded during prepare() so the first text query never waits on the
    network and offline hosts fail fast at startup instead of at query time.
    """

    model_name = CLIP_MODEL_NAME
    dimensions = CLIP_DIM

    def __init__(self, config: EmbeddingsConfig) -> None:
        self.config = config
        self.model_dir = Path(config.model_dir)
        self.quantization = normalize_quantization(getattr(config, "quantization", "fp32"))
        self.lazy_text_model = bool(getattr(config, "lazy_text_model", False))
        self.text_idle_unload_seconds = max(
            0.0, float(getattr(config, "text_model_idle_unload_seconds", 0) or 0)
        )
        tok_rel, text_rel, vision_rel = clip_model_files(self.quantization)
        self._files = (tok_rel, text_rel, vision_rel)
        self._text_path = self.model_dir / text_rel
        self._vision_path = self.model_dir / vision_rel
        self._text_sess: Any = None
        self._vision_sess: Any = None
        self._tokenizer: Any = None
        self._lock = asyncio.Lock()  # guards prepare()/vision load
        self._text_lock = asyncio.Lock()  # guards lazy text load/unload
        self._ready = False
        self._providers: list[str] = []
        self._session_opts: Any = None
        self._text_last_used = 0.0
        self._unload_handle: asyncio.TimerHandle | None = None
        self._unload_task: asyncio.Task[None] | None = None
        self.text_model_loads = 0
        self.text_model_unloads = 0
        self.active_provider: str = "unloaded"

    @property
    def text_model_loaded(self) -> bool:
        return self._text_sess is not None

    def status(self) -> dict[str, Any]:
        return {
            "quantization": self.quantization,
            "visionModel": self._vision_path.name,
            "textModel": self._text_path.name,
            "textModelLoaded": self.text_model_loaded,
            "lazyTextModel": self.lazy_text_model,
            "textModelIdleUnloadSeconds": self.text_idle_unload_seconds,
            "textModelLoads": self.text_model_loads,
            "textModelUnloads": self.text_model_unloads,
        }

    async def prepare(self) -> None:
        if self._ready:
            return
        async with self._lock:
            if self._ready:
                return
            await asyncio.to_thread(self._ensure_and_load_sync)
            self._ready = True

    def _ensure_files_sync(self) -> None:
        for rel in self._files:
            target = self.model_dir / rel
            if not target.is_file():
                if not self.config.auto_download:
                    raise FileNotFoundError(
                        f"Missing CLIP model file for quantization={self.quantization}: {target}"
                    )
                url = f"https://huggingface.co/{self.config.hf_repo}/resolve/main/{rel}"
                _download_file(url, target)

    def _ensure_and_load_sync(self) -> None:
        self._ensure_files_sync()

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
        self._providers = preferred

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = max(1, int(self.config.threads))
        opts.log_severity_level = 3
        self._session_opts = opts

        self._vision_sess = ort.InferenceSession(str(self._vision_path), opts, providers=preferred)
        self.active_provider = self._vision_sess.get_providers()[0]
        self._tokenizer = Tokenizer.from_file(str(self.model_dir / "tokenizer.json"))
        self._tokenizer.no_padding()
        self._tokenizer.enable_truncation(_CLIP_CONTEXT)
        if not self.lazy_text_model:
            self._text_sess = self._load_text_session_sync()
        LOG.info(
            "Loaded CLIP ViT-L/14 ONNX from %s (quantization=%s, vision=%s, text=%s, "
            "provider=%s, threads=%d)",
            self.model_dir,
            self.quantization,
            self._vision_path.name,
            "loaded" if self._text_sess is not None else "lazy (loads on first text query)",
            self.active_provider,
            self.config.threads,
        )

    def _load_text_session_sync(self) -> Any:
        import onnxruntime as ort

        if not self._text_path.is_file():
            # Files are fetched in prepare(); re-check in case the cache was pruned since.
            self._ensure_files_sync()
        started = time.monotonic()
        sess = ort.InferenceSession(
            str(self._text_path), self._session_opts, providers=self._providers
        )
        self.text_model_loads += 1
        LOG.info(
            "Loaded CLIP text encoder %s in %.2fs (load #%d)",
            self._text_path.name,
            time.monotonic() - started,
            self.text_model_loads,
        )
        return sess

    async def _acquire_text_session(self) -> Any:
        await self.prepare()
        async with self._text_lock:
            if self._text_sess is None:
                self._text_sess = await asyncio.to_thread(self._load_text_session_sync)
            self._text_last_used = time.monotonic()
            self._arm_idle_unload()
            return self._text_sess

    def _arm_idle_unload(self) -> None:
        if not self.lazy_text_model or self.text_idle_unload_seconds <= 0:
            return
        if self._unload_handle is not None:
            self._unload_handle.cancel()
        loop = asyncio.get_running_loop()
        self._unload_handle = loop.call_later(self.text_idle_unload_seconds, self._spawn_unload)

    def _spawn_unload(self) -> None:
        self._unload_handle = None
        self._unload_task = asyncio.get_running_loop().create_task(self._maybe_unload_text())

    async def _maybe_unload_text(self) -> None:
        async with self._text_lock:
            if self._text_sess is None:
                return
            idle = time.monotonic() - self._text_last_used
            if idle + 1e-3 < self.text_idle_unload_seconds:
                self._arm_idle_unload()
                return
            # In-flight encodes hold their own session reference, so dropping ours is safe.
            self._text_sess = None
            self.text_model_unloads += 1
            LOG.info("Unloaded idle CLIP text encoder after %.0fs without text queries", idle)

    def _encode_text_sync(self, text: str, sess: Any = None) -> list[float]:
        sess = sess if sess is not None else self._text_sess
        ids = np.array([self._tokenizer.encode(text.lower()).ids], dtype=np.int64)
        inputs = {"input_ids": ids}
        input_names = {inp.name for inp in sess.get_inputs()}
        if "attention_mask" in input_names:
            inputs["attention_mask"] = np.ones_like(ids, dtype=np.int64)
        out = sess.run(["text_embeds"], inputs)[0][0]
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
        sess = await self._acquire_text_session()
        return await asyncio.to_thread(self._encode_text_sync, text, sess)

    async def embed_image_crops(
        self, image_bytes: bytes, regions: list[tuple[float, float, float, float]]
    ) -> list[list[float]]:
        await self.prepare()
        return await asyncio.to_thread(self._encode_image_crops_sync, image_bytes, regions)

    async def close(self) -> None:
        if self._unload_handle is not None:
            self._unload_handle.cancel()
            self._unload_handle = None
        if self._unload_task is not None and not self._unload_task.done():
            self._unload_task.cancel()
        self._unload_task = None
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

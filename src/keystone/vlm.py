"""Structured Vision-Language Model client (Ollama, OpenAI-compatible, Anthropic)."""

from __future__ import annotations

import base64
import json
import logging
import re
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

import aiohttp
from PIL import Image

from .brand import USER_AGENT
from .config import VisionConfig

LOG = logging.getLogger(__name__)

NAME_RULES = (
    "Never guess, infer, or invent a person's name. Only if a 'Known people' line is provided may you "
    "refer to those listed people by name (e.g. 'Alex walks up to the front door'), and only for the "
    "person in the frames that the line refers to; describe everyone else generically.\n"
)

DEFAULT_SYSTEM_PROMPT = (
    "You analyze security camera event frames and return ONLY valid JSON with no markdown.\n"
    "When multiple images are provided, they are chronological frames (earliest to latest) from the same short video clip.\n"
    "Compare the subject's position across frames to describe its actual motion "
    "(e.g. driving past, turning in, pulling out, walking across, or stationary/parked).\n"
    "Do NOT assume a vehicle is parked unless it stays in the same position across multiple frames; "
    "if only a single frame is shown, avoid claiming it is parked unless clearly stationary in a parking spot.\n"
    "If camera layout context is provided, use it to describe direction accurately "
    "(e.g. entering vs. exiting, moving toward vs. away from the house, or driving past on the street).\n"
    "If a related sighting from another camera is provided, use it ONLY to clarify ambiguous details "
    "(such as vehicle make or body type) when visually consistent with these frames; "
    "never copy details that contradict what is visible here.\n"
    "Be concrete, accurate, and concise. Only describe details clearly visible.\n"
    "For vehicles: identify color, make/brand (e.g. Tesla, Toyota, Ford, UPS, FedEx, Amazon, USPS), "
    "and body type (sedan, SUV, pickup truck, van, motorcycle) when visually clear; "
    "do not guess a specific model name unless clearly distinguishable.\n"
    "For people: identify clothing color/type, accessories (backpack, hat, package), and action.\n"
    f"{NAME_RULES}"
    "For animals: identify species and color.\n"
    "Return JSON matching this exact schema:\n"
    '{"description": "One concise sentence (<= 22 words) naming the main subject, clearly visible specifics, and motion/action.", '
    '"tags": ["lowercase", "single-or-two-word", "tags"], '
    '"attributes": {"vehicle_color": "", "vehicle_make": "", "vehicle_type": "", '
    '"clothing": "", "accessories": "", "carrier": ""}}'
)

_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "description": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "attributes": {
            "type": "object",
            "properties": {
                "vehicle_color": {"type": "string"},
                "vehicle_make": {"type": "string"},
                "vehicle_type": {"type": "string"},
                "clothing": {"type": "string"},
                "accessories": {"type": "string"},
                "carrier": {"type": "string"},
            },
        },
    },
    "required": ["description", "tags"],
}

_SUMMARY_SYSTEM_PROMPT = (
    "You analyze a security camera frame and return ONLY valid JSON with no markdown.\n"
    "Write one concrete, accurate sentence (<= 22 words) describing only what is clearly visible: "
    "vehicle color/make/type, person clothing/accessories/action, or animal species/color.\n"
    "Do not guess whether a vehicle is parked or moving from a single still frame unless visually unmistakable.\n"
    "If camera layout or related sighting context is provided, use it only when visually consistent with the frame.\n"
    f"{NAME_RULES}"
    'Return JSON matching this exact schema: {"description": "..."}'
)

_SUMMARY_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"description": {"type": "string"}},
    "required": ["description"],
}

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


@dataclass
class VisionResult:
    description: str
    tags: list[str] = field(default_factory=list)
    attributes: dict[str, Any] = field(default_factory=dict)


def build_people_line(people: list[str] | None) -> str:
    """Render the verified-identity line injected into the user prompt ('' when none)."""
    cleaned = [" ".join(str(p).split()) for p in (people or []) if str(p).strip()]
    if not cleaned:
        return ""
    return (
        "Known people: " + "; ".join(cleaned) + ". Use the name naturally as the subject "
        "(e.g. 'NAME walks to the door') for that person; do not name anyone else."
    )


def build_focus_line(focus_objects: list[str] | None) -> str:
    """Guide the VLM toward non-vehicle trigger classes when no vehicle triggered the event."""
    kinds = {str(k).strip().lower() for k in (focus_objects or []) if str(k).strip()}
    if not kinds or "vehicle" in kinds:
        return ""
    if "person" in kinds:
        return (
            "Detected subject: person. Focus your description on the person(s) and their action "
            "(even if small or partially visible in the background) rather than stationary vehicles or clutter."
        )
    if "animal" in kinds:
        return (
            "Detected subject: animal. Focus your description on the animal(s) and their action "
            "rather than stationary background vehicles or objects."
        )
    if "package" in kinds:
        return (
            "Detected subject: package. Focus your description on the package/delivery "
            "and any person handling it."
        )
    return ""


def prepare_image_jpeg(image_bytes: bytes, max_side: int = 960, quality: int = 85) -> bytes:
    """Resize an image to fit within max_side x max_side and encode as RGB JPEG."""
    with Image.open(BytesIO(image_bytes)) as img:
        rgb = img.convert("RGB")
        if max(rgb.size) > max_side:
            rgb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        out = BytesIO()
        rgb.save(out, format="JPEG", quality=quality)
        return out.getvalue()


def parse_vision_output(raw_text: str) -> VisionResult:
    """Parse structured JSON from VLM output, tolerating fenced JSON or plain text."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Vision model returned empty output")

    cleaned = _FENCE_RE.sub("", text).strip()
    candidate = cleaned
    if not candidate.startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if 0 <= start < end:
            candidate = candidate[start : end + 1]

    try:
        parsed = json.loads(candidate)
    except ValueError:
        # Graceful plain-text fallback
        summary = " ".join(cleaned.split())[:240]
        return VisionResult(description=summary)

    if not isinstance(parsed, dict):
        summary = " ".join(cleaned.split())[:240]
        return VisionResult(description=summary)

    desc = str(parsed.get("description") or "").strip()
    desc = " ".join(desc.split())[:300]
    raw_tags = parsed.get("tags") or []
    tags = [str(t).strip().lower() for t in raw_tags if isinstance(t, str) and t.strip()]
    raw_attrs = parsed.get("attributes")
    attrs = (
        {
            str(k): v.strip()
            for k, v in raw_attrs.items()
            if isinstance(v, str) and v.strip()
        }
        if isinstance(raw_attrs, dict)
        else {}
    )
    if not desc:
        desc = ", ".join(tags[:6]) if tags else "Motion detected in camera view."
    return VisionResult(description=desc, tags=tags, attributes=attrs)


class VisionClient:
    """Async VLM client supporting Ollama, OpenAI-compatible, and Anthropic APIs."""

    def __init__(self, config: VisionConfig) -> None:
        self.config = config
        self._session: aiohttp.ClientSession | None = None

    @property
    def enabled(self) -> bool:
        return self.config.provider.lower() != "disabled" and bool(self.config.model)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.config.timeout_seconds)
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                headers={"User-Agent": USER_AGENT},
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def describe(
        self,
        images: list[bytes],
        *,
        frame_offsets_s: list[float] | None = None,
        hint: str = "",
        summary_only: bool = False,
        people: list[str] | None = None,
        focus_objects: list[str] | None = None,
    ) -> VisionResult:
        """Send 1..N JPEG frames to the configured VLM and return structured VisionResult.

        ``people`` lists verified identities (e.g. "Alex (identified by face recognition)");
        when empty the model is told nothing about names and must describe people generically.
        """
        if not self.enabled:
            raise RuntimeError("Vision provider is disabled")
        if not images:
            raise ValueError("At least one image is required")

        max_side = min(640, self.config.max_image_side) if summary_only else self.config.max_image_side
        max_frames = 1 if summary_only else self.config.max_frames
        max_tokens = min(100, self.config.max_tokens) if summary_only else self.config.max_tokens
        prepared = [
            prepare_image_jpeg(img, max_side=max_side)
            for img in images[:max_frames]
        ]
        b64_images = [base64.b64encode(img).decode("ascii") for img in prepared]
        if summary_only:
            system_prompt = _SUMMARY_SYSTEM_PROMPT
            user_prompt = "Describe this security camera frame in one concise sentence."
            schema = _SUMMARY_JSON_SCHEMA
        else:
            system_prompt = self.config.custom_prompt.strip() or DEFAULT_SYSTEM_PROMPT
            if len(prepared) > 1:
                if frame_offsets_s and len(frame_offsets_s) >= len(prepared):
                    base_t = frame_offsets_s[0]
                    labels = ", ".join(
                        f"Frame {idx + 1} at t={'0.0s' if idx == 0 else f'+{max(0.0, offset - base_t):.1f}s'}"
                        for idx, offset in enumerate(frame_offsets_s[: len(prepared)])
                    )
                    user_prompt = (
                        f"These {len(prepared)} images are chronological frames from a security camera clip "
                        f"({labels}). Compare subject movement across frames and return the JSON object."
                    )
                else:
                    user_prompt = (
                        f"These {len(prepared)} images are chronological frames from a security camera clip "
                        "(earliest to latest). Compare subject movement across frames and return the JSON object."
                    )
            else:
                user_prompt = "Analyze this security camera event and return the JSON object."
            schema = _JSON_SCHEMA
        people_line = build_people_line(people)
        if people_line:
            user_prompt += f"\n{people_line}"
        focus_line = build_focus_line(focus_objects)
        if focus_line:
            user_prompt += f"\n{focus_line}"
        if hint.strip():
            user_prompt += f"\nContext: {hint.strip()}"

        provider = self.config.provider.lower()
        if provider == "ollama":
            raw_text = await self._call_ollama(
                system_prompt, user_prompt, b64_images, schema=schema, max_tokens=max_tokens
            )
        elif provider in {"openai", "openai-compatible"}:
            raw_text = await self._call_openai(
                system_prompt, user_prompt, b64_images, max_tokens=max_tokens
            )
        elif provider == "anthropic":
            raw_text = await self._call_anthropic(
                system_prompt, user_prompt, b64_images, max_tokens=max_tokens
            )
        else:
            raise ValueError(f"Unsupported vision provider: {self.config.provider!r}")

        return parse_vision_output(raw_text)

    async def _call_ollama(
        self,
        system_prompt: str,
        user_prompt: str,
        b64_images: list[str],
        *,
        schema: dict[str, Any] = _JSON_SCHEMA,
        max_tokens: int | None = None,
    ) -> str:
        base = self.config.base_url.rstrip("/")
        url = f"{base}/chat" if base.endswith("/api") else f"{base}/api/chat"
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt, "images": b64_images},
            ],
            "format": schema,
            "stream": False,
            "think": False,
            "keep_alive": self.config.keep_alive,
            "options": {
                "temperature": 0,
                "num_predict": max_tokens or self.config.max_tokens,
                "num_ctx": self.config.num_ctx,
            },
        }
        session = await self._get_session()
        async with session.post(url, json=payload) as resp:
            if resp.status != 200:
                body = (await resp.text())[:300]
                raise RuntimeError(f"Ollama HTTP {resp.status}: {body}")
            data = await resp.json()
        return str((data.get("message") or {}).get("content") or "")

    async def _call_openai(
        self,
        system_prompt: str,
        user_prompt: str,
        b64_images: list[str],
        *,
        max_tokens: int | None = None,
    ) -> str:
        base = self.config.base_url.rstrip("/")
        url = f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        content: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        for b64 in b64_images:
            content.append(
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
            )
        headers: dict[str, str] = {}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": content},
            ],
            "max_tokens": max_tokens or self.config.max_tokens,
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }
        session = await self._get_session()
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status != 200:
                body = (await resp.text())[:300]
                raise RuntimeError(f"OpenAI-compatible HTTP {resp.status}: {body}")
            data = await resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("OpenAI-compatible provider returned no choices")
        return str((choices[0].get("message") or {}).get("content") or "")

    async def _call_anthropic(
        self,
        system_prompt: str,
        user_prompt: str,
        b64_images: list[str],
        *,
        max_tokens: int | None = None,
    ) -> str:
        base = self.config.base_url.rstrip("/")
        url = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
        content: list[dict[str, Any]] = []
        for b64 in b64_images:
            content.append(
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/jpeg", "data": b64},
                }
            )
        content.append({"type": "text", "text": user_prompt})
        headers = {
            "x-api-key": self.config.api_key,
            "anthropic-version": "2023-06-01",
        }
        payload = {
            "model": self.config.model,
            "system": system_prompt,
            "max_tokens": max_tokens or self.config.max_tokens,
            "messages": [{"role": "user", "content": content}],
        }
        session = await self._get_session()
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status != 200:
                body = (await resp.text())[:300]
                raise RuntimeError(f"Anthropic HTTP {resp.status}: {body}")
            data = await resp.json()
        parts = [
            block.get("text", "")
            for block in data.get("content") or []
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        return "\n".join(parts)

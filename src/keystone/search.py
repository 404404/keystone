"""Find Anything search WebSocket handler (wss://<controller>:7443/wss/nl-search/v1)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import ssl
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp

from .config import Config
from .control import DeviceStateStore
from .embedder import Embedder
from .ram_tags import RamTagVocabulary
from .tls import PinnedTCPConnector, load_or_pin_fingerprint
from .ucp4 import MAX_RECORD_BYTES, decode_message, make_response

LOG = logging.getLogger(__name__)
MAX_SEARCH_IMAGE_BYTES = 6 * 1024 * 1024


def parse_time_window(query: str, now_epoch_ms: int, tz_name: str = "UTC") -> dict[str, Any]:
    """Parse common relative English time phrases into Protect startTime/endTime ms."""
    lowered = " ".join((query or "").lower().split())
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo("UTC")

    utc_now = datetime.fromtimestamp(now_epoch_ms / 1000, UTC)
    local_now = utc_now.astimezone(tz)
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)

    m_hours = re.search(r"\b(?:last|past)\s+(\d{1,2})\s+hours?\b", lowered)
    if m_hours:
        hrs = max(1, min(int(m_hours.group(1)), 72))
        start, end, tag = utc_now - timedelta(hours=hrs), utc_now, f"last_{hrs}_hours"
    elif re.search(r"\b(?:last|past)\s+hour\b", lowered):
        start, end, tag = utc_now - timedelta(hours=1), utc_now, "last_hour"
    elif re.search(r"\blast\s+night\b", lowered):
        start, end, tag = (
            (midnight - timedelta(days=1)).replace(hour=18),
            midnight.replace(hour=6),
            "last_night",
        )
    elif re.search(r"\bthis\s+morning\b", lowered):
        start, end, tag = midnight.replace(hour=5), midnight.replace(hour=12), "this_morning"
    elif re.search(r"\bthis\s+afternoon\b", lowered):
        start, end, tag = midnight.replace(hour=12), midnight.replace(hour=18), "this_afternoon"
    elif re.search(r"\b(?:this\s+evening|tonight)\b", lowered):
        start, end, tag = midnight.replace(hour=18), midnight + timedelta(days=1), "this_evening"
    elif re.search(r"\byesterday\b", lowered):
        start, end, tag = midnight - timedelta(days=1), midnight, "yesterday"
    elif re.search(r"\btoday\b", lowered):
        start, end, tag = midnight, local_now, "today"
    else:
        return {}

    return {
        "startTime": int(start.timestamp() * 1000),
        "endTime": int(end.timestamp() * 1000),
        "timeTag": tag,
    }


class SearchService:
    """Connects to Protect's NL Search WebSocket and serves NL_PARSE & IMAGE_SEARCH."""

    def __init__(
        self,
        config: Config,
        store: DeviceStateStore,
        embedder: Embedder,
        vocab: RamTagVocabulary,
        *,
        client_ssl_context: ssl.SSLContext,
        search_fingerprint: str | None,
        media_fingerprint: str,
    ) -> None:
        self.config = config
        self.store = store
        self.embedder = embedder
        self.vocab = vocab
        self.client_ssl_context = client_ssl_context
        self.search_fingerprint = search_fingerprint
        self.media_fingerprint = media_fingerprint

        self._task: asyncio.Task[None] | None = None
        self._session: aiohttp.ClientSession | None = None
        self._media_session: aiohttp.ClientSession | None = None
        self.connected = False
        self.last_error: str | None = None
        self.queries_served = 0
        self.image_queries_served = 0

    @property
    def search_url(self) -> str:
        host = self.config.controller.host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"wss://{host}:{self.config.controller.search_port}/wss/nl-search/v1"

    def _ensure_search_session(self) -> aiohttp.ClientSession:
        assert self.search_fingerprint is not None
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=PinnedTCPConnector(
                    ssl_context=self.client_ssl_context,
                    expected_fingerprint=self.search_fingerprint,
                ),
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=15),
            )
        return self._session

    async def start(self) -> None:
        if self._task is not None or not self.config.embeddings.enabled:
            return
        if self.search_fingerprint is not None:
            self._ensure_search_session()
        self._media_session = aiohttp.ClientSession(
            connector=PinnedTCPConnector(
                ssl_context=self.client_ssl_context,
                expected_fingerprint=self.media_fingerprint,
            ),
            timeout=aiohttp.ClientTimeout(total=20),
        )
        self._task = asyncio.create_task(self._run_loop(), name="keystone-search")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        for sess in (self._session, self._media_session):
            if sess is not None and not sess.closed:
                await sess.close()
        self._session = None
        self._media_session = None
        self.connected = False

    async def _run_loop(self) -> None:
        backoff = 2.0
        while True:
            if not self.store.adopted:
                await asyncio.sleep(2.0)
                continue
            try:
                if self.search_fingerprint is None:
                    self.search_fingerprint, _ = await asyncio.to_thread(
                        load_or_pin_fingerprint,
                        self.config.state_dir,
                        "search",
                        self.config.controller.host,
                        self.config.controller.search_port,
                        configured_fingerprint=self.config.controller.search_fingerprint,
                        auto_pin=self.config.controller.auto_pin_tls,
                    )
                self._ensure_search_session()
                await self._connect_once()
                backoff = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.connected = False
                self.last_error = f"{type(exc).__name__}: {exc}"
                LOG.warning("Search WSS disconnected (%s); retrying in %.0fs", self.last_error, backoff)
                backoff = min(30.0, backoff * 2)
                await asyncio.sleep(backoff)

    async def _connect_once(self) -> None:
        assert self._session is not None
        async with self._session.ws_connect(
            self.search_url,
            headers={"x-ident": self.store.mac.lower()},
            protocols=("ucp4",),
            heartbeat=30,
            max_msg_size=MAX_RECORD_BYTES,
        ) as ws:
            self.connected = True
            self.last_error = None
            LOG.info("Connected Find Anything search WSS to %s", self.search_url)
            async for frame in ws:
                if frame.type == aiohttp.WSMsgType.BINARY:
                    reply = await self.handle_frame(frame.data)
                    if reply is not None and not ws.closed:
                        await ws.send_bytes(reply)
                elif frame.type == aiohttp.WSMsgType.ERROR:
                    raise ConnectionError("Search WebSocket transport error")
        self.connected = False

    async def handle_frame(self, wire: bytes) -> bytes | None:
        msg = decode_message(wire)
        if msg.header.get("type") != "request":
            return None
        req_id = str(msg.header.get("id") or "")
        action = str(msg.header.get("action") or "")

        try:
            if action == "NL_PARSE":
                result = await self._handle_nl_parse(msg.body)
            elif action == "IMAGE_SEARCH":
                result = await self._handle_image_search(msg.body)
            else:
                return make_response(req_id, {}, error=f"Unsupported search action: {action}", error_code=95)
            return make_response(req_id, result, error=None, error_code=0)
        except Exception as exc:
            LOG.warning("Search %s failed: %s", action, exc)
            return make_response(req_id, {}, error=str(exc), error_code=5)

    async def _handle_nl_parse(self, body: dict[str, Any]) -> dict[str, Any]:
        query = str(body.get("querySentence") or "").strip()
        if not query:
            raise ValueError("Empty querySentence")

        vector = await self.embedder.embed_text(query)
        key_tags = self.vocab.match_query_tags(query)
        object_types = self.vocab.infer_object_types(query)
        time_filters = parse_time_window(query, int(time.time() * 1000), self.store.timezone)

        self.queries_served += 1
        LOG.info(
            "Find Anything NL_PARSE query=%r -> objectTypes=%s keyTags=%d",
            query,
            object_types,
            len(key_tags),
        )
        return {
            "keyTags": key_tags,
            "objectTypes": object_types,
            "txtEmbed": [round(v, 6) for v in vector],
            "model": self.embedder.model_name,
            "dim": self.embedder.dimensions,
            "exact_match": False,
            **time_filters,
        }

    async def _handle_image_search(self, body: dict[str, Any]) -> dict[str, Any]:
        uri = str(body.get("imgUri") or "").strip()
        parsed = urlsplit(uri)
        if (
            parsed.scheme != "https"
            or parsed.hostname != self.config.controller.host
            or (parsed.port or 443) != self.config.controller.media_port
            or not parsed.path.startswith("/internal/files/")
            or ".." in parsed.path
        ):
            raise ValueError(f"Rejected unexpected IMAGE_SEARCH URI: {uri!r}")

        assert self._media_session is not None
        headers = {
            "x-ident": self.store.mac,
            "x-type": self.config.device.model,
            "x-sysid": self.config.device.sysid,
        }
        async with self._media_session.get(uri, headers=headers, allow_redirects=False) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Protect image fetch returned HTTP {resp.status}")
            img_bytes = await resp.read()
            if len(img_bytes) > MAX_SEARCH_IMAGE_BYTES:
                raise ValueError("Search image exceeds maximum size")

        vectors = await self.embedder.embed_image_crops(img_bytes, [(0.0, 0.0, 1.0, 1.0)])
        self.image_queries_served += 1
        return {"imgEmbed": [round(v, 6) for v in vectors[0]]}

"""Find Anything search WebSocket handler (wss://<controller>:7443/wss/nl-search/v1)."""

from __future__ import annotations

import asyncio
import calendar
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


_MONTHS = {
    name.lower(): i
    for names in (calendar.month_name, calendar.month_abbr)
    for i, name in enumerate(names)
    if i
}
_WEEKDAYS = {name.lower(): i for i, name in enumerate(calendar.day_name)}
_DAY = re.compile(
    rf"\b(?:(?:on|from)\s+)?(?:(today|yesterday)|(?:(last)\s+)?({'|'.join(_WEEKDAYS)})|"
    rf"({'|'.join(_MONTHS)})\s+(\d{{1,2}})|(\d{{1,2}})/(\d{{1,2}}))\b",
    re.I,
)
_CLOCK = r"(?:1[0-2]|0?[1-9])(?::[0-5]\d)?\s*[ap]m"
_CLOCK_RANGE = rf"(?:between|from)\s+({_CLOCK})\s+(?:and|to)\s+({_CLOCK})"
_FILLER = re.compile(r"\b(?:show\s+me|find|search\s+for|any|all|events?\s+of)\b", re.I)


def _clock_on(day: datetime, clock: str) -> datetime:
    hour, _, minute = clock[:-2].strip().partition(":")
    return day.replace(hour=int(hour) % 12 + 12 * (clock[-2] == "p"), minute=int(minute or 0))


def parse_time_window(query: str, now_epoch_ms: int, tz_name: str = "UTC") -> dict[str, Any]:
    """Return Protect's temporal filters plus the remaining visualQuery for local use."""
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo("UTC")
    now = datetime.fromtimestamp(now_epoch_ms / 1000, tz)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    visual = " ".join((query or "").split())

    def consume(match: re.Match[str]) -> None:
        nonlocal visual
        visual = visual[: match.start()] + " " + visual[match.end() :]

    start, end = day, now
    tag = ""
    rolling = re.search(
        r"\b(?:(?:in|over|during)\s+)?(?:the\s+)?(?:last|past)\s+"
        r"(?:(\d{1,6})\s+)?(minutes?|hours?|days?)\b",
        visual,
        re.I,
    )
    week = re.search(
        r"\b(?:(?:during|over|on)\s+)?(?:the\s+)?(this week|last week|(?:(?:this|last) )?weekend)\b",
        visual,
        re.I,
    )
    if rolling:
        n = max(1, int(rolling[1] or 1))
        unit = rolling[2].lower().rstrip("s")
        utc_now = now.astimezone(UTC)
        elapsed = timedelta(**{unit + "s": n})
        start = utc_now - min(elapsed, utc_now - datetime.min.replace(tzinfo=UTC))
        tag = f"last_{n}_{unit}s" if rolling[1] else f"last_{unit}"
        consume(rolling)
    elif week:
        tag = week[1].lower().replace(" ", "_")
        monday = day - timedelta(days=day.weekday())
        if "weekend" in tag:
            start = day - timedelta(days=(day.weekday() - 5) % 7)
            if tag == "last_weekend" and day.weekday() >= 5:
                start -= timedelta(days=7)
            end = min(start + timedelta(days=2), now)
        elif tag == "last_week":
            start, end = monday - timedelta(days=7), monday
        else:
            start = monday
        consume(week)
    elif night := re.search(r"\blast night\b", visual, re.I):
        start, end, tag = day - timedelta(hours=6), day + timedelta(hours=6), "last_night"
        consume(night)
    else:
        if date_match := _DAY.search(visual):
            relative, last, weekday, month, date, numeric_month, numeric_day = date_match.groups()
            if relative:
                tag = relative.lower()
                if tag == "yesterday":
                    day -= timedelta(days=1)
            elif weekday:
                tag = weekday.lower()
                delta = (day.weekday() - _WEEKDAYS[tag]) % 7
                day -= timedelta(days=delta or (7 if last else 0))
                if last:
                    tag = "last_" + tag
            else:
                m = _MONTHS[month.lower()] if month else int(numeric_month)
                d = int(date or numeric_day)
                year = day.year - ((m, d) > (day.month, day.day))
                # Search the most recent valid occurrence (including leap days).
                for y in range(year, year - 8, -1):
                    try:
                        day = day.replace(year=y, month=m, day=d)
                    except ValueError:
                        continue
                    tag = day.date().isoformat()
                    break
            if tag:
                consume(date_match)
                start, end = day, now if tag == "today" else day + timedelta(days=1)

        part = re.search(
            r"\b(?:(?:in the|this)\s+)?(morning|afternoon|evening|night|tonight)\b", visual, re.I
        )
        if part:
            name = part[1].lower()
            lo, hi = {
                "morning": (5, 12),
                "afternoon": (12, 18),
                "evening": (18, 24),
                "night": (18, 24),
                "tonight": (18, 24),
            }[name]
            start, end = day + timedelta(hours=lo), day + timedelta(hours=hi)
            tag = (tag or "this") + "_" + ("evening" if name == "tonight" else name)
            consume(part)
        if clocks := re.search(rf"\b{_CLOCK_RANGE}\b", visual, re.I):
            start, end = (_clock_on(day, clock.lower()) for clock in clocks.groups())
            if end <= start:
                end += timedelta(days=1)
            tag = (tag + "_range").lstrip("_")
            consume(clocks)
        elif point := re.search(rf"\b(at|around|after|before)\s+({_CLOCK})\b", visual, re.I):
            mode = point[1].lower()
            clock = _clock_on(day, point[2].lower())
            if mode == "after":
                start, end = clock, day + timedelta(days=1)
            elif mode == "before":
                start, end = day, clock
            else:
                radius = timedelta(minutes=30 if mode == "around" else 5)
                start, end = clock - radius, clock + radius
            tag = (tag + "_" + mode).lstrip("_")
            consume(point)

    result: dict[str, Any] = {
        "visualQuery": " ".join(_FILLER.sub(" ", visual).split()).strip(" ,.!?")
    }
    if tag:
        result.update(
            startTime=int(start.timestamp() * 1000),
            endTime=int(end.timestamp() * 1000),
            timeTag=tag,
        )
    return result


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

        time_filters = parse_time_window(query, int(time.time() * 1000), self.store.timezone)
        visual = time_filters.pop("visualQuery")
        vector = await self.embedder.embed_text(visual or query)
        remaining = visual.casefold().replace("’", "'")
        nickname_tags = []
        for nickname in sorted(self.config.vehicles.values(), key=len, reverse=True):
            name = nickname.casefold().replace("’", "'").strip()
            if not name:
                continue
            remaining, matches = re.subn(rf"(?<!\w){re.escape(name)}(?!\w)", " ", remaining)
            if matches:
                nickname_tags.append(
                    {"matchedWord": nickname, "tags": self.vocab.vehicle_tags(name)}
                )
        key_tags = nickname_tags + self.vocab.match_query_tags(remaining)
        object_types = self.vocab.infer_object_types(remaining)
        if nickname_tags and "vehicle" not in object_types:
            object_types.append("vehicle")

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

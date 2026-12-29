"""Operational status dashboard and JSON API for monitoring Keystone.

The dashboard itself is a React + shadcn/ui single-page app (source in ``web/``)
compiled to one self-contained HTML file, ``keystone/ui/index.html``. This module
serves that file with the current status embedded as a JSON seed, so the page
paints instantly and then refreshes itself from the JSON endpoints below.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import logging
import re
import secrets
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager
from functools import lru_cache
from html.parser import HTMLParser
from importlib import resources
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from aiohttp.typedefs import Handler
from keystone_perception.media_ops import origin_allowed, register_routes
from keystone_perception.pipeline import PerceptionService
from keystone_perception.server import MEDIA_TIMEOUT_S

from .aiport_profile_probe import ProfileRefreshCoolingDown
from .animal_reid import AnimalShadow
from .auth import AuthRateLimiter, hash_password_sync, normalize_ip
from .brand import APP_NAME
from .event_clips import EventClips
from .frame_cache import EventFrameCache
from .history import HistoryStore
from .history_query import HistoryQuery, query_history
from .management_lan import normalize_management_hosts, normalize_management_networks
from .metrics import CONTENT_TYPE as METRICS_CONTENT_TYPE
from .metrics import render_metrics
from .peer_networks import parse_peer_network

_SAFE_THUMB_RE = re.compile(r"^data:image/(?:jpeg|png|webp);base64,[A-Za-z0-9+/=]+$")
_MAX_RENDER_THUMB_CHARS = 20_000
_MAX_SEED_ITEMS = 60

_SEED_PLACEHOLDER = "<!--keystone:initial-data-->"


_SCRIPT_TYPE_KEYWORDS = frozenset({"", "module", "importmap", "speculationrules"})
_JS_MIME_TYPES = frozenset(
    {
        "application/ecmascript",
        "application/javascript",
        "application/x-ecmascript",
        "application/x-javascript",
        "text/ecmascript",
        "text/javascript",
        "text/javascript1.0",
        "text/javascript1.1",
        "text/javascript1.2",
        "text/javascript1.3",
        "text/javascript1.4",
        "text/javascript1.5",
        "text/jscript",
        "text/livescript",
        "text/x-ecmascript",
        "text/x-javascript",
    }
)


class _InlineScriptExtractor(HTMLParser):
    """Extract executable inline ``<script>`` bodies using an HTML parser (not regex)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.bodies: list[str] = []
        self._chunks: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "script":
            return
        # HTML5 first-attribute-wins semantics when an attribute name is repeated.
        attr_map: dict[str, str] = {}
        for k, v in attrs:
            attr_map.setdefault(k.lower(), (v or "").strip().lower())
        if "src" in attr_map:
            return
        raw_type = attr_map.get("type", "")
        media_type = raw_type.split(";", 1)[0].strip()
        if raw_type not in _SCRIPT_TYPE_KEYWORDS and media_type not in _JS_MIME_TYPES:
            return
        self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._chunks is not None:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._chunks is not None and tag.lower() == "script":
            body = "".join(self._chunks)
            if body:
                self.bodies.append(body)
            self._chunks = None


def _extract_inline_scripts(document: str) -> list[str]:
    parser = _InlineScriptExtractor()
    parser.feed(document)
    parser.close()
    return parser.bodies


def _safe_thumb_uri(raw: Any) -> str | None:
    if not isinstance(raw, str) or len(raw) > _MAX_RENDER_THUMB_CHARS:
        return None
    if _SAFE_THUMB_RE.match(raw):
        return raw
    return None


def _safe_json_for_script(data: Any) -> str:
    """JSON that cannot terminate the surrounding <script> element or open a comment."""
    raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )


def _clean_items(items: Any) -> list[dict[str, Any]]:
    """Bound the seed size and drop any thumbnail that isn't a small raster data URI."""
    cleaned: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return cleaned
    for raw in items[:_MAX_SEED_ITEMS]:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        if "thumbnail" in item:
            safe = _safe_thumb_uri(item.get("thumbnail"))
            if safe:
                item["thumbnail"] = safe
            else:
                item.pop("thumbnail", None)
        cleaned.append(item)
    return cleaned


_FALLBACK_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{title}</title>
</head>
<body style="font:14px/1.5 system-ui,sans-serif;max-width:40rem;margin:4rem auto;padding:0 1rem">
<h1 style="font-size:20px">{title}</h1>
<p>The dashboard bundle (<code>keystone/ui/index.html</code>) is missing from this install.
Build it with <code>cd web &amp;&amp; npm ci &amp;&amp; npm run build</code>.</p>
<p>The JSON API still works: <a href="api/status">/api/status</a>, <a href="api/events">/api/events</a>,
<a href="api/activity">/api/activity</a>.</p>
{seed}
</body>
</html>
"""


@lru_cache(maxsize=1)
def _load_template() -> str | None:
    try:
        return resources.files("keystone").joinpath("ui", "index.html").read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, OSError):
        return None


@lru_cache(maxsize=1)
def _content_security_policy() -> str:
    """CSP that allows exactly the bundle's inline scripts (by hash) and nothing remote."""
    template = _load_template() or ""
    hashes = [
        f"'sha256-{base64.b64encode(hashlib.sha256(body.encode('utf-8')).digest()).decode('ascii')}'"
        for body in _extract_inline_scripts(template)
    ]
    script_src = " ".join(hashes) if hashes else "'none'"
    return (
        "default-src 'none'; "
        f"script-src {script_src}; "
        "style-src 'unsafe-inline'; "
        "img-src 'self' data:; "
        "font-src data:; "
        "connect-src 'self'; "
        # Home Assistant Ingress frames the page from the same origin.
        "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
    )


def _render_dashboard(
    status: dict[str, Any],
    events: list[dict[str, Any]],
    activity: list[dict[str, Any]] | None = None,
    *,
    generated_at_ms: int | None = None,
    demo: dict[str, Any] | None = None,
) -> str:
    """Return the dashboard HTML with the current state embedded as a JSON seed.

    The same document works when served (it then polls ``/api/*`` every few
    seconds) and when saved to disk, where it renders as a static snapshot.
    ``demo`` (``{"link": url | None, "queue": [events]}``) marks sample data:
    the page then never polls, animates its counters, and releases the queued
    events one at a time.
    """
    status = status if isinstance(status, dict) else {}
    payload = {
        "generatedAt": int(generated_at_ms if generated_at_ms is not None else time.time() * 1000),
        "status": status,
        "events": _clean_items(events),
        "activity": _clean_items(activity if activity is not None else []),
    }
    if demo is not None:
        link = demo.get("link")
        payload["demo"] = {
            "link": link if isinstance(link, str) and link.startswith(("https://", "http://", "/")) else None,
            "queue": _clean_items(demo.get("queue") or []),
        }
    seed = (
        '<script id="keystone-initial-data" type="application/json">'
        f"{_safe_json_for_script(payload)}</script>"
    )

    template = _load_template()
    if template is None:
        title = html.escape(str(status.get("app") or APP_NAME))
        return _FALLBACK_HTML.format(title=title, seed=seed)
    if _SEED_PLACEHOLDER in template:
        return template.replace(_SEED_PLACEHOLDER, seed, 1)
    return template.replace("</body>", f"{seed}</body>", 1)


def _animal_routes(app: web.Application, shadow: AnimalShadow) -> None:
    store = shadow.store
    headers = {"Cache-Control": "no-store", "Cross-Origin-Resource-Policy": "same-origin"}

    async def animals(request: web.Request) -> web.Response:
        try:
            if request.method == "POST":
                # A non-simple request prevents cross-site form submission, including
                # requests from another port on the same host. No CORS exceptions.
                # TLS may end at a proxy. Never infer the public origin from forwarded headers.
                web_config = shadow.config.web
                if request.headers.get("X-Keystone-Review") != "1" or not origin_allowed(
                    request, web_config.external_origin, *web_config.external_origins
                ):
                    raise web.HTTPForbidden()
                if "animal" in request.match_info:
                    await asyncio.to_thread(shadow.upload, request.match_info["animal"], await request.read())
                else:
                    data = await request.json()
                    if not isinstance(data, dict):
                        raise web.HTTPBadRequest()
                    if data.get("action") == "preview":
                        result = await asyncio.to_thread(shadow.preview, data)
                        return web.json_response(result, headers=headers)
                    if data.get("action") == "integration":
                        await asyncio.to_thread(store.configure, data)
                    else:
                        await asyncio.to_thread(store.change, data)
            snapshot = await asyncio.to_thread(store.snapshot)
            snapshot["protectReady"] = shadow.protect_allowed(None)
            return web.json_response(snapshot, headers=headers)
        except (ValueError, KeyError, TypeError, sqlite3.IntegrityError, sqlite3.ProgrammingError):
            return web.json_response({"error": "Check the values or refresh if the event has changed."}, status=400)
        except (OSError, sqlite3.Error, RuntimeError):
            return web.json_response({"error": "Animal storage or model unavailable."}, status=503)

    async def photo(request: web.Request) -> web.Response:
        info = request.match_info
        image = await asyncio.to_thread(store.photo, info["kind"], info["key"])
        if not image:
            raise web.HTTPNotFound()
        return web.Response(body=image, content_type="image/png", headers=headers)

    async def retention(_app):
        async def cleanup():
            while True:
                try:
                    await asyncio.to_thread(store.prune)
                except Exception as exc:
                    logging.getLogger(__name__).warning("Animal retention unavailable (%s)", type(exc).__name__)
                await asyncio.sleep(3600)

        task = asyncio.create_task(cleanup())
        yield
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    app.cleanup_ctx.append(retention)
    app.router.add_get("/api/animals", animals)
    app.router.add_post("/api/animals", animals)
    app.router.add_post("/api/animals/{animal}/photo", animals)
    app.router.add_get("/api/animals/{kind:refs|detections}/{key}", photo)


def create_status_app(
    status_provider: Callable[[], dict[str, Any]],
    events_provider: Callable[[], list[dict[str, Any]]] | None = None,
    activity_provider: Callable[[], list[dict[str, Any]]] | None = None,
    *,
    history: HistoryStore | None = None,
    frame_cache: EventFrameCache | None = None,
    event_clips: EventClips | None = None,
    animal_shadow: AnimalShadow | None = None,
    allowed_clients: Iterable[str] = (),
    onvif_profile_refresh: Callable[[str], Awaitable[bool]] | None = None,
    analysis_profile_update: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    analysis_profile_operation_status: Callable[[str], dict[str, Any] | None] | None = None,
    analysis_defaults_update: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    live_preview: Callable[[web.Request, Callable[[], object]], Awaitable[web.StreamResponse]] | None = None,
    plate_osd_observations: Callable[[str], list[dict[str, Any]]] | None = None,
    management_password: str = "",
    management_auth_mode: str = "password",
    management_trusted_clients: Iterable[str] = (),
    management_allowed_hosts: Iterable[str] = (),
    management_allow_http: bool = False,
    management_trusted_proxies: Iterable[str] = (),
    perception: PerceptionService | None = None,
    external_origin: str = "",
    external_origins: Iterable[str] = (),
    vision_slot: Callable[[], AbstractAsyncContextManager[None]] | None = None,
    ffmpeg: str = "ffmpeg",
) -> web.Application:
    networks = [parse_peer_network(entry) for entry in allowed_clients]
    trusted_proxies = [parse_peer_network(entry) for entry in management_trusted_proxies]
    management_credential = hash_password_sync("dashboard", management_password) if management_password else None
    if management_auth_mode not in {"password", "trusted_lan"}:
        raise ValueError("Invalid management authentication mode")
    lan_networks = [parse_peer_network(entry) for entry in normalize_management_networks(
        list(management_trusted_clients)
    )]
    lan_hosts = set(normalize_management_hosts(list(management_allowed_hosts)))
    management_limiter = AuthRateLimiter()
    # The peer and transport are bound to trusted-LAN sessions. Password sessions
    # retain their existing behavior.
    management_sessions: dict[str, tuple[str, float, str | None, bool]] = {}

    @web.middleware
    async def only_allowed_clients(request: web.Request, handler: Handler) -> web.StreamResponse:
        remote = normalize_ip(request.remote)
        allowed = remote is not None and any(ip_address(remote) in network for network in networks)
        # Liveness probes, such as the Linux installer's, may come from outside the list.
        if not allowed and request.path != "/healthz":
            raise web.HTTPForbidden(text="This client is not allowed to open the dashboard")
        return await handler(request)

    @web.middleware
    async def audit_management(request: web.Request, handler: Handler) -> web.StreamResponse:
        if request.method not in {"POST", "PUT", "PATCH", "DELETE"} or not request.path.startswith("/api/"):
            return await handler(request)
        status = 500
        try:
            response = await handler(request)
            status = response.status
            return response
        except web.HTTPException as exc:
            status = exc.status
            raise
        finally:
            resource = request.match_info.route.resource
            route = resource.canonical if resource is not None else "unmatched"
            logging.getLogger(__name__).info(
                "management audit method=%s route=%s status=%s", request.method, route, status
            )

    app = web.Application(
        middlewares=([only_allowed_clients] if networks else []) + [audit_management],
        client_max_size=16 * 1024,
    )

    register_routes(
        app, perception, authorize=event_clips.authorize if event_clips else None,
        external_origin=external_origin, external_origins=tuple(external_origins),
        vision_slot=vision_slot, ffmpeg=ffmpeg,
    )
    if perception is not None:
        async def media_session(_app):
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=MEDIA_TIMEOUT_S)) as session:
                perception.session = session
                yield
                await perception.close()

        app.cleanup_ctx.append(media_session)

    if history is None and events_provider is None:
        raise ValueError("A history store or events provider is required")

    def _uses_live_history() -> bool:
        if history is None or history.pending_writes:
            return True
        dropped = history.dropped_activity_times
        if not dropped:
            return False
        # Rejected records stay visible for as long as their live buffers retain them.
        return any(
            item.get("timestamp") in dropped
            for provider in (events_provider, activity_provider) if provider
            for item in provider()
        )

    async def _get_recent(
        archived: Callable[[], list[dict[str, Any]]] | None,
        live: Callable[[], list[dict[str, Any]]] | None,
    ) -> list[dict[str, Any]]:
        if archived and not _uses_live_history():
            try:
                return await asyncio.to_thread(archived)
            except (sqlite3.Error, OSError):
                pass
        if live:
            return live()
        raise web.HTTPServiceUnavailable(text="Activity history is unavailable")

    async def _get_events() -> list[dict[str, Any]]:
        return await _get_recent(history.latest_events if history else None, events_provider)

    async def _get_activity() -> list[dict[str, Any]]:
        return await _get_recent(
            history.latest_activity if history else None, activity_provider or events_provider
        )

    async def index(_request: web.Request) -> web.Response:
        events = await _get_events()
        activity = await _get_activity() if history is not None or activity_provider else None
        resp = web.Response(
            text=_render_dashboard(status_provider(), events, activity),
            content_type="text/html",
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": _content_security_policy(),
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            },
        )
        resp.enable_compression()
        return resp

    async def api_status(_request: web.Request) -> web.Response:
        return web.json_response(status_provider())

    async def api_events(_request: web.Request) -> web.Response:
        return web.json_response({"events": await _get_events()})

    def event_frames_response(event_id: str) -> web.Response:
        frames = frame_cache.get(event_id) if frame_cache is not None else ()
        headers = {"Cache-Control": "no-store"}
        if not frames:
            return web.json_response({"error": "Event frames not found"}, status=404, headers=headers)
        first_ms = frames[0][0]
        return web.json_response(
            {
                "eventId": event_id,
                "frames": [
                    {
                        "timestampMs": ts,
                        "offsetMs": ts - first_ms,
                        "contentType": "image/jpeg",
                        "dataUrl": "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii"),
                    }
                    for ts, data in frames
                ],
            },
            headers=headers,
        )

    async def api_event_frames(request: web.Request) -> web.Response:
        return await asyncio.to_thread(event_frames_response, request.match_info["event_id"])

    async def api_activity(_request: web.Request) -> web.Response:
        return web.json_response({"activity": await _get_activity()})

    def _same_origin(request: web.Request) -> bool:
        origin = request.headers.get("Origin")
        try:
            parsed_origin = urlsplit(origin) if origin else None
        except ValueError:
            return False
        return bool(
            parsed_origin is not None
            and parsed_origin.scheme in {"http", "https"}
            and parsed_origin.netloc.lower() == request.host.lower()
            and parsed_origin.username is None
            and parsed_origin.password is None
            and parsed_origin.path in {"", "/"}
            and not parsed_origin.query
            and not parsed_origin.fragment
            and request.headers.get("Sec-Fetch-Site", "same-origin").lower() == "same-origin"
        )

    def _same_origin_read(request: web.Request) -> bool:
        """Validate a credentialed read without requiring write-request CSRF tokens.

        Browsers normally omit Origin on same-origin GET fetches and include
        Sec-Fetch-Site. If Origin is present, it remains authoritative. When
        Fetch Metadata is unavailable, a same-origin Referer is required.
        """
        origin = request.headers.get("Origin")
        fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
        referer = request.headers.get("Referer")

        if fetch_site and fetch_site != "same-origin":
            return False
        if origin:
            return _same_origin(request)
        if referer:
            try:
                parsed_referer = urlsplit(referer)
            except ValueError:
                return False
            referer_matches = (
                parsed_referer.scheme in {"http", "https"}
                and parsed_referer.netloc.lower() == request.host.lower()
                and parsed_referer.username is None
                and parsed_referer.password is None
            )
            return referer_matches
        # Plain HTTP LAN origins may omit both Fetch Metadata and Referer
        # (the dashboard uses Referrer-Policy: no-referrer). A non-simple
        # header requires a CORS preflight for cross-origin browser requests;
        # this application does not grant cross-origin access.
        return fetch_site == "same-origin" or (
            management_auth_mode == "trusted_lan" and not fetch_site and request.headers.get("X-Keystone-Read") == "1"
        )

    def _is_secure_management_request(request: web.Request) -> bool:
        if request.secure:
            return True
        remote = normalize_ip(request.remote)
        if remote is None or not any(ip_address(remote) in network for network in trusted_proxies):
            return False
        forwarded_proto = request.headers.get("X-Forwarded-Proto", "").strip().lower()
        return forwarded_proto == "https"

    def _trusted_client(request: web.Request) -> bool:
        if management_auth_mode != "trusted_lan" or not lan_networks or not lan_hosts:
            return False
        # Direct peer only. A proxy's address cannot identify its downstream client.
        if any(
            key.lower() in {"forwarded", "x-real-ip"} or key.lower().startswith("x-forwarded-")
            for key in request.headers
        ):
            return False
        remote = normalize_ip(request.remote)
        if remote is None:
            return False
        address = ip_address(remote)
        if any(address in network for network in trusted_proxies):
            return False
        if networks and not any(address in network for network in networks):
            return False
        if not any(address in network for network in lan_networks):
            return False
        if request.headers.get("Host", "").lower() not in lan_hosts:
            return False
        return request.secure or management_allow_http

    def _trusted_origin(request: web.Request) -> bool:
        if not _trusted_client(request) or not _same_origin(request):
            return False
        try:
            return urlsplit(request.headers["Origin"]).scheme == request.scheme
        except (KeyError, ValueError):
            return False

    def _session(request: web.Request) -> tuple[str, str] | None:
        sid = request.cookies.get("keystone_management")
        if not sid:
            return None
        session = management_sessions.get(sid)
        if session is None:
            return None
        csrf, expires_at, peer, secure = session
        if expires_at <= time.monotonic():
            management_sessions.pop(sid, None)
            return None
        if management_auth_mode == "trusted_lan" and (
            not _trusted_client(request) or peer != normalize_ip(request.remote) or secure != request.secure
        ):
            return None
        return sid, csrf

    def _management_transport(request: web.Request) -> None:
        if management_auth_mode == "trusted_lan":
            if not _trusted_client(request):
                raise web.HTTPForbidden(text="Trusted management source required")
        else:
            if not management_credential:
                raise web.HTTPServiceUnavailable(text="Dashboard management is not configured")
            if not _is_secure_management_request(request):
                raise web.HTTPUpgradeRequired(text="HTTPS is required for management actions")

    def _require_management(request: web.Request) -> tuple[str, str]:
        _management_transport(request)
        if not (_trusted_origin(request) if management_auth_mode == "trusted_lan" else _same_origin(request)):
            raise web.HTTPForbidden(text="Same-origin request required")
        session = _session(request)
        if session is None:
            raise web.HTTPUnauthorized(text="Management authentication required")
        if not secrets.compare_digest(request.headers.get("X-CSRF-Token", ""), session[1]):
            raise web.HTTPForbidden(text="CSRF verification failed")
        return session

    def _require_management_read(request: web.Request) -> tuple[str, str]:
        """Require a live session and a same-origin browser context for reads."""
        _management_transport(request)
        if not _same_origin_read(request):
            raise web.HTTPForbidden(text="Same-origin request required")
        if management_auth_mode == "trusted_lan":
            referer = request.headers.get("Referer")
            origin = request.headers.get("Origin")
            if origin and not _trusted_origin(request):
                raise web.HTTPForbidden(text="Same-origin request required")
            if referer and urlsplit(referer).scheme != request.scheme:
                raise web.HTTPForbidden(text="Same-origin request required")
        session = _session(request)
        if session is None:
            raise web.HTTPUnauthorized(text="Management authentication required")
        return session

    def _new_session(request: web.Request, *, trusted: bool) -> web.Response:
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        now = time.monotonic()
        for key, (_, expiry, _, _) in list(management_sessions.items()):
            if expiry <= now:
                management_sessions.pop(key, None)
        if len(management_sessions) >= 256:
            oldest = min(management_sessions, key=lambda key: management_sessions[key][1])
            management_sessions.pop(oldest, None)
        management_sessions[sid] = (
            csrf, now + 8 * 60 * 60,
            normalize_ip(request.remote) if trusted else None,
            request.secure if trusted else True,
        )
        response = web.json_response({"authenticated": True, "csrfToken": csrf})
        response.headers["Cache-Control"] = "no-store"
        response.set_cookie(
            "keystone_management", sid, httponly=True,
            secure=request.secure if trusted else True, samesite="Strict", path="/", max_age=8 * 60 * 60,
        )
        return response

    async def api_management_trusted_session(request: web.Request) -> web.Response:
        if not _trusted_origin(request):
            raise web.HTTPForbidden(text="Trusted same-origin management required")
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="JSON required")
        if request.content_length is not None and request.content_length > 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=1024, actual_size=request.content_length)
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise web.HTTPBadRequest(text="Invalid JSON") from exc
        if body != {}:
            raise web.HTTPBadRequest(text="Empty JSON object required")
        existing = _session(request)
        if existing is not None:
            return web.json_response(
                {"authenticated": True, "csrfToken": existing[1]}, headers={"Cache-Control": "no-store"}
            )
        return _new_session(request, trusted=True)

    async def api_management_login(request: web.Request) -> web.Response:
        if management_auth_mode != "password" or not management_credential:
            raise web.HTTPServiceUnavailable(text="Dashboard management is not configured")
        if not _is_secure_management_request(request):
            raise web.HTTPUpgradeRequired(text="HTTPS is required for management actions")
        if not _same_origin(request):
            raise web.HTTPForbidden(text="Same-origin request required")
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="JSON required")
        if request.content_length is not None and request.content_length > 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=1024, actual_size=request.content_length)
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise web.HTTPBadRequest(text="Invalid JSON") from exc
        if not isinstance(body, dict) or set(body) != {"password"} or not isinstance(body["password"], str):
            raise web.HTTPBadRequest(text="password is required")
        matched, retry_after = await management_limiter.verify_password(
            request.remote,
            "dashboard",
            body["password"],
            stored_cred=management_credential,
            adopted=True,
            config_username="",
            config_password="",
        )
        if retry_after:
            raise web.HTTPTooManyRequests(
                text="Authentication is temporarily rate limited",
                headers={"Retry-After": str(max(1, int(retry_after)))},
            )
        if not matched:
            raise web.HTTPUnauthorized(text="Invalid management password")
        return _new_session(request, trusted=False)

    async def api_management_session(request: web.Request) -> web.Response:
        trusted = management_auth_mode == "trusted_lan"
        can_start = trusted and _trusted_client(request)
        session = _session(request)
        if trusted and session is not None and not _same_origin_read(request):
            raise web.HTTPForbidden(text="Same-origin request required")
        data = {
            "configured": bool(lan_networks and lan_hosts) if trusted else bool(management_credential),
            "authenticated": session is not None,
            "authMode": management_auth_mode,
            "canStartTrustedSession": can_start,
            "httpManagement": bool(trusted and management_allow_http),
        }
        if session is not None:
            data["csrfToken"] = session[1]
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    async def api_management_logout(request: web.Request) -> web.Response:
        sid, _ = _require_management(request)
        management_sessions.pop(sid, None)
        response = web.json_response({"authenticated": False})
        response.headers["Cache-Control"] = "no-store"
        response.del_cookie("keystone_management", path="/")
        return response

    async def api_onvif_profile_refresh(request: web.Request) -> web.Response:
        if onvif_profile_refresh is None:
            raise web.HTTPServiceUnavailable(text="ONVIF profile discovery is unavailable")
        _require_management(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="JSON required")
        if request.content_length is not None and request.content_length > 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=1024, actual_size=request.content_length)
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise web.HTTPBadRequest(text="Invalid JSON") from exc
        if (
            not isinstance(body, dict)
            or set(body) != {"deviceId"}
            or not isinstance(body.get("deviceId"), str)
        ):
            raise web.HTTPBadRequest(text="deviceId is required")
        device_id = body["deviceId"].strip()
        if not device_id or len(device_id) > 64:
            raise web.HTTPBadRequest(text="Invalid deviceId")
        try:
            refreshed = await onvif_profile_refresh(device_id)
        except ProfileRefreshCoolingDown as exc:
            raise web.HTTPTooManyRequests(
                text="Profile refresh is cooling down",
                headers={"Retry-After": str(max(1, int(exc.retry_after)))},
            ) from exc
        if not refreshed:
            raise web.HTTPConflict(text="Camera pairing changed or is no longer active")
        return web.json_response({"ok": True})

    async def api_analysis_profile_update(request: web.Request) -> web.Response:
        if analysis_profile_update is None:
            raise web.HTTPServiceUnavailable(text="Analysis profile selection is unavailable")
        _require_management(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="JSON required")
        if request.content_length is not None and request.content_length > 2048:
            raise web.HTTPRequestEntityTooLarge(max_size=2048, actual_size=request.content_length)
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise web.HTTPBadRequest(text="Invalid JSON") from exc
        allowed = {
            "deviceId", "profileToken", "detectFps", "maxWidth", "snapshotMaxWidth",
            "packageEnabled", "lprProvider", "name", "inferenceMode",
            "hdSnapshotsEnabled", "protectOverlayEnabled", "plateOsdEnabled",
        }
        if not isinstance(body, dict) or set(body) - allowed or "deviceId" not in body:
            raise web.HTTPBadRequest(text="Invalid analysis profile request")
        if not isinstance(body["deviceId"], str) or not body["deviceId"].strip():
            raise web.HTTPBadRequest(text="Invalid deviceId")
        profile_token = body.get("profileToken")
        if profile_token is not None and (not isinstance(profile_token, str) or not profile_token or len(profile_token) > 128):
            raise web.HTTPBadRequest(text="Invalid profileToken")
        detect_fps = body.get("detectFps")
        max_width = body.get("maxWidth")
        if detect_fps is not None and (isinstance(detect_fps, bool) or not isinstance(detect_fps, (int, float)) or not 0.1 <= detect_fps <= 30):
            raise web.HTTPBadRequest(text="detectFps must be between 0.1 and 30")
        if max_width is not None and (isinstance(max_width, bool) or not isinstance(max_width, int) or max_width < 320 or max_width > 7680 or max_width % 2):
            raise web.HTTPBadRequest(text="maxWidth must be an even integer from 320 to 7680")
        snapshot_width = body.get("snapshotMaxWidth")
        if snapshot_width is not None and (
            isinstance(snapshot_width, bool)
            or not isinstance(snapshot_width, int)
            or snapshot_width < 0
            or snapshot_width > 7680
            or (snapshot_width != 0 and snapshot_width < 320)
            or snapshot_width % 2
        ):
            raise web.HTTPBadRequest(text="snapshotMaxWidth must be zero or an even integer from 320 to 7680")
        package_enabled = body.get("packageEnabled")
        for key in ("hdSnapshotsEnabled", "protectOverlayEnabled", "plateOsdEnabled"):
            if body.get(key) is not None and not isinstance(body[key], bool):
                raise web.HTTPBadRequest(text=f"{key} must be a boolean or null")
        inference_mode = body.get("inferenceMode")
        if inference_mode is not None and (
            not isinstance(inference_mode, str) or inference_mode not in {"adaptive", "fixed"}
        ):
            raise web.HTTPBadRequest(text="inferenceMode must be adaptive, fixed, or null")
        if package_enabled is not None and not isinstance(package_enabled, bool):
            raise web.HTTPBadRequest(text="packageEnabled must be a boolean or null")
        lpr_provider = body.get("lprProvider")
        if lpr_provider is not None and (
            not isinstance(lpr_provider, str) or lpr_provider not in {"native", "disabled"}
        ):
            raise web.HTTPBadRequest(text="lprProvider must be native, disabled, or null")
        name = body.get("name")
        if name is not None and (
            not isinstance(name, str)
            or not name.strip()
            or len(name.strip()) > 64
            or not name.isprintable()
        ):
            raise web.HTTPBadRequest(text="name must be between 1 and 64 printable characters")
        try:
            update = {
                "deviceId": body["deviceId"].strip(),
            }
            for key in ("profileToken", "detectFps", "maxWidth", "inferenceMode"):
                if key in body:
                    update[key] = body[key]
            for key in ("hdSnapshotsEnabled", "protectOverlayEnabled", "plateOsdEnabled"):
                if key in body:
                    update[key] = body[key]
            if "snapshotMaxWidth" in body:
                update["snapshotMaxWidth"] = snapshot_width
            if "packageEnabled" in body:
                update["packageEnabled"] = package_enabled
            if "lprProvider" in body:
                update["lprProvider"] = lpr_provider
            if "name" in body:
                update["name"] = name.strip() if isinstance(name, str) else None
            result = await analysis_profile_update(update)
        except ValueError as exc:
            raise web.HTTPConflict(text=str(exc)) from exc
        if not result.get("ok"):
            raise web.HTTPConflict(text="Analysis profile was not changed")
        return web.json_response(
            result,
            status=202 if result.get("accepted") and result.get("operationId") else 200,
            headers={"Cache-Control": "no-store"},
        )

    async def api_live_preview(request: web.Request) -> web.StreamResponse:
        if live_preview is None:
            raise web.HTTPNotFound()
        _require_management_read(request)
        return await live_preview(request, lambda: _require_management_read(request))

    async def api_plate_osd_observations(request: web.Request) -> web.Response:
        if plate_osd_observations is None:
            raise web.HTTPNotFound()
        _require_management_read(request)
        return web.json_response(plate_osd_observations(request.match_info["device"]),
                                 headers={"Cache-Control": "no-store"})

    async def api_analysis_profile_operation(request: web.Request) -> web.Response:
        if analysis_profile_operation_status is None:
            raise web.HTTPServiceUnavailable(text="Analysis profile operation status is unavailable")
        _require_management_read(request)
        operation_id = request.match_info.get("operation_id", "")
        if not re.fullmatch(r"[0-9a-f]{32}", operation_id):
            raise web.HTTPNotFound(text="Analysis profile operation was not found")
        operation = analysis_profile_operation_status(operation_id)
        if operation is None:
            raise web.HTTPNotFound(text="Analysis profile operation was not found")
        return web.json_response(operation, headers={"Cache-Control": "no-store"})

    async def api_analysis_defaults_update(request: web.Request) -> web.Response:
        if analysis_defaults_update is None:
            raise web.HTTPServiceUnavailable(text="Analysis defaults are unavailable")
        _require_management(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="JSON required")
        if request.content_length is not None and request.content_length > 2048:
            raise web.HTTPRequestEntityTooLarge(max_size=2048, actual_size=request.content_length)
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise web.HTTPBadRequest(text="Invalid JSON") from exc
        allowed = {
            "detectFps", "maxWidth", "snapshotMaxWidth", "packageEnabled", "lprProvider",
            "refreshProfilesOnStartup", "automaticProfileRefresh", "profileRefreshIntervalSeconds",
            "profileVerificationTimeoutSeconds", "analysisActivationTimeoutSeconds",
            "revalidateChangedProfiles",
        }
        if not isinstance(body, dict) or not body or set(body) - allowed:
            raise web.HTTPBadRequest(text="Invalid analysis defaults request")
        fps = body.get("detectFps")
        if fps is not None and (
            isinstance(fps, bool) or not isinstance(fps, (int, float)) or not 0.1 <= fps <= 30
        ):
            raise web.HTTPBadRequest(text="detectFps must be between 0.1 and 30")
        for key, minimum in (("maxWidth", 320), ("snapshotMaxWidth", 0)):
            value = body.get(key)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value < minimum
                or value > 7680
                or value % 2
                or (key == "snapshotMaxWidth" and value != 0 and value < 320)
            ):
                raise web.HTTPBadRequest(text=f"{key} must be an even value in its supported range")
        package_enabled = body.get("packageEnabled")
        if package_enabled is not None and not isinstance(package_enabled, bool):
            raise web.HTTPBadRequest(text="packageEnabled must be a boolean or null")
        provider = body.get("lprProvider")
        if provider is not None and (
            not isinstance(provider, str) or provider not in {"native", "disabled"}
        ):
            raise web.HTTPBadRequest(text="lprProvider must be native, disabled, or null")
        for key in (
            "refreshProfilesOnStartup", "automaticProfileRefresh", "revalidateChangedProfiles"
        ):
            value = body.get(key)
            if value is not None and not isinstance(value, bool):
                raise web.HTTPBadRequest(text=f"{key} must be a boolean")
        interval = body.get("profileRefreshIntervalSeconds")
        if interval is not None and (
            isinstance(interval, bool)
            or not isinstance(interval, int)
            or not 60 <= interval <= 86_400
        ):
            raise web.HTTPBadRequest(text="profileRefreshIntervalSeconds must be between 60 and 86400")
        for key in ("profileVerificationTimeoutSeconds", "analysisActivationTimeoutSeconds"):
            value = body.get(key)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or not 5 <= value <= 60
            ):
                raise web.HTTPBadRequest(text=f"{key} must be between 5 and 60")
        try:
            result = await analysis_defaults_update(body)
        except ValueError as exc:
            raise web.HTTPConflict(text=str(exc)) from exc
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def api_history(request: web.Request) -> web.Response:
        assert history is not None
        try:
            query = HistoryQuery.parse(request.query)
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from exc
        if history.pending_writes:
            await asyncio.to_thread(history.retry_pending)
        if _uses_live_history():
            raise web.HTTPServiceUnavailable(text="Activity history is incomplete; showing live activity")
        try:
            result = await asyncio.to_thread(query_history, history, query)
        except (sqlite3.Error, OSError) as exc:
            raise web.HTTPServiceUnavailable(text="Activity history is unavailable") from exc
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def healthz(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def metrics(_request: web.Request) -> web.Response:
        return web.Response(
            text=render_metrics(status_provider()),
            headers={"Content-Type": METRICS_CONTENT_TYPE, "Cache-Control": "no-store"},
        )

    if animal_shadow is not None:
        _animal_routes(app, animal_shadow)
    app.router.add_get("/", index)
    app.router.add_get("/api/status", api_status)
    app.router.add_get("/api/events", api_events)
    app.router.add_get("/api/events/{event_id:[^/]*}/frames", api_event_frames)
    if event_clips is not None:
        app.router.add_get("/api/events/{event_id}/clip.mp4", event_clips.serve, allow_head=False)
    app.router.add_get("/api/activity", api_activity)
    if live_preview is not None:
        app.router.add_get("/api/live/{device}", api_live_preview, allow_head=False)
    if plate_osd_observations is not None:
        app.router.add_get("/api/plate-osd/{device}/observations", api_plate_osd_observations, allow_head=False)
    app.router.add_get("/api/management/session", api_management_session)
    if management_auth_mode == "trusted_lan":
        app.router.add_post("/api/management/trusted-session", api_management_trusted_session)
        app.router.add_delete("/api/management/session", api_management_logout)
    elif management_credential:
        app.router.add_post("/api/management/session", api_management_login)
        app.router.add_delete("/api/management/session", api_management_logout)
    if onvif_profile_refresh is not None:
        app.router.add_post("/api/onvif/profiles/refresh", api_onvif_profile_refresh)
    if analysis_profile_update is not None:
        app.router.add_post("/api/analysis/profile", api_analysis_profile_update)
    if analysis_profile_operation_status is not None:
        app.router.add_get(
            "/api/analysis/profile/operations/{operation_id}", api_analysis_profile_operation
        )
    if analysis_defaults_update is not None:
        app.router.add_post("/api/analysis/defaults", api_analysis_defaults_update)
    if history is not None:
        app.router.add_get("/api/history", api_history)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/metrics", metrics)
    return app

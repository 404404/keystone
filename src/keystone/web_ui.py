"""Minimal status web UI and JSON API for monitoring adoption, search, and captions."""

from __future__ import annotations

import html
from collections.abc import Callable
from typing import Any

from aiohttp import web

from .brand import APP_NAME, APP_VERSION


def _clip_detail(emb: dict[str, Any]) -> str:
    """', int8, text: lazy' style suffix for the Find Anything card (empty for non-CLIP)."""
    if "quantization" not in emb:
        return ""
    text_state = "loaded" if emb.get("textModelLoaded") else "lazy"
    return f", {emb['quantization']}, text: {text_state}"


def _render_dashboard(status: dict[str, Any], events: list[dict[str, Any]]) -> str:
    ctrl = status.get("control", {})
    srch = status.get("search", {})
    wrk = status.get("worker", {})
    vis = status.get("vision", {})
    emb = status.get("embeddings", {})
    ap = status.get("aiport", {})
    fc = status.get("faces", {})

    retro_line = ""
    if emb.get("retroactiveProcessing") or int(wrk.get("retroactiveCompleted", 0)):
        retro_line = (
            f'<div class="muted">Retroactive: {int(wrk.get("retroactiveQueued", 0))} queued &middot; '
            f'{int(wrk.get("retroactiveCompleted", 0))} events / '
            f'{int(wrk.get("retroactiveImagesIndexed", 0))} thumbnails indexed &middot; '
            f'{int(wrk.get("retroactiveFailed", 0))} err</div>'
        )

    def badge(ok: bool, yes: str = "ONLINE", no: str = "WAITING") -> str:
        cls = "ok" if ok else "warn"
        return f'<span class="badge {cls}">{html.escape(yes if ok else no)}</span>'

    aiport_card = ""
    if ap.get("enabled"):
        paired = ap.get("pairedCameras") or []
        aiport_card = (
            f'<div class="card">'
            f'<h2>AI Port X (ONVIF)</h2>'
            f'<div class="val">{badge(bool(ap.get("connected")), "ONLINE", "READY TO ADOPT")}</div>'
            f'<div class="muted" style="margin-top:6px">MAC: <code>{html.escape(str(ap.get("mac", "")))}</code></div>'
            f'<div class="muted">Paired: {len(paired)} cam(s) &middot; {int(ap.get("totalSmartEvents", 0))} smart events</div>'
            f'</div>'
        )

    faces_card = ""
    if fc.get("enabled"):
        gal = fc.get("gallery") or {}
        per = gal.get("perPerson") or {}
        faces_card = (
            f'<div class="card">'
            f'<h2>Face Recognition</h2>'
            f'<div class="val">{badge(bool(fc.get("ready")), "READY", "LOADING")}</div>'
            f'<div class="muted" style="margin-top:6px">{html.escape(str(fc.get("detector", "")))} + '
            f'{html.escape(str(fc.get("recognizer", "")))}</div>'
            f'<div class="muted">Gallery: {int(gal.get("people", 0))} people / {int(gal.get("templates", 0))} refs</div>'
            f'<div class="muted">{html.escape(", ".join(f"{k} ({v})" for k, v in per.items()))}</div>'
            f'<div class="muted">Matched faces: {int(fc.get("facesMatched", 0))} in {int(fc.get("eventsScanned", 0))} scans</div>'
            f'</div>'
        )

    rows = []
    for ev in events[:30]:
        tags_html = "".join(
            f'<span class="tag">{html.escape(str(t))}</span>' for t in (ev.get("tags") or [])[:10]
        )
        people_html = "".join(
            f'<span class="tag person" title="{html.escape(str(i.get("source", "")))}">'
            f'{html.escape(str(i.get("name", "")))}'
            f'{"" if i.get("source") != "propagated" else " ↪"}</span>'
            for i in (ev.get("identities") or [])
            if isinstance(i, dict)
        )
        rows.append(
            f"<tr>"
            f"<td><code>{html.escape(str(ev.get('cameraId', ''))[:12])}</code></td>"
            f"<td>{html.escape(str(ev.get('description', '')))}</td>"
            f"<td>{people_html}</td>"
            f"<td>{tags_html}</td>"
            f"<td>{int(ev.get('elapsedMs', 0))} ms</td>"
            f"</tr>"
        )
    table_body = (
        "\n".join(rows)
        if rows
        else '<tr><td colspan="5" class="muted">No captioned events yet. Trigger a camera detection in UniFi Protect.</td></tr>'
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<meta http-equiv="refresh" content="10"/>
<title>{html.escape(APP_NAME)} — Local AI Key</title>
<style>
  :root {{ --bg:#0d1117; --card:#161b22; --border:#30363d; --fg:#e6edf3; --muted:#8b949e; --ok:#2ea043; --warn:#d29922; --accent:#58a6ff; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:24px; background:var(--bg); color:var(--fg); font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }}
  .wrap {{ max-width:1100px; margin:0 auto; }}
  header {{ display:flex; align-items:baseline; justify-content:space-between; margin-bottom:20px; border-bottom:1px solid var(--border); padding-bottom:12px; }}
  h1 {{ margin:0; font-size:22px; }}
  .muted {{ color:var(--muted); }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); gap:14px; margin-bottom:20px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px 16px; }}
  .card h2 {{ margin:0 0 8px; font-size:12px; text-transform:uppercase; letter-spacing:.05em; color:var(--muted); }}
  .val {{ font-size:15px; font-weight:600; }}
  .badge {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:700; color:#fff; }}
  .badge.ok {{ background:var(--ok); }}
  .badge.warn {{ background:var(--warn); color:#111; }}
  table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--border); border-radius:10px; overflow:hidden; }}
  th, td {{ text-align:left; padding:10px 12px; border-bottom:1px solid var(--border); vertical-align:top; }}
  th {{ font-size:12px; text-transform:uppercase; color:var(--muted); background:#11161d; }}
  .tag {{ display:inline-block; margin:2px 4px 2px 0; padding:1px 7px; border-radius:6px; background:#21262d; border:1px solid var(--border); font-size:12px; color:var(--accent); }}
  .tag.person {{ color:#fff; background:#1f6feb33; border-color:#1f6feb; }}
  code {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>{html.escape(APP_NAME)} <span class="muted">v{html.escape(APP_VERSION)}</span></h1>
      <div class="muted">Local AI Key for UniFi Protect &middot; MAC <code>{html.escape(str(status.get('mac', '')))}</code> &middot; IP <code>{html.escape(str(status.get('advertiseIp', '')))}</code></div>
    </div>
    <div>{badge(bool(ctrl.get('adopted')), 'ADOPTED', 'READY TO ADOPT')}</div>
  </header>
  <div class="grid">
    <div class="card">
      <h2>Protect Control (:7442)</h2>
      <div class="val">{badge(bool(ctrl.get('connected')))}</div>
      <div class="muted" style="margin-top:6px">Console: {html.escape(str(ctrl.get('consoleName') or status.get('controllerHost', '')))}</div>
      <div class="muted">Protect: {html.escape(str(ctrl.get('protectVersion') or 'pending'))}</div>
    </div>
    <div class="card">
      <h2>Find Anything (:7443)</h2>
      <div class="val">{badge(bool(srch.get('connected')))}</div>
      <div class="muted" style="margin-top:6px">CLIP: {html.escape(str(emb.get('backend', '')))} ({html.escape(str(emb.get('provider', '')))}{html.escape(_clip_detail(emb))})</div>
      <div class="muted">Queries: {int(srch.get('queriesServed', 0))} text / {int(srch.get('imageQueriesServed', 0))} image</div>
    </div>
    <div class="card">
      <h2>Vision Model</h2>
      <div class="val">{html.escape(str(vis.get('model', 'disabled')))}</div>
      <div class="muted" style="margin-top:6px">Provider: {html.escape(str(vis.get('provider', '')))}</div>
      <div class="muted">URL: <code>{html.escape(str(vis.get('baseUrl', '')))}</code></div>
    </div>
    <div class="card">
      <h2>Job Queue</h2>
      <div class="val">{int(wrk.get('completed', 0))} done / {int(wrk.get('failed', 0))} err</div>
      <div class="muted" style="margin-top:6px">Active: {int(wrk.get('active', 0))} &middot; Queued: {int(wrk.get('queued', 0))}</div>{retro_line}
    </div>
    {aiport_card}
    {faces_card}
  </div>
  <table>
    <thead><tr><th>Camera</th><th>VLM Description</th><th>People</th><th>Matched Protect RAM Tags</th><th>Latency</th></tr></thead>
    <tbody>{table_body}</tbody>
  </table>
</div>
</body>
</html>"""


def create_status_app(
    status_provider: Callable[[], dict[str, Any]],
    events_provider: Callable[[], list[dict[str, Any]]],
) -> web.Application:
    app = web.Application()

    async def index(_request: web.Request) -> web.Response:
        return web.Response(
            text=_render_dashboard(status_provider(), events_provider()),
            content_type="text/html",
        )

    async def api_status(_request: web.Request) -> web.Response:
        return web.json_response(status_provider())

    async def api_events(_request: web.Request) -> web.Response:
        return web.json_response({"events": events_provider()})

    async def healthz(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    app.router.add_get("/", index)
    app.router.add_get("/api/status", api_status)
    app.router.add_get("/api/events", api_events)
    app.router.add_get("/healthz", healthz)
    return app

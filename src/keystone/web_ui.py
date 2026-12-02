"""Operational status web UI and JSON API for monitoring Keystone."""

from __future__ import annotations

import html
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from aiohttp import web

from .brand import APP_NAME, APP_VERSION

_SAFE_THUMB_RE = re.compile(r"^data:image/(?:jpeg|png|webp);base64,[A-Za-z0-9+/=]+$")
_MAX_RENDER_THUMB_CHARS = 20_000

_FACE_REJECT_HINTS: dict[str, str] = {
    "blurry": "Sharpness below faces.min_sharpness (Laplacian variance of aligned 112px crop)",
    "small": "Face box smaller than faces.min_face_px (source pixels)",
    "low_score": "SCRFD confidence below faces.min_det_score",
    "profile": "Head turn exceeded faces.max_yaw (near-profile angle)",
    "yaw": "Head turn exceeded faces.max_yaw (near-profile angle)",
}

_AUDIO_ALARM_LABELS: dict[str, str] = {
    "alrmspeak": "Speech",
    "speak": "Speech",
    "speech": "Speech",
    "alrmbark": "Dog bark",
    "bark": "Dog bark",
    "alrmsiren": "Siren",
    "siren": "Siren",
    "alrmsmoke": "Smoke alarm",
    "smoke": "Smoke alarm",
    "alrmcmonx": "CO alarm",
    "cmonx": "CO alarm",
    "alrmbabycry": "Baby cry",
    "babycry": "Baby cry",
    "alrmglassbreak": "Glass break",
    "glassbreak": "Glass break",
    "alrmcaralarm": "Car alarm",
    "caralarm": "Car alarm",
    "alrmcarhorn": "Car horn",
    "carhorn": "Car horn",
    "alrmburglar": "Burglar alarm",
    "burglar": "Burglar alarm",
}


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_thumb_uri(raw: Any) -> str | None:
    if not isinstance(raw, str) or len(raw) > _MAX_RENDER_THUMB_CHARS:
        return None
    if _SAFE_THUMB_RE.match(raw):
        return raw
    return None


def _safe_json_for_script(data: Any) -> str:
    raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _clip_detail(emb: dict[str, Any]) -> str:
    """', int8, text: lazy' style suffix for the Find Anything card (empty for non-CLIP)."""
    if "quantization" not in emb:
        return ""
    text_state = "loaded" if emb.get("textModelLoaded") else "lazy"
    return f", {emb['quantization']}, text: {text_state}"


def _format_bytes(value: Any) -> str:
    n = max(0, _safe_int(value, 0))
    if n == 0:
        return "0 B"
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    if n < 1024 * 1024 * 1024:
        mb = n / (1024 * 1024)
        return f"{mb:.0f} MB" if mb >= 100 else f"{mb:.1f} MB"
    return f"{n / (1024 * 1024 * 1024):.2f} GB"


def _format_latency(ms: Any) -> str:
    val = _safe_int(ms, 0)
    if val <= 0:
        return "—"
    if val < 1000:
        return f"{val} ms"
    return f"{val / 1000:.1f}s"


def _format_ts(ts_ms: Any) -> str:
    val = _safe_int(ts_ms, 0)
    if val <= 0:
        return "—"
    try:
        return datetime.fromtimestamp(val / 1000.0, tz=UTC).strftime("%H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return "—"


def _short_model_name(raw: Any) -> tuple[str, str]:
    text = str(raw or "").strip()
    if not text:
        return "", ""
    if " (" in text:
        short, _ = text.split(" (", 1)
        return short.strip(), text
    return text, text


def _normalize_cam_key(raw: str) -> str:
    return raw.replace(":", "").replace("-", "").strip().upper()


def _resolve_camera_name(
    cam_id: str,
    explicit_name: Any,
    cameras_map: dict[str, Any],
) -> str:
    name = str(explicit_name or "").strip()
    if name and name != cam_id:
        return name
    if cam_id and isinstance(cameras_map, dict):
        direct = cameras_map.get(cam_id)
        if isinstance(direct, str) and direct.strip():
            return direct.strip()
        if isinstance(direct, dict) and str(direct.get("name") or "").strip():
            return str(direct["name"]).strip()
        norm = _normalize_cam_key(cam_id)
        for key, val in cameras_map.items():
            if _normalize_cam_key(str(key)) == norm:
                if isinstance(val, str) and val.strip():
                    return val.strip()
                if isinstance(val, dict) and str(val.get("name") or "").strip():
                    return str(val["name"]).strip()
    return cam_id or "Unknown"


def _format_audio_label(raw: str) -> str:
    key = raw.strip()
    if not key:
        return "Audio"
    return _AUDIO_ALARM_LABELS.get(key.lower(), key)


def _detect_acceleration(status: dict[str, Any]) -> tuple[str, str, bool]:
    accel = status.get("acceleration")
    emb = status.get("embeddings") if isinstance(status.get("embeddings"), dict) else {}
    if isinstance(accel, dict) and accel:
        active = str(accel.get("label") or accel.get("active") or "").strip()
        backend = str(accel.get("backend") or accel.get("provider") or accel.get("executionProvider") or "").strip()
        device = str(accel.get("device") or accel.get("openvinoDevice") or "").strip()
        if active:
            is_hw = not active.upper().startswith("CPU")
            return active, backend or active, is_hw
        low_b = backend.lower()
        if "openvino" in low_b or accel.get("openvino"):
            dev = (device or "AUTO").upper()
            return f"OpenVINO · {dev}", f"{backend or 'OpenVINO'} ({dev})", dev != "CPU"
        if "cuda" in low_b:
            return "CUDA · GPU", backend, True
        if "coreml" in low_b:
            return "CoreML", backend, True
        if "tensorrt" in low_b:
            return "TensorRT · GPU", backend, True
        if device and device.upper() != "CPU":
            return f"{backend or 'Accelerated'} · {device.upper()}", f"{backend} ({device})", True
        return "CPU", backend or "CPUExecutionProvider", False

    provider = str(emb.get("provider") or "").strip()
    emb_device = str(emb.get("device") or "").strip()
    low_p = provider.lower()
    if "openvino" in low_p:
        dev = (emb_device or "GPU").upper()
        return f"OpenVINO · {dev}", f"{provider} ({dev})", dev != "CPU"
    if "cuda" in low_p:
        return "CUDA · GPU", provider, True
    if "coreml" in low_p:
        return "CoreML", provider, True
    if "tensorrt" in low_p:
        return "TensorRT · GPU", provider, True
    return "CPU", provider or "CPUExecutionProvider", False


def _item_categories(item: dict[str, Any]) -> list[str]:
    cats: list[str] = []
    kind = str(item.get("kind") or item.get("type") or "").strip().lower()
    if kind in ("", "caption", "recognizekeyframes", "describeimage", "on_demand"):
        cats.append("caption")
    if kind in ("face", "enhance"):
        cats.append("face")
    if kind == "lpr":
        cats.append("lpr")
    if kind in ("stt", "speechtotext", "audio"):
        cats.append("audio")
    if kind == "package":
        cats.append("package")

    faces = item.get("faces")
    identities = item.get("identities") if isinstance(item.get("identities"), list) else []
    if isinstance(faces, dict) and (
        _safe_int(faces.get("detections")) > 0
        or _safe_int(faces.get("qualityFaces")) > 0
        or bool(faces.get("matches"))
        or bool(faces.get("rejectedReasons"))
    ):
        if "face" not in cats:
            cats.append("face")
    for ident in identities:
        if not isinstance(ident, dict):
            continue
        src = str(ident.get("source") or "").lower()
        if src in ("face", "propagated") and "face" not in cats:
            cats.append("face")
        if src == "lpr" and "lpr" not in cats:
            cats.append("lpr")

    plates = item.get("plates")
    if isinstance(plates, dict) and plates.get("plates"):
        if "lpr" not in cats:
            cats.append("lpr")
    elif isinstance(plates, list) and plates:
        if "lpr" not in cats:
            cats.append("lpr")

    if item.get("transcript") or item.get("audioType") or item.get("audioAlarm"):
        if "audio" not in cats:
            cats.append("audio")

    tags = [str(t).lower() for t in (item.get("tags") or [])]
    if any(t in {"package", "parcel", "delivery", "box", "cardboard"} for t in tags) or item.get("packageCount"):
        if "package" not in cats:
            cats.append("package")

    if not cats:
        cats.append("caption")
    return cats


def _item_display_kind(item: dict[str, Any]) -> tuple[str, str]:
    kind = str(item.get("kind") or item.get("type") or "").strip().lower()
    if kind in ("stt", "speechtotext"):
        return "STT", "audio"
    if kind == "audio":
        return "AUDIO", "audio"
    if kind == "enhance":
        return "ENHANCE", "face"
    if kind == "face":
        return "FACE", "face"
    if kind == "lpr":
        return "LPR", "lpr"
    if kind == "package":
        return "PACKAGE", "package"
    subtype = str(item.get("subtype") or "").strip().lower()
    if subtype == "on_demand":
        return "SUMMARY", "caption"
    return "CAPTION", "caption"


def _merge_feed_items(
    events: list[dict[str, Any]],
    activity: list[dict[str, Any]] | None,
    cameras_map: dict[str, Any],
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _add(raw: dict[str, Any]) -> None:
        if not isinstance(raw, dict):
            return
        item = dict(raw)
        cam_id = str(item.get("cameraId") or "")
        item["cameraName"] = _resolve_camera_name(cam_id, item.get("cameraName"), cameras_map)
        thumb = _safe_thumb_uri(item.get("thumbnail"))
        if thumb:
            item["thumbnail"] = thumb
        else:
            item.pop("thumbnail", None)
        kind_tag, _ = _item_display_kind(item)
        ev_id = str(item.get("eventId") or "")
        if ev_id:
            dedupe = (ev_id, kind_tag)
            if dedupe in seen_keys:
                return
            seen_keys.add(dedupe)
        item["_categories"] = _item_categories(item)
        merged.append(item)

    for entry in activity or []:
        _add(entry)
    for entry in events or []:
        _add(entry)

    merged.sort(key=lambda x: _safe_int(x.get("timestamp"), 0), reverse=True)
    return merged[:80]


def _collect_face_rejections(
    status: dict[str, Any],
    feed: list[dict[str, Any]],
) -> dict[str, int]:
    fc = status.get("faces") if isinstance(status.get("faces"), dict) else {}
    direct = fc.get("rejectedReasons")
    if isinstance(direct, dict) and any(_safe_int(v) > 0 for v in direct.values()):
        return {str(k): _safe_int(v) for k, v in direct.items() if _safe_int(v) > 0}
    agg: dict[str, int] = {}
    for item in feed:
        faces = item.get("faces")
        if not isinstance(faces, dict):
            continue
        rej = faces.get("rejectedReasons")
        if isinstance(rej, dict):
            for k, v in rej.items():
                cnt = _safe_int(v)
                if cnt > 0:
                    agg[str(k)] = agg.get(str(k), 0) + cnt
    return agg


def _compute_caption_latencies(
    worker: dict[str, Any],
    events: list[dict[str, Any]],
) -> tuple[int, int]:
    avg_ms = _safe_int(worker.get("avgLatencyMs"), 0)
    last_ms = _safe_int(worker.get("lastLatencyMs"), 0)
    if avg_ms > 0 or last_ms > 0:
        return avg_ms, last_ms
    caption_ms = [
        _safe_int(ev.get("elapsedMs"), 0)
        for ev in events
        if isinstance(ev, dict)
        and str(ev.get("type") or ev.get("kind") or "").lower() not in {"speechtotext", "stt", "audio"}
        and _safe_int(ev.get("elapsedMs"), 0) > 0
    ]
    if not caption_ms:
        return 0, 0
    return round(sum(caption_ms) / len(caption_ms)), caption_ms[0]


def _pill(label: str, tone: str = "neutral", title: str = "") -> str:
    ttl = f' title="{_esc(title)}"' if title else ""
    return f'<span class="pill pill-{_esc(tone)}"{ttl}>{_esc(label)}</span>'


def _status_badge(label: str, tone: str) -> str:
    return (
        f'<span class="status-pill status-{_esc(tone)}">'
        f'<span class="status-dot" aria-hidden="true"></span>{_esc(label)}</span>'
    )


def _render_subsystems(
    status: dict[str, Any],
    events: list[dict[str, Any]],
    feed: list[dict[str, Any]],
) -> str:
    ctrl = status.get("control") if isinstance(status.get("control"), dict) else {}
    srch = status.get("search") if isinstance(status.get("search"), dict) else {}
    wrk = status.get("worker") if isinstance(status.get("worker"), dict) else {}
    vis = status.get("vision") if isinstance(status.get("vision"), dict) else {}
    emb = status.get("embeddings") if isinstance(status.get("embeddings"), dict) else {}
    ap = status.get("aiport") if isinstance(status.get("aiport"), dict) else {}
    fc = status.get("faces") if isinstance(status.get("faces"), dict) else {}
    lpr = status.get("lpr") if isinstance(status.get("lpr"), dict) else {}
    stt = status.get("stt") if isinstance(status.get("stt"), dict) else {}
    enh = status.get("enhance") if isinstance(status.get("enhance"), dict) else {}

    # 1. Protect Control (:7442)
    ctrl_connected = bool(ctrl.get("connected"))
    ctrl_err = ctrl.get("lastError")
    ctrl_tone = "live" if ctrl_connected else ("err" if ctrl_err else "warn")
    ctrl_state = "ONLINE" if ctrl_connected else ("ERROR" if ctrl_err else "WAITING")
    commands = ctrl.get("commands") if isinstance(ctrl.get("commands"), dict) else {}
    cmd_total = sum(_safe_int(v) for v in commands.values())
    cmd_tip = ", ".join(f"{k}: {_safe_int(v)}" for k, v in sorted(commands.items(), key=lambda kv: -_safe_int(kv[1]))[:6])
    console_name = str(ctrl.get("consoleName") or status.get("controllerHost") or "Pending adoption")
    protect_ver = str(ctrl.get("protectVersion") or "pending")
    ctrl_err_html = f'<div class="card-err" title="{_esc(ctrl_err)}">{_esc(str(ctrl_err)[:96])}</div>' if ctrl_err else ""
    card_control = (
        f'<article class="card rail-{ctrl_tone}">'
        f'<div class="card-head"><h2>Protect Control <span class="port">:7442</span></h2>{_status_badge(ctrl_state, ctrl_tone)}</div>'
        f'<div class="card-hero">{_esc(console_name)}</div>'
        f'<div class="kv-list">'
        f'<div class="kv"><span>Protect</span><span class="mono">{_esc(protect_ver)}</span></div>'
        f'<div class="kv" title="{_esc(cmd_tip)}"><span>UCP4 cmds</span><span class="mono">{cmd_total:,}</span></div>'
        f'<div class="kv"><span>Controller</span><span class="mono">{_esc(status.get("controllerHost") or "—")}</span></div>'
        f'</div>'
        f'{ctrl_err_html}'
        f'</article>'
    )

    # 2. Find Anything (:7443)
    emb_enabled = emb.get("enabled", True)
    srch_connected = bool(srch.get("connected"))
    srch_err = srch.get("lastError")
    if not emb_enabled:
        srch_tone, srch_state = "off", "DISABLED"
    elif srch_connected:
        srch_tone, srch_state = "live", "ONLINE"
    elif srch_err:
        srch_tone, srch_state = "err", "ERROR"
    else:
        srch_tone, srch_state = "warn", "WAITING"

    clip_backend = str(emb.get("backend") or "clip").upper()
    clip_provider = str(emb.get("provider") or "ready")
    clip_device = str(emb.get("device") or "").strip()
    if "openvino" in clip_provider.lower():
        clip_exec = f"OpenVINO {clip_device or 'GPU'}".strip()
    elif "cuda" in clip_provider.lower():
        clip_exec = "CUDA"
    elif "coreml" in clip_provider.lower():
        clip_exec = "CoreML"
    elif clip_provider == "CPUExecutionProvider":
        clip_exec = "CPU"
    else:
        clip_exec = clip_provider
    clip_chips: list[str] = []
    if emb.get("quantization"):
        clip_chips.append(_pill(str(emb["quantization"]), "ai"))
    if "textModelLoaded" in emb:
        text_loaded = bool(emb.get("textModelLoaded"))
        clip_chips.append(_pill(f"text: {'loaded' if text_loaded else 'lazy'}", "live" if text_loaded else "neutral"))
    if clip_device and clip_device.upper() not in clip_exec.upper():
        clip_chips.append(_pill(clip_device.upper(), "ai"))

    retro_on = bool(emb.get("retroactiveProcessing"))
    retro_q = _safe_int(wrk.get("retroactiveQueued"), 0)
    retro_done = _safe_int(wrk.get("retroactiveCompleted"), 0)
    retro_err = _safe_int(wrk.get("retroactiveFailed"), 0)
    retro_imgs = _safe_int(wrk.get("retroactiveImagesIndexed"), 0)
    retro_html = ""
    if retro_on or retro_done > 0 or retro_q > 0 or retro_imgs > 0:
        retro_total = retro_done + retro_q
        pct = 100 if (retro_done > 0 and retro_q == 0) else (round((retro_done / retro_total) * 100) if retro_total > 0 else 0)
        retro_html = (
            f'<div class="retro-box">'
            f'<div class="retro-head"><span>Retroactive backfill</span>'
            f'<span class="mono">{retro_done:,} ev &middot; {retro_imgs:,} idx'
            f'{f" &middot; {retro_q} q" if retro_q else ""}'
            f'{f" &middot; {retro_err} err" if retro_err else ""}</span></div>'
            f'<div class="progress-track" role="progressbar" aria-valuenow="{pct}" aria-valuemin="0" aria-valuemax="100">'
            f'<div class="progress-fill" style="width:{pct}%"></div></div>'
            f'</div>'
        )
    srch_err_html = f'<div class="card-err" title="{_esc(srch_err)}">{_esc(str(srch_err)[:96])}</div>' if srch_err else ""
    card_search = (
        f'<article class="card rail-{srch_tone}">'
        f'<div class="card-head"><h2>Find Anything <span class="port">:7443</span></h2>{_status_badge(srch_state, srch_tone)}</div>'
        f'<div class="card-hero">{_esc(clip_backend)} <span class="hero-sub">{_esc(clip_exec)}</span></div>'
        f'<div class="chip-row">{"".join(clip_chips)}</div>'
        f'<div class="kv-list">'
        f'<div class="kv"><span>Queries</span><span class="mono">{_safe_int(srch.get("queriesServed")):,} text &middot; {_safe_int(srch.get("imageQueriesServed")):,} image</span></div>'
        f'</div>'
        f'{retro_html}{srch_err_html}'
        f'</article>'
    )

    # 3. Vision Captions (VLM)
    vis_provider = str(vis.get("provider") or "disabled")
    vis_model = str(vis.get("model") or "disabled")
    vis_enabled = vis_provider.lower() != "disabled" and vis_model.lower() != "disabled"
    w_active = _safe_int(wrk.get("liveActive", wrk.get("active")), 0)
    w_queued = _safe_int(wrk.get("liveQueued", wrk.get("queued")), 0)
    w_done = _safe_int(wrk.get("completed"), 0)
    w_err = _safe_int(wrk.get("failed"), 0)
    avg_lat, last_lat = _compute_caption_latencies(wrk, events)
    if not vis_enabled:
        vis_tone, vis_state = "off", "DISABLED"
    elif w_active > 0:
        vis_tone, vis_state = "ai", "RUNNING"
    elif w_err > 0 and w_done == 0:
        vis_tone, vis_state = "err", "ERROR"
    else:
        vis_tone, vis_state = "live", "READY"

    frame_layout = str(vis.get("frameLayout") or vis.get("layout") or "").strip()
    if not frame_layout and _safe_int(vis.get("maxFrames"), 0) > 0:
        frame_layout = f"{_safe_int(vis.get('maxFrames'))}-frame"
    vis_chips = [_pill(vis_provider, "neutral")]
    if frame_layout:
        vis_chips.append(_pill(frame_layout, "ai"))
    err_cls = " metric-err" if w_err > 0 else ""
    card_vision = (
        f'<article class="card rail-{vis_tone}">'
        f'<div class="card-head"><h2>Vision Captions (VLM)</h2>{_status_badge(vis_state, vis_tone)}</div>'
        f'<div class="card-hero mono-tight">{_esc(vis_model)}</div>'
        f'<div class="chip-row">{"".join(vis_chips)}</div>'
        f'<div class="mini-stats">'
        f'<div><span class="ms-val">{w_active}</span><span class="ms-lbl">Active</span></div>'
        f'<div><span class="ms-val">{w_queued}</span><span class="ms-lbl">Queued</span></div>'
        f'<div><span class="ms-val">{w_done:,}</span><span class="ms-lbl">Done</span></div>'
        f'<div class="{err_cls}"><span class="ms-val">{w_err:,}</span><span class="ms-lbl">Err</span></div>'
        f'</div>'
        f'<div class="kv-list" style="margin-top:8px">'
        f'<div class="kv"><span>Latency</span><span class="mono">{_format_latency(avg_lat)} avg &middot; {_format_latency(last_lat)} last</span></div>'
        f'</div>'
        f'</article>'
    )

    # 4. Face Recognition
    fc_enabled = bool(fc.get("enabled"))
    fc_ready = bool(fc.get("ready"))
    fc_err = fc.get("lastError")
    if not fc_enabled:
        fc_tone, fc_state = "off", "OFF"
    elif fc_ready:
        fc_tone, fc_state = "live", "READY"
    elif fc_err:
        fc_tone, fc_state = "err", "ERROR"
    else:
        fc_tone, fc_state = "warn", "LOADING"

    gal = fc.get("gallery") if isinstance(fc.get("gallery"), dict) else {}
    per = gal.get("perPerson") if isinstance(gal.get("perPerson"), dict) else {}
    rejections = _collect_face_rejections(status, feed)
    rej_pills = "".join(
        _pill(
            f"{reason} {count}",
            "warn",
            _FACE_REJECT_HINTS.get(reason, f"Face rejected: {reason}"),
        )
        for reason, count in sorted(rejections.items(), key=lambda kv: (-kv[1], kv[0]))[:6]
    )
    fc_badges = []
    if fc_enabled and fc.get("nativeProtect"):
        fc_badges.append(_pill("Native Protect", "ai"))
    if fc_enabled and fc.get("detector"):
        fc_badges.append(_pill(f"{fc.get('detector')} + {fc.get('recognizer') or ''}".strip(" +"), "neutral"))

    if fc_enabled:
        per_str = ", ".join(f"{k} ({_safe_int(v)})" for k, v in list(per.items())[:5])
        fc_body = (
            f'<div class="chip-row">{"".join(fc_badges)}</div>'
            f'<div class="kv-list">'
            f'<div class="kv"><span>Gallery</span><span class="mono">{_safe_int(gal.get("people"))} people / {_safe_int(gal.get("templates"))} refs</span></div>'
            f'<div class="kv"><span>Matched</span><span class="mono">{_safe_int(fc.get("facesMatched")):,} / {_safe_int(fc.get("eventsScanned")):,} scans</span></div>'
            f'</div>'
            f'{f"<div class=\"sub-note\">{_esc(per_str)}</div>" if per_str else ""}'
            f'{f"<div class=\"rej-row\"><span class=\"rej-lbl\">Rejected</span>{rej_pills}</div>" if rej_pills else ""}'
            f'{f"<div class=\"card-err\">{_esc(str(fc_err)[:84])}</div>" if fc_err else ""}'
        )
    else:
        fc_body = '<div class="sub-note">Disabled in config (<code>faces.enabled: false</code>)</div>'

    card_faces = (
        f'<article class="card rail-{fc_tone}">'
        f'<div class="card-head"><h2>Face Recognition</h2>{_status_badge(fc_state, fc_tone)}</div>'
        f'{fc_body}'
        f'</article>'
    )

    # 5. License Plate Recognition (LPR)
    lpr_enabled = bool(lpr.get("enabled"))
    lpr_ready = bool(lpr.get("ready"))
    lpr_err = lpr.get("lastError")
    if not lpr_enabled:
        lpr_tone, lpr_state = "off", "OFF"
    elif lpr_ready:
        lpr_tone, lpr_state = "live", "READY"
    elif lpr_err:
        lpr_tone, lpr_state = "err", "ERROR"
    else:
        lpr_tone, lpr_state = "warn", "LOADING"

    if lpr_enabled:
        det_short, det_full = _short_model_name(lpr.get("detector"))
        ocr_short, ocr_full = _short_model_name(lpr.get("ocr"))
        lpr_chips = []
        if lpr.get("nativeProtect"):
            lpr_chips.append(_pill("Native Protect", "ai"))
        if det_short or ocr_short:
            lpr_chips.append(
                _pill(
                    f"{det_short} + {ocr_short}".strip(" +"),
                    "neutral",
                    f"{det_full} / {ocr_full}".strip(" /"),
                )
            )
        plates_read = _safe_int(lpr.get("platesRecognized"), _safe_int(lpr.get("aiKeyPlates"), 0))
        lpr_body = (
            f'<div class="chip-row">{"".join(lpr_chips)}</div>'
            f'<div class="kv-list">'
            f'<div class="kv"><span>Plates read</span><span class="mono">{plates_read:,}</span></div>'
            f'<div class="kv"><span>AI Key uploads</span><span class="mono">{_safe_int(lpr.get("aiKeyUploads")):,}</span></div>'
            f'<div class="kv"><span>Last infer</span><span class="mono">{_format_latency(lpr.get("lastInferMs"))}</span></div>'
            f'</div>'
            f'{f"<div class=\"card-err\">{_esc(str(lpr_err)[:84])}</div>" if lpr_err else ""}'
        )
    else:
        lpr_body = '<div class="sub-note">Disabled in config (<code>lpr.enabled: false</code>)</div>'

    card_lpr = (
        f'<article class="card rail-{lpr_tone}">'
        f'<div class="card-head"><h2>License Plate (LPR)</h2>{_status_badge(lpr_state, lpr_tone)}</div>'
        f'{lpr_body}'
        f'</article>'
    )

    # 6. Speech-to-Text & Face Enhance
    stt_enabled = bool(stt.get("enabled"))
    stt_ready = bool(stt.get("ready"))
    enh_enabled = bool(enh.get("enabled"))
    enh_loaded = bool(enh.get("modelLoaded"))
    if stt_enabled and stt_ready or enh_enabled:
        se_tone = "live" if (not stt_enabled or stt_ready) else "warn"
        se_state = "READY" if se_tone == "live" else "LOADING"
    else:
        se_tone, se_state = "off", "OFF"

    if stt_enabled:
        stt_model = str(stt.get("model") or "whisper")
        stt_quant = str(stt.get("quantization") or "").strip()
        stt_ms = _safe_int(stt.get("avgElapsedMs") or stt.get("lastElapsedMs"), 0)
        stt_done = _safe_int(stt.get("completed") or stt.get("transcriptions"), 0)
        stt_seg = _safe_int(stt.get("segments"), 0)
        stt_row = (
            f'<div class="split-block">'
            f'<div class="split-head"><span class="split-title">Whisper STT</span>'
            f'{_pill(f"{stt_model} {stt_quant}".strip(), "ai" if stt_ready else "warn")}</div>'
            f'<div class="kv"><span>Transcripts</span><span class="mono">{stt_done:,} done &middot; {stt_seg:,} seg &middot; {_format_latency(stt_ms)} avg</span></div>'
            f'</div>'
        )
    else:
        stt_row = (
            '<div class="split-block">'
            '<div class="split-head"><span class="split-title">Whisper STT</span>'
            '<span class="pill pill-neutral">off</span></div>'
            '<div class="sub-note">Enable with <code>stt.enabled: true</code></div>'
            '</div>'
        )

    if enh_enabled:
        enh_backend = str(enh.get("backend") or "gfpgan").upper()
        enh_state_lbl = "loaded" if enh_loaded else "lazy"
        enh_cnt = _safe_int(enh.get("enhanced") or wrk.get("enhanceCompleted"), 0)
        enh_ms = _safe_int(enh.get("lastElapsedMs"), 0)
        enh_row = (
            f'<div class="split-block">'
            f'<div class="split-head"><span class="split-title">Face Enhance</span>'
            f'{_pill(f"{enh_backend} · {enh_state_lbl}", "live" if enh_loaded else "neutral")}</div>'
            f'<div class="kv"><span>Restored</span><span class="mono">{enh_cnt:,} faces'
            f'{f" &middot; {_format_latency(enh_ms)} last" if enh_ms else ""}</span></div>'
            f'</div>'
        )
    else:
        enh_row = (
            '<div class="split-block">'
            '<div class="split-head"><span class="split-title">Face Enhance</span>'
            '<span class="pill pill-neutral">off</span></div>'
            '<div class="sub-note">Enable with <code>enhance.enabled: true</code></div>'
            '</div>'
        )

    card_stt_enh = (
        f'<article class="card rail-{se_tone}">'
        f'<div class="card-head"><h2>Speech &amp; Enhance</h2>{_status_badge(se_state, se_tone)}</div>'
        f'{stt_row}{enh_row}'
        f'</article>'
    )

    # 7. Virtual AI Port X
    ap_enabled = bool(ap.get("enabled"))
    ap_connected = bool(ap.get("connected"))
    ap_err = ap.get("lastError")
    if not ap_enabled:
        ap_tone, ap_state = "off", "OFF"
    elif ap_connected:
        ap_tone, ap_state = "live", "ONLINE"
    elif ap_err:
        ap_tone, ap_state = "err", "ERROR"
    else:
        ap_tone, ap_state = "warn", "READY TO ADOPT"

    if ap_enabled:
        paired = ap.get("pairedCameras") if isinstance(ap.get("pairedCameras"), list) else []
        total_smart = _safe_int(ap.get("totalSmartEvents"), 0)
        total_audio = _safe_int(ap.get("totalAudioEvents"), 0)
        total_faces = _safe_int(ap.get("totalFaces"), 0)
        total_plates = _safe_int(
            ap.get("totalPlates"),
            sum(_safe_int(c.get("platesRecognized")) for c in paired if isinstance(c, dict)),
        )
        pkg_info = ap.get("packageDetector") if isinstance(ap.get("packageDetector"), dict) else (
            ap.get("packages") if isinstance(ap.get("packages"), dict) else {}
        )
        total_pkgs = _safe_int(
            ap.get("totalPackages"),
            _safe_int(
                pkg_info.get("detections", pkg_info.get("eventsEmitted", 0)),
                sum(_safe_int(c.get("packagesDetected")) for c in paired if isinstance(c, dict)),
            ),
        )

        # Edge detector pills: Silero VAD, YAMNet audio classifier, D-FINE package detector
        det_pills: list[str] = []
        vad = ap.get("audioVad") if isinstance(ap.get("audioVad"), dict) else {}
        if ap.get("audioVadEnabled"):
            det_pills.append(
                _pill(
                    "Silero VAD",
                    "live" if vad.get("ready") else "neutral",
                    f"Silero VAD ({'ready' if vad.get('ready') else 'standby'})",
                )
            )
        yamnet = ap.get("audioClassifier") if isinstance(ap.get("audioClassifier"), dict) else (
            ap.get("yamnet") if isinstance(ap.get("yamnet"), dict) else {}
        )
        if yamnet and yamnet.get("enabled", True):
            det_pills.append(
                _pill(
                    "YAMNet",
                    "ai" if yamnet.get("ready", True) else "neutral",
                    "YAMNet full smart audio classifier",
                )
            )
        if pkg_info and pkg_info.get("enabled", True):
            pkg_lbl = str(pkg_info.get("model") or "D-FINE").strip()
            if "d-fine" in pkg_lbl.lower() or "dfine" in pkg_lbl.lower():
                pkg_lbl = "D-FINE Pkg"
            elif "pkg" not in pkg_lbl.lower() and "package" not in pkg_lbl.lower():
                pkg_lbl = f"{pkg_lbl} Pkg"
            det_pills.append(
                _pill(
                    pkg_lbl,
                    "ai" if pkg_info.get("ready", True) else "neutral",
                    "Local package detector",
                )
            )

        ap_stat_items = [
            (f"{total_smart:,}", "Smart"),
            (f"{total_audio:,}", "Audio"),
            (f"{total_faces:,}", "Face"),
            (f"{total_plates:,}", "Plate"),
        ]
        if total_pkgs > 0 or (pkg_info and pkg_info.get("enabled", False)):
            ap_stat_items.append((f"{total_pkgs:,}", "Pkg"))
        ap_stats_html = "".join(
            f'<div><span class="ms-val">{val}</span><span class="ms-lbl">{lbl}</span></div>'
            for val, lbl in ap_stat_items
        )
        ap_cols_cls = "mini-stats-5" if len(ap_stat_items) >= 5 else ""

        ap_body = (
            f'<div class="kv-list" style="margin-bottom:8px">'
            f'<div class="kv"><span>Paired</span><span class="mono">{len(paired)} cam(s) &middot; <code>{_esc(ap.get("mac") or "—")}</code></span></div>'
            f'</div>'
            f'<div class="mini-stats {ap_cols_cls}">{ap_stats_html}</div>'
            f'{f"<div class=\"chip-row\" style=\"margin-top:8px;margin-bottom:0\">{"".join(det_pills)}</div>" if det_pills else ""}'
            f'{f"<div class=\"card-err\">{_esc(str(ap_err)[:84])}</div>" if ap_err else ""}'
        )
    else:
        ap_body = '<div class="sub-note">Disabled in config (<code>aiport.enabled: false</code>)</div>'

    card_aiport = (
        f'<article class="card rail-{ap_tone}">'
        f'<div class="card-head"><h2>Virtual AI Port X</h2>{_status_badge(ap_state, ap_tone)}</div>'
        f'{ap_body}'
        f'</article>'
    )

    return (
        f'<div class="grid-primary">{card_control}{card_search}{card_vision}</div>'
        f'<div class="grid-engines">{card_faces}{card_lpr}{card_stt_enh}{card_aiport}</div>'
    )


def _render_cameras_matrix(status: dict[str, Any]) -> str:
    ap = status.get("aiport") if isinstance(status.get("aiport"), dict) else {}
    paired = ap.get("pairedCameras") if isinstance(ap.get("pairedCameras"), list) else []
    if not ap.get("enabled") or not paired:
        return ""

    cameras_map = status.get("cameras") if isinstance(status.get("cameras"), dict) else {}
    total_bytes = sum(_safe_int(c.get("bytesSent"), 0) for c in paired if isinstance(c, dict))

    rows: list[str] = []
    for cam in paired:
        if not isinstance(cam, dict):
            continue
        dev_id = str(cam.get("deviceId") or "")
        cam_name = _resolve_camera_name(dev_id, cam.get("name"), cameras_map)
        sub_mac = f'<span class="cam-mac">{_esc(dev_id)}</span>' if dev_id and cam_name != dev_id else ""

        width = _safe_int(cam.get("width"), 0)
        height = _safe_int(cam.get("height"), 0)
        fps = _safe_int(cam.get("fps"), 0)
        res_str = f"{width}×{height}@{fps}" if width and height else "—"

        channels = cam.get("channels") if isinstance(cam.get("channels"), dict) else {}
        ch_pills: list[str] = []
        if channels:
            ordered = sorted(channels.keys(), key=lambda k: (0 if k.startswith("video") else 1, k))
            for ch_name in ordered:
                info = channels.get(ch_name)
                if not isinstance(info, dict):
                    continue
                is_conn = bool(info.get("connected"))
                b_sent = _format_bytes(info.get("bytesSent"))
                dot_cls = "ch-live" if is_conn else "ch-idle"
                ch_pills.append(
                    f'<span class="flv-pill {dot_cls}" title="{_esc(info.get("streamName") or ch_name)}">'
                    f'<span class="ch-dot" aria-hidden="true"></span>{_esc(ch_name)} '
                    f'<span class="flv-bytes">{_esc(b_sent)}</span></span>'
                )
        else:
            is_run = bool(cam.get("relayRunning"))
            b_sent = _format_bytes(cam.get("bytesSent"))
            ch_pills.append(
                f'<span class="flv-pill {"ch-live" if is_run else "ch-idle"}">'
                f'<span class="ch-dot" aria-hidden="true"></span>relay '
                f'<span class="flv-bytes">{_esc(b_sent)}</span></span>'
            )

        # Active AI badges
        ai_badges: list[str] = []
        enabled_types = {str(t).lower() for t in (cam.get("enabledTypes") or [])}
        if "face" in enabled_types or _safe_int(cam.get("facesDetected"), 0) > 0:
            fc_cnt = _safe_int(cam.get("facesDetected"), 0)
            ai_badges.append(_pill(f"face{f' {fc_cnt}' if fc_cnt else ''}", "ai"))
        if cam.get("licensePlateEnabled") or "licenseplate" in enabled_types or _safe_int(cam.get("platesRecognized"), 0) > 0:
            lp_cnt = _safe_int(cam.get("platesRecognized"), 0)
            ai_badges.append(_pill(f"LPR{f' {lp_cnt}' if lp_cnt else ''}", "plate"))
        if cam.get("packageEnabled") or "package" in enabled_types or _safe_int(cam.get("packagesDetected"), 0) > 0:
            pk_cnt = _safe_int(cam.get("packagesDetected"), 0)
            ai_badges.append(_pill(f"package{f' {pk_cnt}' if pk_cnt else ''}", "live"))

        audio_types_raw = (
            cam.get("audioTypes")
            or cam.get("enabledAudioTypes")
            or cam.get("smartDetectAudioTypes")
            or []
        )
        audio_labels: list[str] = []
        if cam.get("audioSpeakEnabled") or cam.get("audioVadRunning"):
            audio_labels.append("speech")
        for at in audio_types_raw:
            lbl = _format_audio_label(str(at)).lower()
            if lbl not in audio_labels:
                audio_labels.append(lbl)
        for lbl in audio_labels[:4]:
            ai_badges.append(_pill(lbl, "warn"))
        if not ai_badges:
            ai_badges.append(_pill("smart", "neutral"))

        frames = _safe_int(cam.get("framesAnalyzed"), 0)
        ev_total = _safe_int(cam.get("eventsEmitted"), 0)
        aud_ev = _safe_int(cam.get("audioEventsEmitted"), 0)
        ev_sub = f' <span class="ev-sub">+{aud_ev}a</span>' if aud_ev else ""

        rows.append(
            f"<tr>"
            f'<td><div class="cam-cell"><span class="cam-name">{_esc(cam_name)}</span>{sub_mac}</div></td>'
            f'<td class="mono nowrap">{_esc(res_str)}</td>'
            f'<td><div class="flv-group">{"".join(ch_pills)}</div></td>'
            f'<td><div class="chip-row tight">{"".join(ai_badges)}</div></td>'
            f'<td class="mono num">{frames:,}</td>'
            f'<td class="mono num">{ev_total:,}{ev_sub}</td>'
            f"</tr>"
        )

    return (
        f'<section class="panel" id="cameras-panel">'
        f'<div class="panel-head">'
        f'<div class="panel-title-group"><h2>Paired ONVIF Cameras</h2>'
        f'<span class="count-chip">{len(paired)}</span></div>'
        f'<div class="panel-meta mono">FLV Relay &middot; {_esc(_format_bytes(total_bytes))} total</div>'
        f'</div>'
        f'<div class="table-wrap"><table class="cam-table">'
        f'<thead><tr>'
        f'<th>Camera</th><th>Stream</th><th>FLV Channels</th><th>Active AI</th>'
        f'<th class="num">Frames</th><th class="num">Events</th>'
        f'</tr></thead>'
        f'<tbody>{"".join(rows)}</tbody>'
        f'</table></div>'
        f'</section>'
    )


def _event_icon_svg(tone: str) -> str:
    if tone == "audio":
        return '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M12 4v16M8 8v8M16 7v10M4 11v2M20 10v4"/></svg>'
    if tone == "face":
        return '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M4 8V5a1 1 0 0 1 1-1h3M16 4h3a1 1 0 0 1 1 1v3M20 16v3a1 1 0 0 1-1 1h-3M8 20H5a1 1 0 0 1-1-1v-3"/><circle cx="12" cy="10" r="2.5"/><path d="M8.5 16.5c.8-1.6 2-2.3 3.5-2.3s2.7.7 3.5 2.3"/></svg>'
    if tone == "lpr":
        return '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><rect x="3" y="7" width="18" height="10" rx="2"/><path d="M7 12h10"/></svg>'
    if tone == "package":
        return '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 4 7.5v9L12 21l8-4.5v-9L12 3Z"/><path d="M12 12 4 7.5M12 12l8-4.5M12 12v9"/></svg>'
    return '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="6" width="18" height="12" rx="2"/><circle cx="12" cy="12" r="2.7"/></svg>'


def _render_feed_rows(feed: list[dict[str, Any]]) -> str:
    if not feed:
        return (
            '<div class="feed-empty">'
            'No events recorded yet. Trigger a camera detection in UniFi Protect or wait for paired AI Port activity.'
            '</div>'
        )

    rows: list[str] = []
    for item in feed[:60]:
        kind_label, kind_tone = _item_display_kind(item)
        cam_name = str(item.get("cameraName") or item.get("cameraId") or "Unknown")
        cam_id = str(item.get("cameraId") or "")
        cam_sub = (
            f'<span class="ev-cam-id">{_esc(cam_id[:12])}</span>'
            if cam_id and cam_id != cam_name
            else ""
        )

        # Thumbnail crop preview (<= 48px) or icon tile
        thumb = _safe_thumb_uri(item.get("thumbnail"))
        if thumb:
            media_html = (
                f'<img class="ev-thumb" src="{_esc(thumb)}" alt="" '
                f'width="44" height="44" loading="lazy"/>'
            )
        else:
            media_html = (
                f'<div class="ev-glyph glyph-{_esc(kind_tone)}" aria-hidden="true">'
                f'{_event_icon_svg(kind_tone)}</div>'
            )

        # Identity pills
        ident_pills: list[str] = []
        for ident in item.get("identities") or []:
            if not isinstance(ident, dict):
                continue
            name = str(ident.get("name") or "").strip()
            if not name:
                continue
            src = str(ident.get("source") or "face").lower()
            sim = ident.get("similarity")
            sim_str = f" {round(_safe_float(sim) * 100)}%" if isinstance(sim, (int, float)) and sim > 0 else ""
            if src == "propagated":
                from_cam = str(ident.get("fromCamera") or "")
                tip = f"Propagated from {from_cam}" if from_cam else "Propagated identity"
                ident_pills.append(
                    f'<span class="id-pill id-propagated" title="{_esc(tip)}">{_esc(name)} ↪</span>'
                )
            elif src == "lpr":
                ident_pills.append(
                    f'<span class="id-pill id-lpr" title="Vehicle matched by LPR">{_esc(name)}</span>'
                )
            else:
                ident_pills.append(
                    f'<span class="id-pill id-face" title="Source: {_esc(src)}{_esc(sim_str)}">'
                    f'{_esc(name)}<span class="id-src">{_esc(src)}</span></span>'
                )

        # Plate badges
        plate_badges: list[str] = []
        plates_obj = item.get("plates")
        raw_plates = (
            plates_obj.get("plates")
            if isinstance(plates_obj, dict)
            else (plates_obj if isinstance(plates_obj, list) else [])
        )
        seen_plates: set[str] = set()
        for p in raw_plates or []:
            if not isinstance(p, dict):
                continue
            ptxt = str(p.get("plate") or p.get("text") or "").strip()
            if not ptxt or ptxt in seen_plates:
                continue
            seen_plates.add(ptxt)
            conf = _safe_float(p.get("confidence"), 0.0)
            conf_str = f" · {round(conf * 100)}%" if conf > 0 else ""
            plate_badges.append(
                f'<span class="plate-badge" title="License plate OCR">'
                f'<span class="plate-num">{_esc(ptxt)}</span>'
                f'<span class="plate-conf">{_esc(conf_str)}</span></span>'
            )

        # Audio alarm pill
        audio_pill = ""
        audio_type = str(item.get("audioType") or item.get("audioAlarm") or "").strip()
        if audio_type:
            lbl = _format_audio_label(audio_type)
            lvl = item.get("leveldB")
            conf = item.get("audioConfidence")
            extra = (
                f" · {round(_safe_float(conf) * 100)}%"
                if isinstance(conf, (int, float)) and conf > 0
                else (f" · {lvl} dB" if isinstance(lvl, (int, float)) else "")
            )
            audio_pill = _pill(f"{lbl}{extra}", "warn")

        # Body text (caption vs STT transcript)
        transcript = str(item.get("transcript") or "").strip()
        desc = str(item.get("description") or "").strip()
        if transcript:
            seg_cnt = _safe_int(item.get("sttSegments"), 0)
            seg_pill = _pill(f"{seg_cnt} seg", "neutral") if seg_cnt else ""
            body_html = f'<div class="ev-transcript">&ldquo;{_esc(transcript)}&rdquo; {seg_pill}</div>'
        elif desc:
            body_html = f'<div class="ev-desc">{_esc(desc)}</div>'
        else:
            body_html = '<div class="ev-desc muted">No description</div>'

        # RAM tags
        tags = [str(t) for t in (item.get("tags") or [])[:12] if str(t).strip()]
        tags_html = "".join(f'<span class="ram-tag">{_esc(t)}</span>' for t in tags)

        # Face rejection diagnostic subline
        face_diag_html = ""
        faces_obj = item.get("faces")
        if isinstance(faces_obj, dict):
            rej = faces_obj.get("rejectedReasons")
            if isinstance(rej, dict) and rej:
                parts = [f"{k} ×{_safe_int(v)}" for k, v in sorted(rej.items(), key=lambda kv: (-_safe_int(kv[1]), str(kv[0])))]
                tip_parts = [
                    f"{k}: {_FACE_REJECT_HINTS.get(str(k), 'quality gate')}"
                    for k in rej
                ]
                dets = _safe_int(faces_obj.get("detections"), 0)
                qual = _safe_int(faces_obj.get("qualityFaces"), 0)
                face_diag_html = (
                    f'<div class="ev-face-diag" title="{_esc("; ".join(tip_parts))}">'
                    f'Face scan ({dets} det, {qual} quality) &middot; rejected: '
                    f'<span class="mono">{_esc(", ".join(parts))}</span></div>'
                )

        # Right-hand metrics
        ts_str = _format_ts(item.get("timestamp"))
        elapsed_ms = _safe_int(item.get("elapsedMs"), 0)
        lat_html = f'<span class="lat-pill">{_esc(_format_latency(elapsed_ms))}</span>' if elapsed_ms > 0 else ""
        idx_objs = _safe_int(item.get("indexedObjects"), 0)
        sub_metric = f'<span class="ev-substat">{idx_objs} idx</span>' if idx_objs > 0 else ""

        footer_parts = []
        if tags_html:
            footer_parts.append(f'<div class="tag-row">{tags_html}</div>')
        if face_diag_html:
            footer_parts.append(face_diag_html)
        footer_html = f'<div class="ev-footer">{"".join(footer_parts)}</div>' if footer_parts else ""

        rows.append(
            f'<div class="ev-row">'
            f'<div class="ev-media">{media_html}</div>'
            f'<div class="ev-main">'
            f'<div class="ev-top">'
            f'<span class="kind-badge kind-{_esc(kind_tone)}">{_esc(kind_label)}</span>'
            f'<span class="ev-cam">{_esc(cam_name)}</span>{cam_sub}'
            f'{"".join(plate_badges)}{"".join(ident_pills)}{audio_pill}'
            f'</div>'
            f'{body_html}'
            f'{footer_html}'
            f'</div>'
            f'<div class="ev-meta">'
            f'<span class="ev-time mono">{_esc(ts_str)}</span>'
            f'{lat_html}{sub_metric}'
            f'</div>'
            f'</div>'
        )
    return "\n".join(rows)


def _render_dashboard(
    status: dict[str, Any],
    events: list[dict[str, Any]],
    activity: list[dict[str, Any]] | None = None,
) -> str:
    """Render full server-side HTML dashboard with progressive 3s live polling."""
    status = status if isinstance(status, dict) else {}
    events = events if isinstance(events, list) else []
    activity_list = activity if isinstance(activity, list) else []

    ctrl = status.get("control") if isinstance(status.get("control"), dict) else {}
    cameras_map = status.get("cameras") if isinstance(status.get("cameras"), dict) else {}
    app_name = str(status.get("app") or APP_NAME)
    app_version = str(status.get("version") or APP_VERSION)

    adopted = bool(ctrl.get("adopted"))
    console_name = str(ctrl.get("consoleName") or "").strip()
    protect_ver = str(ctrl.get("protectVersion") or "").strip()
    accel_label, accel_tip, accel_hw = _detect_acceleration(status)

    feed = _merge_feed_items(events, activity_list, cameras_map)
    cat_counts = {
        "all": len(feed),
        "caption": sum(1 for x in feed if "caption" in x.get("_categories", [])),
        "face": sum(1 for x in feed if "face" in x.get("_categories", [])),
        "lpr": sum(1 for x in feed if "lpr" in x.get("_categories", [])),
        "audio": sum(1 for x in feed if "audio" in x.get("_categories", [])),
        "package": sum(1 for x in feed if "package" in x.get("_categories", [])),
    }

    meta_bits: list[str] = []
    if status.get("mac"):
        meta_bits.append(f'MAC <code>{_esc(status["mac"])}</code>')
    if status.get("advertiseIp"):
        meta_bits.append(f'IP <code>{_esc(status["advertiseIp"])}</code>')
    if console_name:
        ver_part = f" · Protect {_esc(protect_ver)}" if protect_ver else ""
        meta_bits.append(f"<span>{_esc(console_name)}{ver_part}</span>")
    elif protect_ver:
        meta_bits.append(f"<span>Protect {_esc(protect_ver)}</span>")
    if not meta_bits:
        meta_bits.append("<span>Local AI Key for UniFi Protect</span>")

    subsystems_html = _render_subsystems(status, events, feed)
    cameras_html = _render_cameras_matrix(status)
    feed_html = _render_feed_rows(feed)

    def _clean_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        cleaned: list[dict[str, Any]] = []
        for raw in items[:60]:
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

    # Initial payload hydrated by client JS for instant filtering/searching even on static demo pages
    initial_payload = {
        "status": status,
        "events": _clean_items(events),
        "activity": _clean_items(activity_list),
    }

    filter_tabs = [
        ("all", "All"),
        ("caption", "Captions"),
        ("face", "Faces"),
        ("lpr", "Plates"),
        ("audio", "Audio & STT"),
        ("package", "Packages"),
    ]
    filter_buttons_html = "".join(
        f'<button type="button" class="filter-btn{" active" if key == "all" else ""}" '
        f'data-filter="{key}" role="tab" aria-selected="{"true" if key == "all" else "false"}">'
        f'{_esc(lbl)} <span class="f-cnt" data-count-for="{key}">{cat_counts[key]}</span></button>'
        for key, lbl in filter_tabs
    )

    logo_svg = (
        '<svg class="brand-mark" viewBox="0 0 32 32" width="32" height="32" aria-hidden="true">'
        '<rect x="1" y="1" width="30" height="30" rx="7" fill="#161d28" stroke="#2d3b4e" stroke-width="1.2"/>'
        '<path d="M8.5 7.5h15l-3.2 17h-8.6l-3.2-17Z" fill="none" stroke="#edf2f7" stroke-width="1.6" stroke-linejoin="round"/>'
        '<circle cx="16" cy="14.5" r="2.7" fill="#38bdf8"/>'
        '<path d="M16 19.5v2.2" stroke="#38bdf8" stroke-width="1.6" stroke-linecap="round"/>'
        '</svg>'
    )

    accel_cls = "accel-hw" if accel_hw else "accel-cpu"
    accel_icon = (
        '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">'
        '<rect x="4" y="4" width="8" height="8" rx="1.2"/>'
        '<path d="M6 1.5v2M10 1.5v2M6 12.5v2M10 12.5v2M1.5 6h2M1.5 10h2M12.5 6h2M12.5 10h2"/>'
        '</svg>'
    )

    latest_ts = _format_ts(feed[0].get("timestamp")) if feed else "—"

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{_esc(app_name)} — Local AI Appliance</title>
<style>
  :root {{
    --bg-canvas: #0a0d12;
    --bg-panel: #11161f;
    --bg-elevated: #161d28;
    --bg-hover: #1b2432;
    --border: #242e3d;
    --border-strong: #334155;
    --ink: #edf2f7;
    --ink-2: #94a3b8;
    --ink-3: #64748b;
    --live: #10b981;
    --live-bg: rgba(16, 185, 129, 0.12);
    --live-bd: rgba(16, 185, 129, 0.34);
    --warn: #f59e0b;
    --warn-bg: rgba(245, 158, 11, 0.12);
    --warn-bd: rgba(245, 158, 11, 0.34);
    --err: #f43f5e;
    --err-bg: rgba(244, 63, 94, 0.13);
    --err-bd: rgba(244, 63, 94, 0.36);
    --ai: #38bdf8;
    --ai-bg: rgba(56, 189, 248, 0.11);
    --ai-bd: rgba(56, 189, 248, 0.34);
    --font-sans: "SF Pro Text", "Segoe UI Variable", -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
    --font-display: "SF Pro Display", "Segoe UI Variable Display", -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
    --font-mono: "SF Mono", "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    --radius: 8px;
  }}

  * {{ box-sizing: border-box; }}
  html {{ color-scheme: dark; }}
  body {{
    margin: 0;
    background: var(--bg-canvas);
    color: var(--ink);
    font: 13.5px/1.48 var(--font-sans);
    -webkit-font-smoothing: antialiased;
    font-feature-settings: "cv02", "cv03", "cv04", "cv11";
  }}

  code, .mono, .f-cnt, .lat-pill, .ms-val, .count-chip, .flv-bytes, .plate-badge, .ev-time, .ev-substat {{
    font-family: var(--font-mono);
    font-variant-numeric: tabular-nums;
  }}
  code {{ font-size: 11.5px; color: var(--ink); }}

  .shell {{
    max-width: 1380px;
    margin: 0 auto;
    padding: 18px 22px 36px;
  }}

  /* Masthead */
  .masthead {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    padding-bottom: 15px;
    margin-bottom: 18px;
    border-bottom: 1px solid var(--border);
  }}
  .brand-cluster {{
    display: flex;
    align-items: center;
    gap: 12px;
    min-width: 0;
  }}
  .brand-mark {{ flex: none; display: block; }}
  .brand-title-row {{
    display: flex;
    align-items: baseline;
    gap: 8px;
    flex-wrap: wrap;
  }}
  h1 {{
    margin: 0;
    font-family: var(--font-display);
    font-size: 19px;
    font-weight: 700;
    letter-spacing: -0.025em;
    line-height: 1.15;
  }}
  .ver-chip {{
    font-family: var(--font-mono);
    font-size: 11px;
    color: var(--ink-2);
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    border-radius: 5px;
    padding: 1px 6px;
  }}
  .brand-meta {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px 12px;
    margin-top: 3px;
    font-size: 12px;
    color: var(--ink-2);
  }}
  .brand-meta > span, .brand-meta > code {{ white-space: nowrap; }}

  .control-cluster {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }}
  .accel-badge {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 9px;
    border-radius: 6px;
    font-family: var(--font-mono);
    font-size: 11.5px;
    font-weight: 600;
    border: 1px solid var(--border);
    background: var(--bg-elevated);
    color: var(--ink-2);
  }}
  .accel-badge.accel-hw {{
    color: var(--ai);
    background: var(--ai-bg);
    border-color: var(--ai-bd);
  }}

  .status-pill {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 3px 8px;
    border-radius: 999px;
    font-family: var(--font-mono);
    font-size: 10.5px;
    font-weight: 700;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    border: 1px solid transparent;
    white-space: nowrap;
  }}
  .status-dot {{
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: currentColor;
    flex: none;
  }}
  .status-live {{ color: var(--live); background: var(--live-bg); border-color: var(--live-bd); }}
  .status-warn {{ color: var(--warn); background: var(--warn-bg); border-color: var(--warn-bd); }}
  .status-err {{ color: var(--err); background: var(--err-bg); border-color: var(--err-bd); }}
  .status-ai {{ color: var(--ai); background: var(--ai-bg); border-color: var(--ai-bd); }}
  .status-off {{ color: var(--ink-3); background: rgba(100,116,139,0.1); border-color: var(--border); }}

  .live-btn {{
    display: inline-flex;
    align-items: center;
    gap: 7px;
    padding: 4px 10px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--bg-panel);
    color: var(--ink);
    font-family: var(--font-mono);
    font-size: 11.5px;
    font-weight: 600;
    cursor: pointer;
    transition: background 140ms ease, border-color 140ms ease;
  }}
  .live-btn:hover {{ background: var(--bg-elevated); border-color: var(--border-strong); }}
  .live-btn:focus-visible, .filter-btn:focus-visible, .search-input:focus-visible, .clear-btn:focus-visible {{
    outline: 2px solid var(--ai);
    outline-offset: 2px;
  }}
  .live-dot {{
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--live);
    animation: pulse 2.4s ease-in-out infinite;
  }}
  .live-btn.is-paused .live-dot {{
    background: var(--warn);
    animation: none;
  }}
  .updated-label {{
    font-family: var(--font-mono);
    font-variant-numeric: tabular-nums;
    font-size: 11px;
    color: var(--ink-3);
    padding-left: 2px;
  }}

  @keyframes pulse {{
    0%, 100% {{ opacity: 1; }}
    50% {{ opacity: 0.35; }}
  }}
  @media (prefers-reduced-motion: reduce) {{
    .live-dot {{ animation: none; }}
    * {{ transition: none !important; }}
  }}

  /* Subsystem Rack Grids */
  .section-eyebrow {{
    font-family: var(--font-mono);
    font-size: 10.5px;
    font-weight: 600;
    letter-spacing: 0.1em;
    text-transform: uppercase;
    color: var(--ink-3);
    margin: 0 0 10px;
  }}

  .grid-primary {{
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 12px;
    margin-bottom: 12px;
  }}
  .grid-engines {{
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 12px;
    margin-bottom: 18px;
  }}

  .card {{
    position: relative;
    background: var(--bg-panel);
    border: 1px solid var(--border);
    border-left-width: 3px;
    border-radius: var(--radius);
    padding: 13px 14px;
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.025);
    min-width: 0;
  }}
  .rail-live {{ border-left-color: var(--live); }}
  .rail-warn {{ border-left-color: var(--warn); }}
  .rail-err {{ border-left-color: var(--err); }}
  .rail-ai {{ border-left-color: var(--ai); }}
  .rail-off {{ border-left-color: var(--border-strong); }}

  .card-head {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 8px;
  }}
  .card h2 {{
    margin: 0;
    font-family: var(--font-mono);
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: var(--ink-2);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .port {{ color: var(--ink-3); font-weight: 500; }}
  .card-hero {{
    font-family: var(--font-display);
    font-size: 16px;
    font-weight: 600;
    letter-spacing: -0.015em;
    color: var(--ink);
    margin-bottom: 6px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .mono-tight {{ font-family: var(--font-mono); font-size: 14.5px; letter-spacing: -0.02em; }}
  .hero-sub {{
    font-family: var(--font-mono);
    font-size: 12px;
    font-weight: 500;
    color: var(--ai);
    margin-left: 4px;
  }}

  .kv-list {{ display: flex; flex-direction: column; gap: 4px; }}
  .kv {{
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 10px;
    font-size: 12px;
    color: var(--ink-2);
  }}
  .kv > span:last-child {{ color: var(--ink); text-align: right; }}
  .sub-note {{
    margin-top: 6px;
    font-size: 11.5px;
    color: var(--ink-3);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .card-err {{
    margin-top: 7px;
    padding: 4px 7px;
    border-radius: 5px;
    background: var(--err-bg);
    border: 1px solid var(--err-bd);
    color: #fda4af;
    font-family: var(--font-mono);
    font-size: 11px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}

  .chip-row {{
    display: flex;
    flex-wrap: wrap;
    gap: 5px;
    margin-bottom: 8px;
  }}
  .chip-row.tight {{ margin-bottom: 0; gap: 4px; }}

  .pill {{
    display: inline-flex;
    align-items: center;
    padding: 1.5px 6.5px;
    border-radius: 5px;
    font-family: var(--font-mono);
    font-size: 11px;
    font-weight: 500;
    line-height: 1.4;
    border: 1px solid var(--border);
    background: var(--bg-elevated);
    color: var(--ink-2);
    white-space: nowrap;
  }}
  .pill-ai {{ color: var(--ai); background: var(--ai-bg); border-color: var(--ai-bd); }}
  .pill-live {{ color: var(--live); background: var(--live-bg); border-color: var(--live-bd); }}
  .pill-warn {{ color: var(--warn); background: var(--warn-bg); border-color: var(--warn-bd); }}
  .pill-err {{ color: var(--err); background: var(--err-bg); border-color: var(--err-bd); }}
  .pill-plate {{ color: #e2e8f0; background: #1e293b; border-color: #475569; }}

  .mini-stats {{
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 6px;
    padding: 7px 8px;
    border-radius: 6px;
    background: var(--bg-elevated);
    border: 1px solid var(--border);
  }}
  .mini-stats.mini-stats-5 {{
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 4px;
    padding: 6px 7px;
  }}
  .mini-stats.mini-stats-5 .ms-val {{ font-size: 13px; }}
  .mini-stats.mini-stats-5 .ms-lbl {{ font-size: 9.5px; }}
  .mini-stats > div {{ display: flex; flex-direction: column; align-items: flex-start; }}
  .ms-val {{ font-size: 14px; font-weight: 700; color: var(--ink); line-height: 1.15; }}
  .ms-lbl {{ font-size: 10px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--ink-3); }}
  .metric-err .ms-val {{ color: var(--err); }}

  .retro-box {{
    margin-top: 9px;
    padding-top: 8px;
    border-top: 1px solid var(--border);
  }}
  .retro-head {{
    display: flex;
    justify-content: space-between;
    gap: 8px;
    font-size: 11px;
    color: var(--ink-2);
    margin-bottom: 5px;
  }}
  .progress-track {{
    height: 4px;
    border-radius: 999px;
    background: var(--bg-elevated);
    overflow: hidden;
  }}
  .progress-fill {{
    height: 100%;
    border-radius: 999px;
    background: var(--ai);
  }}

  .rej-row {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px;
    margin-top: 8px;
    padding-top: 7px;
    border-top: 1px solid var(--border);
  }}
  .rej-lbl {{
    font-family: var(--font-mono);
    font-size: 10px;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--ink-3);
    margin-right: 2px;
  }}

  .split-block {{ padding-top: 2px; }}
  .split-block + .split-block {{
    margin-top: 9px;
    padding-top: 9px;
    border-top: 1px solid var(--border);
  }}
  .split-head {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    margin-bottom: 4px;
  }}
  .split-title {{
    font-size: 12px;
    font-weight: 600;
    color: var(--ink);
  }}

  /* Panels (Cameras Matrix & Unified Feed) */
  .panel {{
    background: var(--bg-panel);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    margin-bottom: 18px;
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.025);
    overflow: hidden;
  }}
  .panel-head {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 11px 15px;
    background: var(--bg-elevated);
    border-bottom: 1px solid var(--border);
  }}
  .panel-title-group {{
    display: flex;
    align-items: center;
    gap: 8px;
  }}
  .panel-head h2 {{
    margin: 0;
    font-family: var(--font-mono);
    font-size: 11.5px;
    font-weight: 600;
    letter-spacing: 0.07em;
    text-transform: uppercase;
    color: var(--ink);
  }}
  .count-chip {{
    font-size: 11px;
    font-weight: 600;
    color: var(--ai);
    background: var(--ai-bg);
    border: 1px solid var(--ai-bd);
    border-radius: 999px;
    padding: 1px 7px;
  }}
  .panel-meta {{ font-size: 11.5px; color: var(--ink-2); }}

  /* Cameras Table */
  .table-wrap {{ width: 100%; overflow-x: auto; }}
  .cam-table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 12.5px;
  }}
  .cam-table th {{
    text-align: left;
    padding: 8px 13px;
    font-family: var(--font-mono);
    font-size: 10.5px;
    font-weight: 600;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: var(--ink-3);
    border-bottom: 1px solid var(--border);
    white-space: nowrap;
  }}
  .cam-table td {{
    padding: 8px 13px;
    border-bottom: 1px solid var(--border);
    vertical-align: middle;
  }}
  .cam-table tbody tr:last-child td {{ border-bottom: none; }}
  .cam-table tbody tr:hover {{ background: var(--bg-hover); }}
  .cam-table .num {{ text-align: right; white-space: nowrap; }}
  .nowrap {{ white-space: nowrap; }}
  .cam-cell {{ display: flex; flex-direction: column; gap: 1px; }}
  .cam-name {{ font-weight: 600; color: var(--ink); }}
  .cam-mac {{ font-family: var(--font-mono); font-size: 10.5px; color: var(--ink-3); }}

  .flv-group {{ display: flex; flex-wrap: wrap; gap: 5px; }}
  .flv-pill {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 2px 7px;
    border-radius: 5px;
    font-family: var(--font-mono);
    font-size: 11px;
    border: 1px solid var(--border);
    background: var(--bg-canvas);
    color: var(--ink-2);
    white-space: nowrap;
  }}
  .ch-dot {{ width: 6px; height: 6px; border-radius: 50%; flex: none; }}
  .ch-live {{ border-color: var(--live-bd); color: var(--ink); }}
  .ch-live .ch-dot {{ background: var(--live); }}
  .ch-idle .ch-dot {{ background: var(--ink-3); }}
  .flv-bytes {{ color: var(--ink-3); font-size: 10.5px; }}
  .ev-sub {{ font-size: 10.5px; color: var(--warn); }}

  /* Feed Toolbar */
  .feed-toolbar {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 10px 15px;
    border-bottom: 1px solid var(--border);
    background: rgba(10, 13, 18, 0.45);
  }}
  .filter-bar {{
    display: flex;
    flex-wrap: wrap;
    gap: 5px;
  }}
  .filter-btn {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 10px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--bg-panel);
    color: var(--ink-2);
    font: 500 12px/1.2 var(--font-sans);
    cursor: pointer;
    transition: background 130ms ease, border-color 130ms ease, color 130ms ease;
  }}
  .filter-btn:hover {{ background: var(--bg-elevated); color: var(--ink); }}
  .filter-btn.active {{
    background: var(--ai-bg);
    border-color: var(--ai-bd);
    color: var(--ink);
  }}
  .f-cnt {{
    font-size: 10.5px;
    color: var(--ink-3);
  }}
  .filter-btn.active .f-cnt {{ color: var(--ai); }}

  .search-box {{
    position: relative;
    display: flex;
    align-items: center;
    min-width: 240px;
    flex: 0 1 320px;
  }}
  .search-input {{
    width: 100%;
    padding: 6px 28px 6px 10px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--bg-canvas);
    color: var(--ink);
    font: 12.5px/1.3 var(--font-sans);
  }}
  .search-input::placeholder {{ color: var(--ink-3); }}
  .clear-btn {{
    position: absolute;
    right: 6px;
    border: none;
    background: transparent;
    color: var(--ink-3);
    cursor: pointer;
    font-size: 14px;
    line-height: 1;
    padding: 2px 4px;
    display: none;
  }}
  .clear-btn.visible {{ display: block; }}
  .clear-btn:hover {{ color: var(--ink); }}

  /* Event Ledger Rows */
  .feed-list {{ display: flex; flex-direction: column; }}
  .ev-row {{
    display: grid;
    grid-template-columns: 48px minmax(0, 1fr) auto;
    gap: 13px;
    align-items: start;
    padding: 12px 15px;
    border-bottom: 1px solid var(--border);
    transition: background 120ms ease;
  }}
  .ev-row:last-child {{ border-bottom: none; }}
  .ev-row:hover {{ background: var(--bg-hover); }}

  .ev-media {{ width: 44px; height: 44px; flex: none; padding-top: 2px; }}
  .ev-thumb {{
    width: 44px;
    height: 44px;
    max-width: 48px;
    max-height: 48px;
    border-radius: 6px;
    object-fit: cover;
    display: block;
    border: 1px solid var(--border-strong);
    background: var(--bg-canvas);
  }}
  .ev-glyph {{
    width: 44px;
    height: 44px;
    border-radius: 6px;
    display: flex;
    align-items: center;
    justify-content: center;
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    color: var(--ink-2);
  }}
  .glyph-caption {{ color: var(--ai); }}
  .glyph-face {{ color: #7dd3fc; }}
  .glyph-lpr {{ color: #e2e8f0; }}
  .glyph-audio {{ color: var(--warn); }}
  .glyph-package {{ color: var(--live); }}

  .ev-main {{ min-width: 0; }}
  .ev-top {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    margin-bottom: 4px;
  }}
  .kind-badge {{
    font-family: var(--font-mono);
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.06em;
    padding: 1.5px 6px;
    border-radius: 4px;
    border: 1px solid var(--border);
    background: var(--bg-elevated);
    color: var(--ink-2);
  }}
  .kind-caption {{ color: var(--ai); background: var(--ai-bg); border-color: var(--ai-bd); }}
  .kind-face {{ color: #7dd3fc; background: rgba(125, 211, 252, 0.11); border-color: rgba(125, 211, 252, 0.32); }}
  .kind-lpr {{ color: #f1f5f9; background: #1e293b; border-color: #475569; }}
  .kind-audio {{ color: var(--warn); background: var(--warn-bg); border-color: var(--warn-bd); }}
  .kind-package {{ color: var(--live); background: var(--live-bg); border-color: var(--live-bd); }}

  .ev-cam {{ font-weight: 600; color: var(--ink); font-size: 13px; }}
  .ev-cam-id {{ font-family: var(--font-mono); font-size: 10.5px; color: var(--ink-3); opacity: 0.72; }}

  .id-pill {{
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 1px 7px;
    border-radius: 999px;
    font-size: 11.5px;
    font-weight: 600;
    border: 1px solid transparent;
  }}
  .id-face {{ color: #e0f2fe; background: rgba(56, 189, 248, 0.16); border-color: rgba(56, 189, 248, 0.42); }}
  .id-propagated {{ color: #bae6fd; background: rgba(56, 189, 248, 0.08); border-color: rgba(56, 189, 248, 0.3); border-style: dashed; }}
  .id-lpr {{ color: #ecfdf5; background: var(--live-bg); border-color: var(--live-bd); }}
  .id-src {{ font-family: var(--font-mono); font-size: 9.5px; opacity: 0.72; text-transform: uppercase; }}

  /* Machined micro license plate badge */
  .plate-badge {{
    display: inline-flex;
    align-items: baseline;
    gap: 2px;
    padding: 1.5px 7px;
    border-radius: 4px;
    background: #1a2332;
    border: 1px solid rgba(226, 232, 240, 0.34);
    border-top: 2px solid var(--ai);
    font-size: 11.5px;
    letter-spacing: 0.06em;
  }}
  .plate-num {{ font-weight: 700; color: #f8fafc; }}
  .plate-conf {{ font-size: 10.5px; color: var(--ink-2); letter-spacing: 0; }}

  .ev-desc {{
    color: var(--ink);
    font-size: 13.5px;
    line-height: 1.48;
    word-break: break-word;
  }}
  .ev-transcript {{
    color: #fef3c7;
    font-size: 13px;
    line-height: 1.5;
    padding: 5px 9px;
    border-left: 2px solid var(--warn);
    background: rgba(245, 158, 11, 0.06);
    border-radius: 0 5px 5px 0;
  }}
  .ev-footer {{
    display: flex;
    flex-direction: column;
    gap: 5px;
    margin-top: 6px;
  }}
  .tag-row {{ display: flex; flex-wrap: wrap; gap: 4px; }}
  .ram-tag {{
    padding: 1px 6px;
    border-radius: 4px;
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    font-family: var(--font-mono);
    font-size: 11px;
    color: var(--ink-2);
  }}
  .ev-face-diag {{
    font-size: 11.5px;
    color: var(--ink-3);
  }}
  .ev-face-diag .mono {{ color: var(--warn); }}

  .ev-meta {{
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 4px;
    white-space: nowrap;
  }}
  .ev-time {{ font-size: 11.5px; color: var(--ink-2); }}
  .lat-pill {{
    padding: 1.5px 6px;
    border-radius: 4px;
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    font-size: 11px;
    color: var(--ink-2);
  }}
  .ev-substat {{ font-size: 10.5px; color: var(--ink-3); }}

  .feed-empty {{
    padding: 28px 16px;
    text-align: center;
    color: var(--ink-3);
    font-size: 13px;
  }}
  .muted {{ color: var(--ink-2); }}

  /* Responsive breakpoints */
  @media (max-width: 1120px) {{
    .grid-primary {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
    .grid-engines {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
  }}
  @media (max-width: 720px) {{
    .shell {{ padding: 14px 14px 28px; }}
    .grid-primary, .grid-engines {{ grid-template-columns: 1fr; }}
    .ev-row {{ grid-template-columns: 44px minmax(0, 1fr); }}
    .ev-meta {{
      grid-column: 2;
      flex-direction: row;
      align-items: center;
      justify-content: flex-start;
      gap: 8px;
      margin-top: 2px;
    }}
    .search-box {{ flex: 1 1 100%; min-width: 0; }}
  }}
</style>
</head>
<body>
<div class="shell">
  <header class="masthead">
    <div class="brand-cluster">
      {logo_svg}
      <div>
        <div class="brand-title-row">
          <h1>{_esc(app_name)}</h1>
          <span class="ver-chip">v{_esc(app_version)}</span>
        </div>
        <div class="brand-meta" id="brand-meta">{" &middot; ".join(meta_bits)}</div>
      </div>
    </div>
    <div class="control-cluster">
      <span class="accel-badge {accel_cls}" id="accel-badge" title="{_esc(accel_tip)}">{accel_icon}<span id="accel-text">{_esc(accel_label)}</span></span>
      <span id="adopt-slot">{_status_badge("ADOPTED" if adopted else "READY TO ADOPT", "live" if adopted else "warn")}</span>
      <button type="button" class="live-btn" id="live-toggle" aria-pressed="true">
        <span class="live-dot" aria-hidden="true"></span>
        <span id="live-label">Live &middot; 3s</span>
      </button>
      <span class="updated-label" id="last-updated">Updated {_esc(latest_ts)}</span>
    </div>
  </header>

  <main>
    <p class="section-eyebrow">Subsystem Telemetry</p>
    <section id="subsystem-root" aria-label="Subsystem health">{subsystems_html}</section>
    <div id="cameras-root">{cameras_html}</div>

    <section class="panel" id="feed-panel" aria-label="Events and diagnostics">
      <div class="panel-head">
        <div class="panel-title-group">
          <h2>Events &amp; Diagnostics</h2>
          <span class="count-chip" id="feed-count">{len(feed)}</span>
        </div>
        <div class="panel-meta" id="feed-summary">Showing {len(feed)} item(s)</div>
      </div>
      <div class="feed-toolbar">
        <div class="filter-bar" role="tablist" aria-label="Filter event categories">
          {filter_buttons_html}
        </div>
        <div class="search-box">
          <input type="search" id="feed-search" class="search-input" placeholder="Search camera, caption, plate, tag, speech…" aria-label="Search events"/>
          <button type="button" id="search-clear" class="clear-btn" aria-label="Clear search">&times;</button>
        </div>
      </div>
      <div class="feed-list" id="feed-list">{feed_html}</div>
    </section>
  </main>
</div>

<script id="keystone-initial-data" type="application/json">{_safe_json_for_script(initial_payload)}</script>
<script>
(() => {{
  const SAFE_THUMB_RE = /^data:image\\/(?:jpeg|png|webp);base64,[A-Za-z0-9+/=]+$/;
  const REJECT_HINTS = {{
    blurry: "Sharpness below faces.min_sharpness",
    small: "Face box smaller than faces.min_face_px",
    low_score: "SCRFD confidence below faces.min_det_score",
    profile: "Head turn exceeded faces.max_yaw",
    yaw: "Head turn exceeded faces.max_yaw",
  }};
  const AUDIO_LABELS = {{
    alrmspeak: "Speech", speak: "Speech", speech: "Speech",
    alrmbark: "Dog bark", bark: "Dog bark", alrmsiren: "Siren", siren: "Siren",
    alrmsmoke: "Smoke alarm", smoke: "Smoke alarm", alrmcmonx: "CO alarm", cmonx: "CO alarm",
    alrmbabycry: "Baby cry", babycry: "Baby cry", alrmglassbreak: "Glass break", glassbreak: "Glass break",
    alrmcaralarm: "Car alarm", caralarm: "Car alarm", alrmcarhorn: "Car horn", carhorn: "Car horn",
    alrmburglar: "Burglar alarm", burglar: "Burglar alarm",
  }};

  const state = {{
    status: {{}},
    events: [],
    activity: [],
    filter: "all",
    query: "",
    live: true,
    everConnected: false,
    timer: null,
  }};

  function esc(v) {{
    return String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }}
  function num(v, d = 0) {{
    const n = Number(v);
    return Number.isFinite(n) ? n : d;
  }}
  function fmtInt(v) {{ return Math.trunc(num(v, 0)).toLocaleString("en-US"); }}
  function fmtBytes(v) {{
    const n = Math.max(0, num(v, 0));
    if (!n) return "0 B";
    if (n < 1024) return `${{Math.trunc(n)}} B`;
    if (n < 1048576) return `${{(n / 1024).toFixed(0)}} KB`;
    if (n < 1073741824) {{
      const mb = n / 1048576;
      return `${{mb >= 100 ? mb.toFixed(0) : mb.toFixed(1)}} MB`;
    }}
    return `${{(n / 1073741824).toFixed(2)}} GB`;
  }}
  function fmtLat(ms) {{
    const v = Math.trunc(num(ms, 0));
    if (v <= 0) return "—";
    return v < 1000 ? `${{v}} ms` : `${{(v / 1000).toFixed(1)}}s`;
  }}
  function fmtTs(ts) {{
    const v = num(ts, 0);
    if (v <= 0) return "—";
    const d = new Date(v);
    if (Number.isNaN(d.getTime())) return "—";
    return d.toISOString().slice(11, 19);
  }}
  function safeThumb(raw) {{
    return typeof raw === "string" && raw.length <= 20000 && SAFE_THUMB_RE.test(raw) ? raw : null;
  }}
  function shortModel(raw) {{
    const s = String(raw || "").trim();
    const idx = s.indexOf(" (");
    return idx > 0 ? [s.slice(0, idx).trim(), s] : [s, s];
  }}
  function normKey(s) {{ return String(s || "").replace(/[:-]/g, "").trim().toUpperCase(); }}
  function resolveCamName(camId, explicitName, camMap) {{
    const exp = String(explicitName || "").trim();
    if (exp && exp !== camId) return exp;
    if (camId && camMap && typeof camMap === "object") {{
      const direct = camMap[camId];
      if (typeof direct === "string" && direct.trim()) return direct.trim();
      if (direct && typeof direct === "object" && direct.name) return String(direct.name).trim();
      const target = normKey(camId);
      for (const [k, v] of Object.entries(camMap)) {{
        if (normKey(k) === target) {{
          if (typeof v === "string" && v.trim()) return v.trim();
          if (v && typeof v === "object" && v.name) return String(v.name).trim();
        }}
      }}
    }}
    return camId || "Unknown";
  }}
  function pill(label, tone = "neutral", title = "") {{
    const t = title ? ` title="${{esc(title)}}"` : "";
    return `<span class="pill pill-${{esc(tone)}}"${{t}}>${{esc(label)}}</span>`;
  }}
  function statusPill(label, tone) {{
    return `<span class="status-pill status-${{esc(tone)}}"><span class="status-dot" aria-hidden="true"></span>${{esc(label)}}</span>`;
  }}
  function audioLabel(raw) {{
    const k = String(raw || "").trim();
    return AUDIO_LABELS[k.toLowerCase()] || k || "Audio";
  }}

  function itemDisplayKind(item) {{
    const k = String(item.kind || item.type || "").trim().toLowerCase();
    if (k === "stt" || k === "speechtotext") return ["STT", "audio"];
    if (k === "audio") return ["AUDIO", "audio"];
    if (k === "enhance") return ["ENHANCE", "face"];
    if (k === "face") return ["FACE", "face"];
    if (k === "lpr") return ["LPR", "lpr"];
    if (k === "package") return ["PACKAGE", "package"];
    if (String(item.subtype || "").toLowerCase() === "on_demand") return ["SUMMARY", "caption"];
    return ["CAPTION", "caption"];
  }}

  function itemCategories(item) {{
    const cats = [];
    const k = String(item.kind || item.type || "").trim().toLowerCase();
    if (!k || k === "caption" || k === "recognizekeyframes" || k === "describeimage" || k === "on_demand") cats.push("caption");
    if (k === "face" || k === "enhance") cats.push("face");
    if (k === "lpr") cats.push("lpr");
    if (k === "stt" || k === "speechtotext" || k === "audio") cats.push("audio");
    if (k === "package") cats.push("package");
    const f = item.faces;
    if (f && typeof f === "object" && (num(f.detections) > 0 || num(f.qualityFaces) > 0 || (f.matches && f.matches.length) || (f.rejectedReasons && Object.keys(f.rejectedReasons).length))) {{
      if (!cats.includes("face")) cats.push("face");
    }}
    for (const id of (Array.isArray(item.identities) ? item.identities : [])) {{
      if (!id || typeof id !== "object") continue;
      const src = String(id.source || "").toLowerCase();
      if ((src === "face" || src === "propagated") && !cats.includes("face")) cats.push("face");
      if (src === "lpr" && !cats.includes("lpr")) cats.push("lpr");
    }}
    const pl = item.plates;
    const plist = Array.isArray(pl) ? pl : (pl && Array.isArray(pl.plates) ? pl.plates : []);
    if (plist.length && !cats.includes("lpr")) cats.push("lpr");
    if ((item.transcript || item.audioType || item.audioAlarm) && !cats.includes("audio")) cats.push("audio");
    const tags = Array.isArray(item.tags) ? item.tags.map(t => String(t).toLowerCase()) : [];
    if ((tags.some(t => ["package", "parcel", "delivery", "box", "cardboard"].includes(t)) || item.packageCount) && !cats.includes("package")) {{
      cats.push("package");
    }}
    if (!cats.length) cats.push("caption");
    return cats;
  }}

  function mergeFeed(events, activity, camMap) {{
    const out = [];
    const seen = new Set();
    const add = (raw) => {{
      if (!raw || typeof raw !== "object") return;
      const item = {{ ...raw }};
      item.cameraName = resolveCamName(String(item.cameraId || ""), item.cameraName, camMap);
      const thumb = safeThumb(item.thumbnail);
      if (thumb) item.thumbnail = thumb; else delete item.thumbnail;
      const [kLabel] = itemDisplayKind(item);
      const evId = String(item.eventId || "");
      if (evId) {{
        const key = `${{evId}}|${{kLabel}}`;
        if (seen.has(key)) return;
        seen.add(key);
      }}
      item._categories = itemCategories(item);
      out.push(item);
    }};
    for (const a of (activity || [])) add(a);
    for (const e of (events || [])) add(e);
    out.sort((a, b) => num(b.timestamp) - num(a.timestamp));
    return out.slice(0, 80);
  }}

  function detectAccel(status) {{
    const accel = status.acceleration;
    const emb = status.embeddings || {{}};
    if (accel && typeof accel === "object" && Object.keys(accel).length) {{
      const active = String(accel.label || accel.active || "").trim();
      const backend = String(accel.backend || accel.provider || accel.executionProvider || "").trim();
      const device = String(accel.device || accel.openvinoDevice || "").trim();
      if (active) return [active, backend || active, !active.toUpperCase().startsWith("CPU")];
      const lb = backend.toLowerCase();
      if (lb.includes("openvino") || accel.openvino) {{
        const d = (device || "AUTO").toUpperCase();
        return [`OpenVINO · ${{d}}`, `${{backend || "OpenVINO"}} (${{d}})`, d !== "CPU"];
      }}
      if (lb.includes("cuda")) return ["CUDA · GPU", backend, true];
      if (lb.includes("coreml")) return ["CoreML", backend, true];
      if (lb.includes("tensorrt")) return ["TensorRT · GPU", backend, true];
      if (device && device.toUpperCase() !== "CPU") return [`${{backend || "Accel"}} · ${{device.toUpperCase()}}`, backend, true];
      return ["CPU", backend || "CPUExecutionProvider", false];
    }}
    const prov = String(emb.provider || "");
    const dev = String(emb.device || "");
    const lp = prov.toLowerCase();
    if (lp.includes("openvino")) {{
      const d = (dev || "GPU").toUpperCase();
      return [`OpenVINO · ${{d}}`, `${{prov}} (${{d}})`, d !== "CPU"];
    }}
    if (lp.includes("cuda")) return ["CUDA · GPU", prov, true];
    if (lp.includes("coreml")) return ["CoreML", prov, true];
    if (lp.includes("tensorrt")) return ["TensorRT · GPU", prov, true];
    return ["CPU", prov || "CPUExecutionProvider", false];
  }}

  function collectFaceRejections(status, feed) {{
    const direct = status.faces && status.faces.rejectedReasons;
    if (direct && typeof direct === "object" && Object.values(direct).some(v => num(v) > 0)) {{
      const out = {{}};
      for (const [k, v] of Object.entries(direct)) if (num(v) > 0) out[k] = Math.trunc(num(v));
      return out;
    }}
    const agg = {{}};
    for (const item of feed) {{
      const rej = item.faces && item.faces.rejectedReasons;
      if (rej && typeof rej === "object") {{
        for (const [k, v] of Object.entries(rej)) if (num(v) > 0) agg[k] = (agg[k] || 0) + Math.trunc(num(v));
      }}
    }}
    return agg;
  }}

  function iconSvg(tone) {{
    if (tone === "audio") return '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M12 4v16M8 8v8M16 7v10M4 11v2M20 10v4"/></svg>';
    if (tone === "face") return '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M4 8V5a1 1 0 0 1 1-1h3M16 4h3a1 1 0 0 1 1 1v3M20 16v3a1 1 0 0 1-1 1h-3M8 20H5a1 1 0 0 1-1-1v-3"/><circle cx="12" cy="10" r="2.5"/><path d="M8.5 16.5c.8-1.6 2-2.3 3.5-2.3s2.7.7 3.5 2.3"/></svg>';
    if (tone === "lpr") return '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><rect x="3" y="7" width="18" height="10" rx="2"/><path d="M7 12h10"/></svg>';
    if (tone === "package") return '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 4 7.5v9L12 21l8-4.5v-9L12 3Z"/><path d="M12 12 4 7.5M12 12l8-4.5M12 12v9"/></svg>';
    return '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="6" width="18" height="12" rx="2"/><circle cx="12" cy="12" r="2.7"/></svg>';
  }}

  function renderHeader(status) {{
    const ctrl = status.control || {{}};
    const bits = [];
    if (status.mac) bits.push(`MAC <code>${{esc(status.mac)}}</code>`);
    if (status.advertiseIp) bits.push(`IP <code>${{esc(status.advertiseIp)}}</code>`);
    if (ctrl.consoleName) {{
      bits.push(`<span>${{esc(ctrl.consoleName)}}${{ctrl.protectVersion ? ` · Protect ${{esc(ctrl.protectVersion)}}` : ""}}</span>`);
    }} else if (ctrl.protectVersion) {{
      bits.push(`<span>Protect ${{esc(ctrl.protectVersion)}}</span>`);
    }}
    if (!bits.length) bits.push("<span>Local AI Key for UniFi Protect</span>");
    document.getElementById("brand-meta").innerHTML = bits.join(" &middot; ");

    const [aLabel, aTip, aHw] = detectAccel(status);
    const badge = document.getElementById("accel-badge");
    badge.className = `accel-badge ${{aHw ? "accel-hw" : "accel-cpu"}}`;
    badge.title = aTip;
    document.getElementById("accel-text").textContent = aLabel;

    document.getElementById("adopt-slot").innerHTML = statusPill(
      ctrl.adopted ? "ADOPTED" : "READY TO ADOPT",
      ctrl.adopted ? "live" : "warn"
    );
  }}

  function renderSubsystems(status, events, feed) {{
    const ctrl = status.control || {{}};
    const srch = status.search || {{}};
    const wrk = status.worker || {{}};
    const vis = status.vision || {{}};
    const emb = status.embeddings || {{}};
    const ap = status.aiport || {{}};
    const fc = status.faces || {{}};
    const lpr = status.lpr || {{}};
    const stt = status.stt || {{}};
    const enh = status.enhance || {{}};

    // 1. Control
    const cTone = ctrl.connected ? "live" : (ctrl.lastError ? "err" : "warn");
    const cState = ctrl.connected ? "ONLINE" : (ctrl.lastError ? "ERROR" : "WAITING");
    const cmds = ctrl.commands && typeof ctrl.commands === "object" ? ctrl.commands : {{}};
    const cmdTotal = Object.values(cmds).reduce((a, b) => a + num(b), 0);
    const cmdTip = Object.entries(cmds).sort((a, b) => num(b[1]) - num(a[1])).slice(0, 6).map(([k, v]) => `${{k}}: ${{num(v)}}`).join(", ");
    const cardCtrl = `<article class="card rail-${{cTone}}">
      <div class="card-head"><h2>Protect Control <span class="port">:7442</span></h2>${{statusPill(cState, cTone)}}</div>
      <div class="card-hero">${{esc(ctrl.consoleName || status.controllerHost || "Pending adoption")}}</div>
      <div class="kv-list">
        <div class="kv"><span>Protect</span><span class="mono">${{esc(ctrl.protectVersion || "pending")}}</span></div>
        <div class="kv" title="${{esc(cmdTip)}}"><span>UCP4 cmds</span><span class="mono">${{fmtInt(cmdTotal)}}</span></div>
        <div class="kv"><span>Controller</span><span class="mono">${{esc(status.controllerHost || "—")}}</span></div>
      </div>
      ${{ctrl.lastError ? `<div class="card-err" title="${{esc(ctrl.lastError)}}">${{esc(String(ctrl.lastError).slice(0, 96))}}</div>` : ""}}
    </article>`;

    // 2. Find Anything
    const embOn = emb.enabled !== false;
    const sTone = !embOn ? "off" : (srch.connected ? "live" : (srch.lastError ? "err" : "warn"));
    const sState = !embOn ? "DISABLED" : (srch.connected ? "ONLINE" : (srch.lastError ? "ERROR" : "WAITING"));
    const prov = String(emb.provider || "ready");
    const dev = String(emb.device || "").trim();
    let exec = prov;
    if (prov.toLowerCase().includes("openvino")) exec = `OpenVINO ${{dev || "GPU"}}`.trim();
    else if (prov.toLowerCase().includes("cuda")) exec = "CUDA";
    else if (prov.toLowerCase().includes("coreml")) exec = "CoreML";
    else if (prov === "CPUExecutionProvider") exec = "CPU";
    const cChips = [];
    if (emb.quantization) cChips.push(pill(emb.quantization, "ai"));
    if ("textModelLoaded" in emb) cChips.push(pill(`text: ${{emb.textModelLoaded ? "loaded" : "lazy"}}`, emb.textModelLoaded ? "live" : "neutral"));
    if (dev && !exec.toUpperCase().includes(dev.toUpperCase())) cChips.push(pill(dev.toUpperCase(), "ai"));

    const rDone = Math.trunc(num(wrk.retroactiveCompleted));
    const rQ = Math.trunc(num(wrk.retroactiveQueued));
    const rErr = Math.trunc(num(wrk.retroactiveFailed));
    const rImg = Math.trunc(num(wrk.retroactiveImagesIndexed));
    let retroHtml = "";
    if (emb.retroactiveProcessing || rDone > 0 || rQ > 0 || rImg > 0) {{
      const tot = rDone + rQ;
      const pct = (rDone > 0 && rQ === 0) ? 100 : (tot > 0 ? Math.round((rDone / tot) * 100) : 0);
      retroHtml = `<div class="retro-box">
        <div class="retro-head"><span>Retroactive backfill</span><span class="mono">${{fmtInt(rDone)}} ev &middot; ${{fmtInt(rImg)}} idx${{rQ ? ` &middot; ${{rQ}} q` : ""}}${{rErr ? ` &middot; ${{rErr}} err` : ""}}</span></div>
        <div class="progress-track" role="progressbar" aria-valuenow="${{pct}}" aria-valuemin="0" aria-valuemax="100"><div class="progress-fill" style="width:${{pct}}%"></div></div>
      </div>`;
    }}
    const cardSrch = `<article class="card rail-${{sTone}}">
      <div class="card-head"><h2>Find Anything <span class="port">:7443</span></h2>${{statusPill(sState, sTone)}}</div>
      <div class="card-hero">${{esc(String(emb.backend || "clip").toUpperCase())}} <span class="hero-sub">${{esc(exec)}}</span></div>
      <div class="chip-row">${{cChips.join("")}}</div>
      <div class="kv-list"><div class="kv"><span>Queries</span><span class="mono">${{fmtInt(srch.queriesServed)}} text &middot; ${{fmtInt(srch.imageQueriesServed)}} image</span></div></div>
      ${{retroHtml}}
      ${{srch.lastError ? `<div class="card-err" title="${{esc(srch.lastError)}}">${{esc(String(srch.lastError).slice(0, 96))}}</div>` : ""}}
    </article>`;

    // 3. Vision
    const vProv = String(vis.provider || "disabled");
    const vMod = String(vis.model || "disabled");
    const vOn = vProv.toLowerCase() !== "disabled" && vMod.toLowerCase() !== "disabled";
    const wAct = Math.trunc(num(wrk.liveActive ?? wrk.active));
    const wQ = Math.trunc(num(wrk.liveQueued ?? wrk.queued));
    const wDone = Math.trunc(num(wrk.completed));
    const wErr = Math.trunc(num(wrk.failed));
    const vTone = !vOn ? "off" : (wAct > 0 ? "ai" : (wErr > 0 && wDone === 0 ? "err" : "live"));
    const vState = !vOn ? "DISABLED" : (wAct > 0 ? "RUNNING" : (wErr > 0 && wDone === 0 ? "ERROR" : "READY"));
    let avgMs = Math.trunc(num(wrk.avgLatencyMs));
    let lastMs = Math.trunc(num(wrk.lastLatencyMs));
    if (!avgMs && !lastMs) {{
      const capMs = (events || []).filter(e => !["speechtotext", "stt", "audio"].includes(String(e.type || e.kind || "").toLowerCase()) && num(e.elapsedMs) > 0).map(e => num(e.elapsedMs));
      if (capMs.length) {{
        avgMs = Math.round(capMs.reduce((a, b) => a + b, 0) / capMs.length);
        lastMs = Math.trunc(capMs[0]);
      }}
    }}
    const layout = String(vis.frameLayout || vis.layout || (num(vis.maxFrames) > 0 ? `${{num(vis.maxFrames)}}-frame` : "")).trim();
    const vChips = [pill(vProv, "neutral"), ...(layout ? [pill(layout, "ai")] : [])];
    const cardVis = `<article class="card rail-${{vTone}}">
      <div class="card-head"><h2>Vision Captions (VLM)</h2>${{statusPill(vState, vTone)}}</div>
      <div class="card-hero mono-tight">${{esc(vMod)}}</div>
      <div class="chip-row">${{vChips.join("")}}</div>
      <div class="mini-stats">
        <div><span class="ms-val">${{wAct}}</span><span class="ms-lbl">Active</span></div>
        <div><span class="ms-val">${{wQ}}</span><span class="ms-lbl">Queued</span></div>
        <div><span class="ms-val">${{fmtInt(wDone)}}</span><span class="ms-lbl">Done</span></div>
        <div class="${{wErr > 0 ? "metric-err" : ""}}"><span class="ms-val">${{fmtInt(wErr)}}</span><span class="ms-lbl">Err</span></div>
      </div>
      <div class="kv-list" style="margin-top:8px"><div class="kv"><span>Latency</span><span class="mono">${{fmtLat(avgMs)}} avg &middot; ${{fmtLat(lastMs)}} last</span></div></div>
    </article>`;

    // 4. Faces
    const fTone = !fc.enabled ? "off" : (fc.ready ? "live" : (fc.lastError ? "err" : "warn"));
    const fState = !fc.enabled ? "OFF" : (fc.ready ? "READY" : (fc.lastError ? "ERROR" : "LOADING"));
    let fBody = '<div class="sub-note">Disabled in config (<code>faces.enabled: false</code>)</div>';
    if (fc.enabled) {{
      const gal = fc.gallery || {{}};
      const per = gal.perPerson || {{}};
      const perStr = Object.entries(per).slice(0, 5).map(([k, v]) => `${{k}} (${{num(v)}})`).join(", ");
      const rejs = collectFaceRejections(status, feed);
      const rejPills = Object.entries(rejs).sort((a, b) => b[1] - a[1]).slice(0, 6)
        .map(([k, v]) => pill(`${{k}} ${{v}}`, "warn", REJECT_HINTS[k] || `Rejected: ${{k}}`)).join("");
      const fChips = [];
      if (fc.nativeProtect) fChips.push(pill("Native Protect", "ai"));
      if (fc.detector) fChips.push(pill(`${{fc.detector}} + ${{fc.recognizer || ""}}`.replace(/\\s*\\+$/, ""), "neutral"));
      fBody = `<div class="chip-row">${{fChips.join("")}}</div>
        <div class="kv-list">
          <div class="kv"><span>Gallery</span><span class="mono">${{num(gal.people)}} people / ${{num(gal.templates)}} refs</span></div>
          <div class="kv"><span>Matched</span><span class="mono">${{fmtInt(fc.facesMatched)}} / ${{fmtInt(fc.eventsScanned)}} scans</span></div>
        </div>
        ${{perStr ? `<div class="sub-note">${{esc(perStr)}}</div>` : ""}}
        ${{rejPills ? `<div class="rej-row"><span class="rej-lbl">Rejected</span>${{rejPills}}</div>` : ""}}
        ${{fc.lastError ? `<div class="card-err">${{esc(String(fc.lastError).slice(0, 84))}}</div>` : ""}}`;
    }}
    const cardFaces = `<article class="card rail-${{fTone}}"><div class="card-head"><h2>Face Recognition</h2>${{statusPill(fState, fTone)}}</div>${{fBody}}</article>`;

    // 5. LPR
    const lTone = !lpr.enabled ? "off" : (lpr.ready ? "live" : (lpr.lastError ? "err" : "warn"));
    const lState = !lpr.enabled ? "OFF" : (lpr.ready ? "READY" : (lpr.lastError ? "ERROR" : "LOADING"));
    let lBody = '<div class="sub-note">Disabled in config (<code>lpr.enabled: false</code>)</div>';
    if (lpr.enabled) {{
      const [ds, df] = shortModel(lpr.detector);
      const [os, of] = shortModel(lpr.ocr);
      const lChips = [];
      if (lpr.nativeProtect) lChips.push(pill("Native Protect", "ai"));
      if (ds || os) lChips.push(pill(`${{ds}} + ${{os}}`.replace(/^\\+\\s*|\\s*\\+$/g, ""), "neutral", `${{df}} / ${{of}}`));
      const platesRead = num(lpr.platesRecognized, num(lpr.aiKeyPlates));
      lBody = `<div class="chip-row">${{lChips.join("")}}</div>
        <div class="kv-list">
          <div class="kv"><span>Plates read</span><span class="mono">${{fmtInt(platesRead)}}</span></div>
          <div class="kv"><span>AI Key uploads</span><span class="mono">${{fmtInt(lpr.aiKeyUploads)}}</span></div>
          <div class="kv"><span>Last infer</span><span class="mono">${{fmtLat(lpr.lastInferMs)}}</span></div>
        </div>
        ${{lpr.lastError ? `<div class="card-err">${{esc(String(lpr.lastError).slice(0, 84))}}</div>` : ""}}`;
    }}
    const cardLpr = `<article class="card rail-${{lTone}}"><div class="card-head"><h2>License Plate (LPR)</h2>${{statusPill(lState, lTone)}}</div>${{lBody}}</article>`;

    // 6. STT & Enhance
    const seOn = Boolean(stt.enabled || enh.enabled);
    const seTone = !seOn ? "off" : ((!stt.enabled || stt.ready) ? "live" : "warn");
    const seState = !seOn ? "OFF" : (seTone === "live" ? "READY" : "LOADING");
    const sttBlock = stt.enabled
      ? `<div class="split-block"><div class="split-head"><span class="split-title">Whisper STT</span>${{pill(`${{stt.model || "whisper"}} ${{stt.quantization || ""}}`.trim(), stt.ready ? "ai" : "warn")}}</div>
         <div class="kv"><span>Transcripts</span><span class="mono">${{fmtInt(stt.completed || stt.transcriptions)}} done &middot; ${{fmtInt(stt.segments)}} seg &middot; ${{fmtLat(stt.avgElapsedMs || stt.lastElapsedMs)}} avg</span></div></div>`
      : `<div class="split-block"><div class="split-head"><span class="split-title">Whisper STT</span>${{pill("off", "neutral")}}</div><div class="sub-note">Enable with <code>stt.enabled: true</code></div></div>`;
    const enhBlock = enh.enabled
      ? `<div class="split-block"><div class="split-head"><span class="split-title">Face Enhance</span>${{pill(`${{String(enh.backend || "gfpgan").toUpperCase()}} · ${{enh.modelLoaded ? "loaded" : "lazy"}}`, enh.modelLoaded ? "live" : "neutral")}}</div>
         <div class="kv"><span>Restored</span><span class="mono">${{fmtInt(enh.enhanced || wrk.enhanceCompleted)}} faces${{num(enh.lastElapsedMs) ? ` &middot; ${{fmtLat(enh.lastElapsedMs)}} last` : ""}}</span></div></div>`
      : `<div class="split-block"><div class="split-head"><span class="split-title">Face Enhance</span>${{pill("off", "neutral")}}</div><div class="sub-note">Enable with <code>enhance.enabled: true</code></div></div>`;
    const cardSttEnh = `<article class="card rail-${{seTone}}"><div class="card-head"><h2>Speech &amp; Enhance</h2>${{statusPill(seState, seTone)}}</div>${{sttBlock}}${{enhBlock}}</article>`;

    // 7. Virtual AI Port X
    const apTone = !ap.enabled ? "off" : (ap.connected ? "live" : (ap.lastError ? "err" : "warn"));
    const apState = !ap.enabled ? "OFF" : (ap.connected ? "ONLINE" : (ap.lastError ? "ERROR" : "READY TO ADOPT"));
    let apBody = '<div class="sub-note">Disabled in config (<code>aiport.enabled: false</code>)</div>';
    if (ap.enabled) {{
      const paired = Array.isArray(ap.pairedCameras) ? ap.pairedCameras : [];
      const totalPlates = num(ap.totalPlates, paired.reduce((a, c) => a + num(c && c.platesRecognized), 0));
      const pkg = ap.packageDetector || ap.packages || {{}};
      const totalPkg = num(ap.totalPackages, num(pkg.detections ?? pkg.eventsEmitted, paired.reduce((a, c) => a + num(c && c.packagesDetected), 0)));
      const apStats = [
        [fmtInt(ap.totalSmartEvents), "Smart"],
        [fmtInt(ap.totalAudioEvents), "Audio"],
        [fmtInt(ap.totalFaces), "Face"],
        [fmtInt(totalPlates), "Plate"],
      ];
      if (totalPkg > 0 || pkg.enabled) apStats.push([fmtInt(totalPkg), "Pkg"]);
      const apStatsHtml = apStats.map(([v, l]) => `<div><span class="ms-val">${{v}}</span><span class="ms-lbl">${{l}}</span></div>`).join("");
      const dPills = [];
      if (ap.audioVadEnabled) dPills.push(pill("Silero VAD", ap.audioVad && ap.audioVad.ready ? "live" : "neutral"));
      const yam = ap.audioClassifier || ap.yamnet;
      if (yam && yam.enabled !== false) dPills.push(pill("YAMNet", yam.ready !== false ? "ai" : "neutral"));
      if (pkg && Object.keys(pkg).length && pkg.enabled !== false) {{
        const pm = String(pkg.model || "D-FINE");
        dPills.push(pill(pm.toLowerCase().includes("fine") ? "D-FINE Pkg" : `${{pm}} Pkg`, pkg.ready !== false ? "ai" : "neutral"));
      }}
      apBody = `<div class="kv-list" style="margin-bottom:8px">
        <div class="kv"><span>Paired</span><span class="mono">${{paired.length}} cam(s) &middot; <code>${{esc(ap.mac || "—")}}</code></span></div>
      </div>
      <div class="mini-stats ${{apStats.length >= 5 ? "mini-stats-5" : ""}}">${{apStatsHtml}}</div>
      ${{dPills.length ? `<div class="chip-row" style="margin-top:8px;margin-bottom:0">${{dPills.join("")}}</div>` : ""}}
      ${{ap.lastError ? `<div class="card-err">${{esc(String(ap.lastError).slice(0, 84))}}</div>` : ""}}`;
    }}
    const cardAp = `<article class="card rail-${{apTone}}"><div class="card-head"><h2>Virtual AI Port X</h2>${{statusPill(apState, apTone)}}</div>${{apBody}}</article>`;

    document.getElementById("subsystem-root").innerHTML =
      `<div class="grid-primary">${{cardCtrl}}${{cardSrch}}${{cardVis}}</div><div class="grid-engines">${{cardFaces}}${{cardLpr}}${{cardSttEnh}}${{cardAp}}</div>`;
  }}

  function renderCameras(status) {{
    const root = document.getElementById("cameras-root");
    const ap = status.aiport || {{}};
    const paired = Array.isArray(ap.pairedCameras) ? ap.pairedCameras : [];
    if (!ap.enabled || !paired.length) {{
      root.innerHTML = "";
      return;
    }}
    const camMap = status.cameras || {{}};
    const totalBytes = paired.reduce((a, c) => a + num(c && c.bytesSent), 0);
    const rows = paired.map(cam => {{
      const devId = String(cam.deviceId || "");
      const name = resolveCamName(devId, cam.name, camMap);
      const subMac = devId && name !== devId ? `<span class="cam-mac">${{esc(devId)}}</span>` : "";
      const res = cam.width && cam.height ? `${{num(cam.width)}}×${{num(cam.height)}}@${{num(cam.fps)}}` : "—";
      const channels = cam.channels && typeof cam.channels === "object" ? cam.channels : {{}};
      const chKeys = Object.keys(channels).sort((a, b) => (a.startsWith("video") ? 0 : 1) - (b.startsWith("video") ? 0 : 1) || a.localeCompare(b));
      const chHtml = chKeys.length
        ? chKeys.map(k => {{
            const inf = channels[k] || {{}};
            return `<span class="flv-pill ${{inf.connected ? "ch-live" : "ch-idle"}}" title="${{esc(inf.streamName || k)}}"><span class="ch-dot" aria-hidden="true"></span>${{esc(k)}} <span class="flv-bytes">${{esc(fmtBytes(inf.bytesSent))}}</span></span>`;
          }}).join("")
        : `<span class="flv-pill ${{cam.relayRunning ? "ch-live" : "ch-idle"}}"><span class="ch-dot" aria-hidden="true"></span>relay <span class="flv-bytes">${{esc(fmtBytes(cam.bytesSent))}}</span></span>`;

      const et = new Set((Array.isArray(cam.enabledTypes) ? cam.enabledTypes : []).map(t => String(t).toLowerCase()));
      const ai = [];
      if (et.has("face") || num(cam.facesDetected) > 0) ai.push(pill(`face${{num(cam.facesDetected) ? ` ${{num(cam.facesDetected)}}` : ""}}`, "ai"));
      if (cam.licensePlateEnabled || et.has("licenseplate") || num(cam.platesRecognized) > 0) ai.push(pill(`LPR${{num(cam.platesRecognized) ? ` ${{num(cam.platesRecognized)}}` : ""}}`, "plate"));
      if (cam.packageEnabled || et.has("package") || num(cam.packagesDetected) > 0) ai.push(pill(`package${{num(cam.packagesDetected) ? ` ${{num(cam.packagesDetected)}}` : ""}}`, "live"));
      const aTypes = [];
      if (cam.audioSpeakEnabled || cam.audioVadRunning) aTypes.push("speech");
      for (const t of (cam.audioTypes || cam.enabledAudioTypes || cam.smartDetectAudioTypes || [])) {{
        const lbl = audioLabel(t).toLowerCase();
        if (!aTypes.includes(lbl)) aTypes.push(lbl);
      }}
      for (const lbl of aTypes.slice(0, 4)) ai.push(pill(lbl, "warn"));
      if (!ai.length) ai.push(pill("smart", "neutral"));
      const audEv = num(cam.audioEventsEmitted);
      return `<tr>
        <td><div class="cam-cell"><span class="cam-name">${{esc(name)}}</span>${{subMac}}</div></td>
        <td class="mono nowrap">${{esc(res)}}</td>
        <td><div class="flv-group">${{chHtml}}</div></td>
        <td><div class="chip-row tight">${{ai.join("")}}</div></td>
        <td class="mono num">${{fmtInt(cam.framesAnalyzed)}}</td>
        <td class="mono num">${{fmtInt(cam.eventsEmitted)}}${{audEv ? ` <span class="ev-sub">+${{audEv}}a</span>` : ""}}</td>
      </tr>`;
    }}).join("");

    root.innerHTML = `<section class="panel" id="cameras-panel">
      <div class="panel-head">
        <div class="panel-title-group"><h2>Paired ONVIF Cameras</h2><span class="count-chip">${{paired.length}}</span></div>
        <div class="panel-meta mono">FLV Relay &middot; ${{esc(fmtBytes(totalBytes))}} total</div>
      </div>
      <div class="table-wrap"><table class="cam-table">
        <thead><tr><th>Camera</th><th>Stream</th><th>FLV Channels</th><th>Active AI</th><th class="num">Frames</th><th class="num">Events</th></tr></thead>
        <tbody>${{rows}}</tbody>
      </table></div>
    </section>`;
  }}

  function matchesSearch(item, q) {{
    if (!q) return true;
    const parts = [
      item.cameraName, item.cameraId, item.description, item.transcript,
      item.audioType, item.audioAlarm, item.kind, item.type,
      ...(Array.isArray(item.tags) ? item.tags : []),
      ...(Array.isArray(item.identities) ? item.identities.map(i => `${{i.name || ""}} ${{i.plate || ""}} ${{i.source || ""}}`) : []),
    ];
    const pl = item.plates;
    const plist = Array.isArray(pl) ? pl : (pl && Array.isArray(pl.plates) ? pl.plates : []);
    for (const p of plist) parts.push(p.plate || p.text || "");
    return parts.join(" ").toLowerCase().includes(q);
  }}

  function renderFeed() {{
    const feed = mergeFeed(state.events, state.activity, state.status.cameras || {{}});
    const counts = {{ all: feed.length, caption: 0, face: 0, lpr: 0, audio: 0, package: 0 }};
    for (const item of feed) {{
      for (const c of item._categories) if (c in counts) counts[c] += 1;
    }}
    for (const [k, v] of Object.entries(counts)) {{
      const el = document.querySelector(`[data-count-for="${{k}}"]`);
      if (el) el.textContent = String(v);
    }}

    const q = state.query.trim().toLowerCase();
    const filtered = feed.filter(item =>
      (state.filter === "all" || item._categories.includes(state.filter)) && matchesSearch(item, q)
    );
    document.getElementById("feed-count").textContent = String(filtered.length);
    document.getElementById("feed-summary").textContent =
      filtered.length === feed.length
        ? `Showing ${{feed.length}} item(s)`
        : `Showing ${{filtered.length}} of ${{feed.length}} item(s)`;

    const listEl = document.getElementById("feed-list");
    if (!filtered.length) {{
      listEl.innerHTML = feed.length
        ? '<div class="feed-empty">No events match the current filter.</div>'
        : '<div class="feed-empty">No events recorded yet. Trigger a camera detection in UniFi Protect or wait for paired AI Port activity.</div>';
      return;
    }}

    listEl.innerHTML = filtered.slice(0, 60).map(item => {{
      const [kLbl, kTone] = itemDisplayKind(item);
      const camName = item.cameraName || item.cameraId || "Unknown";
      const camId = String(item.cameraId || "");
      const camSub = camId && camId !== camName ? `<span class="ev-cam-id">${{esc(camId.slice(0, 12))}}</span>` : "";
      const thumb = safeThumb(item.thumbnail);
      const media = thumb
        ? `<img class="ev-thumb" src="${{esc(thumb)}}" alt="" width="44" height="44" loading="lazy"/>`
        : `<div class="ev-glyph glyph-${{esc(kTone)}}" aria-hidden="true">${{iconSvg(kTone)}}</div>`;

      const ids = (Array.isArray(item.identities) ? item.identities : []).map(id => {{
        if (!id || !id.name) return "";
        const src = String(id.source || "face").toLowerCase();
        if (src === "propagated") {{
          return `<span class="id-pill id-propagated" title="${{esc(id.fromCamera ? `Propagated from ${{id.fromCamera}}` : "Propagated")}}">${{esc(id.name)}} ↪</span>`;
        }}
        if (src === "lpr") return `<span class="id-pill id-lpr" title="Vehicle matched by LPR">${{esc(id.name)}}</span>`;
        return `<span class="id-pill id-face" title="Source: ${{esc(src)}}">${{esc(id.name)}}<span class="id-src">${{esc(src)}}</span></span>`;
      }}).join("");

      const pl = item.plates;
      const plist = Array.isArray(pl) ? pl : (pl && Array.isArray(pl.plates) ? pl.plates : []);
      const seenP = new Set();
      const platesHtml = plist.map(p => {{
        const txt = String((p && (p.plate || p.text)) || "").trim();
        if (!txt || seenP.has(txt)) return "";
        seenP.add(txt);
        const c = num(p.confidence, 0);
        return `<span class="plate-badge"><span class="plate-num">${{esc(txt)}}</span><span class="plate-conf">${{c > 0 ? ` · ${{Math.round(c * 100)}}%` : ""}}</span></span>`;
      }}).join("");

      let audPill = "";
      const aType = String(item.audioType || item.audioAlarm || "").trim();
      if (aType) {{
        const extra = num(item.audioConfidence) > 0 ? ` · ${{Math.round(num(item.audioConfidence) * 100)}}%` : (item.leveldB != null ? ` · ${{item.leveldB}} dB` : "");
        audPill = pill(`${{audioLabel(aType)}}${{extra}}`, "warn");
      }}

      const transcript = String(item.transcript || "").trim();
      const desc = String(item.description || "").trim();
      const body = transcript
        ? `<div class="ev-transcript">&ldquo;${{esc(transcript)}}&rdquo; ${{num(item.sttSegments) ? pill(`${{num(item.sttSegments)}} seg`, "neutral") : ""}}</div>`
        : (desc ? `<div class="ev-desc">${{esc(desc)}}</div>` : '<div class="ev-desc muted">No description</div>');

      const tags = (Array.isArray(item.tags) ? item.tags : []).slice(0, 12).filter(Boolean).map(t => `<span class="ram-tag">${{esc(t)}}</span>`).join("");
      let faceDiag = "";
      if (item.faces && item.faces.rejectedReasons && Object.keys(item.faces.rejectedReasons).length) {{
        const entries = Object.entries(item.faces.rejectedReasons).sort((a, b) => num(b[1]) - num(a[1]));
        const parts = entries.map(([k, v]) => `${{k}} ×${{num(v)}}`).join(", ");
        const tip = entries.map(([k]) => `${{k}}: ${{REJECT_HINTS[k] || "quality gate"}}`).join("; ");
        faceDiag = `<div class="ev-face-diag" title="${{esc(tip)}}">Face scan (${{num(item.faces.detections)}} det, ${{num(item.faces.qualityFaces)}} quality) &middot; rejected: <span class="mono">${{esc(parts)}}</span></div>`;
      }}
      const footer = (tags || faceDiag)
        ? `<div class="ev-footer">${{tags ? `<div class="tag-row">${{tags}}</div>` : ""}}${{faceDiag}}</div>`
        : "";
      const lat = num(item.elapsedMs) > 0 ? `<span class="lat-pill">${{esc(fmtLat(item.elapsedMs))}}</span>` : "";
      const idx = num(item.indexedObjects) > 0 ? `<span class="ev-substat">${{num(item.indexedObjects)}} idx</span>` : "";

      return `<div class="ev-row">
        <div class="ev-media">${{media}}</div>
        <div class="ev-main">
          <div class="ev-top"><span class="kind-badge kind-${{esc(kTone)}}">${{esc(kLbl)}}</span><span class="ev-cam">${{esc(camName)}}</span>${{camSub}}${{platesHtml}}${{ids}}${{audPill}}</div>
          ${{body}}${{footer}}
        </div>
        <div class="ev-meta"><span class="ev-time mono">${{esc(fmtTs(item.timestamp))}}</span>${{lat}}${{idx}}</div>
      </div>`;
    }}).join("");
  }}

  function renderAll() {{
    const feed = mergeFeed(state.events, state.activity, state.status.cameras || {{}});
    renderHeader(state.status);
    renderSubsystems(state.status, state.events, feed);
    renderCameras(state.status);
    renderFeed();
  }}

  async function pollOnce() {{
    if (!state.live) return;
    if (window.location.protocol !== "http:" && window.location.protocol !== "https:") return;
    try {{
      const [sRes, eRes, aRes] = await Promise.all([
        fetch("/api/status", {{ cache: "no-store" }}),
        fetch("/api/events", {{ cache: "no-store" }}),
        fetch("/api/activity", {{ cache: "no-store" }}),
      ]);
      if (!sRes.ok || !eRes.ok || !aRes.ok) return;
      const [sJson, eJson, aJson] = await Promise.all([sRes.json(), eRes.json(), aRes.json()]);
      if (!sJson || typeof sJson !== "object") return;
      state.everConnected = true;
      state.status = sJson;
      state.events = Array.isArray(eJson && eJson.events) ? eJson.events : [];
      state.activity = Array.isArray(aJson && aJson.activity) ? aJson.activity : [];
      renderAll();
      const now = new Date();
      document.getElementById("last-updated").textContent = `Updated ${{now.toTimeString().slice(0, 8)}}`;
    }} catch (_err) {{
      if (state.everConnected) {{
        document.getElementById("last-updated").textContent = "Reconnecting…";
      }}
    }}
  }}

  // Hydrate initial server-rendered data for instant filtering/search
  try {{
    const seedEl = document.getElementById("keystone-initial-data");
    if (seedEl && seedEl.textContent) {{
      const seed = JSON.parse(seedEl.textContent);
      state.status = seed.status || {{}};
      state.events = Array.isArray(seed.events) ? seed.events : [];
      state.activity = Array.isArray(seed.activity) ? seed.activity : [];
    }}
  }} catch (_e) {{}}

  // Filter pill handlers
  document.querySelectorAll(".filter-btn").forEach(btn => {{
    btn.addEventListener("click", () => {{
      state.filter = btn.getAttribute("data-filter") || "all";
      document.querySelectorAll(".filter-btn").forEach(b => {{
        const active = b === btn;
        b.classList.toggle("active", active);
        b.setAttribute("aria-selected", active ? "true" : "false");
      }});
      renderFeed();
    }});
  }});

  // Search input handlers
  const searchEl = document.getElementById("feed-search");
  const clearEl = document.getElementById("search-clear");
  if (searchEl) {{
    searchEl.addEventListener("input", () => {{
      state.query = searchEl.value;
      clearEl.classList.toggle("visible", Boolean(state.query));
      renderFeed();
    }});
  }}
  if (clearEl) {{
    clearEl.addEventListener("click", () => {{
      state.query = "";
      if (searchEl) {{ searchEl.value = ""; searchEl.focus(); }}
      clearEl.classList.remove("visible");
      renderFeed();
    }});
  }}

  // Live / Pause toggle
  const liveBtn = document.getElementById("live-toggle");
  const liveLbl = document.getElementById("live-label");
  if (liveBtn) {{
    liveBtn.addEventListener("click", () => {{
      state.live = !state.live;
      liveBtn.classList.toggle("is-paused", !state.live);
      liveBtn.setAttribute("aria-pressed", state.live ? "true" : "false");
      if (liveLbl) liveLbl.innerHTML = state.live ? "Live &middot; 3s" : "Paused";
      if (state.live) pollOnce();
    }});
  }}

  state.timer = window.setInterval(pollOnce, 3000);
}})();
</script>
</body>
</html>"""


def create_status_app(
    status_provider: Callable[[], dict[str, Any]],
    events_provider: Callable[[], list[dict[str, Any]]],
    activity_provider: Callable[[], list[dict[str, Any]]] | None = None,
) -> web.Application:
    app = web.Application()

    def _get_activity() -> list[dict[str, Any]]:
        if activity_provider is not None:
            return activity_provider()
        return events_provider()

    async def index(_request: web.Request) -> web.Response:
        activity = activity_provider() if activity_provider is not None else None
        return web.Response(
            text=_render_dashboard(status_provider(), events_provider(), activity),
            content_type="text/html",
        )

    async def api_status(_request: web.Request) -> web.Response:
        return web.json_response(status_provider())

    async def api_events(_request: web.Request) -> web.Response:
        return web.json_response({"events": events_provider()})

    async def api_activity(_request: web.Request) -> web.Response:
        return web.json_response({"activity": _get_activity()})

    async def healthz(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    app.router.add_get("/", index)
    app.router.add_get("/api/status", api_status)
    app.router.add_get("/api/events", api_events)
    app.router.add_get("/api/activity", api_activity)
    app.router.add_get("/healthz", healthz)
    return app

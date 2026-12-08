#!/usr/bin/env python3
"""Read-only ONVIF profile and finite FFprobe verification for a paired RTSP source."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import re
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import aiohttp

SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"
if SOURCE_ROOT.is_dir():
    sys.path.insert(0, str(SOURCE_ROOT))

from keystone import onvif_substream  # noqa: E402
from keystone.aiport_profile_probe import probe_rtsp_profile, resolve_ffprobe  # noqa: E402
from keystone.onvif_substream import OnvifProfileStream, discover_onvif_profiles  # noqa: E402

_SOAP_ACTION_RE = re.compile(
    r"<(?:[\w.-]+:)?(GetServices|GetCapabilities|GetProfiles|GetStreamUri)\b"
)


def _action_name(body: str) -> str:
    match = _SOAP_ACTION_RE.search(body)
    return match.group(1) if match else "Other"


def discovery_status(
    profiles: list[OnvifProfileStream], soap_calls: list[dict[str, Any]]
) -> str:
    if profiles:
        return "profiles_found"
    statuses = [call.get("httpStatus") for call in soap_calls]
    if any(status in (401, 403) for status in statuses):
        return "authentication_rejected"
    if 200 in statuses:
        return "onvif_reached_no_verified_source"
    if soap_calls:
        return "onvif_request_failed"
    return "no_onvif_response"


def profile_report(
    option: OnvifProfileStream, observed: dict[str, Any] | None
) -> dict[str, Any]:
    profile = option.profile
    return {
        "name": profile.name or profile.token,
        "profileToken": profile.token,
        "sourceToken": profile.source_token or None,
        "pairedUriMatch": option.matches_paired_stream,
        "declared": {
            "encoding": profile.encoding,
            "width": profile.width,
            "height": profile.height,
            "fps": profile.fps or None,
            "bitrateKbps": profile.bitrate_kbps or None,
            "audio": profile.has_audio,
        },
        "observed": observed,
    }


def _credentialed_locator() -> str:
    locator = getpass.getpass(
        "Paired RTSP URI (hidden; it may contain a stream token or credentials): "
    ).strip()
    parsed = urlsplit(locator)
    if parsed.scheme.lower() not in ("rtsp", "rtsps") or not parsed.hostname:
        raise ValueError("A valid rtsp:// or rtsps:// locator is required")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("The RTSP locator has an invalid port") from exc
    if parsed.username is not None:
        return locator

    username = getpass.getpass("ONVIF/RTSP username (blank for anonymous): ").strip()
    if not username:
        return locator
    password = getpass.getpass("ONVIF/RTSP password: ")
    userinfo = f"{quote(username, safe='')}:{quote(password, safe='')}@"
    return urlunsplit(
        (parsed.scheme, userinfo + parsed.netloc, parsed.path, parsed.query, parsed.fragment)
    )


async def _verify(locator: str, label: str) -> dict[str, Any]:
    soap_calls: list[dict[str, Any]] = []
    original_post_soap = onvif_substream._post_soap
    device_url: str | None = None

    async def trace_post_soap(session: Any, url: str, body: str, **kwargs: Any) -> Any:
        nonlocal device_url
        action = _action_name(body)
        try:
            result = await original_post_soap(session, url, body, **kwargs)
        except Exception as exc:
            soap_calls.append({"action": action, "error": type(exc).__name__})
            raise
        soap_calls.append({"action": action, "httpStatus": result[0]})
        if action == "GetServices" and result[0] == 200:
            device_url = url
        return result

    onvif_substream._post_soap = trace_post_soap
    discovery_timed_out = False
    try:
        async with asyncio.timeout(60):
            profiles = await discover_onvif_profiles(locator)
    except TimeoutError:
        profiles = []
        discovery_timed_out = True
    finally:
        onvif_substream._post_soap = original_post_soap

    if device_url and not any(call["action"] == "GetCapabilities" for call in soap_calls):
        parsed = urlsplit(locator)
        try:
            async with aiohttp.ClientSession() as session:
                async with asyncio.timeout(8):
                    status, response, _ = await onvif_substream._authenticated_soap(
                        session,
                        device_url,
                        '<GetCapabilities xmlns="http://www.onvif.org/ver10/device/wsdl">'
                        "<Category>Media</Category></GetCapabilities>",
                        device_url=device_url,
                        username=unquote(parsed.username or ""),
                        password=unquote(parsed.password or ""),
                        timeout=2.0,
                        nonce_counts={},
                        wsse_created=None,
                    )
            soap_calls.append(
                {
                    "action": "GetCapabilities",
                    "httpStatus": status,
                    "mediaServiceAvailable": bool(onvif_substream._parse_media_xaddr(response)),
                }
            )
        except Exception as exc:
            soap_calls.append({"action": "GetCapabilities", "error": type(exc).__name__})

    observations: list[dict[str, Any] | None] = [None] * len(profiles)
    ffprobe = resolve_ffprobe(shutil.which("ffmpeg") or "/usr/bin/ffmpeg")
    if ffprobe and profiles:
        semaphore = asyncio.Semaphore(2)

        async def probe(index: int, option: OnvifProfileStream) -> None:
            async with semaphore:
                observations[index] = await probe_rtsp_profile(
                    ffprobe, option.rtsp_url, timeout=5.0
                )

        try:
            async with asyncio.timeout(64):
                await asyncio.gather(
                    *(probe(index, option) for index, option in enumerate(profiles))
                )
        except TimeoutError:
            pass

    if discovery_timed_out:
        result_status = "discovery_timeout"
    else:
        result_status = discovery_status(profiles, soap_calls)
    if profiles and not ffprobe:
        result_status = "profiles_found_ffprobe_unavailable"
    return {
        "label": label,
        "checkedAt": datetime.now(UTC).isoformat(),
        "status": result_status,
        "soapCalls": soap_calls,
        "profiles": [
            profile_report(option, observations[index])
            for index, option in enumerate(profiles)
        ],
        "securityNote": (
            "The current FFprobe helper passes the RTSP locator to a child-process argument. "
            "Run this tool only in an isolated environment where other users cannot inspect "
            "process arguments. The locator and credentials are not printed or included here."
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--label",
        default="",
        help="Non-sensitive camera label such as normal-1440p or ultra-wide",
    )
    args = parser.parse_args()
    try:
        locator = _credentialed_locator()
        result = asyncio.run(_verify(locator, args.label))
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "input_or_runtime_error", "error": type(exc).__name__}))
        return 2

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["profiles"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

"""Loopback-only AIO fixture for browser-to-Analyzer qualification."""

import asyncio
import contextlib
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path

from aiohttp import web
from rtsp_safety_smoke import (
    _FIXTURE_DASHBOARD_PASSWORD,
    _Canary,
    _frame_nals,
    _OnvifFixture,
    _RTSPFixture,
)

import keystone.aiport as aiport_module
from keystone.aiport import AiPortService
from keystone.config import Config
from keystone.web_ui import create_status_app


async def main(state: Path) -> None:
    canary = _Canary()
    fixture = _RTSPFixture(
        "normal", _frame_nals("/usr/bin/ffmpeg", size="640x360"), canary,
        frame_interval=1, primary_frame_interval=1 / 25, playback_duration=300,
    )
    onvif = _OnvifFixture(fixture.port)
    await onvif.start()
    discover = aiport_module.discover_onvif_profiles

    async def local_discovery(url):
        return await discover(url, ports=(onvif.port,))

    aiport_module.discover_onvif_profiles = local_discovery
    config = Config(state_dir=state)
    config.aiport.enabled = True
    config.aiport.substream_discovery = False
    config.ffmpeg_path = "/usr/bin/ffmpeg"
    config.resolve_defaults()
    detector = type("SyntheticDetector", (), {
        "provider": "CPUExecutionProvider", "status": lambda self: {},
        "detect": lambda self, *_args, **_kwargs: asyncio.sleep(0, result=[]),
    })()
    service = AiPortService(config, expected_fingerprint="0" * 64, detector=detector)
    device = "SYNTHETICBROWSERCAMERA"
    runner = None
    try:
        await service._handle_onvif_stream_control(
            {"deviceID": device, "streamUrl": f"{fixture.url}/main", "width": 2560,
             "height": 1440, "fps": 25, "audio": False}, onvif=True,
        )
        if not await service.refresh_onvif_profiles(device, if_missing=True):
            raise RuntimeError("isolated profile discovery failed")
        app = create_status_app(
            lambda: {"app": "Keystone", "version": "fixture", "aiport": service.status()},
            events_provider=list, activity_provider=list, allowed_clients=("127.0.0.1/32",),
            onvif_profile_refresh=service.refresh_onvif_profiles,
            analysis_profile_update=service.start_analysis_profile_update,
            analysis_profile_operation_status=service.get_analysis_profile_operation,
            management_password=_FIXTURE_DASHBOARD_PASSWORD,
        )
        with tempfile.TemporaryDirectory() as cert_dir:
            cert, key = Path(cert_dir) / "cert.pem", Path(cert_dir) / "key.pem"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=localhost", "-keyout", str(key), "-out", str(cert)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
            )
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls)
            await site.start()
            assert site._server is not None
            port = site._server.sockets[0].getsockname()[1]
            (state / "browser-port").write_text(str(port))
            await asyncio.Event().wait()
    finally:
        if runner:
            await runner.cleanup()
        for camera in service._cameras.values():
            await service._stop_camera_pipelines(camera)
        aiport_module.discover_onvif_profiles = discover
        fixture.close()
        await onvif.close()
        canary.close()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main(Path(sys.argv[1])))

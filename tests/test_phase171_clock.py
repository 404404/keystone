"""Phase 17.1 clock regressions."""

import asyncio
from types import SimpleNamespace

from test_aiport_flv_timing import (
    _AUDIO, _AVC_SEQUENCE, _FLV_HEADER, _INTERFRAME, _KEYFRAME, _VIDEO, ffmpeg_launches, make_relay,
)

from keystone import aiport_flv


async def test_recording_anchor_requires_fresh_picture(monkeypatch, ffmpeg_launches):
    now = 100.0
    monkeypatch.setattr(aiport_flv, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    relay = make_relay()
    video = relay.subscribe_local()
    audio = relay.subscribe_local(video=False, audio=True)
    fresh = lambda: getattr(relay, "fresh_video_clocks", relay.current_video_clocks)()
    try:
        async with asyncio.timeout(3):
            proc = await ffmpeg_launches.get()
            proc.stdout.feed_data(_FLV_HEADER)
            proc.tag(_VIDEO, _AVC_SEQUENCE, 0)
            proc.tag(_AUDIO, b"\xaf\x00\x11\x88", 0)
            await audio.read()
            assert fresh() is None
            proc.tag(_VIDEO, _KEYFRAME, 45_200)
            await video.read()
            assert fresh() is not None
            now += 13.39
            proc.tag(_AUDIO, b"\xaf\x01\x01", 58_590)
            await audio.read()
            assert fresh() is None
            proc.tag(_VIDEO, _AVC_SEQUENCE + b"\x00", 58_590)
            await video.read()
            assert fresh() is None
            proc.tag(_VIDEO, _INTERFRAME, 58_600)
            await video.read()
            assert fresh() is not None
    finally:
        await relay.stop()

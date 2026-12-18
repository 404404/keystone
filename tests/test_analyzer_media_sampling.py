"""Exercise the production sampler with real, uniquely numbered encoded pictures."""

import json
import re
import shutil
import subprocess
from fractions import Fraction

import pytest

from keystone.aiport import analyzer_video_filter, build_analyzer_ffmpeg_args
from keystone.aiport_camera_clock import CameraClock

WIDTH, HEIGHT = 192, 96


def run_media(*args, data=None):
    result = subprocess.run(args, input=data, capture_output=True, timeout=120, check=False)
    assert result.returncode == 0, result.stderr.decode(errors="replace")[-3000:]
    return result.stdout


def frame_bytes(number, timestamp_ms):
    values = (number, number ^ 0xffff, timestamp_ms)
    return b"".join(
        bytes(224 if value & (1 << (15 - x // 12)) else 32 for x in range(WIDTH)) * 32
        for value in values
    )


def decode_identity(frame):
    def row_value(y):
        return sum((frame[y * WIDTH + bit * 12 + 6] > 128) << (15 - bit) for bit in range(16))

    number, complement, timestamp = (row_value(y) for y in (16, 48, 80))
    assert number ^ complement == 0xffff
    return number, timestamp


def timestamps(path):
    data = run_media(
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames",
        "-show_entries", "frame=best_effort_timestamp_time", "-of", "json", str(path),
    )
    return [float(frame["best_effort_timestamp_time"]) for frame in json.loads(data)["frames"]]


@pytest.fixture(scope="module")
def media_sources(tmp_path_factory):
    assert shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and FFprobe are required"
    directory = tmp_path_factory.mktemp("sampling-media")
    sources = {}

    def create(codec, rate, irregular=False):
        key = (codec, rate, irregular)
        if key in sources:
            return sources[key]
        path = directory / f"{codec}-{rate.numerator}-{rate.denominator}-{irregular}.mkv"
        count = 50 if irregular else int(8 * rate)
        times = [i * 100 for i in range(count)] if irregular else [
            round(i * 1000 / rate) for i in range(count)
        ]
        if irregular:
            times = [i * 100 if i < 20 else 2000 + (i - 20) * 500 if i < 30
                     else 8500 + (i - 30) * 100 for i in range(count)]
        raw = b"".join(frame_bytes(i, ms) for i, ms in enumerate(times))
        encoder = ["-c:v", "libx264", "-qp", "0", "-threads", "1"] if codec == "h264" else [
            "-c:v", "libx265", "-x265-params", "lossless=1:pools=1:frame-threads=1:log-level=error",
        ]
        timing = [
            "-vf", "settb=1/1000,setpts='if(lt(N,20),N*100,if(lt(N,30),2000+(N-20)*500,8500+(N-30)*100))'",
        ] if irregular else []
        run_media(
            "ffmpeg", "-v", "error", "-nostdin", "-f", "rawvideo", "-pixel_format", "gray",
            "-video_size", f"{WIDTH}x{HEIGHT}", "-framerate", str(rate), "-i", "pipe:0",
            *timing, *encoder, "-pix_fmt", "yuv420p", "-enc_time_base", "1:1000",
            "-fps_mode", "passthrough", str(path), data=raw,
        )
        source_times = timestamps(path)
        assert len(source_times) == count
        assert all(abs(t * 1000 - ms) <= 1 for t, ms in zip(source_times, times, strict=True))
        sources[key] = path, source_times, times
        return sources[key]

    return create


@pytest.mark.parametrize("codec", ["h264", "hevc"])
@pytest.mark.parametrize(("source_rate", "target"), [
    (Fraction(25), 1), (Fraction(25), 2), (Fraction(5), 1), (Fraction(5), 2),
    (Fraction(5), 5), (Fraction(1), 2), (Fraction(1), 5), (Fraction(1, 2), 1),
])
@pytest.mark.parametrize("relative_pts", [False, True])
def test_real_media_sampler(media_sources, tmp_path, codec, source_rate, target, relative_pts):
    source, source_times, markers = media_sources(codec, source_rate)
    check_sampler(source, source_times, markers, tmp_path, target, relative_pts)


@pytest.mark.parametrize("codec", ["h264", "hevc"])
@pytest.mark.parametrize("relative_pts", [False, True])
def test_real_media_sampler_irregular(media_sources, tmp_path, codec, relative_pts):
    source, source_times, markers = media_sources(codec, Fraction(10), irregular=True)
    check_sampler(source, source_times, markers, tmp_path, 2, relative_pts)


def check_sampler(source, source_times, markers, tmp_path, target, relative_pts):
    output = tmp_path / "sampled.nut"
    vf = analyzer_video_filter(target, WIDTH, relative_pts=relative_pts)
    run_media(
        "ffmpeg", "-v", "error", "-nostdin", "-copyts", "-i", str(source), "-vf", vf,
        "-an", "-c:v", "rawvideo", "-threads", "1", "-pix_fmt", "gray",
        "-enc_time_base", "1:1000", "-fps_mode", "passthrough", str(output),
    )
    output_times = timestamps(output)
    raw = run_media(
        "ffmpeg", "-v", "error", "-nostdin", "-i", str(output), "-f", "rawvideo",
        "-pix_fmt", "gray", "-fps_mode", "passthrough", "pipe:1",
    )
    size = WIDTH * HEIGHT
    assert len(raw) == len(output_times) * size
    identities = [decode_identity(raw[i:i + size]) for i in range(0, len(raw), size)]
    ids = [number for number, _ in identities]
    assert ids and ids == sorted(set(ids)), f"repeated or out-of-order source frames: {ids}"
    assert all(0 <= number < len(markers) and stamp == markers[number] for number, stamp in identities)
    assert all(abs(output_times[i] - source_times[number]) <= 0.001
               for i, (number, _) in enumerate(identities)), "output PTS differs from source"
    buckets = {int(round(t * 1000) * target // 1000) for t in source_times}
    observed = {int(round(source_times[number] * 1000) * target // 1000) for number in ids}
    assert observed == buckets, f"missing or extra time buckets: {observed ^ buckets}"
    assert len(ids) == len(buckets)


@pytest.mark.parametrize(("source_rate", "target", "irregular"), [
    (Fraction(5), 2, False), (Fraction(1), 5, False), (Fraction(1, 2), 1, False),
    (Fraction(10), 2, True),
])
def test_real_flv_replay_clock_matches_selected_pictures(media_sources, tmp_path, source_rate, target, irregular):
    from keystone.aiport_flv import MotionVideoBuffer, build_flv_tag

    source, _, _ = media_sources("h264", source_rate, irregular=irregular)
    flv = tmp_path / "source.flv"
    run_media("ffmpeg", "-v", "error", "-nostdin", "-i", str(source), "-c:v", "copy", "-an", "-f", "flv", str(flv))
    data = flv.read_bytes()
    offset = int.from_bytes(data[5:9], "big") + 4
    video = MotionVideoBuffer()
    config = None
    while offset + 15 <= len(data):
        tag = data[offset]
        size = int.from_bytes(data[offset + 1:offset + 4], "big")
        ts = int.from_bytes(data[offset + 4:offset + 7], "big") | (data[offset + 7] << 24)
        payload = data[offset + 11:offset + 11 + size]
        if tag == 9 and len(payload) >= 5:
            if payload[1] == 0:
                config = payload
            elif payload[1] == 1 and config:
                video.append(config, build_flv_tag(9, payload, ts), payload[0] >> 4 == 1, ts, ts)
        offset += 15 + size
    replay = video.replay(0, detect_fps=target)
    assert replay is not None
    args = CameraClock.frame_stats_args(build_analyzer_ffmpeg_args(
        ffmpeg_path="ffmpeg", stream_url="pipe:0", detect_fps=target, analyze_max_width=WIDTH,
    ))
    result = subprocess.run(args, input=data, capture_output=True, timeout=120, check=False)
    assert result.returncode == 0, result.stderr.decode(errors="replace")[-3000:]
    stats = re.findall(rb"keystone_frame (-?\d+) (\d+/\d+)", result.stderr)
    raw = run_media(
        "ffmpeg", "-v", "error", "-f", "image2pipe", "-c:v", "mjpeg", "-i", "pipe:0",
        "-f", "rawvideo", "-pix_fmt", "gray", "-fps_mode", "passthrough", "pipe:1",
        data=result.stdout,
    )
    size = WIDTH * HEIGHT
    assert len(raw) == len(stats) * size and stats
    identities = [decode_identity(raw[i:i + size])[0] for i in range(0, len(raw), size)]
    assert identities == sorted(set(identities))
    source_times = timestamps(flv)
    for index, ((pts, timebase), identity) in enumerate(zip(stats, identities, strict=True)):
        pts_ms = round(int(pts) * Fraction(timebase.decode()) * 1000)
        actual, _ = replay.frame_timing(index, 100_000, source_pts_ms=pts_ms)
        assert abs(actual - round(source_times[identity] * 1000)) <= 2

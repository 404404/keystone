"""Real FFmpeg sampling across the R2.1 supported analysis sizes and rates."""

import re
import subprocess

import pytest

from keystone.aiport import analyzer_video_filter
from keystone.inference_policy import inference_trigger


@pytest.mark.parametrize("size", [(640, 360), (1280, 350), (1280, 720)])
@pytest.mark.parametrize("fps", [1, 2, 3, 5])
def test_real_frames_for_fixed_and_adaptive_policy(size, fps):
    width, height = size
    filters = analyzer_video_filter(fps, width) + ",showinfo"
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-filter_threads", "1",
         "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=5:duration=1.1",
         "-vf", filters, "-an", "-f", "null", "-"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    frames = re.findall(r"pts_time:([0-9.]+).*?s:(\d+)x(\d+)", result.stderr)
    assert frames
    times = [float(t) for t, _, _ in frames]
    assert times == sorted(set(times))
    assert all((int(w), int(h)) == size for _, w, h in frames)
    assert len(times) == len({int(round(t * 1000) * fps // 1000) for t in [0, .2, .4, .6, .8, 1]})
    conditions = dict(scene_transition=False, tracking=False, motion=False, small_motion=False,
                      package=False, idle=False, clock_changed=False, forced=False)
    assert all(inference_trigger(mode="fixed", **conditions) == "fixed" for _ in times)
    assert all(not inference_trigger(mode="adaptive", **conditions) for _ in times)

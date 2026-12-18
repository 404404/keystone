"""Print only non-sensitive effective Basic Events settings from a private copy."""

import json
import logging
from pathlib import Path

from keystone.config import load_config, normalize_mac

logging.disable(logging.CRITICAL)
cfg = load_config("/rehearsal/config.yaml")
ap = cfg.aiport
state = json.loads(Path("/rehearsal/aiport/device-state.json").read_text())
profiles = json.loads(Path("/rehearsal/aiport/analysis_profiles.json").read_text())
defaults = profiles.get("defaults", {})
entries = list(profiles.get("cameras", {}).values())
print(json.dumps({
    "configured_mac_matches_state": not ap.mac or normalize_mac(ap.mac) == state["mac"].upper(),
    "detector": ap.detector_variant,
    "detector_threads": ap.detector_threads,
    "detect_fps": ap.detect_fps,
    "max_width": ap.analyze_max_width,
    "snapshot_max_width": ap.snapshot_max_width,
    "package": ap.package_enabled,
    "package_clip": ap.package_clip_verify,
    "lpr": cfg.lpr.enabled,
    "lpr_native_protect": cfg.lpr.native_protect,
    "faces": cfg.faces.enabled,
    "animal_clip": ap.animal_clip_verify,
    "audio_vad": ap.audio_vad_enabled,
    "audio_alarms": ap.audio_alarms_enabled,
    "motion_crops": getattr(ap, "motion_crops", 0),
    "animal_reid_enabled": getattr(getattr(cfg, "animal_reid", None), "enabled", False) is True,
    "animal_reid_shadow": getattr(getattr(cfg, "animal_reid", None), "shadow", False),
    "fixed_profiles": sum(bool(entry.get("profileToken")) for entry in entries),
    "package_override_enabled": sum(
        entry.get("packageEnabled", defaults.get("packageEnabled")) is True for entry in entries
    ),
    "native_lpr_override": sum(
        entry.get("lprProvider", defaults.get("lprProvider")) == "native" for entry in entries
    ),
    "snapshot_override_nonzero": sum(
        (entry.get("snapshotMaxWidth", defaults.get("snapshotMaxWidth", ap.snapshot_max_width)) or 0) != 0
        for entry in entries
    ),
}, sort_keys=True))

"""Exercise the installed version's state readers on an isolated copy only.

Run with /rehearsal mounted from a private directory and networking disabled.
The checkpoint contains hashes and is private too. No state values are printed.
"""

import hashlib
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

from keystone.aiport import AiPortService
from keystone.control import DeviceStateStore
from keystone.tls import ensure_device_certificate

logging.disable(logging.CRITICAL)
root = Path("/rehearsal")
state = root / "aiport"
checkpoint = root / "checkpoint.json"
phase = sys.argv[1]
if phase not in {"baseline", "upgrade", "rollback"}:
    raise SystemExit("Unknown phase")


def digest(value):
    return hashlib.sha256(value).hexdigest()


def identity():
    store = DeviceStateStore(state)
    cert, key = ensure_device_certificate(state, store.mac, "192.0.2.1")
    return {
        "state": digest(json.dumps(store.state, sort_keys=True).encode()),
        "certificate": digest(cert.read_bytes()),
        "key": digest(key.read_bytes()),
    }


service = AiPortService.__new__(AiPortService)
service._analysis_profile_path = state / "analysis_profiles.json"
service._analysis_defaults = {}
profiles = service._load_analysis_profiles()
service._analysis_profiles = profiles
binding_keys = ("profileToken", "sourceToken", "sourceConfigToken", "detectFps",
                "maxWidth", "snapshotMaxWidth", "packageEnabled", "lprProvider", "name",
                "profileMedia", "profileView")
bindings = {
    camera: {key: entry.get(key) for key in binding_keys}
    for camera, entry in profiles.items()
}
for camera, entry in profiles.items():
    restored = SimpleNamespace()
    # The real preparation routine expects the camera's device identity.
    restored.device_id = camera
    service._prepare_saved_analysis_profile(restored)
    assert restored.analysis_profile_token == entry.get("profileToken")
    if entry.get("profileToken"):
        assert restored.analysis_mode == "profile" and restored.analysis_blocked

current = {"identity": identity(), "bindings": bindings}
assert bindings and any(entry["profileToken"] for entry in bindings.values()), "No fixed profiles"
if phase == "baseline":
    checkpoint.write_text(json.dumps(current, sort_keys=True))
else:
    expected = json.loads(checkpoint.read_text())
    assert current == expected, "Identity or profile binding changed"
    service._write_analysis_profiles(profiles)
    service._analysis_defaults = {}
    assert service._load_analysis_profiles() == profiles, "Profile round-trip changed"
print(json.dumps({"phase": phase, "identity_preserved": True,
                  "fixed_profiles": sum(bool(x["profileToken"]) for x in bindings.values()),
                  "profile_read_write": phase != "baseline"}))

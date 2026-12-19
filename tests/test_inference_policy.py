from keystone.aiport_detector import SmartZone
from keystone.inference_policy import detection_coverage, inference_trigger

FULL = [(0, 0), (1000, 0), (1000, 1000), (0, 1000)]
PART = [(0, 0), (400, 0), (400, 400), (0, 400)]


def test_coverage_preserves_default_empty_and_class_specific_zones():
    assert detection_coverage("person", {"person"}, None, [])["coverage"] == "all"
    assert detection_coverage("person", {"person"}, [], [])["coverage"] == "empty"
    zones = [SmartZone(1, PART, {"person"}), SmartZone(2, FULL, {"vehicle"})]
    assert detection_coverage("person", {"person", "vehicle"}, zones, [])["coverage"] == "partial"
    assert detection_coverage("vehicle", {"person", "vehicle"}, zones, [])["coverage"] == "all"
    assert detection_coverage("animal", {"person", "animal"}, zones, [])["coverage"] == "empty"
    assert detection_coverage("person", set(), None, [])["reason"] == "category_disabled"


def test_coverage_accounts_for_exclusions_without_guessing_union():
    assert detection_coverage("person", {"person"}, None, [SmartZone(1, FULL)])["coverage"] == "empty"
    assert detection_coverage("person", {"person"}, None, [SmartZone(1, PART)])["coverage"] == "unknown"
    assert detection_coverage("person", {"person"}, None, [SmartZone(1, FULL, {"animal"})])["coverage"] == "all"
    assert detection_coverage("person", {"person"}, [SmartZone(1, PART), SmartZone(2, PART)], [])["coverage"] == "unknown"


def test_fixed_schedules_real_admitted_frames_even_during_scene_transition():
    args = dict(scene_transition=True, tracking=False, motion=False, small_motion=False,
                package=False, idle=False, clock_changed=False, forced=False)
    assert inference_trigger(mode="fixed", **args) == "fixed"
    assert inference_trigger(mode="adaptive", **args) == ""
    args.update(scene_transition=False, motion=True)
    assert inference_trigger(mode="adaptive", **args) == "motion"

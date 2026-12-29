"""Only allow non-sensitive test identifiers into the public CI summary."""

from types import SimpleNamespace

from scripts.ci_safe_pytest import Results, safe_nodeid, skip_category


def test_nodeid_removes_parameters_and_rejects_unexpected_paths():
    assert safe_nodeid("tests/test_example.py::test_case[synthetic]") == (
        "tests/test_example.py::test_case"
    )
    assert safe_nodeid("../private/test.py::test_case") == "OTHER_TEST"
    assert safe_nodeid("tests/../private/test.py::test_case") == "OTHER_TEST"
    assert safe_nodeid("tests/test.py::unexpected value") == "OTHER_TEST"


def test_summary_reconciles_deselection_and_phase_errors():
    results = Results()
    first = SimpleNamespace(nodeid="tests/test_example.py::test_first[synthetic]")
    second = SimpleNamespace(nodeid="tests/test_example.py::test_second")
    for item in (first, second):
        results.pytest_itemcollected(item)
    results.pytest_deselected([second])
    for phase, outcome in (("setup", "passed"), ("call", "passed"), ("teardown", "failed")):
        results.pytest_runtest_logreport(SimpleNamespace(nodeid=first.nodeid, when=phase, outcome=outcome))
    summary = results.summary()
    assert summary["collected_before_deselection"] == 2
    assert summary["deselected"] == 1
    assert summary["outcomes"] == {"error": 1}
    assert summary["failures"] == [
        {"test": "tests/test_example.py::test_first", "phase": "teardown", "count": 1}
    ]


def test_skips_report_only_safe_identifiers_and_categories():
    results = Results()
    nodeid = "tests/test_example.py::test_case[synthetic-private-value]"
    reason = ("private-path", 1, "Skipped: ffmpeg unavailable synthetic-private-value")
    results.pytest_runtest_logreport(
        SimpleNamespace(nodeid=nodeid, when="setup", outcome="skipped", skipped=True, longrepr=reason)
    )
    assert results.summary()["skips"] == [
        {"test": "tests/test_example.py::test_case", "phase": "setup", "category": "executable", "count": 1}
    ]
    assert "synthetic-private-value" not in str(results.summary())
    assert skip_category(object()) == "unknown"
    assert skip_category(("path", 1, "Skipped: macOS only")) == "platform"

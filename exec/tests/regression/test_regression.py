"""
Regression tests for PDF remediation: every case under tests/regression/cases
(and DIGTK_REGRESSION_CORPUS, when set) is tagged again from its recorded
model replies and must produce the numbers stored in its case.json.

See tests/regression/README.md for adding a case and re-recording one.
"""
import os

import pytest

from tests.regression import harness

CASES = harness.case_dirs()
LIVE = [c for c in CASES if harness.load(c).get("live")]


@pytest.mark.parametrize("case_dir", CASES, ids=[os.path.basename(c) for c in CASES])
def test_case_still_produces_its_recorded_result(case_dir):
    result = harness.run(harness.load(case_dir))
    assert result["problems"] == [], (
        f"{os.path.basename(case_dir)} changed:\n  " + "\n  ".join(result["problems"])
        + "\nIf the change is intended, re-record: uv run python -m tests.regression update "
        + os.path.basename(case_dir))


@pytest.mark.skipif(not os.environ.get(harness.LIVE_ENV),
                    reason=f"calls the vision model; set {harness.LIVE_ENV}=1 to run")
@pytest.mark.parametrize("case_dir", LIVE, ids=[os.path.basename(c) for c in LIVE])
def test_descriptions_still_hold_up_against_the_model(case_dir):
    problems = harness.live(harness.load(case_dir))
    assert problems == [], "\n  ".join(problems)


def test_there_is_at_least_one_committed_case():
    assert any(os.path.dirname(c) == harness.CASES_DIR for c in CASES)


# --- the harness itself -------------------------------------------------------

def test_compare_reports_exact_and_ranged_mismatches():
    metrics = {"figures": 3, "tables": 1, "untagged_images": 5, "compliant": True}
    expected = {"figures": 4, "tables": 1, "untagged_images": {"max": 4}, "compliant": True,
                "failed_rules": 0}  # not measured (no veraPDF): skipped

    assert harness.compare(metrics, expected) == [
        "figures: 3, expected 4", "untagged_images: 5, expected at most 4"]
    assert harness.compare(metrics, {"figures": {"min": 3, "max": 3}}) == []
    assert harness.compare(metrics, {"figures": {"min": 4}}) == ["figures: 3, expected at least 4"]


def test_out_of_order_names_the_phrase_that_breaks_the_order():
    text = ["Left column ends.", "Right column starts.", "Footer"]

    assert harness.out_of_order(text, ["Left column", "Right column", "Footer"]) is None
    assert harness.out_of_order(text, ["Right column", "Left column"]) == \
        "reading order: 'Left column' is read too early"
    assert harness.out_of_order(text, ["Left column", "Sidebar"]) == "reading order: 'Sidebar' is missing"


def test_record_then_update_keeps_hand_set_ranges(tmp_path):
    import json

    source = harness.load(os.path.join(harness.CASES_DIR, "synthetic-manual"))
    case_dir = harness.record("copy", source["source"], os.path.join(source["dir"], "pages"),
                              {"root": str(tmp_path), "title": source["title"], "order": source["order"]})
    recorded = harness.load(case_dir)
    assert {k: v for k, v in recorded["expected"].items() if k not in ("compliant", "failed_rules")} == \
        {k: v for k, v in source["expected"].items() if k not in ("compliant", "failed_rules")}
    assert recorded["original"] is None and "expected_existing" not in recorded

    stored = json.load(open(os.path.join(case_dir, "case.json")))
    stored["expected"]["figures"] = {"min": 2}
    stored["expected"]["tables"] = 99  # a stale exact number is replaced
    json.dump(stored, open(os.path.join(case_dir, "case.json"), "w"))
    harness.update(case_dir)

    updated = harness.load(case_dir)
    assert updated["expected"]["figures"] == {"min": 2}
    assert updated["expected"]["tables"] == 1
    assert harness.run(updated)["problems"] == []


def test_a_changed_result_is_reported(tmp_path):
    source = harness.load(os.path.join(harness.CASES_DIR, "synthetic-manual"))
    # the same document with its figures step missing
    broken = {**source, "dir": str(tmp_path)}

    problems = harness.run(broken)["problems"]

    assert "figures: 0, expected 3" in problems
    assert any(p.startswith("reading_order:") or p.startswith("structure:") for p in problems)

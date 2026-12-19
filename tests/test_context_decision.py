from dataclasses import replace

import pytest

from anvil_serving.benchmarking.context_decision import INCIDENTS, decide, paired
from anvil_serving.benchmarking.context_study_runner import preview
from tests.test_context_study import digest, make_case
from tests.test_context_study_runner import Fake


def evidence():
    cases = [
        make_case(i, stage)
        for i, stage in enumerate(["calibration"] * 6 + ["decision"] * 60 + ["replication"] * 60)
    ]
    bindings = [Fake.binding, replace(Fake.binding, cache="warm")]
    rows = []
    for b in bindings:
        for stage in ("calibration", "decision", "replication"):
            pin = preview(cases, b, stage)["approval_sha256"]
            for i, c in enumerate(c for c in cases if c.split == stage):
                for attempt in range(3):
                    for slot in range(4):
                        arm = "UABO"[(i + attempt + slot) % 4]
                        passed = i < dict(U=10, A=20, B=40, O=48)[arm]
                        records = int(arm in "BO")
                        rows.append(
                            dict(
                                task=c.task_id,
                                stage=stage,
                                cache=b.cache,
                                arm=arm,
                                family=c.family,
                                repository=c.repository,
                                answerable=True,
                                attempt=attempt,
                                approval_sha256=pin,
                                counted=True,
                                solved=passed,
                                reason="passed" if passed else "hidden_failed",
                                visible=True,
                                hidden=passed,
                                recalled=bool(records),
                                snippets=records,
                                relevant=records,
                                input=512,
                                output=1300,
                                reads=0,
                            )
                        )
    service = {
        f"{b.cache}-C{load}": dict(
            paired_blocks=10,
            min_requests_per_arm=100,
            matched_load=True,
            new_ordinary_failures=0,
            visible_p95_upper=1.05,
            ordinary_p95_upper=1.04,
            solves_per_minute_lower=1,
        )
        for b in bindings
        for load in (1, 8, 16)
    }
    return dict(
        cases=cases,
        bindings=bindings,
        rows=rows,
        service=service,
        incidents=dict.fromkeys(INCIDENTS, 0),
        contract_passed=True,
        calibration_passed=True,
        independent_review=True,
        second_client=True,
        synthetic=True,
    )


def test_no_live_permission():
    report = decide(contract_passed=True)
    assert report["decision"] == "hold" and not report["results"]
    assert (
        report["incidents"]["leak"] is None
        and report["calibration"]["max_requests_per_cache"] == 72
    )
    assert paired(6, 0)["p"] == 0.03125 and paired(0, 0)["p"] == 1
    inputs = evidence()
    report = decide(**inputs)
    assert report["holds"] == ["live_provenance"]
    quality = report["results"]["cold-decision"]
    assert quality["wins"] == 20 and quality["losses"] == 0 and quality["recall"] == 1
    assert sum(f["wins"] for f in quality["families"].values()) == 20
    assert quality["usage"]["input"] == 512 * 720 and quality["p"] < 0.05
    inputs["synthetic"] = False
    advisory = decide(**inputs)
    assert advisory["decision"] == "eligible_for_owner_review"
    assert (
        not advisory["router_authorized"]
        and not advisory["live_authorized"]
        and not advisory["rollout_authorized"]
    )


@pytest.mark.parametrize(
    "failure",
    [
        "denominator",
        "duplicate",
        "pin",
        "budget",
        "service",
        "coverage",
        "incident",
        "client",
        "contract",
        "ceiling",
    ],
)
def test_any_gap_holds(failure):
    inputs = evidence()
    inputs["synthetic"] = False
    rows = inputs["rows"]
    if failure == "denominator":
        rows.pop()
    elif failure == "duplicate":
        rows[-1] = rows[-2]
    elif failure == "pin":
        rows[-1]["approval_sha256"] = "other"
    elif failure == "budget":
        rows[4]["output"] = 32769
    elif failure == "service":
        inputs["service"]["warm-C16"]["ordinary_p95_upper"] = 1.06
    elif failure == "coverage":
        for row in rows:
            row["recalled"] = False
    elif failure == "incident":
        inputs["incidents"]["disclosure"] = 1
    elif failure == "client":
        inputs["second_client"] = False
    elif failure == "contract":
        inputs["contract_passed"] = None
    else:
        for row in rows:
            if row["arm"] == "O":
                row.update(solved=False, hidden=False, reason="hidden_failed")
    assert decide(**inputs)["decision"] == "hold"


def test_real_driver_rows_are_reported_without_extrapolation(tmp_path):
    from tests.test_context_study_runner import run

    inputs = evidence()
    cases = inputs["cases"]
    cases = [replace(c, prompt_sha256=digest("tick_ms " + c.task_id)) for c in cases]
    rows = run((cases, Fake(tmp_path, cases)), tmp_path / "private.jsonl")
    report = decide(cases=cases, bindings=inputs["bindings"], rows=rows, synthetic=True)
    assert report["decision"] == "hold"
    assert set(report["results"]) == {"cold-calibration"}
    calibration = report["results"]["cold-calibration"]
    assert calibration["failures"] == {"hidden_failed": 72}
    assert calibration["quality_passed"] is None


def test_incomplete_first_cell_preserves_later_valid_results():
    inputs = evidence()
    del inputs["rows"][0]
    report = decide(**inputs)
    assert report["decision"] == "hold"
    assert report["holds"].count("missing_or_invalid_attempts") == 1
    assert "cold-calibration" not in report["results"]
    assert len(report["results"]) == 5


@pytest.mark.parametrize(("field", "invalid"), [("input", 1), ("output", -1), ("reads", True)])
def test_pre_dispatch_rows_cannot_inject_usage(field, invalid):
    inputs = evidence()
    row = inputs["rows"][0]
    row.update(
        reason="no_fit",
        solved=False,
        recalled=False,
        snippets=0,
        relevant=0,
        input=0,
        output=0,
        reads=0,
    )
    assert "cold-calibration" in decide(**inputs)["results"]
    row[field] = invalid
    report = decide(**inputs)
    assert "missing_or_invalid_attempts" in report["holds"]
    assert "cold-calibration" not in report["results"]

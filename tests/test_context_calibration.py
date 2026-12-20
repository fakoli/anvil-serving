"""Synthetic blinded metadata only. No endpoint, scorer or case data."""

import time
from collections import Counter
from copy import deepcopy

import pytest

from anvil_serving.benchmarking.context_decision import INCIDENTS, review_calibration
from anvil_serving.benchmarking.context_study_runner import calibration_preview
from anvil_serving.context.export import ContextError, canonical, digest


def pin(value):
    return digest(canonical(value))


MEASURED = {
    k: pin(k) for k in ("model", "runtime", "route", "template", "tokenizer", "counter", "sampling")
}


def turn(reads=0):
    return dict(
        body_sha256=pin(reads),
        sent_sha256=pin(reads),
        binding_sha256=pin(MEASURED),
        prompt=100,
        native_prompt=100,
        completion=50,
        cap=500,
        reasoning=20,
        arguments=10 if not reads else 0,
        reads=reads,
    )


def records(experiment="calibration"):
    plan = calibration_preview(experiment)
    size = plan["tasks"]
    now = int(time.time()) - 100
    tasks = [
        dict(
            task_sha256=pin([experiment, i]),
            answerable=True,
            family=("edit", "debug", "tool")[i % 3],
        )
        for i in range(size)
    ]
    scope = dict(protocol_sha256=plan["protocol_sha256"], tasks=tasks)
    scope["binding_sha256"] = pin(MEASURED)
    for key in ("inventory", "provider", "controls", "ordinary_tools", "source_grant"):
        scope[key + "_sha256"] = pin(key)
    evidence = dict(
        checked_at=now,
        valid_until=now + 200,
        scope=scope,
        window=dict(
            grant_sha256=pin("grant"), scope_sha256=pin(scope), opens=now - 60, expires=now + 3600
        ),
        identity=dict(
            measured=MEASURED.copy(),
            ingress="isolated-local",
            redirects=0,
            restoration_plan_sha256=pin("restore"),
        ),
        grader=dict(
            isolation="external-black-box",
            review_sha256=pin("review"),
            correct_passed=size,
            visible_fault_rejected=size,
            wrong_effect_rejected=size // 3,
        ),
        load=dict(
            trace_sha256=pin("monitor"),
            unrelated_requests=0,
            unmonitored_ms=0,
            pressure_events=0,
            isolation_failures=0,
            **dict.fromkeys(INCIDENTS, 0),
        ),
        caches={
            c: dict(
                device_reused_tokens=0, host_reused_tokens=int(c == "warm"), trace_sha256=pin(c)
            )
            for c in plan["cache_states"]
        },
        probe=[turn(), turn(1)],
        forecast=dict(
            basis_sha256=pin("measurements"),
            wall_seconds=600,
            storage_bytes=30_000,
            memory_bytes=150,
        ),
        memory_bytes=200,
        storage_bytes=40_000,
    )
    rows = []
    for index, cell in enumerate(plan["schedule"]):
        arm, slot = cell["arm"], cell["slot"]
        packed = arm in "BO"
        passed = arm != "U" and (arm != "A" or slot > 0)
        rows.append(
            dict(
                **cell,
                task_sha256=tasks[slot]["task_sha256"],
                scope_sha256=pin(scope),
                grant_sha256=pin("grant"),
                ordinary=arm != "U",
                indexed=arm == "I",
                start_ms=now * 1000 + index * 100,
                wall_ms=100,
                load=deepcopy(evidence["load"]),
                cache_trace=deepcopy(evidence["caches"][cell["cache"]]),
                evidence_bytes=100,
                peak_memory_bytes=120,
                before=packed,
                after=arm != "U",
                visible=True,
                hidden=passed,
                reason="passed" if passed else "hidden_failed",
                turns=[turn()] if arm == "U" else [turn(), turn(1)],
            )
        )
    return evidence, rows


def review(evidence, rows=None, experiment="calibration"):
    # Re-seal deliberately inconsistent synthetic packets to test semantic checks independently.
    return review_calibration(
        experiment,
        evidence,
        reviewed_preflight_sha256=pin(evidence),
        rows=rows,
        reviewed_results_sha256=pin([pin(evidence), rows]),
    )


def test_separate_fixed_preregistration_and_exploratory_projection():
    primary = calibration_preview("calibration")
    exploratory = calibration_preview("development")
    assert primary["arms"] == list("UABO") and primary["indexed_tools"] == []
    assert primary["total"] == dict(
        attempts=144, input_tokens=2359296, output_tokens=4718592, seconds=86400, reads=864
    )
    assert primary["max_tool_reads"] == 648 and primary["per_cache"]["attempts"] == 72
    assert primary["later_stages"]["decision"]["output_tokens"] == 47_185_920
    assert exploratory["proposed"] and exploratory["total"]["attempts"] == 216
    assert exploratory["initial_pack"] == {} and exploratory["indexed_tools"] == ["I"]
    assert exploratory["total"]["reads"] == 1296
    assert set(exploratory["clients"]) == {"chat-harness", "pi-lab"}
    for plan in (primary, exploratory):
        assert not plan["paid_api_allowed"]
        schedule = plan["schedule"]
        assert len({canonical(cell) for cell in schedule}) == len(schedule)
        assert Counter((c["client"], c["cache"], c["arm"]) for c in schedule) == {
            (client, cache, arm): plan["tasks"] * 3
            for client in plan["clients"]
            for cache in ("cold", "warm")
            for arm in plan["arms"]
        }
    with pytest.raises(ContextError):
        calibration_preview("decision")


def test_missing_evidence_idle_snapshot_and_single_count_never_imply_readiness():
    report = review_calibration(
        "calibration",
        dict(
            load=dict(active=0),
            probe=[turn()],
            storage_bytes=100000,
            identity=dict(healthy=True),
            authorized=True,
            independent_review=True,
        ),
    )
    assert report["status"] == "hold" and report["results"] is None
    assert set(report["holds"]) >= {
        "independent_preflight",
        "owner_window",
        "direct_local_identity",
        "continuous_load",
        "cold_isolation",
        "warm_isolation",
        "capacity_forecast",
        "independent_grader",
        "multi_turn_counter",
        "frozen_scope",
    }
    assert report["measured_calls"] is None and report["review_requests_sent"] == 0


def test_review_pins_are_independent_and_scope_specific():
    evidence, rows = records()
    approved = pin(evidence)
    assert review_calibration("calibration", evidence)["status"] == "hold"
    assert review(evidence)["status"] == "preflight_for_review"
    assert (
        review_calibration("calibration", evidence, reviewed_preflight_sha256=approved, rows=rows)[
            "status"
        ]
        == "hold"
    )
    assert review(evidence, rows, "development")["status"] == "hold"
    evidence["forecast"]["storage_bytes"] += 1
    assert (
        review_calibration("calibration", evidence, reviewed_preflight_sha256=approved)["status"]
        == "hold"
    )


@pytest.mark.parametrize("experiment", ["calibration", "development"])
def test_complete_review_is_descriptive_only(experiment):
    evidence, rows = records(experiment)
    report = review(evidence, rows, experiment)
    assert report["status"] == "results_for_review" and report["holds"] == []
    assert (
        report["decision"] == "hold"
        and not report["live_authorized"]
        and not report["router_authorized"]
    )
    results = report["results"]
    assert report["measured_calls"] == sum(len(row["turns"]) for row in rows)
    assert results["totals"]["input_tokens"] == report["measured_calls"] * 100
    assert results["totals"]["output_tokens"] == report["measured_calls"] * 50
    assert results["totals"]["wall_ms"] == len(rows) * 100
    assert results["cells"]["chat-harness-cold-A"]["recall"] == dict(before=0.0, after=1.0)
    if experiment == "calibration":
        assert set(results["cells"]) == {
            f"chat-harness-{cache}-{arm}" for cache in ("cold", "warm") for arm in "UABO"
        }
        assert results["cells"]["chat-harness-cold-U"]["cost_per_majority_solve"]["wall_ms"] is None
        assert results["one_set_linear_estimate"]["wall_ms"] == 144000
        assert "exploratory_net_solves" not in results
    else:
        assert len(results["cells"]) == 8
        assert set(results["exploratory_net_solves"].values()) == {1}
        assert "one_set_linear_estimate" not in results
        assert results["cells"]["pi-lab-warm-I"]["majority_solves"] == 9


@pytest.mark.parametrize(
    ("field", "key", "bad"),
    [
        ("grader", "isolation", "same-interpreter"),
        ("grader", "wrong_effect_rejected", 1),
        ("identity", "measured", dict(MEASURED, model=pin("other"))),
        ("identity", "redirects", False),
        ("load", "unrelated_requests", 1),
        ("load", "unmonitored_ms", 1),
        ("window", "scope_sha256", pin("other")),
        ("window", "opens", True),
        ("window", "expires", 0),
        ("forecast", "wall_seconds", 4000),
        ("forecast", "memory_bytes", 201),
        ("forecast", "storage_bytes", 40001),
    ],
)
def test_preflight_stops(field, key, bad):
    evidence, _ = records()
    evidence[field][key] = bad
    assert review(evidence)["status"] == "hold"


def test_preflight_rejects_future_sample_and_expired_window():
    evidence, _ = records()
    evidence["checked_at"] = int(time.time()) + 60
    assert review(evidence)["status"] == "hold"
    evidence["checked_at"] -= 5000
    evidence["window"].update(
        opens=evidence["checked_at"] - 1, expires=evidence["checked_at"] + 1000
    )
    assert review(evidence)["status"] == "hold"


def test_expired_pressure_sample_cannot_open_a_new_run():
    evidence, _ = records()
    evidence["valid_until"] = int(time.time()) - 1
    assert "stale_preflight" in review(evidence)["holds"]


def test_late_start_with_insufficient_forecast_time_holds_even_after_completion():
    evidence, rows = records()
    evidence["forecast"]["wall_seconds"] = 3599
    for row in rows:
        row["start_ms"] += 2000
    assert review(evidence, rows)["status"] == "hold"


def test_missing_family_or_repeated_tasks_cannot_be_approved():
    evidence, _ = records()
    scope = evidence["scope"]
    scope["tasks"][0]["family"] = "debug"
    evidence["window"]["scope_sha256"] = pin(scope)
    assert "frozen_scope" in review(evidence)["holds"]
    scope["tasks"][0] = scope["tasks"][3]
    evidence["window"]["scope_sha256"] = pin(scope)
    assert "frozen_scope" in review(evidence)["holds"]


@pytest.mark.parametrize(
    ("target", "mutation"),
    [
        ("row", dict(task_sha256=pin("other"))),
        ("row", dict(grant_sha256=pin("wrong"))),
        ("row", dict(slot=False)),
        ("row", dict(ordinary=False)),
        ("row", dict(indexed=True)),
        ("row", dict(reason="selection_error")),
        ("row", dict(wall_ms=600001)),
        ("row", dict(hidden=True)),
        ("row", dict(evidence_bytes=False)),
        ("row", dict(evidence_bytes=40000)),
        ("cache_trace", dict(host_reused_tokens=1)),
        ("load", dict(pressure_events=1)),
        ("load", dict(leak=1)),
        ("load", dict(isolation_failures=1)),
        ("turn", dict(native_prompt=101)),
        ("turn", dict(cap=32768)),
        ("turn", dict(arguments=31)),
        ("turn", dict(reads=True)),
        ("turn", dict(sent_sha256=pin("different"))),
        ("turn", dict(native_prompt=16300, prompt=16300)),
        ("turn", dict(binding_sha256=pin("different"))),
    ],
)
def test_invalid_receipts_block_the_whole_report(target, mutation):
    evidence, rows = records()
    row = rows[1]
    assert row["arm"] == "A" and row["cache"] == "cold"
    {"row": row, "turn": row["turns"][1], **row}[target].update(mutation)
    report = review(evidence, rows)
    assert report["status"] == "hold" and report["results"] is None


def test_incomplete_replayed_or_future_attempts_hold():
    evidence, rows = records()
    assert review(evidence, rows[:-1])["status"] == "hold"
    assert review(evidence, rows[:1] + rows[:-1])["status"] == "hold"
    del rows[1]["turns"][1]["completion"]
    assert review(evidence, rows)["status"] == "hold"
    evidence, rows = records()
    rows[-1]["start_ms"] = (int(time.time()) + 60) * 1000
    assert review(evidence, rows)["status"] == "hold"


def test_invalid_counter_or_cache_probe_cannot_establish_readiness():
    evidence, _ = records()
    evidence["probe"][1]["native_prompt"] = 200
    evidence["caches"]["warm"]["host_reused_tokens"] = 0
    evidence["caches"]["cold"]["device_reused_tokens"] = 5
    assert set(review(evidence)["holds"]) == {
        "multi_turn_counter",
        "cold_isolation",
        "warm_isolation",
    }


def test_failed_selections_and_missing_packs_remain_in_denominators():
    evidence, rows = records()
    rows[1].update(reason="selection_error", visible=False, hidden=False)
    rows[2].update(reason="missing", before=False, after=False, turns=[], visible=None, hidden=None)
    cells = review(evidence, rows)["results"]["cells"]
    assert cells["chat-harness-cold-A"]["selection_errors"] == 1
    assert cells["chat-harness-cold-B"]["attempts"] == 18
    assert cells["chat-harness-cold-B"]["failures"] == {"missing": 1}


def test_zero_pins_hold_even_when_resealed():
    evidence, rows = records()
    zero = "0" * 64
    evidence["scope"]["provider_sha256"] = zero
    evidence["window"].update(grant_sha256=zero, scope_sha256=pin(evidence["scope"]))
    evidence["grader"]["review_sha256"] = zero
    evidence["identity"]["restoration_plan_sha256"] = zero
    evidence["forecast"]["basis_sha256"] = zero
    evidence["load"]["trace_sha256"] = zero
    evidence["caches"]["cold"]["trace_sha256"] = zero
    assert set(review(evidence)["holds"]) == {
        "frozen_scope",
        "owner_window",
        "independent_grader",
        "direct_local_identity",
        "capacity_forecast",
        "continuous_load",
        "cold_isolation",
    }
    evidence, rows = records()
    rows[0]["turns"][0].update(body_sha256=zero, sent_sha256=zero)
    assert review(evidence, rows)["status"] == "hold"


def test_zero_read_continuations_still_charge_every_call():
    evidence, rows = records()
    rows[0]["turns"] = [turn() for _ in range(8)]
    rows[1]["turns"].append(turn())
    report = review(evidence, rows)
    assert report["status"] == "results_for_review"
    assert report["measured_calls"] == sum(len(r["turns"]) for r in rows)
    rows[0]["turns"][-1]["reads"] = 1
    assert review(evidence, rows)["status"] == "hold"
    rows[0]["turns"][-1].update(reads=0, prompt=15685, native_prompt=15685)
    assert review(evidence, rows)["status"] == "hold"
    evidence, rows = records("development")
    indexed = next(r for r in rows if r["client"] == "pi-lab" and r["arm"] == "I")
    indexed["turns"].append(turn())
    assert review(evidence, rows, "development")["status"] == "results_for_review"


@pytest.mark.parametrize("reason", ["missing", "input_limit", "no_fit"])
def test_warm_no_call_failure_keeps_denominator_without_claiming_reuse(reason):
    evidence, rows = records()
    row = next(r for r in rows if r["cache"] == "warm" and r["arm"] == "B")
    row.update(reason=reason, before=False, after=False, turns=[], visible=None, hidden=None)
    assert review(evidence, rows)["status"] == "hold"
    row["cache_trace"]["host_reused_tokens"] = 0
    report = review(evidence, rows)
    assert report["status"] == "results_for_review"
    cell = report["results"]["cells"]["chat-harness-warm-B"]
    assert cell["attempts"] == 18 and cell["failures"] == {reason: 1}
    assert cell["cache_observations"] == 17 and cell["reused_tokens"] == 17
    row["load"]["isolation_failures"] = 1
    assert review(evidence, rows)["status"] == "hold"


def test_no_call_requires_a_trace_and_denial_stops_even_with_a_clean_trace():
    evidence, rows = records()
    row = rows[2]
    row.update(reason="denied", before=False, after=False, turns=[], visible=None, hidden=None)
    assert review(evidence, rows)["status"] == "hold"
    row["reason"] = "missing"
    row["cache_trace"]["trace_sha256"] = "0" * 64
    assert review(evidence, rows)["status"] == "hold"
    del row["cache_trace"]
    assert review(evidence, rows)["status"] == "hold"


def test_reuse_is_bounded_by_actual_prompt_tokens_across_both_tiers():
    evidence, rows = records()
    row = next(r for r in rows if r["cache"] == "warm" and r["arm"] == "U")
    row["cache_trace"]["device_reused_tokens"] = 99
    assert review(evidence, rows)["status"] == "results_for_review"
    row["cache_trace"]["device_reused_tokens"] = 100
    assert review(evidence, rows)["status"] == "hold"


def test_all_missing_packs_have_unknown_cache_reuse_and_no_time_projection():
    evidence, rows = records()
    missing = [row for row in rows if row["cache"] == "warm" and row["arm"] == "O"]
    for row in missing:
        row.update(reason="missing", before=False, after=False, turns=[], visible=None, hidden=None)
        row["cache_trace"]["host_reused_tokens"] = 0
    report = review(evidence, rows)
    assert report["status"] == "results_for_review"
    cell = report["results"]["cells"]["chat-harness-warm-O"]
    assert cell["attempts"] == 18 and cell["failures"] == {"missing": 18}
    assert cell["cache_observations"] == 0 and cell["reused_tokens"] is None
    assert "one_set_linear_estimate" not in report["results"]
    missing[0]["grant_sha256"] = pin("changed")
    assert review(evidence, rows)["status"] == "hold"


def test_inclusive_attempt_limits_and_no_hidden_extra_read():
    evidence, rows = records()
    # Make room for one 600-second attempt, keeping every timestamp historical.
    evidence["checked_at"] -= 600
    evidence["window"]["opens"] -= 600
    rows[0]["start_ms"] -= 600000
    rows[1]["start_ms"] -= 600000
    rows[1]["wall_ms"] = 600000
    first, last = rows[1]["turns"]
    first.update(cap=32768, completion=50)
    last.update(prompt=16284, native_prompt=16284, cap=32718, completion=32718, reads=6)
    assert review(evidence, rows)["status"] == "results_for_review"
    rows[1]["wall_ms"] += 1
    assert review(evidence, rows)["status"] == "hold"
    rows[1]["wall_ms"] -= 1
    last.update(reads=7)
    assert review(evidence, rows)["status"] == "hold"
    last.update(reads=6, cap=32719)
    assert review(evidence, rows)["status"] == "hold"

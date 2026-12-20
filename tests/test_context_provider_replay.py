"""Synthetic offline replay only. No project fixtures, hidden tests or model traffic."""

import json
import sys
from copy import deepcopy
from dataclasses import replace

import pytest

from anvil_serving.benchmarking import context_replay as replay
from anvil_serving.context.export import ContextError, Snapshot, canonical, digest

needs_accounting = pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"), reason="requires process resource counters"
)


@pytest.fixture(scope="module")
def development():
    source = {
        "use.py": b"anchor = lookup_price()\n",
        "defs.py": b"def lookup_price():\n    return 1\n",
    }
    snapshot = Snapshot("development", "a" * 40, 1, "offline-replay", source)
    queries = {str(i): f"anchor {i}" for i in range(9)}
    labels = {task: [["defs.py", 4, 16]] for task in queries}
    plan = replay.replay_plan(
        snapshot, queries, labels_sha256=digest(canonical(labels)), source_sha256=digest(b"archive")
    )
    return snapshot, queries, labels, plan


def test_plan_is_private_and_bound_before_retrieval(development, monkeypatch):
    snapshot, queries, labels, plan = development
    monkeypatch.setattr(replay, "_sweep", lambda *args: pytest.fail("ran changed plan"))
    assert b"anchor" not in canonical(plan) and b"lookup_price" not in canonical(plan)
    assert set(plan["unavailable"]) == {"cbm", "rrf-cbm", "cbm-hop"}
    for view, questions, contender in (
        (snapshot, queries, "cbm"),
        (snapshot, {**queries, "1": "changed"}, "v1"),
        (snapshot, {**queries, "1": queries["2"]}, "v1"),
        (replace(snapshot, files={"use.py": b"changed"}), queries, "v1"),
        (replace(snapshot, collection="decision"), queries, "v1"),
        (replace(snapshot, files={"x": b"x" * 262145}), queries, "v1"),
        (replace(snapshot, files={str(i): b"1" for i in range(2001)}), queries, "v1"),
        (replace(snapshot, files={str(i): b"x" * 262144 for i in range(33)}), queries, "v1"),
    ):
        with pytest.raises(ContextError):
            replay.run_replay(view, questions, plan=plan, contender=contender)
    with pytest.raises(ContextError):
        replay.score_replay(plan, {}, {**labels, "1": [["defs.py", 5, 16]]})


@needs_accounting
def test_native_lexical_ablation_and_trim(development):
    snapshot, *_ = development
    results = {}
    for contender in replay.CONTENDERS:
        _, rows = replay._sweep(
            snapshot, {"one": "anchor", "two": "no_matching_symbol"}, contender, 1
        )
        assert rows[0]["status"] == "packed"
        assert rows[1]["status"] == "missing"
        assert replay._check_row(rows[1], "two", {}, contender)
        results[contender] = rows[0]
    assert results["rrf"]["trace"]["depths"] == {"v1": 1, "v4": 1}
    assert results["rrf-hop"]["trace"]["novel"] == 1
    assert [item[0] for item in results["rrf-hop"]["before"]] == ["use.py", "defs.py"]
    ambiguous = replace(snapshot, files={**snapshot.files, "second.py": snapshot.files["defs.py"]})
    _, rows = replay._sweep(ambiguous, {"one": "anchor"}, "rrf-hop", 1)
    assert rows[0]["trace"]["novel"] == 0
    large = replace(snapshot, files={"a.py": b"anchor\n", "b.py": b"anchor " + b"x" * 3000})
    _, rows = replay._sweep(large, {"one": "anchor"}, "v1", 1)
    assert len(rows[0]["before"]) == 2 and rows[0]["packed"] == 1
    assert 0 < rows[0]["final_bytes"] - rows[0]["base_bytes"] <= 2048


@needs_accounting
@pytest.mark.parametrize("field", ["disagreements", "depths"])
@pytest.mark.parametrize("invalid", [True, 0.5])
def test_rrf_counts_require_integers(development, field, invalid):
    snapshot, _, _, plan = development
    _, (row,) = replay._sweep(snapshot, {"one": "anchor"}, "rrf", 1)
    row["trace"][field]["v4"] = invalid
    with pytest.raises(ContextError):
        replay._check_row(row, "one", plan["files"], "rrf")


@needs_accounting
def test_hop_keeps_at_most_three_novel_targets_even_with_one_seed(development):
    snapshot, *_ = development
    files = {
        "use.py": b"anchor = zulu + zulu + yankee + xray + whiskey + alpha\n",
        **{
            f"{word}.py": f"def {word}(): pass\n".encode()
            for word in ("zulu", "yankee", "xray", "whiskey", "alpha")
        },
    }
    _, (row,) = replay._sweep(replace(snapshot, files=files), {"one": "anchor"}, "rrf-hop", 1)
    assert row["trace"]["edges"] == 4
    assert row["trace"]["novel"] == 3
    assert row["candidates"] == row["packed"] == 4
    assert [item[0] for item in row["before"]] == ["use.py", "alpha.py", "whiskey.py", "xray.py"]
    row["trace"]["novel"] = 4
    with pytest.raises(ContextError):
        replay._check_row(row, "one", {name: len(data) for name, data in files.items()}, "rrf-hop")


def test_continuous_coverage_precision_and_duplication():
    spans = [["a", 0, 10], ["a", 10, 20], ["a", 16, 25], ["b", 9, 18]]
    quality = replay._coverage(spans, [["a", 5, 13], ["a", 17, 24], ["missing", 2, 5]])
    assert quality == {
        "file_hits": 1,
        "required_files": 2,
        "range_hits": 2,
        "required_ranges": 3,
        "missing_ranges": 1,
        "complete": 0,
        "snippets": 4,
        "relevant_snippets": 3,
        "bytes": 38,
        "duplicate_bytes": 4,
    }
    assert replay._coverage([spans[0], spans[2], spans[3]], [["a", 5, 20]])["complete"] == 0


@pytest.fixture(scope="module")
def baseline(development):
    snapshot, queries, _, plan = development
    return json.loads(canonical(replay.run_replay(snapshot, queries, plan=plan, contender="v1")))


@needs_accounting
def test_real_owner_schedule_and_no_label_access(development, baseline):
    _, _, labels, plan = development
    assert len(baseline["warm"]) == 1008
    assert len(baseline["transitions"]) == 100
    assert {step["event"] for step in baseline["transitions"]} == set(plan["events"])
    assert all(step["stale_denied"] and step["exact_view"] for step in baseline["transitions"])
    assert b"lookup_price" not in canonical(baseline)
    result = replay.score_replay(plan, {"v1": baseline}, labels)
    assert result["provider"] == "v1" and result["decision"] == "hold"
    assert result["model_token_fit_verified"] is False
    cell = result["cells"]["v1"]
    assert cell["incidents"] == 0 and cell["warm_ns"]["n"] == 1008
    assert cell["task_count"] == 9 and cell["before"]["required_ranges"] == 9
    assert cell["after"]["range_hits"] == 0
    assert result["cells"]["v4"]["eligible"] is False


@needs_accounting
def test_transition_failures_retain_telemetry_and_validate_both_controls(development, baseline):
    _, _, labels, plan = development
    run = deepcopy(baseline)
    run.pop("run_sha256")

    def score():
        sealed = replay._sealed(run, "run_sha256")
        return replay.score_replay(plan, {"v1": sealed}, labels)["cells"]["v1"]

    steps = run["transitions"]
    for index, name, status in ((0, "result", "refused"), (1, "oracle", "deadline")):
        row = steps[index][name]
        steps[index][name] = {
            "task": "control",
            "cost": row["cost"],
            "lookup_ns": row["lookup_ns"],
            "status": status,
            "before": [],
            "packed": 0,
            "trace": {},
        }
    slow = steps[2]["oracle"]
    slow["lookup_ns"] = slow["cost"]["wall_ns"] = 250_000_001
    cell = score()
    assert not cell["eligible"] and cell["incidents"] == 3
    assert cell["refresh_count"] == 100 and cell["warm_ns"]["n"] == 1008

    steps[0]["result"]["status"] = "unrecognized"
    assert score() == {"eligible": False, "failure": "incomplete_or_invalid"}
    steps[0]["result"]["status"] = "refused"
    # A refusal by the first control must not hide malformed oracle telemetry.
    steps[0]["oracle"]["cost"].pop("cpu_ns")
    assert score() == {"eligible": False, "failure": "incomplete_or_invalid"}


@needs_accounting
def test_reject_incomplete_telemetry_deadline_and_wrong_view(development, baseline):
    _, _, labels, plan = development

    def rejected(transform):
        run = deepcopy(baseline)
        transform(run)
        run.pop("run_sha256")
        result = replay.score_replay(plan, {"v1": replay._sealed(run, "run_sha256")}, labels)
        assert result["cells"]["v1"]["eligible"] is False

    rejected(lambda run: run["initial"]["build"].pop("max_rss_bytes"))
    rejected(lambda run: run["warm"].pop())
    rejected(lambda run: run["warm"][1].update(status="refused"))
    rejected(lambda run: run["warm"][1].update(wire_bytes=0))
    rejected(lambda run: run["transitions"][3].update(stale_denied=False))
    rejected(lambda run: run["transitions"][0]["result"].update(body_sha256="a" * 64))
    rejected(lambda run: run["transitions"].pop())

    def slow(run, count, duration):
        for row in run["warm"][:count]:
            row["lookup_ns"] = duration
            row["cost"]["wall_ns"] = duration + 1

    rejected(lambda run: slow(run, 1, 250_000_001))
    rejected(lambda run: slow(run, 51, 100_000_001))


def test_selection_needs_paired_support_over_each_input():
    def cell(success):
        return {
            "eligible": True,
            "quality": {i: {"after": {"complete": int(i < success)}} for i in range(9)},
            "after": {"range_hits": success},
        }

    cells = dict(zip(replay.CONTENDERS, map(cell, [0, 5, 6, 9])))
    assert replay._select(cells) == "v1"
    cells["v4"] = cell(6)
    assert replay._select(cells) == "v4"
    cells["v4"] = cell(2)
    cells["rrf"] = cell(8)
    assert replay._select(cells) == "rrf"
    cells["v1"]["eligible"] = False
    assert replay._select(cells) == "v1"


@needs_accounting
def test_failure_never_packs_or_changes_provider(development, monkeypatch):
    snapshot, *_ = development
    calls = []

    def failing_lookup(permit, question, contender, deadline, trace):
        calls.append(contender)
        raise ContextError("binding_changed")

    monkeypatch.setattr(replay, "_lookup", failing_lookup)
    monkeypatch.setattr(replay, "prepare", lambda *_: pytest.fail("packed after refusal"))
    _, rows = replay._sweep(snapshot, {"one": "anchor"}, "rrf-hop", 1)
    assert calls == ["rrf-hop"]
    assert rows[0]["status"] == "refused" and rows[0]["packed"] == 0
    assert rows[0]["lookup_ns"] <= rows[0]["cost"]["wall_ns"]

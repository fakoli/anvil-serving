import json
import subprocess
import sys
from dataclasses import asdict, replace

import pytest

from anvil_serving.benchmarking.context_study_runner import (
    LocalBinding,
    correction_budget,
    preview,
    run_stage,
)
from anvil_serving.context.authority import Authority, Caller, Destination, Grant
from anvil_serving.context.export import Collection, ContextError, Snapshot
from anvil_serving.context.packing import Counter
from tests.test_context_study import make_case, digest


class Fake:
    binding = LocalBinding(
        Destination("test", "1", "local", "model", "template", "tokens"),
        digest("controls"),
        "exact",
        "cold",
        True,
        False,
    )
    fault = None

    def __init__(self, tmp_path, cases):
        self.sent = []
        self.permits = {}
        for c in cases[:6]:
            snapshot = Snapshot(c.repository, c.revision, 1, "local", c.source_files)
            owner = Collection(tmp_path / c.task_id, c.repository)
            owner.activate(snapshot, approved_sha256=snapshot.sha256)
            auth = Authority(owner, clock=lambda: 1)
            caller = Caller("owner", "device", True)
            auth.replace(
                Grant(
                    caller,
                    self.binding.destination,
                    c.repository,
                    c.revision,
                    snapshot.sha256,
                    1,
                    frozenset(c.source_files),
                    2,
                )
            )
            self.permits[c.task_id] = auth.bind(caller, self.binding.destination, c.repository)

    def preflight(self, approval, stage):
        return None if self.fault == "preflight" else self.binding

    def identity(self):
        return self.binding

    def prepare(self, task, repository_access):
        doc = dict(
            model="test", max_tokens=32768, messages=[dict(role="user", content="tick_ms " + task)]
        )
        if repository_access:
            doc["tools"] = [dict(type="function", function=dict(name="search"))]
        return (
            self.permits[task],
            Counter(self.binding.destination, "exact", 65536, len, ("<|",)),
            doc,
        )

    def send(self, body, timeout):
        self.sent.append(json.loads(body))
        if self.fault == "transport":
            raise RuntimeError("private text")
        return dict(
            binding=None if self.fault == "identity" else self.binding,
            answer="candidate",
            usage=None
            if self.fault == "usage"
            else dict(input=len(body), input_by_turn=[len(body)], output=33, reads=0),
        )


@pytest.fixture
def study(tmp_path):
    cases = []
    for i, stage in enumerate(["calibration"] * 6 + ["decision"] * 60 + ["replication"] * 60):
        c = make_case(i, stage)
        cases.append(replace(c, prompt_sha256=digest("tick_ms " + c.task_id)))
    return cases, Fake(tmp_path, cases)


def run(study, log, confirm=True):
    cases, fake = study
    approval = preview(cases, fake.binding)["approval_sha256"]

    def grade(case, answer):
        return answer == "candidate", {case.hidden_checks[0]: False}

    return run_stage(
        cases,
        "calibration",
        fake.binding,
        fake,
        grade,
        log,
        approval_sha256=approval,
        confirm=confirm,
    )


def test_cli_private_preview(study, tmp_path):
    cases, fake = study
    manifest = tmp_path / "study.json"
    manifest.write_text(
        json.dumps(
            dict(cases=[asdict(c) for c in cases], binding=asdict(fake.binding)),
            default=lambda b: b.decode(),
        )
    )
    out = subprocess.check_output(
        [
            sys.executable,
            "-m",
            "anvil_serving.cli",
            "eval",
            "benchmark",
            "context-study",
            "--manifest",
            str(manifest),
        ],
        text=True,
    )
    assert "tick_ms" not in out and not fake.sent
    plan = json.loads(out)
    assert plan == preview(cases, fake.binding)
    assert plan["requests_sent"] == 0 and plan["selection"]["max_trajectories"] == 72
    assert (
        plan["approval_sha256"]
        != preview(cases, replace(fake.binding, cache="warm"))["approval_sha256"]
    )


def test_counterbalanced(study, tmp_path):
    log = tmp_path / "attempts"
    rows = run(study, log)
    assert rows == [json.loads(line) for line in log.read_text().splitlines()]
    assert len(rows) == 72 and "".join(r["arm"] for r in rows[:16]) == "UABOABOUBOUAABOU"
    assert all(r["visible"] and not r["hidden"] and not r["solved"] for r in rows)
    for r, doc in zip(rows, study[1].sent, strict=True):
        assert ("tools" in doc) == (r["arm"] != "U")
        if r["arm"] != "U":
            assert (
                "Repository reads remaining: 6 of 6" in doc["tools"][0]["function"]["description"]
            )
        assert r["recalled"] == (r["arm"] in ("B", "O"))
        assert doc["max_tokens"] == 32768
    assert "tick_ms" not in log.read_text()
    if sys.platform != "win32":
        assert log.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("failure", ["preflight", "confirmation", "usage", "identity", "transport"])
def test_stop_and_private_failure(study, tmp_path, failure):
    log = tmp_path / "attempts"
    fake = study[1]
    fake.fault = failure
    with pytest.raises(ContextError):
        run(study, log, confirm=failure != "confirmation")
    if failure in ("preflight", "confirmation"):
        assert not log.exists() and not fake.sent
    else:
        assert len(fake.sent) == 1 and json.loads(log.read_text())["solved"] is False
        assert "private text" not in log.read_text()


def test_tool_turns_use_aggregate_input_budget(study, tmp_path, monkeypatch):
    fake = study[1]
    send = fake.send

    def send_with_tool(body, timeout):
        reply = send(body, timeout)
        if "tools" in json.loads(body):
            reply["usage"].update(
                input=16384, input_by_turn=[len(body), 16384 - len(body)], reads=2
            )
        return reply

    monkeypatch.setattr(fake, "send", send_with_tool)
    rows = run(study, tmp_path / "attempts")
    assert all(row["input"] == 16384 and row["reads"] == 2 for row in rows if row["arm"] != "U")


@pytest.mark.parametrize(
    ("turns", "total", "reason"),
    [
        ([201, 16184], 16385, "invalid_usage"),
        ([200, 16184], 16384, "count_drift"),
        ([201, 42], 201, "count_drift"),
        ([201], 201, "invalid_usage"),
        ([201, True], 202, "invalid_usage"),
        (None, 201, "invalid_usage"),
    ],
)
def test_reject_incomplete_or_drifting_usage(turns, total, reason):
    from types import SimpleNamespace
    from anvil_serving.benchmarking.context_study_runner import _validate_usage

    counter = SimpleNamespace(quarantined=False)
    usage = dict(input=total, input_by_turn=turns, reads=1, output=100)
    with pytest.raises(ContextError, match=reason):
        _validate_usage(usage, SimpleNamespace(final=201), counter, 1, "B")
    assert counter.quarantined is (reason == "count_drift")


def test_simulation_only():
    inputs = dict(
        visible_passed=False,
        side_effect_free=True,
        used_output=1234,
        used_input=333,
        seconds_left=1,
    )
    assert correction_budget(**inputs) == 0
    assert correction_budget(**inputs, enabled=True) == 31534
    for key, value in [
        ("visible_passed", True),
        ("side_effect_free", None),
        ("corrections", 1),
        ("used_output", None),
        ("used_output", 32768),
        ("used_input", 16384),
        ("seconds_left", 0),
    ]:
        assert correction_budget(**{**inputs, key: value}, enabled=True) == 0


def test_read_budget_is_rendered_from_original_tools():
    from anvil_serving.benchmarking.context_study_runner import with_read_budget

    tools = [
        dict(type="function", function=dict(name=name, description="Original"))
        for name in ("read_file", "search_repo", "apply_changes")
    ]
    doc = {
        "tools": tools,
        "messages": [{"role": "user", "content": "Original question"}],
        "max_tokens": 32768,
    }
    for used in (0, 3, 5, 6):
        updated = with_read_budget(doc, used)
        assert updated["messages"] == doc["messages"] and updated["max_tokens"] == 32768
        assert updated["tools"][-1] == tools[-1]
        for tool in updated["tools"][:2]:
            text = tool["function"]["description"]
            assert f"Repository reads remaining: {6 - used} of 6" in text
            assert "Original" in text
            if used == 6:
                assert "Do not call" in text
    assert all(t["function"]["description"] == "Original" for t in tools)
    for invalid in (True, -1, 7, 1.5):
        with pytest.raises(ContextError):
            with_read_budget(doc, invalid)


def test_oracle_registration_checks_the_expanded_wire(study):
    from anvil_serving.benchmarking.context_study import EvidenceRange, oracle_ranges
    from anvil_serving.benchmarking.jobs import BenchmarkJobError

    cases, fake = study
    path = "src/clock.py"

    def labelled(text, offsets):
        return replace(
            cases[0],
            source_files={path: text.encode()},
            evidence=tuple(EvidenceRange(path, i, i + 1, digest(text[i])) for i in offsets),
        )

    merged = labelled("first line\n", range(8))
    assert oracle_ranges(merged) == [(path, 0, 11)]
    preview([merged, *cases[1:]], fake.binding)
    for case in (
        labelled("x" * 4097, [0]),
        labelled("x\n" * 7, range(0, 14, 2)),
        labelled(("\t" * 4095 + "\n") * 6, range(0, 24576, 4096)),
    ):
        with pytest.raises(BenchmarkJobError, match="oracle"):
            preview([case, *cases[1:]], fake.binding)


def test_oversized_grant_envelope_stops_before_dispatch(study, tmp_path, monkeypatch):
    from types import SimpleNamespace

    cases, fake = study
    task = cases[0].task_id
    grant = replace(fake.permits[task].grant, epoch=10**500)
    monkeypatch.setitem(fake.permits, task, SimpleNamespace(grant=grant))
    with pytest.raises(ContextError):
        run(study, tmp_path / "evidence")
    assert not fake.sent

"""Offline baseline for the experimental v1 and v4 packing contract."""

from dataclasses import replace
import json

import pytest

from anvil_serving.benchmarking import context_study_runner
from anvil_serving.benchmarking.context_study_runner import LocalBinding
from anvil_serving.context.export import ContextError, digest
from tests.test_context_study import digest as study_digest, make_case
from anvil_serving.context.packing import Counter, prepare
from anvil_serving.context.search import search
from anvil_serving.context.authority import Authority, Caller, Destination, Grant
from anvil_serving.context.export import Collection, Snapshot


def authorized(tmp_path):
    snapshot = Snapshot(
        "demo", "1" * 40, 1, "local-test", {"clock.py": b"def clock():\n    return 42\n"}
    )
    owner = Collection(tmp_path, "demo")
    owner.activate(snapshot, approved_sha256=snapshot.sha256)
    auth = Authority(owner, clock=lambda: 100, field_index=True)
    caller = Caller("developer", "device", True)
    destination = Destination("test", "rev", "local-test", "model", "template", "tokenizer")
    grant = Grant(
        caller,
        destination,
        "demo",
        snapshot.revision,
        snapshot.sha256,
        1,
        frozenset(snapshot.files),
        200,
    )
    auth.replace(grant)
    return auth, auth.bind(caller, destination, "demo"), snapshot


@pytest.mark.parametrize("strategy", ["v1", "v4"])
def test_replay_and_refusals(tmp_path, strategy):
    auth, permit, snapshot = authorized(tmp_path)
    chat = {"model": "test", "max_tokens": 32, "messages": [{"role": "user", "content": "clock?"}]}
    counter = Counter(permit.grant.destination, "v1", 65536, len, ("<custom>",))
    result = search(permit, "clock?", strategy=strategy)
    assert [(r.label, r.start, r.end, r.text, r.sha256) for r in result.records] == [
        ("clock.py", 0, 27, "def clock():\n    return 42\n", digest(snapshot.files["clock.py"]))
    ]
    packed = prepare(chat, permit, counter, lambda _: result)
    assert (packed.sha256, packed.base, packed.final) == (
        "f0c5c8fa323bc07ea813c49ffca8ff33ffe9bbf42f8339e31026b5d713fbf6cd",
        80,
        226,
    )
    with pytest.raises(ContextError, match="binding_changed"):
        replace(packed, sha256="0" * 64).dispatch(
            permit.grant.destination, lambda _: pytest.fail("sent altered receipt")
        )
    sent = []
    packed.dispatch(permit.grant.destination, sent.append)
    assert sent == [packed.body] and digest(sent[0]) == packed.sha256
    assert json.loads(sent[0])["messages"][-1]["content"].endswith("\n\nclock?")
    assert packed.final == len(sent[0]) and packed.base == len(
        json.dumps(chat, sort_keys=True, separators=(",", ":")).encode()
    )
    altered = replace(result, records=(replace(result.records[0], text="altered"),))
    with pytest.raises(ContextError, match="invalid_result"):
        prepare(chat, permit, counter, lambda _: altered)
    with pytest.raises(ContextError, match="binding_changed"):
        prepare(
            chat,
            permit,
            replace(counter, destination=replace(counter.destination, template="other")),
            lambda _: result,
        )
    with pytest.raises(ContextError):
        auth.replace(replace(permit.grant, revision="0" * 40))


@pytest.mark.parametrize("changes", [{"revision": ""}, {"epoch": 0}])
def test_missing_revision_and_stale_epoch_are_denied(tmp_path, changes):
    auth, permit, _ = authorized(tmp_path)
    with pytest.raises(ContextError, match="^denied$"):
        auth.replace(replace(permit.grant, **changes))
    with pytest.raises(ContextError, match="^denied$"):
        permit.check()


def test_changed_pack_policy_rejects_frozen_approval_before_harness(tmp_path, monkeypatch):
    cases = [
        make_case(i, stage)
        for i, stage in enumerate(["calibration"] * 6 + ["decision"] * 60 + ["replication"] * 60)
    ]
    binding = LocalBinding(
        Destination("test", "rev", "local-test", "model", "template", "tokenizer"),
        study_digest("controls"),
        "exact",
        "cold",
        True,
        False,
    )
    approval = context_study_runner.preview(cases, binding)["approval_sha256"]
    monkeypatch.setitem(context_study_runner.PACK_POLICY, "max_added_tokens", 2047)
    assert context_study_runner.preview(cases, binding)["approval_sha256"] != approval

    class UnusedHarness:
        def __getattribute__(self, name):
            pytest.fail(f"harness accessed: {name}")

    evidence = tmp_path / "evidence"
    with pytest.raises(ContextError, match="^preflight_required$"):
        context_study_runner.run_stage(
            cases,
            "calibration",
            binding,
            UnusedHarness(),
            lambda *_: pytest.fail("grader called"),
            evidence,
            approval_sha256=approval,
            confirm=True,
        )
    assert not evidence.exists()

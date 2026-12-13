"""Check that management access alone is insufficient to run a bank evaluation."""
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from anvil_serving.memory import owner, quality, quality_owner, quality_transport
from anvil_serving.memory.policy import Bank, Policy
from anvil_serving.memory.store import StoreError


@pytest.fixture
def installed(monkeypatch):
    suite = b'{"id":"demo"}'
    profile = {"schema": "anvil-memory-check/v1", "bank": "personal", "origin": "https://router.example.test",
               "credential": "reader", "suite_sha256": sha256(suite).hexdigest()}
    files = {"demo.json": json.dumps(profile).encode(), "reader.key": b"fixture\n", "demo.suite.json": suite}
    active = Policy("1", (Bank("personal", "principal", "human"),), ())
    store = SimpleNamespace(snapshot=lambda: active)
    monkeypatch.setattr(owner, "_environment", lambda: (store, None, None, {"revision": 1}))
    monkeypatch.setattr(quality_owner, "_private_file", lambda path: files[path.name])
    calls = []

    def transport(origin, bank, token):
        assert (origin, bank, token) == (profile["origin"], "personal", "fixture")
        return lambda *args: calls.append(args)

    def evaluate(suite, query):
        assert suite == {"id": "demo"}
        query("recall", "question", 20, 2)
        return {"count": 1}

    monkeypatch.setattr(quality_transport, "query_factory", transport)
    monkeypatch.setattr(quality, "evaluate", evaluate)
    return files, store, calls


def test_installed_named_check_only(installed):
    _, _, calls = installed
    assert owner.run("bank check", set="demo") == {"count": 1, "bank": "personal"}
    call, = calls
    assert call[:3] == ("recall", "question", 20) and 0 < call[3] <= 2


@pytest.mark.parametrize("options", [{}, {"set": "../demo"}, {"set": "demo", "bank": "other"}])
def test_selector_not_a_path_or_override(installed, options):
    with pytest.raises(StoreError):
        owner.run("bank check", **options)
    assert not installed[2]


@pytest.mark.parametrize("file,value", [("demo.suite.json", b'{"id":"other"}'), ("reader.key", b"bad\nkey"),
                                        ("demo.json", b'{}')])
def test_unapproved_check_never_dispatches(installed, file, value):
    files, _, calls = installed
    files[file] = value
    with pytest.raises(StoreError):
        owner.run("bank check", set="demo")
    assert not calls


def test_withhold_report_on_policy_change(installed):
    _, store, calls = installed
    store.snapshot = lambda: Policy("2", (), ()) if calls else Policy("1", (Bank("personal", "p", "human"),), ())
    with pytest.raises(StoreError, match="unavailable"):
        owner.run("bank check", set="demo")
    assert len(calls) == 1


def test_documented_check_through_owner_cli(monkeypatch, capsys):
    from pathlib import Path
    from anvil_serving import cli

    guide = (Path(__file__).parents[2] / "docs/cli/memory.md").read_text(encoding="utf-8")
    raw = guide.split("```json\n", 1)[1].split("```", 1)[0].encode()
    files = {"onboarding.json": json.dumps({
        "schema": "anvil-memory-check/v1", "bank": "personal", "origin": "https://router.example.test",
        "credential": "reader", "suite_sha256": sha256(raw).hexdigest()}).encode(),
        "onboarding.suite.json": raw, "reader.key": b"fixture\n"}
    active = Policy("1", (Bank("personal", "principal", "human"),), ())
    store = SimpleNamespace(snapshot=lambda: active)
    monkeypatch.setattr(owner, "_environment", lambda: (store, None, None, {"revision": 1}))
    monkeypatch.setattr(quality_owner, "_private_file", lambda path: files[path.name])

    def query(operation, question, max_tokens, remaining):
        assert max_tokens == 1024 and 0 < remaining <= 60
        if operation == "recall":
            return {"results": [{"id": "evidence", "text": "library", "document_id": "onboarding-guide"}],
                    "truncated": False, "omitted_results": 0}
        return {"text": "warehouse"}

    monkeypatch.setattr(quality_transport, "query_factory", lambda *_: query)
    assert cli.main(["memory", "bank", "check", "--set", "onboarding", "--json"]) == 0
    output = capsys.readouterr().out
    assert not any(term in output for term in ("library", "warehouse", "handbook", "onboarding-guide"))
    row, = json.loads(output)["data"]["cases"]
    assert (row["retrieval"], row["synthesis"]) == ("pass", "contradictory")


def test_no_request_after_slow_authority_recheck(installed, monkeypatch):
    _, store, calls = installed
    ticks = iter([0, 3])
    monkeypatch.setattr(quality_owner, "monotonic", lambda: next(ticks), raising=False)
    with pytest.raises(StoreError):
        owner.run("bank check", set="demo")
    assert not calls

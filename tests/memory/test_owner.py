"""Owner workflows using real protected policy and receipt stores."""
from datetime import datetime, timezone
import os
import sys
from types import ModuleType

import pytest

from anvil_serving.memory import owner, store as module
from anvil_serving.memory.identity import human_subject
from anvil_serving.memory.policy import Bank, Grant, Principal
from anvil_serving.memory.receipts import ReceiptStore
from anvil_serving.memory.store import PolicyStore, StoreError

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
RAW = "human:" + "a" * 64
FENCE = "b" * 64
SUBJECT = human_subject(RAW, FENCE)
MANAGER = Principal("owner", "management", True)


@pytest.fixture
def environment(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("protected policy store requires POSIX")
    monkeypatch.setattr(module, "_OWNER_UID", os.geteuid())
    monkeypatch.setattr(PolicyStore, "_root", lambda _self: None)
    state, witness, receipts = (tmp_path / name for name in ("state", "witness", "receipts"))
    for path in (state, witness):
        path.mkdir(mode=0o750)
        path.chmod(0o750)
    receipts.mkdir(mode=0o700)
    receipt_store = ReceiptStore(receipts, initialize=True, clock=lambda: NOW.timestamp())
    store = PolicyStore(state, witness, reader_gid=state.stat().st_gid, receipts=receipt_store)
    store.initialize("owner")
    def change(action, payload):
        receipt, scope = store.preview(MANAGER, action, payload, expected_revision=store.snapshot().revision,
                                       expires_at=int(NOW.timestamp()) + 300)
        return store.apply(MANAGER, action, payload, receipt=receipt, scope=scope, now=NOW)
    change("personal-publish", {"principal": RAW, "fence": FENCE, "bank": "personal",
                                "operations": ["recall"], "grant_id": "home", "starts_at": NOW.isoformat(), "reenroll": False})
    change("add-bank", Bank("shared", "service:owner", "service"))
    change("add-bank", Bank("fleet-imported", "service:fleet", "service"))
    backend = object()
    environment_module = ModuleType("anvil_serving.memory.owner_config")
    environment_module.load_owner = lambda: (store, MANAGER, backend)
    health_module = ModuleType("anvil_serving.memory.health")
    health_module.bank_health = lambda _backend, bank: {"status": "delayed" if bank == "shared" else "quiet"}
    monkeypatch.setitem(sys.modules, "anvil_serving.memory.owner_config", environment_module)
    monkeypatch.setitem(sys.modules, "anvil_serving.memory.health", health_module)
    monkeypatch.setattr(owner, "_now", lambda: NOW)
    return store, change, environment_module


def test_bank_health_receipt_and_access_are_metadata_only(environment):
    store, _, _ = environment
    result = owner.run("bank show")
    assert all("health" not in item and item["recovery"] == "unverified" for item in result["banks"])
    assert owner.run("bank show", bank="shared")["banks"][0]["health"]["status"] == "delayed"
    preview = owner.run("access grant", bank="shared", principal=RAW, duration="2h")
    assert preview["operations"] == ["recall"] and preview["expires_at"] == "2026-01-01T02:00:00+00:00"
    status = owner.run("bank show", bank="shared", receipt=preview["receipt"])
    assert status["receipt"]["status"] == "preview"
    reopened = PolicyStore(store.directory, store.witness_directory, reader_gid=store.gid,
                           receipts=ReceiptStore(store.receipts.directory, clock=lambda: NOW.timestamp()))
    assert reopened.snapshot().revision == preview["revision"]
    completed = owner.run("access grant", confirm=True, receipt=preview["receipt"])
    assert completed["applied"] and completed["grant_id"] == preview["grant_id"]
    rows = owner.run("access show", bank="shared", principal=RAW)["grants"]
    assert len(rows) == 1 and rows[0]["policy_effective_operations"] == ["recall"]
    assert rows[0]["credential_status"] == "unverified"
    assert "login" not in str(rows) and "device_id" not in str(rows)


def test_overlap_expiry_and_revoke_residual(environment):
    store, change, _ = environment
    change("grant", Grant("existing", SUBJECT, "human", "shared", NOW, permanent=True))
    preview = owner.run("access grant", bank="shared", principal=RAW, duration="2h")
    assert [row["grant_id"] for row in preview["after_expiry"] if row["policy_effective_operations"]] == ["existing"]
    result = owner.run("access grant", confirm=True, receipt=preview["receipt"])
    revoke = owner.run("access revoke", grant=result["grant_id"])
    assert [row["grant_id"] for row in revoke["after_revoke"] if row["policy_effective_operations"]] == ["existing"]
    finished = owner.run("access revoke", confirm=True, receipt=revoke["receipt"])
    assert finished["residual_grant_ids"] == ["existing"]
    assert "cannot retract" in finished["warning"]


def test_stale_confirmation_nonowner_and_protected_fleet(environment):
    store, change, env_module = environment
    preview = owner.run("access grant", bank="shared", principal=RAW, duration="2h")
    change("add-bank", Bank("new", "service:new", "service"))
    with pytest.raises(StoreError):
        owner.run("access grant", confirm=True, receipt=preview["receipt"])
    with pytest.raises(StoreError, match="protected"):
        owner.run("access grant", bank="fleet-imported", principal=RAW, duration="2h")
    with pytest.raises(StoreError):
        owner.run("access grant", bank="shared", principal="unknown", duration="2h")
    with pytest.raises(StoreError):
        owner.run("access grant", bank="shared", principal=RAW, duration="2h", permanent=True)
    env_module.load_owner = lambda: (store, Principal("other", "management", True), object())
    with pytest.raises(StoreError):
        owner.run("bank show")


def test_stale_or_substituted_plan_does_not_authorize(environment):
    store, _, _ = environment
    preview = owner.run("access grant", bank="shared", principal=RAW, duration="2h")
    with pytest.raises(StoreError):
        owner.run("access revoke", confirm=True, receipt=preview["receipt"])
    with pytest.raises(StoreError):
        owner.run("access grant", confirm=True, receipt=preview["receipt"], bank="shared")
    path = store.receipts.directory / ("policy-plan-" + preview["receipt"] + ".json")
    path.chmod(0o644)
    with pytest.raises(StoreError):
        owner.run("access grant", confirm=True, receipt=preview["receipt"])


def test_permanent_preview_limit_and_expired_confirmation(environment, monkeypatch):
    _store, change, _ = environment
    change("grant", Grant("existing", SUBJECT, "human", "shared", NOW, permanent=True))
    with monkeypatch.context() as patch:
        patch.setattr(owner, "_LIMIT", 0)
        with pytest.raises(StoreError, match="complete preview"):
            owner.run("access grant", bank="shared", principal=RAW, duration="2h")
    preview = owner.run("access grant", bank="shared", principal=RAW, permanent=True)
    assert preview["expires_at"] is None
    assert owner.run("access grant", confirm=True, receipt=preview["receipt"])["applied"]
    temporary = owner.run("access grant", bank="shared", principal=RAW, duration="1m")
    monkeypatch.setattr(owner, "_now", lambda: NOW.replace(minute=1))
    with pytest.raises(StoreError, match="expired"):
        owner.run("access grant", confirm=True, receipt=temporary["receipt"])


def test_receipt_only_inspection_never_probes_backend(environment):
    _store, _change, _env = environment
    preview = owner.run("access grant", bank="shared", principal=RAW, duration="2h")
    health = sys.modules["anvil_serving.memory.health"]
    def unexpected(*_args):
        raise AssertionError("inventory must not call the backend")
    health.bank_health = unexpected
    result = owner.run("bank show", receipt=preview["receipt"])
    assert result["receipt"]["status"] == "preview"


@pytest.mark.parametrize("kind", ["human", "bot"])
def test_inspection_reports_withdrawal_without_allowing_a_new_grant(environment, kind):
    from anvil_serving.memory.policy import BotBinding

    _, change, _ = environment
    subject, selector = SUBJECT, RAW
    if kind == "bot":
        subject = selector = "bot:reader"
        change("add-bank", Bank("home", subject, "bot"))
        change("bind-bot", BotBinding(subject, "key", "member@example.test", "100.64.0.10",
                                     "example.test/reader", "home"))
    change("grant", Grant("borrowed", subject, kind, "shared", NOW, permanent=True))
    assert not owner.run("access show", principal=selector)["withdrawn"]
    change("withdraw", subject)
    result = owner.run("access show", principal=selector, bank="shared")
    assert result["withdrawn"] and result["principal"] == subject
    assert len(result["grants"]) == 1 and not result["grants"][0]["policy_effective_operations"]
    assert "member@example.test" not in str(result)
    with pytest.raises(StoreError):
        owner.run("access grant", bank="shared", principal=selector, duration="1h")


def test_revoke_remains_available_at_capacity_and_history_does_not_consume_quota(environment, monkeypatch):
    _, change, _ = environment
    monkeypatch.setattr(owner, "_LIMIT", 1)
    change("grant", Grant("old", SUBJECT, "human", "shared", NOW, expires_at=NOW.replace(minute=1)))
    monkeypatch.setattr(owner, "_now", lambda: NOW.replace(minute=1))
    preview = owner.run("access grant", bank="shared", principal=RAW, permanent=True)
    assert preview["existing"] == []
    assert owner.run("access grant", confirm=True, receipt=preview["receipt"])["applied"]
    with pytest.raises(StoreError, match="complete preview"):
        owner.run("access grant", bank="shared", principal=RAW, permanent=True)
    for name in ("second", "third"):
        change("grant", Grant(name, SUBJECT, "human", "shared", NOW, permanent=True))
    for grant in ("second", "third", preview["grant_id"]):
        revoke = owner.run("access revoke", grant=grant)
        result = owner.run("access revoke", confirm=True, receipt=revoke["receipt"])
        assert result["residual_truncated"] == (grant == "second")
        assert len(result["residual_grant_ids"]) <= 1
    assert owner.run("access grant", bank="shared", principal=RAW, duration="1h")["existing"] == []
    assert owner.run("access show", bank="shared")["truncated"]


def test_interrupted_intent_never_publishes_partial_marker(environment, monkeypatch):
    from anvil_serving.memory import plans

    store, _, _ = environment
    marker = "1" * 32
    path = plans._path(store.receipts, marker)
    def fail_sync(_fd):
        raise OSError("no space left")
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_sync)
        with pytest.raises(OSError):
            plans.save(store.receipts, marker, {"attempt": 1})
    assert not path.exists()
    plans.save(store.receipts, marker, {"attempt": 2})
    with pytest.raises(FileExistsError):
        plans.save(store.receipts, marker, {"attempt": 3})
    assert plans.load(store.receipts, marker) == {"attempt": 2}

from datetime import datetime, timedelta, timezone
import os
import shutil

import pytest

from anvil_serving.memory import store as module
from anvil_serving.memory.policy import Bank, Grant, Principal, decide
from anvil_serving.memory.receipts import ReceiptStore
from anvil_serving.memory.store import PolicyReader, PolicyStore, StoreError

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
OWNER = Principal("owner", "management", True)
USER = Principal("human:user", "human", True)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "_OWNER_UID", os.geteuid())
    monkeypatch.setattr(PolicyStore, "_root", lambda self: None)
    state = tmp_path / "state"
    witness = tmp_path / "witness"
    receipts = tmp_path / "receipts"
    for path in (state, witness):
        path.mkdir(mode=0o750)
        path.chmod(0o750)
    receipts.mkdir(mode=0o700)
    receipt_store = ReceiptStore(receipts, initialize=True, clock=lambda: 100)
    writer = PolicyStore(state, witness, reader_gid=os.getgid(), receipts=receipt_store)
    writer.initialize(OWNER.subject)
    return writer


def change(store, action, payload, actor=OWNER):
    receipt, scope = store.preview(actor, action, payload, expected_revision=store.snapshot().revision, expires_at=110)
    return store.apply(actor, action, payload, receipt=receipt, scope=scope, now=NOW)


def test_persisted_expiry_and_overlap_revoke(tmp_path, storage):
    change(storage, "add-bank", Bank("personal", USER.subject, "human"))
    temporary = Grant("temporary", USER.subject, "human", "personal", NOW, expires_at=NOW + timedelta(hours=2))
    permanent = Grant("permanent", USER.subject, "human", "personal", NOW, permanent=True)
    change(storage, "grant", temporary)
    change(storage, "grant", permanent)
    reader = PolicyReader(storage.directory, storage.witness_directory, reader_gid=os.getgid())
    snap = reader.snapshot()
    assert decide(snap, USER, "personal", "recall", now=NOW, grant_id="temporary")["allowed"]
    assert not decide(snap, USER, "personal", "recall", now=NOW + timedelta(hours=2), grant_id="temporary")["allowed"]
    result = change(storage, "revoke", "temporary")
    assert result["residual_grant_ids"] == ["permanent"]
    assert not decide(reader.snapshot(), USER, "personal", "recall", now=NOW, grant_id="temporary")["allowed"]
    with pytest.raises(StoreError):
        change(storage, "grant", temporary)


def test_stale_preview_and_rollback_fail_closed(storage, tmp_path):
    bank = Bank("one", USER.subject, "human")
    first, first_scope = storage.preview(OWNER, "add-bank", bank, expected_revision="1", expires_at=110)
    second, second_scope = storage.preview(OWNER, "add-bank", Bank("two", USER.subject, "human"), expected_revision="1", expires_at=110)
    old = tmp_path / "old"
    shutil.copy2(storage.directory / "policy.json", old)
    storage.apply(OWNER, "add-bank", bank, receipt=first, scope=first_scope, now=NOW)
    with pytest.raises(StoreError, match="stale"):
        storage.apply(OWNER, "add-bank", Bank("two", USER.subject, "human"), receipt=second, scope=second_scope, now=NOW)
    shutil.copyfile(old, storage.directory / "policy.json")
    with pytest.raises(StoreError, match="witness"):
        storage.snapshot()


def test_emergency_requires_committed_record_and_correct_owner(storage):
    change(storage, "add-bank", Bank("personal", USER.subject, "human"))
    event = {"audit_id": "audit-1", "actor_subject": "owner", "bank_id": "personal", "reason": "investigation",
             "starts_at": NOW, "expires_at": NOW + timedelta(minutes=10)}
    with pytest.raises(StoreError):
        storage.emergency("audit-1", actor=OWNER)
    change(storage, "emergency", event)
    proof = storage.emergency("audit-1", actor=OWNER)
    assert decide(storage.snapshot(), OWNER, "personal", "recall", now=NOW, emergency=proof)["allowed"]
    assert not decide(storage.snapshot(), OWNER, "personal", "recall", now=event["expires_at"], emergency=proof)["allowed"]
    with pytest.raises(StoreError):
        storage.emergency("audit-1", actor=Principal("other", "management", True))


def test_failed_audit_publication_cannot_open_emergency(storage, monkeypatch):
    change(storage, "add-bank", Bank("personal", USER.subject, "human"))
    event = {"audit_id": "audit-1", "actor_subject": "owner", "bank_id": "personal", "reason": "incident",
             "starts_at": NOW, "expires_at": NOW + timedelta(minutes=10)}
    receipt, scope = storage.preview(OWNER, "emergency", event, expected_revision=storage.snapshot().revision, expires_at=110)
    original = module._atomic
    def fail_policy(path, payload, gid, *, create=False):
        if path.name == "policy.json":
            raise OSError("injected write failure")
        return original(path, payload, gid, create=create)
    monkeypatch.setattr(module, "_atomic", fail_policy)
    with pytest.raises(OSError):
        storage.apply(OWNER, "emergency", event, receipt=receipt, scope=scope, now=NOW)
    assert storage.receipts.show(receipt, actor="owner")["status"] == "unknown"
    with pytest.raises(StoreError):
        storage.emergency("audit-1", actor=OWNER)


def test_owner_required_and_subject_withdrawn(storage):
    change(storage, "add-bank", Bank("personal", USER.subject, "human"))
    change(storage, "grant", Grant("g", USER.subject, "human", "personal", NOW, permanent=True))
    with pytest.raises(StoreError):
        storage.preview(Principal("other", "management", True), "revoke", "g", expected_revision=storage.snapshot().revision, expires_at=110)
    change(storage, "withdraw", USER.subject)
    assert not decide(storage.snapshot(), USER, "personal", "recall", now=NOW, grant_id="g")["allowed"]
    with pytest.raises(StoreError):
        change(storage, "grant", Grant("new", USER.subject, "human", "personal", NOW, permanent=True))
    change(storage, "resume", USER.subject)
    assert not decide(storage.snapshot(), USER, "personal", "recall", now=NOW, grant_id="g")["allowed"]


def test_oversized_candidate_refused_before_receipt(storage, monkeypatch):
    before = (storage.directory / "policy.json").read_bytes()
    monkeypatch.setattr(module, "_MAX_BYTES", len(before) + 20)
    with pytest.raises(StoreError, match="too large"):
        storage.preview(OWNER, "add-bank", Bank("personal", USER.subject, "human"), expected_revision="1", expires_at=110)
    assert (storage.directory / "policy.json").read_bytes() == before


def test_empty_expiry_does_not_become_permanent():
    doc = {"schema": module.SCHEMA, "revision": 1, "owner": "owner", "banks": [{"bank_id": "b", "owner_subject": "u", "owner_kind": "human"}],
           "grants": [{"grant_id": "g", "subject": "u", "subject_kind": "human", "bank_id": "b", "starts_at": NOW.isoformat(),
                       "expires_at": "", "permanent": True, "revoked": False, "operations": ["recall"]}],
           "bots": [], "emergencies": [], "withdrawn": []}
    with pytest.raises(StoreError):
        module._policy(doc)

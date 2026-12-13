from datetime import datetime, timedelta, timezone
import os
import shutil
import threading
import json

import pytest

from anvil_serving.memory import store as module
from anvil_serving.memory.policy import Bank, BotBinding, Grant, Principal, decide
from anvil_serving.memory.receipts import ReceiptStore
from anvil_serving.memory.store import PolicyReader, PolicyStore, StoreError

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
OWNER = Principal("owner", "management", True)
USER = Principal("human:user", "human", True)


def test_policy_and_witness_directories_must_be_disjoint(tmp_path):
    root = tmp_path / "policy"
    for policy, witness in ((root, root), (root, root / "witness"), (root / "policy", root)):
        with pytest.raises(StoreError, match="separate witness"):
            PolicyReader(policy, witness, reader_gid=0)
    PolicyReader(root, tmp_path / "policy-other", reader_gid=0)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("protected policy storage requires POSIX")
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
    writer = PolicyStore(state, witness, reader_gid=state.stat().st_gid, receipts=receipt_store)
    writer.initialize(OWNER.subject)
    return writer


def change(store, action, payload, actor=OWNER):
    receipt, scope = store.preview(actor, action, payload, expected_revision=store.snapshot().revision, expires_at=110)
    return store.apply(actor, action, payload, receipt=receipt, scope=scope, now=NOW)


def test_persisted_expiry_and_overlap_revoke(tmp_path, storage):
    service = Principal("service:client", "service", True)
    change(storage, "add-bank", Bank("personal", service.subject, "service"))
    temporary = Grant("temporary", service.subject, "service", "personal", NOW, expires_at=NOW + timedelta(hours=2))
    permanent = Grant("permanent", service.subject, "service", "personal", NOW, permanent=True)
    change(storage, "grant", temporary)
    change(storage, "grant", permanent)
    reader = PolicyReader(storage.directory, storage.witness_directory, reader_gid=storage.gid)
    snap = reader.snapshot()
    assert decide(snap, service, "personal", "recall", now=NOW, grant_id="temporary")["allowed"]
    assert not decide(snap, service, "personal", "recall", now=NOW + timedelta(hours=2), grant_id="temporary")["allowed"]
    result = change(storage, "revoke", "temporary")
    assert result["residual_grant_ids"] == ["permanent"]
    assert not decide(reader.snapshot(), service, "personal", "recall", now=NOW, grant_id="temporary")["allowed"]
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
    assert not hasattr(PolicyReader(storage.directory, storage.witness_directory, reader_gid=storage.gid), "emergency")
    assert b"investigation" not in (storage.directory / "policy.json").read_bytes()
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


def test_withdrawn_bot_binding_is_hidden_until_resume_without_restoring_grants(storage):
    from anvil_serving.router.memory_governance import actor
    from anvil_serving.router.keys import Principal as RouterPrincipal
    from anvil_serving.router.tailscale import Requirement

    subject, key, device, capability = "bot:one", "key_ts_1234567890123456", "100.64.0.10", "example.test/node-one"
    binding = BotBinding(subject, key, "login", device, capability, "bot-home")
    router_principal = RouterPrincipal(key, ("memory.imported",), ("/v1/memory",), is_bot=True,
                                      verified_tailscale=Requirement("login", capability, "bot"),
                                      verified_device_id=device)
    change(storage, "add-bank", Bank("bot-home", subject, "bot"))
    change(storage, "bind-bot", binding)
    change(storage, "grant", Grant("bot-grant", subject, "bot", "bot-home", NOW, permanent=True))
    reader = PolicyReader(storage.directory, storage.witness_directory, reader_gid=storage.gid)
    snapshot = reader.snapshot()
    assert actor(snapshot, router_principal).subject == subject
    assert decide(snapshot, actor(snapshot, router_principal), "bot-home", "recall", now=NOW)["allowed"]
    change(storage, "withdraw", subject)
    withdrawn = reader.snapshot()
    assert withdrawn.bot_bindings == ()
    assert next(grant for grant in withdrawn.grants if grant.grant_id == "bot-grant").revoked
    with pytest.raises(PermissionError):
        actor(withdrawn, router_principal)
    with pytest.raises(StoreError, match="binding already exists"):
        change(storage, "bind-bot", binding)
    assert module._policy(storage._document()).bot_bindings == (binding,)
    change(storage, "resume", subject)
    resumed = reader.snapshot()
    assert resumed.bot_bindings == (binding,)
    assert not decide(resumed, actor(resumed, router_principal), "bot-home", "recall", now=NOW)["allowed"]
    change(storage, "grant", Grant("new-bot-grant", subject, "bot", "bot-home", NOW, permanent=True))
    assert decide(reader.snapshot(), actor(reader.snapshot(), router_principal), "bot-home", "recall", now=NOW)["allowed"]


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


def emergency_request(storage):
    event = {"audit_id": "audit-1", "actor_subject": "owner", "bank_id": "personal", "reason": "incident",
             "starts_at": NOW, "expires_at": NOW + timedelta(minutes=10)}
    receipt, scope = storage.preview(OWNER, "emergency", event, expected_revision=storage.snapshot().revision, expires_at=110)
    return event, receipt, scope


def test_failed_after_policy_rename_cannot_open_audit_after_restart(storage, monkeypatch):
    change(storage, "add-bank", Bank("personal", USER.subject, "human"))
    event, receipt, scope = emergency_request(storage)
    real_replace = os.replace

    def fail_after_rename(source, destination):
        real_replace(source, destination)
        if destination.name == "policy.json":
            raise OSError("interrupted before directory fsync")

    monkeypatch.setattr(os, "replace", fail_after_rename)
    with pytest.raises(OSError, match="directory fsync"):
        storage.apply(OWNER, "emergency", event, receipt=receipt, scope=scope, now=NOW)
    assert storage.receipts.show(receipt, actor="owner")["status"] == "unknown"
    restarted = PolicyStore(storage.directory, storage.witness_directory, reader_gid=storage.gid,
                            receipts=ReceiptStore(storage.receipts.directory, clock=lambda: 100))
    with pytest.raises(StoreError):
        restarted.emergency("audit-1", actor=OWNER)


def test_emergency_read_denied_while_reconciliation_is_pending(storage, monkeypatch):
    change(storage, "add-bank", Bank("personal", USER.subject, "human"))
    event, receipt, scope = emergency_request(storage)
    entered, release = threading.Event(), threading.Event()
    original = storage.receipts.reconcile
    errors = []

    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(storage.receipts, "reconcile", pause)
    def apply():
        try:
            storage.apply(OWNER, "emergency", event, receipt=receipt, scope=scope, now=NOW)
        except Exception as exc:
            errors.append(exc)
    thread = threading.Thread(target=apply)
    thread.start()
    try:
        assert entered.wait(5)
        with pytest.raises(StoreError):
            storage.emergency("audit-1", actor=OWNER)
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive() and not errors
    assert storage.emergency("audit-1", actor=OWNER).audit_committed


def test_reconciliation_failure_keeps_audit_closed_after_restart(storage, monkeypatch):
    change(storage, "add-bank", Bank("personal", USER.subject, "human"))
    event, receipt, scope = emergency_request(storage)
    def fail_reconcile(*_args, **_kwargs):
        raise OSError("injected reconcile failure")
    monkeypatch.setattr(storage.receipts, "reconcile", fail_reconcile)
    with pytest.raises(OSError, match="reconcile"):
        storage.apply(OWNER, "emergency", event, receipt=receipt, scope=scope, now=NOW)
    restarted = PolicyStore(storage.directory, storage.witness_directory, reader_gid=storage.gid,
                            receipts=ReceiptStore(storage.receipts.directory, clock=lambda: 100))
    with pytest.raises(StoreError):
        restarted.emergency("audit-1", actor=OWNER)


def test_duplicate_emergency_id_refused_without_starting_receipt(storage):
    change(storage, "add-bank", Bank("personal", USER.subject, "human"))
    event, receipt, scope = emergency_request(storage)
    _, competing, competing_scope = emergency_request(storage)
    storage.apply(OWNER, "emergency", event, receipt=receipt, scope=scope, now=NOW)
    with pytest.raises(StoreError, match="already used"):
        storage.preview(OWNER, "emergency", event, expected_revision=storage.snapshot().revision, expires_at=110)
    with pytest.raises(StoreError):
        storage.apply(OWNER, "emergency", event, receipt=competing, scope=competing_scope, now=NOW)
    assert storage.receipts.show(competing, actor="owner")["status"] == "stale"


def test_duplicate_audit_discovered_after_preview_leaves_receipt_unstarted(storage):
    change(storage, "add-bank", Bank("personal", USER.subject, "human"))
    event, receipt, scope = emergency_request(storage)
    storage._audit_path("audit-1").touch(mode=0o600)
    with pytest.raises(StoreError, match="already used"):
        storage.apply(OWNER, "emergency", event, receipt=receipt, scope=scope, now=NOW)
    assert storage.receipts.show(receipt, actor="owner")["status"] == "preview"


def test_emergency_receipt_binds_exact_audit_record(storage):
    change(storage, "add-bank", Bank("personal", USER.subject, "human"))
    event, receipt, scope = emergency_request(storage)
    storage.apply(OWNER, "emergency", event, receipt=receipt, scope=scope, now=NOW)
    path = storage._audit_path("audit-1")
    record = json.loads(path.read_bytes())
    record["event"]["reason"] = "different scope"
    path.write_text(json.dumps(record))
    with pytest.raises(StoreError):
        storage.emergency("audit-1", actor=OWNER)


@pytest.mark.parametrize("emergency", [False, True])
def test_read_closes_descriptor_if_stream_creation_fails(storage, monkeypatch, emergency):
    if emergency:
        change(storage, "add-bank", Bank("personal", USER.subject, "human"))
        event, receipt, scope = emergency_request(storage)
        storage.apply(OWNER, "emergency", event, receipt=receipt, scope=scope, now=NOW)
    target = storage._audit_path("audit-1") if emergency else storage.directory / "policy.json"
    expected = target.stat()
    opened = []
    original = os.fdopen

    def fail_stream(fd, *args, **kwargs):
        if os.path.samestat(expected, os.fstat(fd)):
            opened.append(fd)
            raise OSError("injected stream failure")
        return original(fd, *args, **kwargs)

    monkeypatch.setattr(os, "fdopen", fail_stream)
    with pytest.raises(StoreError, match="unavailable"):
        if emergency:
            storage.emergency("audit-1", actor=OWNER)
        else:
            storage.snapshot()
    assert len(opened) == 1
    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_exclusive_publication_removes_temporary_link_before_sync(storage, monkeypatch):
    path = storage.directory / "fresh.json"
    synced = []
    original = os.fsync

    def inspect_sync(fd):
        if os.path.samestat(storage.directory.stat(), os.fstat(fd)):
            synced.append(path.stat().st_nlink)
        original(fd)

    monkeypatch.setattr(os, "fsync", inspect_sync)
    module._atomic(path, b"{}", storage.gid, create=True)
    assert synced == [1]
    with pytest.raises(FileExistsError):
        module._atomic(path, b"changed", storage.gid, create=True)
    assert path.read_bytes() == b"{}"


def test_cleanup_failure_does_not_mask_publication_failure(storage, monkeypatch):
    def fail_replace(*_args):
        raise OSError("original publication failure")

    def fail_cleanup(*_args):
        raise OSError("cleanup failed")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        patch.setattr(module.Path, "unlink", fail_cleanup)
        with pytest.raises(OSError, match="original publication"):
            module._atomic(storage.directory / "fresh.json", b"{}", storage.gid)


def test_invalid_owner_cannot_create_unusable_policy(storage):
    for path in (storage.directory / "policy.json", storage.witness_directory / "policy.witness"):
        path.unlink()
    for owner in ("owner@example.test", "owner/identifier", "a" * 129):
        with pytest.raises(StoreError, match="invalid serving owner"):
            storage.initialize(owner)
    assert not list(storage.witness_directory.iterdir())
    assert not list(storage.directory.iterdir())


def test_first_install_can_only_resume_same_empty_policy(storage, monkeypatch):
    policy = storage.directory / "policy.json"
    witness = storage.witness_directory / "policy.witness"
    witness.unlink()
    with pytest.raises(FileExistsError):
        storage.initialize("operator")
    assert not witness.exists()
    policy.unlink()
    original = module._atomic

    def fail_policy(path, *args, **kwargs):
        if path == policy:
            raise OSError("injected initial write failure")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(module, "_atomic", fail_policy)
        with pytest.raises(OSError, match="initial write"):
            storage.initialize("owner")
    with pytest.raises(StoreError, match="witness"):
        storage.initialize("another")
    assert not policy.exists()
    storage.initialize("owner")
    assert storage.snapshot().revision == "1"
    change(storage, "add-bank", Bank("personal", USER.subject, "human"))
    policy.unlink()
    with pytest.raises(StoreError, match="witness"):
        storage.initialize("owner")
    assert not policy.exists()


def test_initial_install_retry_syncs_witness_before_exposing_policy(storage, monkeypatch):
    policy = storage.directory / "policy.json"
    witness = storage.witness_directory / "policy.witness"
    policy.unlink()
    witness.unlink()
    original = os.fsync

    def fail_witness_sync(fd):
        if os.path.samestat(storage.witness_directory.stat(), os.fstat(fd)):
            raise OSError("injected witness sync failure")
        original(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_witness_sync)
        for _ in range(2):
            with pytest.raises(OSError, match="witness sync"):
                storage.initialize("owner")
            assert witness.exists() and not policy.exists()
    storage.initialize("owner")
    assert storage.snapshot().revision == "1"


def test_policy_precommit_refusal_preserves_snapshot_and_reconciles(storage):
    bank = Bank('new-bank', 'service:new', 'service')
    receipt, scope = storage.preview(OWNER, 'add-bank', bank, expected_revision='1', expires_at=110)
    before = storage.snapshot()
    with pytest.raises(StoreError, match='authorization changed'):
        storage.apply(OWNER, 'add-bank', bank, receipt=receipt, scope=scope, now=NOW, precommit=lambda:False)
    assert storage.snapshot() == before
    assert storage.receipts.show(receipt, actor=OWNER.subject)['status'] == 'not_applied'

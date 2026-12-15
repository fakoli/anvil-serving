"""Connect memory decisions across stale projections and account replacement."""
from dataclasses import replace
import json

from datetime import datetime, timedelta, timezone
import os

import pytest

from anvil_serving.memory import store as module
from anvil_serving.memory.lifecycle import current_revision, personal_reenrollment_required, publish_personal, withdraw_personal
from anvil_serving.memory.policy import Bank, Grant, Principal, decide
from anvil_serving.memory.receipts import ReceiptStore
from anvil_serving.memory.store import PolicyReader, PolicyStore, StoreError
from anvil_serving.memory.identity import human_subject

from anvil_serving import memory_access
from anvil_serving.router.memory import MemoryError
from tests.router.test_memory_governance import NOW, OWNER as ACCOUNT, PERSON, SUBJECT, setup_router


def invoke(router, op, arguments, principal=PERSON, **fields):
    return router.dispatch({"alias": "memory.user", "operation": op, "arguments": arguments, **fields},
                           principal=principal)["result"]


def test_role_and_stale_access_file_do_not_widen_governed_router(monkeypatch):
    router, reader, _, calls = setup_router()
    legacy = {"admin": True, "default_bank": "shared", "banks": {"shared": ["recall", "detail"]}}
    monkeypatch.setattr(memory_access, "read", lambda _: {"users": {ACCOUNT: legacy}})
    assert router.aliases(PERSON) == ("memory.user",)
    assert invoke(router, "banks", {}) == {"default_bank": "home", "total": 1,
        "banks": [{"bank_id": "home", "operations": ["recall"]}]}
    assert invoke(router, "banks", {"native": True})["banks"] == []
    with pytest.raises(MemoryError) as denied:
        invoke(router, "recall", {"query": "facts"}, bank="shared")
    assert denied.value.status == 403
    assert not calls
    invoke(router, "recall", {"query": "facts"})
    assert len(calls) == 1 and "/banks/home/" in calls[0][0]
    original = reader.policy
    reader.policy = replace(original, grants=tuple(replace(g, revoked=True) for g in original.grants))
    assert router.aliases(PERSON) == () and not router.granted_operations(PERSON)
    with pytest.raises(MemoryError):
        invoke(router, "recall", {"query": "facts"})
    assert len(calls) == 1


def test_native_inventory_rechecks_account_and_authorized_operations():
    router, reader, _, calls = setup_router()
    native = Grant("native", SUBJECT, "human", "home", NOW,
                   operations=frozenset({"list", "detail"}), permanent=True)
    reader.policy = replace(reader.policy, grants=reader.policy.grants + (native,))
    inventory = invoke(router, "banks", {"native": True, "expected_principal": ACCOUNT})
    assert inventory["banks"] == [{"bank_id": "home", "operations": ["detail", "list", "recall"]}]
    assert "shared" not in json.dumps(inventory)
    for other in (replace(PERSON, memory_owner_recheck=lambda: False),
                  replace(PERSON, owner=(ACCOUNT, "1", "d" * 64))):
        assert router.aliases(other) == ()
        with pytest.raises(MemoryError):
            invoke(router, "banks", {"native": True}, principal=other)
    assert not calls


USER = "human:" + "a" * 64
OTHER = "human:" + "b" * 64
FENCE = "c" * 64
OWNER = Principal("owner", "management", True)


@pytest.fixture
def environment(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("protected lifecycle requires POSIX")
    monkeypatch.setattr(module, "_OWNER_UID", os.geteuid())
    monkeypatch.setattr(PolicyStore, "_root", lambda self: None)
    state, witness, receipts = (tmp_path / name for name in ("state", "witness", "receipts"))
    for path in (state, witness):
        path.mkdir(mode=0o750)
        path.chmod(0o750)
    receipts.mkdir(mode=0o700)
    receipt_store = ReceiptStore(receipts, initialize=True)
    store = PolicyStore(state, witness, reader_gid=state.stat().st_gid, receipts=receipt_store)
    store.initialize("owner")
    config = {"reader_gid": state.stat().st_gid, "policy": {"directory": str(state), "witness_directory": str(witness),
              "receipt_directory": str(receipts), "owner": "owner"}}
    return config, store


def publish(config, principal=USER, fence=FENCE, bank="personal", operations=("recall", "retain"), **kwargs):
    return publish_personal(config, principal, fence, bank, operations,
                            expected_revision=kwargs.pop("revision", current_revision(config)), **kwargs)


def direct(store, action, value):
    import time
    now = datetime.now(timezone.utc)
    receipt, scope = store.preview(OWNER, action, value, expected_revision=store.snapshot().revision,
                                   expires_at=int(time.time()) + 300)
    return store.apply(OWNER, action, value, receipt=receipt, scope=scope, now=now)


def test_active_personal_operations_change_without_reviving_grants(environment):
    config, store = environment
    subject = publish(config)["subject"]
    direct(store, "add-bank", Bank("other", "human:other", "human"))
    direct(store, "grant", Grant("borrow", subject, "human", "other", datetime.now(timezone.utc), permanent=True))
    direct(store, "revoke", "borrow")
    first = store._document()["humans"][0]["home_grant"]
    assert publish(config, operations=("recall", "invalidate", "detail"))["operations"] == ["detail", "invalidate", "recall"]
    second = store._document()["humans"][0]["home_grant"]
    assert first != second
    assert publish(config, operations=("recall", "list"))["operations"] == ["list", "recall"]
    document = store._document()
    assert all(next(g for g in document["grants"] if g["grant_id"] == key)["revoked"] for key in (first, second, "borrow"))
    actor = Principal(subject, "human", True)
    now = datetime.now(timezone.utc)
    assert not decide(store.snapshot(), actor, "personal", "invalidate", now=now)["allowed"]
    assert decide(store.snapshot(), actor, "personal", "list", now=now)["allowed"]
    assert not decide(store.snapshot(), actor, "other", "recall", now=now, grant_id="borrow")["allowed"]


def test_resume_status_uses_verified_binding_and_current_revision(environment):
    config, _ = environment
    revision = current_revision(config)
    assert not personal_reenrollment_required(config, USER, FENCE, expected_revision=revision)
    publish(config)
    assert not personal_reenrollment_required(config, USER, FENCE, expected_revision=current_revision(config))


def test_connect_publish_retry_uses_current_withdrawal_state(environment, monkeypatch, tmp_path):
    from anvil_serving.connect import manage, user_memory
    from anvil_serving.memory import lifecycle

    config, store = environment
    config["access_file"] = str(tmp_path / "access.json")
    data = {"memory": config}
    prepared = {"principal": USER, "bank": "personal", "default_bank": "personal", "shared": False,
                "ready": True, "grant": {"admin": False, "default_bank": "personal",
                                         "banks": {"personal": ["recall", "retain"]}}}
    monkeypatch.setattr(user_memory, "_publish", lambda *_: None)
    user_memory.publish_grant(data, prepared, fence=FENCE, expected_revision=current_revision(config), reenroll=True)
    withdraw_personal(config, USER, expected_revision=current_revision(config))
    original = lifecycle.publish_personal
    monkeypatch.setattr(lifecycle, "publish_personal", lambda *_args, **_kwargs: (_ for _ in ()).throw(StoreError("failed")))
    with pytest.raises(manage.ManageError):
        user_memory.publish_grant(data, prepared, fence=FENCE, expected_revision=current_revision(config), reenroll=True)
    monkeypatch.setattr(lifecycle, "publish_personal", original)
    with pytest.raises(manage.ManageError):
        user_memory.publish_grant(data, prepared, fence=FENCE, expected_revision=current_revision(config))
    assert store._document()["withdrawn"]
    user_memory.publish_grant(data, prepared, fence=FENCE, expected_revision=current_revision(config), reenroll=True)
    assert store._document()["withdrawn"] == []
    withdraw_personal(config, USER, expected_revision=current_revision(config))
    revision = current_revision(config)
    assert personal_reenrollment_required(config, USER, FENCE, expected_revision=revision)
    with pytest.raises(StoreError, match="identity changed"):
        personal_reenrollment_required(config, USER, "d" * 64, expected_revision=revision)
    with pytest.raises(StoreError, match="stale"):
        personal_reenrollment_required(config, USER, FENCE, expected_revision="1")
    publish(config, reenroll=True)
    assert not personal_reenrollment_required(config, USER, FENCE, expected_revision=current_revision(config))


def test_withdraw_and_approved_reenrollment_never_restore_borrowed(environment):
    config, store = environment
    first = publish(config)
    subject = first["subject"]
    direct(store, "add-bank", Bank("other", "human:other", "human"))
    direct(store, "grant", Grant("borrow", subject, "human", "other", datetime.now(timezone.utc), permanent=True))
    stale_revision = current_revision(config)
    result = withdraw_personal(config, USER, expected_revision=stale_revision)
    policy = store.snapshot()
    actor = Principal(subject, "human", True)
    now = datetime.now(timezone.utc)
    assert not decide(policy, actor, "other", "recall", now=now, grant_id="borrow")["allowed"]
    with pytest.raises(StoreError, match="stale"):
        publish(config, revision=stale_revision)
    with pytest.raises(StoreError, match="explicit"):
        publish(config)
    resumed = publish(config, operations=("recall", "reflect"), reenroll=True)
    assert resumed["operations"] == ["recall"]
    assert result["operations"] == []
    now = datetime.now(timezone.utc)
    assert not decide(store.snapshot(), actor, "other", "recall", now=now, grant_id="borrow")["allowed"]
    assert decide(store.snapshot(), actor, "personal", "recall", now=now)["allowed"]
    assert not decide(store.snapshot(), actor, "personal", "reflect", now=now)["allowed"]


def test_manual_revoke_is_not_revived_by_repeat_or_suspend_resume(environment):
    config, store = environment
    publish(config)
    grant_id = store._document()["humans"][0]["home_grant"]
    direct(store, "revoke", grant_id)
    with pytest.raises(StoreError, match="revoked"):
        publish(config)
    withdraw_personal(config, USER, expected_revision=current_revision(config))
    with pytest.raises(StoreError, match="previously authorized"):
        publish(config, reenroll=True)


@pytest.mark.parametrize("owner_action", ["withdraw", "revoke"])
def test_owner_action_after_personal_suspend_prevents_automatic_resume(environment, owner_action):
    config, store = environment
    subject = publish(config)["subject"]
    home_grant = store._document()["humans"][0]["home_grant"]
    withdraw_personal(config, USER, expected_revision=current_revision(config))
    assert store._document()["humans"][0]["resume_operations"]
    direct(store, owner_action, home_grant if owner_action == "revoke" else subject)
    assert store._document()["humans"][0]["resume_operations"] == []
    with pytest.raises(StoreError, match="previously authorized"):
        publish(config, reenroll=True)
    assert not decide(store.snapshot(), Principal(subject, "human", True), "personal", "recall",
                      now=datetime.now(timezone.utc))["allowed"]


def test_revoke_borrowed_grant_does_not_cancel_personal_resume(environment):
    config, store = environment
    subject = publish(config)["subject"]
    direct(store, "add-bank", Bank("other", "human:other", "human"))
    direct(store, "grant", Grant("borrow", subject, "human", "other", datetime.now(timezone.utc), permanent=True))
    withdraw_personal(config, USER, expected_revision=current_revision(config))
    direct(store, "revoke", "borrow")
    assert publish(config, reenroll=True)["operations"] == ["recall", "retain"]
    assert not decide(store.snapshot(), Principal(subject, "human", True), "other", "recall",
                      now=datetime.now(timezone.utc), grant_id="borrow")["allowed"]


def test_identity_fence_and_bank_cannot_be_reused(environment):
    config, store = environment
    first = publish(config)
    with pytest.raises(StoreError, match="identity or bank"):
        publish(config, fence="d" * 64)
    with pytest.raises(StoreError, match="identity or bank"):
        publish(config, bank="other")
    with pytest.raises(StoreError, match="existing bank"):
        publish(config, principal=OTHER)
    second = publish(config, principal=OTHER, bank="other")
    withdraw_personal(config, USER, expected_revision=current_revision(config))
    policy = store.snapshot()
    assert decide(policy, Principal(second["subject"], "human", True), "other", "recall", now=datetime.now(timezone.utc))["allowed"]
    assert first["subject"] != second["subject"]


def test_withdraw_is_repeatable_without_fence_and_unknown_identity_fails(environment):
    config, _ = environment
    publish(config)
    first = withdraw_personal(config, USER, expected_revision=current_revision(config))
    second = withdraw_personal(config, USER, expected_revision=current_revision(config))
    assert first["subject"] == second["subject"] and second["operations"] == []
    with pytest.raises(StoreError, match="binding unavailable"):
        withdraw_personal(config, OTHER, expected_revision=current_revision(config))


def test_managed_key_readiness_uses_authority_and_current_fence(environment):
    config, store = environment
    publish(config)

    def read(fence):
        return memory_access.personal_grant(config["policy"], config["reader_gid"], USER, fence)

    assert read(FENCE) == {"admin": False, "default_bank": "personal",
                           "banks": {"personal": ["recall", "retain"]}}
    with pytest.raises(PermissionError):
        read("f" * 64)
    direct(store, "revoke", store._document()["humans"][0]["home_grant"])
    with pytest.raises(PermissionError):
        read(FENCE)


def test_key_rotation_uses_enrollment_projection_with_extra_home_grants(environment, tmp_path, monkeypatch):
    import contextlib
    import io
    import sys
    from types import SimpleNamespace
    from anvil_serving.connect import manage, user_memory_key, users
    from anvil_serving.router import config as router_config, connect_keys, key_container, keys

    config, store = environment
    subject = publish(config)["subject"]
    now = datetime.now(timezone.utc)
    direct(store, "grant", Grant("extra", subject, "human", "personal", now - timedelta(minutes=1),
                                 frozenset({"list"}), expires_at=now + timedelta(hours=1)))
    direct(store, "grant", Grant("expired", subject, "human", "personal", now - timedelta(hours=2),
                                 frozenset({"detail"}), expires_at=now - timedelta(hours=1)))
    projection = {"admin": False, "default_bank": "personal", "banks": {"personal": ["recall", "retain"]}}
    assert memory_access.personal_grant(config["policy"], config["reader_gid"], USER, FENCE) == projection
    actor = Principal(subject, "human", True)
    assert decide(store.snapshot(), actor, "personal", "list", now=now)["allowed"]
    assert not decide(store.snapshot(), actor, "personal", "detail", now=now)["allowed"]

    access_path = tmp_path / "access.json"
    access_path.write_text(json.dumps({"schema": memory_access.SCHEMA, "users": {USER: projection}}))
    access_path.chmod(0o640)
    config["access_file"] = str(access_path)
    key_path = tmp_path / "router" / "keys.sqlite3"
    key_store = keys.KeyStore.initialize(key_path)
    connect_keys.migrate(key_store)
    config["router"] = {"container": "router", "store_path": str(key_path), "key_directory": str(tmp_path / "userkeys")}
    data = {"memory": config, "gateway": {"oidc": {"issuer": "https://auth.example.test"}, "gateway": {}}}
    generation = [1]
    monkeypatch.setattr(users, "_principal", lambda *_: USER)
    def native(_data, _manifest, request, _runner):
        if request["operation"] == "human-inspect":
            return {"operation": "human-inspect", "found": True, "human": {
                "id": USER, "username": "owner", "disabled": False, "generation": generation[0]}}
        return {"operation": "human-router-identity", "principal": USER, "generation": generation[0], "epoch": FENCE}
    monkeypatch.setattr(users, "_human_admin_read", native)
    monkeypatch.setattr(manage, "_safe_root_ancestors", lambda *_: None)
    monkeypatch.setattr(user_memory_key.key_container, "_container_id", lambda *_: "c" * 64)
    monkeypatch.setattr(router_config, "load_server_config", lambda *_args, **_kwargs: SimpleNamespace(
        api_keys_path=str(key_path), connect_check_env="SYNTHETIC_CHECK", connect_home_url="https://home.example.test"))
    monkeypatch.setattr(router_config, "load", lambda *_: SimpleNamespace(
        memory_routes=[SimpleNamespace(alias="memory.user", access_file=str(access_path))],
        memory_policy=SimpleNamespace(directory=config["policy"]["directory"],
            witness_directory=config["policy"]["witness_directory"], reader_gid=config["reader_gid"])))
    monkeypatch.setenv("SYNTHETIC_CHECK", "synthetic-check")
    monkeypatch.setattr(connect_keys, "principal_checker", lambda *_: lambda *_actor: True)
    def invoke(_container, payload):
        output = io.StringIO()
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        with contextlib.redirect_stdout(output):
            assert key_container.main() == 0
        return json.loads(output.getvalue())
    monkeypatch.setattr(user_memory_key.key_container, "_invoke", invoke)
    first = user_memory_key.provision(data, "unused", "owner", "subject", apply=True)
    generation[0] = 2
    direct(store, "revoke", "extra")
    second = user_memory_key.provision(data, "unused", "owner", "subject", apply=True)
    assert first["key_id"] != second["key_id"]
    assert memory_access.read(str(access_path))["users"][USER] == projection
    assert not decide(store.snapshot(), actor, "personal", "list", now=datetime.now(timezone.utc))["allowed"]


def test_explicit_unenrolled_withdrawal_requires_current_authority(environment):
    config, store = environment
    revision = current_revision(config)
    with pytest.raises(StoreError, match="binding unavailable"):
        withdraw_personal(config, USER, expected_revision=revision)
    with pytest.raises(StoreError, match="invalid Connect principal"):
        withdraw_personal(config, "bad", expected_revision=revision, allow_unenrolled=True)
    with pytest.raises(StoreError, match="invalid unenrolled"):
        withdraw_personal(config, USER, expected_revision=revision, allow_unenrolled="true")
    wrong_owner = {**config, "policy": {**config["policy"], "owner": "other"}}
    with pytest.raises(StoreError, match="serving owner"):
        withdraw_personal(wrong_owner, USER, expected_revision=revision, allow_unenrolled=True)
    result = withdraw_personal(config, USER, expected_revision=revision, allow_unenrolled=True)
    assert result["subject"] is None and result["bank"] is None and result["operations"] == []
    with pytest.raises(StoreError, match="stale"):
        withdraw_personal(config, USER, expected_revision=revision, allow_unenrolled=True)
    assert result["revision"] == store.snapshot().revision


def test_unbound_human_grants_are_inert_and_cannot_be_adopted(environment):
    config, store = environment
    subject = human_subject(USER, FENCE)
    direct(store, "add-bank", Bank("other", "human:other", "human"))
    direct(store, "grant", Grant("old", subject, "human", "other", datetime.now(timezone.utc), permanent=True))
    reader = PolicyReader(store.directory, store.witness_directory, reader_gid=config["reader_gid"])
    actor = Principal(subject, "human", True)
    now = datetime.now(timezone.utc)
    assert not decide(reader.snapshot(), actor, "other", "recall", now=now, grant_id="old")["allowed"]
    assert decide(module._policy(store._document()), actor, "other", "recall", now=now, grant_id="old")["allowed"]
    absent = withdraw_personal(config, USER, expected_revision=current_revision(config), allow_unenrolled=True)
    assert absent["subject"] is None
    with pytest.raises(StoreError, match="historical identity"):
        publish(config)
    assert not decide(reader.snapshot(), actor, "other", "recall", now=now, grant_id="old")["allowed"]


def test_router_cannot_use_unbound_human_with_real_policy_reader(environment):
    config, store = environment
    direct(store, "add-bank", Bank("other", "human:other", "human"))
    direct(store, "grant", Grant("orphan", SUBJECT, "human", "other", datetime.now(timezone.utc), permanent=True))
    router, _, _, calls = setup_router()
    router._policy_reader = PolicyReader(store.directory, store.witness_directory, reader_gid=config["reader_gid"])
    assert router.granted_operations(PERSON) == {}
    with pytest.raises(MemoryError):
        router.dispatch({"grant_id": "orphan", "operation": "recall", "arguments": {"query": "x"}}, principal=PERSON)
    assert not calls


def test_fence_refuses_null_native_identity(monkeypatch):
    from anvil_serving.connect import manage, users

    monkeypatch.setattr(users, "_human_admin_read", lambda *_: {"found": True, "human": None})
    with pytest.raises(manage.ManageError, match="Enabled native"):
        users._memory_identity_fence({"gateway": {"gateway": {}}}, "unused", "user", USER, None)


@pytest.mark.parametrize("key,value", [("principal", ""), ("fence", 1), ("starts_at", None), ("starts_at", "yesterday")])
def test_invalid_personal_inputs_are_store_errors(environment, key, value):
    _, store = environment
    payload = {"principal": USER, "fence": FENCE, "starts_at": datetime.now(timezone.utc).isoformat(),
               "operations": ["recall"], "bank": "personal", "grant_id": "home", "reenroll": False}
    payload[key] = value
    with pytest.raises(StoreError, match="invalid personal enrollment"):
        store._transition(store._document(), "personal-publish", payload)



def test_generic_resume_cannot_consume_personal_reenrollment(environment):
    config, store = environment
    subject = publish(config)["subject"]
    withdraw_personal(config, USER, expected_revision=current_revision(config))
    before = store._document()
    with pytest.raises(StoreError, match="explicit Connect"):
        direct(store, "resume", subject)
    assert store._document() == before
    assert publish(config, reenroll=True)["subject"] == subject

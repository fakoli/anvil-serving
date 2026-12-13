"""Interrupted provisioning retries safely, and shared banks are never adopted."""
import json
import os
import http.client
import http.server
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from anvil_serving import memory_access
from anvil_serving.connect import manage, memory_backend, user_delete, user_memory, users
from tests.router.key_fixtures import tmp_path as tmp_path

# Connect refuses native user-memory provisioning and its CLI outside Linux amd64.
connect_native = pytest.mark.skipif(not manage.supported_platform(), reason="Connect native operations require Linux amd64")


@pytest.fixture
def personal_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(manage, "_safe_root_ancestors", lambda *_: None)
    token = tmp_path / "token"; token.write_text("test-token"); token.chmod(0o600)
    directory = tmp_path / "access"; directory.mkdir(mode=0o750); directory.chmod(0o750)
    data = {"gateway": {"oidc": {"issuer": "https://auth.example.test"}}, "memory": {
        "base_url": "http://127.0.0.1:8888", "auth_file": str(token),
        "access_file": str(directory / "access.json"), "default_banks": {},
        "shared_banks": {}, "reader_gid": os.getegid()}}
    banks = {}; configs = {}; calls = []
    def transport(url, *, data, method, **_):
        parsed = urlsplit(url)
        target = parsed.path
        calls.append((target, method))
        if target == "/v1/default/banks":
            query = parse_qs(parsed.query)
            offset, limit = int(query["offset"][0]), int(query["limit"][0])
            result = {"banks": list(banks.values())[offset:offset + limit], "total": len(banks),
                      "offset": offset, "limit": limit}
        elif target.startswith("/anvil/protected-banks/") and method == "GET":
            bank = target.rsplit("/", 1)[1]
            result = {"name": banks[bank]["name"], **configs[bank]}
        elif target.startswith("/anvil/protected-banks/") and method == "PUT":
            bank = target.rsplit("/", 1)[1]
            assert bank not in banks
            result = json.loads(data)
            assert data == json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
            banks[bank] = {"bank_id": bank, "name": result["name"]}
            configs[bank] = {"memory_defense": result["memory_defense"]}
        else:
            bank = target.split("/")[4]
            if method == "PUT":
                banks[bank] = {"bank_id": bank, **json.loads(data)}; result = banks[bank]
            elif method == "PATCH":
                configs[bank] = json.loads(data)["updates"]; result = {}
            else:
                result = {"bank_id": bank, "config": configs[bank], "overrides": configs[bank]}
        return json.dumps(result).encode()
    monkeypatch.setattr(memory_backend, "request", transport)
    subject = "owner-subject"
    principal = users._principal(data["gateway"]["oidc"]["issuer"], subject)
    result = user_memory.provision(data, "owner", subject, admin=False)
    return SimpleNamespace(data=data, banks=banks, calls=calls, subject=subject, principal=principal,
        bank=result["bank"], receipt=directory / ("." + principal.removeprefix("human:") + ".creation.json"))


@pytest.mark.parametrize("damage", ["missing_receipt", "wrong_principal", "wrong_marker", "missing_bank"])
@connect_native
def test_personal_opt_in_requires_existing_exact_receipt_and_live_ownership(personal_memory, monkeypatch, damage):
    fixture = personal_memory
    fixture.data["memory"]["shared_banks"] = {"owner": {fixture.bank: ["list", "invalidate"]}}
    if damage == "missing_receipt":
        fixture.receipt.unlink()
        monkeypatch.setattr(user_memory.secrets, "token_hex", lambda _: fixture.bank.removeprefix("user-"))
    elif damage == "wrong_principal":
        value = json.loads(fixture.receipt.read_bytes()); value["principal"] = "human:" + "f" * 64
        fixture.receipt.write_text(json.dumps(value))
    elif damage == "wrong_marker":
        fixture.banks[fixture.bank]["name"] = "someone else's bank"
    else:
        del fixture.banks[fixture.bank]
    user_memory.quarantine(fixture.data, fixture.subject)
    before = len(fixture.calls)
    with pytest.raises(manage.ManageError, match="bank access remains closed"):
        user_memory.provision(fixture.data, "owner", fixture.subject, admin=False)
    assert fixture.principal not in memory_access.read(fixture.data["memory"]["access_file"])["users"]
    assert all(method == "GET" for _, method in fixture.calls[before:])


@connect_native
def test_other_accounts_personal_bank_remains_an_explicit_shared_grant(personal_memory):
    fixture = personal_memory
    receipt = fixture.receipt.read_bytes()
    fixture.data["memory"]["shared_banks"] = {"other": {fixture.bank: ["list"]}}
    fixture.data["memory"]["default_banks"] = {"other": fixture.bank}
    before = len(fixture.calls)
    result = user_memory.provision(fixture.data, "other", "other-subject", admin=False)
    principal = users._principal(fixture.data["gateway"]["oidc"]["issuer"], "other-subject")
    grant = memory_access.read(fixture.data["memory"]["access_file"])["users"][principal]
    assert result["bank"] != fixture.bank and result["shared"]
    assert grant["banks"][fixture.bank] == ["list"]
    assert grant["banks"][result["bank"]] == sorted(memory_access.LEGACY_OPERATIONS)
    assert fixture.receipt.read_bytes() == receipt
    assert all(fixture.bank not in target for target, method in fixture.calls[before:] if method != "GET")


@connect_native
def test_governed_reprovision_uses_verified_identity_and_keeps_borrowed_grants(personal_memory, monkeypatch):
    from anvil_serving.memory import lifecycle
    from anvil_serving.connect import user_memory_key

    fixture = personal_memory
    fixture.data["gateway"]["gateway"] = {}
    fixture.data["memory"].update(policy={}, router={})
    calls = []
    monkeypatch.setattr(user_memory, "governed_enrollment", lambda *_: (calls.append("revision") or True, "7"))
    monkeypatch.setattr(users, "_human_set", lambda *_: calls.append("human-set"))

    def read(_data, _manifest, payload, _runner):
        calls.append(payload["operation"])
        if payload["operation"] == "human-inspect":
            return {"operation": "human-inspect", "found": True, "human": {
                "id": fixture.principal, "username": "owner", "disabled": False, "generation": 3}}
        assert payload["expected_generation"] == 3
        return {"operation": "human-router-identity", "principal": fixture.principal,
                "generation": 3, "epoch": "a" * 64}

    def publish(memory, principal, fence, bank, operations, *, expected_revision, reenroll):
        calls.append("publish")
        assert (principal, fence, bank, expected_revision, reenroll) == (
            fixture.principal, "a" * 64, fixture.bank, "7", False)
        return {"operations": operations}

    monkeypatch.setattr(users, "_human_admin_read", read)
    monkeypatch.setattr(lifecycle, "publish_personal", publish)
    monkeypatch.setattr(lifecycle, "personal_reenrollment_required", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(lifecycle, "withdraw_personal", lambda *_args, **_kwargs: pytest.fail("rotation withdrew grants"))
    monkeypatch.setattr(user_memory_key, "provision", lambda *_args, **_kwargs: {"ready": True})
    result = {}
    users._set_user_access(fixture.data, "unused", "owner", fixture.subject,
                           {"groups": ["admins"]}, {}, None, result)
    grant = memory_access.read(fixture.data["memory"]["access_file"])["users"][fixture.principal]
    assert grant["admin"] is False and set(grant["banks"]) == {fixture.bank}
    assert calls == ["revision", "human-set", "human-inspect", "human-router-identity", "publish"]


@connect_native
def test_unenrolled_account_sets_identity_without_provisioning_and_stale_intent_holds(personal_memory, tmp_path, monkeypatch):
    from anvil_serving.memory import lifecycle, store as policy_module
    from anvil_serving.memory.receipts import ReceiptStore
    from anvil_serving.memory.store import PolicyStore
    from anvil_serving.connect import user_memory_key

    fixture = personal_memory
    fixture.receipt.unlink()
    state, witness, receipts = (tmp_path / name for name in ('state', 'witness', 'receipts'))
    for path in (state, witness):
        path.mkdir(mode=0o750); path.chmod(0o750)
    receipts.mkdir(mode=0o700)
    monkeypatch.setattr(policy_module, '_OWNER_UID', os.geteuid())
    monkeypatch.setattr(PolicyStore, '_root', lambda self: None)
    receipt_store = ReceiptStore(receipts, initialize=True)
    store = PolicyStore(state, witness, reader_gid=os.getegid(), receipts=receipt_store)
    store.initialize('owner')
    fixture.data['memory'].update(policy={'directory':str(state), 'witness_directory':str(witness),
        'receipt_directory':str(receipts), 'owner':'owner'}, router={})
    monkeypatch.setattr(lifecycle, '_store', lambda _memory: (store, policy_module.Principal('owner', 'management', True)))
    calls = []
    monkeypatch.setattr(users, '_human_set', lambda *_: calls.append('human-set'))
    monkeypatch.setattr(user_memory, 'provision', lambda *_a, **_k: pytest.fail('unexpected bank provisioning'))
    monkeypatch.setattr(user_memory_key, 'provision', lambda *_a, **_k: pytest.fail('unexpected key issuance'))
    result = {}
    users._set_user_access(fixture.data, 'unused', 'owner', fixture.subject, {'groups':[]}, None, None, result)
    assert calls == ['human-set'] and result['memory'] == {'enrolled': False}
    assert fixture.principal not in memory_access.read(fixture.data['memory']['access_file'])['users']
    assert not fixture.receipt.exists() and store._document().get('humans', []) == []
    fixture.receipt.write_text('{"stale":true}'); fixture.receipt.chmod(0o600)
    with pytest.raises(manage.ManageError, match='inspect policy and receipts'):
        users._set_user_access(fixture.data, 'unused', 'owner', fixture.subject, {'groups':[]}, {}, None, {})
    assert calls == ['human-set'] and store._document().get('humans', []) == []
    lifecycle.publish_personal(fixture.data['memory'], fixture.principal, 'a' * 64, fixture.bank,
                               ['recall'], expected_revision=store.snapshot().revision)
    with pytest.raises(manage.ManageError, match='inspect policy and receipts'):
        users._set_user_access(fixture.data, 'unused', 'owner', fixture.subject, {'groups':[]}, {}, None, {})
    assert calls == ['human-set']


@connect_native
def test_governed_publication_refuses_shared_override_and_stale_identity(personal_memory, monkeypatch):
    from anvil_serving.memory import lifecycle

    fixture = personal_memory
    fixture.data["gateway"]["gateway"] = {}
    fixture.data["memory"].update(policy={}, router={})
    fixture.data["memory"]["shared_banks"] = {"owner": {"shared": ["recall"]}}
    with pytest.raises(manage.ManageError, match="bank access remains closed"):
        user_memory.provision(fixture.data, "owner", fixture.subject, admin=True, publish=False)
    fixture.data["memory"]["shared_banks"] = {}
    monkeypatch.setattr(user_memory, "governed_enrollment", lambda *_: (True, "7"))
    monkeypatch.setattr(users, "_human_set", lambda *_: None)
    def stale(_data, _manifest, payload, _runner):
        if payload["operation"] == "human-inspect":
            return {"operation": "human-inspect", "found": True, "human": {
                "id": fixture.principal, "username": "owner", "disabled": False, "generation": 3}}
        return {"operation": "human-router-identity", "principal": fixture.principal,
                "generation": 4, "epoch": "a" * 64}
    monkeypatch.setattr(users, "_human_admin_read", stale)
    monkeypatch.setattr(lifecycle, "publish_personal", lambda *_args, **_kwargs: pytest.fail("stale identity published"))
    with pytest.raises(manage.ManageError, match="identity changed"):
        users._set_user_access(fixture.data, "unused", "owner", fixture.subject,
                               {"groups": []}, {}, None, {})
    assert fixture.principal not in memory_access.read(fixture.data["memory"]["access_file"])["users"]


@connect_native
def test_governed_withdraw_happens_before_projection_removal_and_fails_redacted(personal_memory, monkeypatch):
    from anvil_serving.memory import lifecycle

    fixture = personal_memory
    fixture.data["memory"]["policy"] = {}
    monkeypatch.setattr(lifecycle, "current_revision", lambda _: "9")
    def fail(_memory, _principal, *, expected_revision, allow_unenrolled):
        assert expected_revision == "9"
        assert fixture.principal in memory_access.read(fixture.data["memory"]["access_file"])["users"]
        raise RuntimeError("secret backend detail")
    monkeypatch.setattr(lifecycle, "withdraw_personal", fail)
    with pytest.raises(manage.ManageError, match="inspect policy and receipts") as error:
        user_memory.quarantine_principal(fixture.data, fixture.principal)
    assert error.value.may_have_executed
    assert "secret backend detail" not in str(error.value)
    assert fixture.principal in memory_access.read(fixture.data["memory"]["access_file"])["users"]
    monkeypatch.setattr(lifecycle, "withdraw_personal", lambda *_args, **_kwargs: {})
    user_memory.quarantine_principal(fixture.data, fixture.principal)
    assert fixture.principal not in memory_access.read(fixture.data["memory"]["access_file"])["users"]


@connect_native
@pytest.mark.parametrize("failure_phase", ["preflight", "projection"])
def test_governed_withdrawal_reports_failure_phase_redacted(personal_memory, monkeypatch, failure_phase):
    from anvil_serving.memory import lifecycle

    fixture = personal_memory
    fixture.data["memory"]["policy"] = {}
    calls = []

    def revision(_memory):
        calls.append("preflight")
        if failure_phase == "preflight":
            raise RuntimeError("private revision failure")
        return "9"

    def withdraw(_memory, principal, *, expected_revision, allow_unenrolled):
        calls.append("withdrawal")
        assert (principal, expected_revision, allow_unenrolled) == (fixture.principal, "9", True)

    def fail_projection(*_args):
        calls.append("projection")
        raise OSError("private projection failure")

    monkeypatch.setattr(lifecycle, "current_revision", revision)
    monkeypatch.setattr(lifecycle, "withdraw_personal", withdraw)
    monkeypatch.setattr(user_memory, "_publish", fail_projection)
    with pytest.raises(manage.ManageError) as error:
        user_memory.quarantine_principal(fixture.data, fixture.principal, allow_unenrolled=True)
    assert error.value.may_have_executed is (failure_phase == "projection")
    assert "private" not in str(error.value)
    assert calls == (["preflight", "withdrawal", "projection"] if failure_phase == "projection" else ["preflight"])
    assert fixture.principal in memory_access.read(fixture.data["memory"]["access_file"])["users"]


@connect_native
def test_governed_delete_rejects_stale_generation_before_withdrawal(personal_memory, tmp_path, monkeypatch):
    from anvil_serving.memory import lifecycle

    fixture = personal_memory
    fixture.data["memory"]["policy"] = {}
    fixture.data["gateway"]["state_directory"] = str(tmp_path)
    monkeypatch.setattr(lifecycle, "current_revision", lambda _: "9")
    monkeypatch.setattr(users, "role_identity", lambda *_: (os.geteuid(), os.getegid()))
    monkeypatch.setattr(manage, "_safe_private_runtime_directory", lambda *_: None)
    monkeypatch.setattr(lifecycle, "withdraw_personal", lambda *_args, **_kwargs: pytest.fail("stale withdrawal"))
    def admin(_manifest, *, request_path, output_path, **_kwargs):
        request = json.loads(request_path.read_text())
        assert request["operation"] == "human-inspect"
        output_path.write_text(json.dumps({"operation": "human-inspect", "found": True,
            "human": {"id": fixture.principal, "generation": 4}}))
        output_path.chmod(0o600)
    monkeypatch.setattr(manage, "admin", admin)
    with pytest.raises(manage.ManageError, match="identity changed"):
        users._human_admin_read(fixture.data, "unused", {"operation": "human-delete-prepare",
            "principal": fixture.principal, "expected_generation": 3}, None)
    assert fixture.principal in memory_access.read(fixture.data["memory"]["access_file"])["users"]


@connect_native
@pytest.mark.parametrize("response", [None, [], {"operation": "human-inspect", "found": True, "human": None},
                                      {"operation": "human-inspect", "found": True, "human": []}])
def test_delete_prepare_holds_on_malformed_native_identity(personal_memory, tmp_path, monkeypatch, response):
    from anvil_serving.memory import lifecycle

    fixture = personal_memory
    fixture.data["memory"]["policy"] = {}
    fixture.data["gateway"]["state_directory"] = str(tmp_path)
    monkeypatch.setattr(lifecycle, "current_revision", lambda _: "9")
    monkeypatch.setattr(lifecycle, "withdraw_personal", lambda *_args, **_kwargs: pytest.fail("unverified withdrawal"))
    monkeypatch.setattr(users, "role_identity", lambda *_: (os.geteuid(), os.getegid()))
    monkeypatch.setattr(manage, "_safe_private_runtime_directory", lambda *_: None)
    def admin(_manifest, *, request_path, output_path, **_kwargs):
        assert json.loads(request_path.read_text())["operation"] == "human-inspect"
        output_path.write_text(json.dumps(response))
        output_path.chmod(0o600)
    monkeypatch.setattr(manage, "admin", admin)
    with pytest.raises(manage.ManageError, match="identity changed|response is invalid") as error:
        users._human_admin_read(fixture.data, "unused", {"operation": "human-delete-prepare",
            "principal": fixture.principal, "expected_generation": 3}, None)
    assert not error.value.may_have_executed
    assert fixture.principal in memory_access.read(fixture.data["memory"]["access_file"])["users"]


@connect_native
@pytest.mark.parametrize("operation,found", [("human-suspend", True), ("human-suspend", False),
    ("human-delete-prepare", True), ("human-delete-prepare-absent", False)])
@pytest.mark.parametrize("enrolled", [False, True])
@pytest.mark.parametrize("operator", [False, True])
def test_unenrolled_verified_account_does_not_block_suspend_or_delete(personal_memory, tmp_path, monkeypatch,
                                                                   operation, found, enrolled, operator):
    from anvil_serving.memory import lifecycle

    fixture = personal_memory
    fixture.data["memory"]["policy"] = {}
    fixture.data["gateway"]["gateway"] = {"browser_administration": {
        "operators": [fixture.principal] if operator else []}}
    fixture.data["gateway"]["state_directory"] = str(tmp_path)
    monkeypatch.setattr(users, "role_identity", lambda *_: (os.geteuid(), os.getegid()))
    monkeypatch.setattr(manage, "_safe_private_runtime_directory", lambda *_: None)
    events = []
    monkeypatch.setattr(lifecycle, "current_revision", lambda _: events.append("revision") or "9")
    def withdraw(_memory, principal, *, expected_revision, allow_unenrolled):
        assert (principal, expected_revision, allow_unenrolled) == (fixture.principal, "9", True)
        events.append("withdraw")
        return {"operations": [], "applied": enrolled}
    monkeypatch.setattr(lifecycle, "withdraw_personal", withdraw)
    def admin(_manifest, *, request_path, output_path=None, **_kwargs):
        request = json.loads(request_path.read_text())
        events.append(request["operation"])
        if output_path is not None:
            value = {"operation": request["operation"]}
            if request["operation"] in {"human-inspect", "operator-inspect"}:
                value.update(found=found, human={"id": fixture.principal, "generation": 3} if found else {})
            else:
                value["deletion"] = {"request_id": request["request_id"], "principal": fixture.principal,
                    "username": request.get("username", "owner"), "generation": 2,
                    "epoch": "b" * 64, "digest": "c" * 64, "complete": False}
            output_path.write_text(json.dumps(value))
            output_path.chmod(0o600)
            return {}
        return {"applied": True}
    monkeypatch.setattr(manage, "admin", admin)
    if operation == "human-suspend":
        assert users._human_admin(fixture.data, "unused", {"operation": operation, "subject": fixture.subject}, None)["applied"]
    else:
        request = {"operation": operation, "principal": fixture.principal,
                   "request_id": "11111111-1111-4111-8111-111111111111"}
        if found:
            request["expected_generation"] = 3
        else:
            request["username"] = "owner"
        assert users._human_admin_read(fixture.data, "unused", request, None)["operation"] == operation
    inspection = "operator-inspect" if operator and operation == "human-suspend" else "human-inspect"
    assert events == ["revision", inspection, "withdraw", operation]
    assert fixture.principal not in memory_access.read(fixture.data["memory"]["access_file"])["users"]


@connect_native
@pytest.mark.parametrize("wrong_operation", [False, True])
def test_operator_suspend_rejects_unverified_native_identity(personal_memory, monkeypatch, wrong_operation):
    from anvil_serving.memory import lifecycle

    fixture = personal_memory
    fixture.data["memory"]["policy"] = {}
    fixture.data["gateway"]["gateway"] = {"browser_administration": {"operators": [fixture.principal]}}
    monkeypatch.setattr(lifecycle, "current_revision", lambda _: "9")
    def inspect(_data, _manifest, request, _runner):
        assert request == {"operation": "operator-inspect", "principal": fixture.principal}
        return {"operation": "human-inspect" if wrong_operation else "operator-inspect", "found": True,
                "human": {"id": fixture.principal if wrong_operation else "human:" + "f" * 64, "generation": 3}}
    monkeypatch.setattr(users, "_human_admin_read", inspect)
    monkeypatch.setattr(lifecycle, "withdraw_personal", lambda *_args, **_kwargs: pytest.fail("unverified withdrawal"))
    with pytest.raises(manage.ManageError, match="identity is unavailable"):
        users._human_admin(fixture.data, "unused", {"operation": "human-suspend", "subject": fixture.subject}, None)


@connect_native
def test_governed_key_rejects_stale_projection_before_router_write(tmp_path, monkeypatch):
    from anvil_serving.connect import user_memory_key

    issuer, subject = "https://auth.example.test", "owner-subject"
    principal = users._principal(issuer, subject)
    stale = {"default_bank": "personal", "admin": True, "banks": {"personal": ["recall"]}}
    monkeypatch.setattr(memory_access, "resolve", lambda *_: ("personal", stale))
    monkeypatch.setattr(memory_access, "personal_grant", lambda *_: {
        "default_bank": "personal", "admin": False, "banks": {"personal": ["recall"]}})
    def read(_data, _manifest, payload, _runner):
        if payload["operation"] == "human-inspect":
            return {"operation": "human-inspect", "found": True, "human": {
                "id": principal, "username": "owner", "disabled": False, "generation": 3}}
        return {"operation": "human-router-identity", "principal": principal,
                "generation": 3, "epoch": "a" * 64}
    monkeypatch.setattr(users, "_human_admin_read", read)
    monkeypatch.setattr(manage, "_safe_root_ancestors", lambda *_: None)
    monkeypatch.setattr(user_memory_key.key_container, "_container_id", lambda *_: pytest.fail("router accessed"))
    data = {"gateway": {"oidc": {"issuer": issuer}, "gateway": {}}, "memory": {
        "policy": {}, "reader_gid": os.getegid(), "access_file": "/unused", "router": {
            "container": "router", "store_path": "/unused", "key_directory": str(tmp_path / "keys")}}}
    with pytest.raises(manage.ManageError, match="access could not be verified"):
        user_memory_key.provision(data, "unused", "owner", subject, apply=True)


@connect_native
def test_governed_projection_failure_reports_possible_committed_change(personal_memory, monkeypatch):
    from anvil_serving.memory import lifecycle

    fixture = personal_memory
    fixture.data["memory"]["policy"] = {}
    prepared = user_memory.provision(fixture.data, "owner", fixture.subject, admin=False, publish=False)
    Path(fixture.data["memory"]["access_file"]).unlink()
    writes = []
    def publish(_memory, _principal, _fence, _bank, operations, **_kwargs):
        writes.append("policy committed")
        return {"operations": operations}
    monkeypatch.setattr(lifecycle, "publish_personal", publish)
    monkeypatch.setattr(lifecycle, "personal_reenrollment_required", lambda *_args, **_kwargs: False)
    def fail(*_args):
        raise OSError("private sensitive detail")
    monkeypatch.setattr(user_memory, "_publish", fail)
    with pytest.raises(manage.ManageError, match="changed but its derived view") as error:
        user_memory.publish_grant(fixture.data, prepared, fence="a" * 64, expected_revision="7")
    assert writes == ["policy committed"]
    assert error.value.may_have_executed
    assert "private sensitive detail" not in str(error.value)


@connect_native
@pytest.mark.parametrize("failure_phase", ["preflight", "publication"])
def test_governed_publication_marks_uncertainty_only_after_dispatch(personal_memory, monkeypatch, failure_phase):
    from anvil_serving.memory import lifecycle

    fixture = personal_memory
    fixture.data["memory"]["policy"] = {}
    prepared = user_memory.provision(fixture.data, "owner", fixture.subject, admin=False, publish=False)
    def fail(*_args, **_kwargs):
        raise RuntimeError("private failure detail")
    monkeypatch.setattr(lifecycle, "personal_reenrollment_required", fail if failure_phase == "preflight" else lambda *_args, **_kwargs: False)
    monkeypatch.setattr(lifecycle, "publish_personal", fail if failure_phase == "publication" else lambda *_args, **_kwargs: pytest.fail("unexpected dispatch"))
    with pytest.raises(manage.ManageError) as error:
        user_memory.publish_grant(fixture.data, prepared, fence="a" * 64, expected_revision="7")
    assert error.value.may_have_executed is (failure_phase == "publication")
    assert "private failure detail" not in str(error.value)


@connect_native
@pytest.mark.parametrize("policy_change", ["publication", "withdrawal"])
def test_governed_policy_change_after_witness_failure_reports_unknown(tmp_path, monkeypatch, policy_change):
    from anvil_serving.memory import store as policy_module
    from anvil_serving.memory.lifecycle import current_revision
    from anvil_serving.memory.receipts import ReceiptStore
    from anvil_serving.memory.store import PolicyStore, StoreError

    state, witness, receipts = (tmp_path / name for name in ("state", "witness", "receipts"))
    for directory in (state, witness):
        directory.mkdir(mode=0o750)
        directory.chmod(0o750)
    receipts.mkdir(mode=0o700)
    monkeypatch.setattr(policy_module, "_OWNER_UID", os.geteuid())
    monkeypatch.setattr(PolicyStore, "_root", lambda self: None)
    writer = PolicyStore(state, witness, reader_gid=os.getegid(), receipts=ReceiptStore(receipts, initialize=True))
    writer.initialize("owner")
    memory = {"reader_gid": os.getegid(), "access_file": str(tmp_path / "access.json"),
              "policy": {"directory": str(state), "witness_directory": str(witness),
                         "receipt_directory": str(receipts), "owner": "owner"}}
    principal = "human:" + "a" * 64
    prepared = {"principal": principal, "bank": "personal", "default_bank": "personal", "shared": False, "ready": True,
                "grant": {"default_bank": "personal", "admin": False, "banks": {"personal": ["recall"]}}}
    data = {"memory": memory}
    if policy_change == "withdrawal":
        monkeypatch.setattr(manage, "_safe_root_ancestors", lambda *_: None)
        user_memory.publish_grant(data, prepared, fence="a" * 64, expected_revision=current_revision(memory))
    revision = current_revision(memory)
    original = policy_module._atomic
    def fail_policy(path, *args, **kwargs):
        if path.name == "policy.json":
            raise OSError("private failure detail")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(policy_module, "_atomic", fail_policy)
    with pytest.raises(manage.ManageError, match="inspect policy and receipts") as error:
        if policy_change == "withdrawal":
            user_memory.quarantine_principal(data, principal, expected_revision=revision)
        else:
            user_memory.publish_grant(data, prepared, fence="a" * 64, expected_revision=revision)
    assert error.value.may_have_executed and "private failure detail" not in str(error.value)
    with pytest.raises(StoreError, match="witness"):
        writer.snapshot()


@pytest.mark.parametrize("local", [False, True])
def test_permanent_deletion_withdraws_username_grants_before_idp_work(tmp_path, monkeypatch, local):
    from tests.connect.test_user_delete import _phase, _local_phase, _request, _intent
    root = tmp_path / "phases"; root.mkdir(mode=0o700)
    request = _request()
    phase = _local_phase(request, {}) if local else _phase(request)
    path = user_delete._write_phase(root, phase)
    declaration = tmp_path / "deployment.json"
    data = {"memory": {
        "default_banks": {"owner": "fleet-imported", "other": "shared"},
        "shared_banks": {"owner": {"fleet-imported": ["recall"]}, "other": {"shared": ["recall"]}}}}
    declaration.write_text(json.dumps(data)); declaration.chmod(0o600)
    receipt = tmp_path / ".creation.json"; receipt.write_text("preserve")
    monkeypatch.setattr(manage, "_safe_root_ancestors", lambda *_: None)
    def held(current, *_):
        assert current == json.loads(declaration.read_text())
        assert current["memory"]["default_banks"] == {"other": "shared"}
        assert current["memory"]["shared_banks"] == {"other": {"shared": ["recall"]}}
        raise manage.ManageError("IdP unavailable")
    monkeypatch.setattr(user_delete, "_preflight", held)
    def advance(current):
        if local:
            return user_delete._run_local_phase(current, str(declaration), path, phase, None, tmp_path)
        return user_delete._run_phase(current, str(declaration), path, phase, None, tmp_path, intent=_intent(request))
    with pytest.raises(manage.ManageError, match="IdP unavailable"):
        advance(data)
    assert path.exists() and receipt.read_text() == "preserve"
    assert declaration.stat().st_mode & 0o777 == 0o600
    monkeypatch.setattr(manage, "_write_atomic", lambda *_: pytest.fail("retry must not rewrite revoked defaults"))
    with pytest.raises(manage.ManageError, match="IdP unavailable"):
        advance(json.loads(declaration.read_text()))


@connect_native
def test_private_installation_resolves_email_and_cli_previews(tmp_path, monkeypatch):
    from anvil_serving.connect import config
    from anvil_serving.connect.cli import dispatch
    from tests.connect.test_render import manifest
    from tests.connect.test_users import record
    source = tmp_path / "input.json"
    destination = tmp_path / "deployment.json"
    data = config.validate_manifest(manifest())
    desired = {"base_url": "http://127.0.0.1:8888", "auth_file": str(tmp_path / "token"),
        "access_file": str(tmp_path / "access" / "access.json"), "default_banks": {},
        "shared_banks": {}, "reader_gid": os.getegid()}
    declaration = {"memory": desired, "user_defaults": [{"email": "OWNER@example.test",
        "bank": "shared", "operations": ["recall"]}]}
    source.write_text(json.dumps(declaration)); source.chmod(0o600)
    monkeypatch.setattr(users, "_require_root", lambda: None)
    monkeypatch.setattr(config, "read_manifest", lambda _: data)
    monkeypatch.setattr(users, "_read_users", lambda _: (json.dumps({"users": {
        "administrator": record("owner@example.test")}}).encode(), None))
    monkeypatch.setattr(manage, "_safe_root_ancestors", lambda *_: None)
    monkeypatch.setattr(manage, "_deployment_lock", lambda _: nullcontext())
    monkeypatch.setattr(manage, "_require_no_authelia_upgrade", lambda _: None)
    args = ["users", "configure-memory", "--manifest", str(destination), "--input", str(source)]
    preview = dispatch(args)
    assert preview.error is None and preview.data["account_defaults"] == 1
    assert not destination.exists() and not (tmp_path / "access").exists()
    prior_umask = os.umask(0o077)
    try:
        applied = dispatch(args + ["--confirm"])
    finally:
        os.umask(prior_umask)
    assert applied.error is None and applied.data["applied"]
    saved = json.loads(destination.read_text())["memory"]
    assert saved["default_banks"] == {"administrator": "shared"}
    assert saved["shared_banks"] == {"administrator": {"shared": ["recall"]}}
    assert memory_access.read(saved["access_file"])["users"] == {}
    assert (tmp_path / "access").stat().st_mode & 0o777 == 0o750
    assert (tmp_path / "access/access.json").stat().st_mode & 0o777 == 0o640
    (tmp_path / "access/access.json").chmod(0o600)
    rejected = dispatch(args + ["--confirm"])
    assert rejected.error is not None
    assert (tmp_path / "access/access.json").stat().st_mode & 0o777 == 0o600
    (tmp_path / "access/access.json").chmod(0o640)
    declaration["user_defaults"][0]["email"] = "missing@example.test"
    source.write_text(json.dumps(declaration))
    assert dispatch(args).error is not None
    declaration["memory"] = []
    source.write_text(json.dumps(declaration))
    assert dispatch(args).error is not None


def test_bank_transport_deadline_covers_dripping_body():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Length", "10000"); self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b"x"); self.wfile.flush(); time.sleep(0.03)
            except (OSError, ValueError):
                pass
        def log_message(self, *_): pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    started = time.monotonic()
    try:
        with pytest.raises((OSError, http.client.HTTPException)):
            memory_backend.request("http://127.0.0.1:" + str(server.server_port) + "/",
                method="GET", data=None, headers={}, timeout=0.15, max_bytes=32768)
        assert time.monotonic() - started < 1
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=1)


def test_personal_key_receipt_recovers_lost_response_and_renews(tmp_path, monkeypatch):
    from anvil_serving.connect import user_memory_key as keys
    from anvil_serving.router.keys import KeyStore
    from anvil_serving.router.connect_keys import provision_memory_key
    monkeypatch.setattr(manage, '_safe_root_ancestors', lambda *_: None)
    subject = 'native-subject'
    issuer = 'https://id.example.test'
    principal = users._principal(issuer, subject)
    generation = [1]
    human = {'id': principal, 'username': 'developer', 'disabled': False, 'generation': 1}
    def native(data, manifest, payload, runner):
        if payload['operation'] == 'human-inspect':
            return {'operation': 'human-inspect', 'found': True, 'human': {**human, 'generation': generation[0]}}
        assert payload['expected_generation'] == generation[0]
        return {'operation': 'human-router-identity', 'principal': principal, 'generation': generation[0], 'epoch': 'f'*64}
    monkeypatch.setattr(users, '_human_admin_read', native)
    monkeypatch.setattr(memory_access, 'resolve', lambda *_: ('personal-bank', ['recall', 'retain']))
    store = KeyStore.initialize(tmp_path / 'router' / 'keys.sqlite3')
    from anvil_serving.router.connect_keys import migrate
    migrate(store)
    store.owner_check = lambda *actor: actor == (principal, str(generation[0]), 'f'*64)
    lost = [True]
    lost_retirement = []
    token_ids = {}
    monkeypatch.setattr(keys.key_container, '_container_id', lambda *_: 'c'*64)
    def invoke(container, payload):
        if payload['action'] == 'memory-key-retire':
            retired = store.revoke(token_ids[payload['secret']])
            if lost_retirement.pop() if lost_retirement else False:
                raise TimeoutError('lost retirement response')
            return {'data': {'key_id': payload['key_id'], 'revoked': retired}}
        actor = (payload['principal'], payload['generation'], payload['epoch'])
        data = provision_memory_key(store, actor, secret=payload['secret'], expected_key_id=payload['expected_key_id'], apply=payload['apply'])
        token_ids[payload['secret']] = data['key_id']
        if lost.pop() if lost else False:
            raise TimeoutError('lost successful pipe response')
        return {'data': data}
    monkeypatch.setattr(keys.key_container, '_invoke', invoke)
    data = {'gateway': {'oidc': {'issuer': issuer}, 'gateway': {}}, 'memory': {'access_file': '/unused',
        'router': {'container': 'router', 'store_path': '/private/keys.sqlite3', 'key_directory': str(tmp_path/'personal')}}}
    preview = keys.provision(data, '/unused', 'developer', subject, apply=False)
    assert preview['would_create'] and not (tmp_path/'personal').exists()
    with pytest.raises(TimeoutError): keys.provision(data, '/unused', 'developer', subject, apply=True)
    path = Path(preview['key_file'])
    pending = json.loads(path.read_text())
    assert pending['key_id'] is None and store.authenticate(pending['secret']).owner[0] == principal
    again = keys.provision(data, '/unused', 'developer', subject, apply=True)
    assert not again['created'] and len(store.list_keys()) == 1
    saved = path.read_bytes()
    assert not keys.provision(data, '/unused', 'developer', subject, apply=True)['created']
    assert path.read_bytes() == saved
    # The account owner invalidates old keys on access-generation changes.
    generation[0] = 2
    renewed = keys.provision(data, '/unused', 'developer', subject, apply=True)
    assert renewed['created'] and renewed['key_id'] != again['key_id']
    receipt = json.loads(path.read_text())
    assert receipt['previous']['retired'] and receipt['previous']['secret'] == pending['secret']
    assert store.authenticate(receipt['secret']).owner[1] == '2'
    assert next(k for k in store.list_keys() if k['key_id'] == again['key_id'])['revoked_at'] is not None
    assert path.stat().st_mode & 0o777 == 0o600

    # A second generation change while creation is pending must still retire
    # that exact token, including a lost successful retirement response.
    generation[0] = 3
    lost.append(True)
    with pytest.raises(TimeoutError): keys.provision(data, '/unused', 'developer', subject, apply=True)
    pending = json.loads(path.read_text())
    assert pending['key_id'] is None
    generation[0] = 4
    # First settle generation two, then lose the pending generation-three retire.
    lost_retirement.extend([True, False])
    with pytest.raises(TimeoutError): keys.provision(data, '/unused', 'developer', subject, apply=True)
    completed = json.loads(path.read_text())
    assert completed['key_id'] and not completed['previous']['retired']
    assert completed['previous']['key_id'] is None
    keys.provision(data, '/unused', 'developer', subject, apply=True)
    assert len(store.list_keys()) == 4
    receipt = json.loads(path.read_text())
    assert receipt['previous']['retired']
    assert store.authenticate(receipt['secret']).owner[1] == '4'
    assert all(k['revoked_at'] is not None for k in store.list_keys() if k['key_id'] != receipt['key_id'])


@pytest.mark.parametrize("failure", ["fence", "publish"])
def test_governed_access_after_native_change_reports_partial(monkeypatch, failure):
    calls = []
    monkeypatch.setattr(users, "_prepare_user_memory", lambda *_: {"principal": "member", "expected_revision": "7"})
    monkeypatch.setattr(users, "_human_set", lambda *_: calls.append("native"))

    def unavailable(*_args, **_kwargs):
        raise manage.ManageError("private rejection detail")

    monkeypatch.setattr(users, "_memory_identity_fence", unavailable if failure == "fence" else lambda *_: "fence")
    monkeypatch.setattr(user_memory, "publish_grant", unavailable)
    with pytest.raises(manage.ManageError) as failed:
        users._set_user_access({"memory": {"policy": {}}}, "unused", "member", "subject", {}, {}, None,
                               {"operation": "access", "private": "hidden"})
    assert calls == ["native"]
    assert failed.value.may_have_executed is True
    assert failed.value.recovery["operation"] == "access"
    assert "private" not in str(failed.value.recovery) + str(failed.value)
    assert "inspect" in failed.value.recovery["recovery_hint"]


@connect_native
@pytest.mark.parametrize("phase", ["prepare", "native"])
def test_governed_quarantine_before_failure_is_a_partial_change(personal_memory, monkeypatch, phase):
    fixture = personal_memory
    fixture.data["memory"].update(policy={}, router={})
    monkeypatch.setattr(user_memory, "governed_enrollment", lambda *_: (True, "7"))
    def unavailable(*_args, **_kwargs):
        raise manage.ManageError("private cause")
    if phase == "prepare":
        monkeypatch.setattr(user_memory, "provision", unavailable)
    else:
        monkeypatch.setattr(users, "_human_set", unavailable)
    with pytest.raises(manage.ManageError) as failed:
        users._set_user_access(fixture.data, "unused", "owner", fixture.subject, {"groups": []}, {}, None, {})
    assert fixture.principal not in memory_access.read(fixture.data["memory"]["access_file"])["users"]
    assert failed.value.may_have_executed is True
    assert "inspect" in failed.value.recovery["recovery_hint"]
    assert "private cause" not in str(failed.value)

@connect_native
@pytest.mark.parametrize("operation", ["human-delete-prepare", "human-delete-prepare-absent"])
@pytest.mark.parametrize("failure", ["native", "response", "intent"])
def test_governed_delete_post_withdrawal_failure_is_partial(personal_memory, tmp_path, monkeypatch, operation, failure):
    from anvil_serving.memory import lifecycle

    fixture = personal_memory
    fixture.data["memory"]["policy"] = {}
    fixture.data["gateway"]["state_directory"] = str(tmp_path)
    monkeypatch.setattr(lifecycle, "current_revision", lambda _: "9")
    monkeypatch.setattr(lifecycle, "withdraw_personal", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(users, "role_identity", lambda *_: (os.geteuid(), os.getegid()))
    monkeypatch.setattr(manage, "_safe_private_runtime_directory", lambda *_: None)
    def admin(_manifest, *, request_path, output_path, **_kwargs):
        request = json.loads(request_path.read_text())
        if request["operation"] == "human-inspect":
            found = operation == "human-delete-prepare"
            value = {"operation": "human-inspect", "found": found,
                     "human": {"id": fixture.principal, "generation": 3} if found else {}}
        elif failure == "native":
            raise manage.ManageError("private native failure")
        elif failure == "response":
            value = {"operation": "wrong"}
        else:
            value = {"operation": operation, "deletion": {"principal": fixture.principal}}
        output_path.write_text(json.dumps(value))
        output_path.chmod(0o600)
    monkeypatch.setattr(manage, "admin", admin)
    request = {"operation": operation, "principal": fixture.principal,
               "request_id": "11111111-1111-4111-8111-111111111111"}
    if operation == "human-delete-prepare":
        request["expected_generation"] = 3
    else:
        request["username"] = "owner"
    with pytest.raises(manage.ManageError) as caught:
        users._human_admin_read(fixture.data, "unused", request, None)
    assert fixture.principal not in memory_access.read(fixture.data["memory"]["access_file"])["users"]
    assert caught.value.may_have_executed
    assert "policy and receipts" in str(caught.value)
    assert "private native failure" not in str(caught.value) + str(caught.value.recovery)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__

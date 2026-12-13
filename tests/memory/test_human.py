from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from anvil_serving import memory_access
from anvil_serving.connect import manage, user_memory, user_memory_key, users
from anvil_serving.memory import human, store as storage
from anvil_serving.memory.identity import human_subject
from anvil_serving.memory.policy import Principal
from anvil_serving.memory.receipts import ReceiptStore
from tests.connect.test_user_memory import connect_native
from tests.connect.test_user_memory import personal_memory as personal_memory
from tests.router.key_fixtures import tmp_path as tmp_path


PROFILE = {"kind": "human", "principal": "member", "bank": "user-" + "c" * 48}
MANAGER = Principal("manager", "management", True)
OIDC_SUBJECT = "active-member"
FENCE = "d" * 64
NOW = datetime.now(timezone.utc)
pytestmark = connect_native


@pytest.fixture
def enrollment(personal_memory, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "_OWNER_UID", os.geteuid())
    monkeypatch.setattr(storage.PolicyStore, "_root", lambda _self: None)
    directory, witness, receipts = (tmp_path / name for name in ("policy", "witness", "receipts"))
    for path, mode in ((directory, 0o750), (witness, 0o750), (receipts, 0o700)):
        path.mkdir(mode=mode)
        path.chmod(mode)
    store = storage.PolicyStore(directory, witness, reader_gid=os.getegid(),
                                receipts=ReceiptStore(receipts, initialize=True))
    store.initialize(MANAGER.subject)
    data = personal_memory.data
    data.update(config_root="/etc/example/rendered", components={"authelia": "/usr/bin/example"})
    data["gateway"]["gateway"] = {}
    data["memory"].update(policy={"directory": str(directory), "witness_directory": str(witness),
                                   "receipt_directory": str(receipts), "owner": MANAGER.subject}, router={})
    identity = {"generation": 1, "fence": FENCE, "disabled": False}
    principal = users._principal(data["gateway"]["oidc"]["issuer"], OIDC_SUBJECT)
    key_calls = []
    lock_held = [False]

    @contextmanager
    def lock(_root, **_kwargs):
        assert not lock_held[0]
        lock_held[0] = True
        try:
            yield
        finally:
            lock_held[0] = False

    def read_identity(_data, _manifest, request, _runner):
        assert lock_held[0] and request["principal"] == principal
        if request["operation"] == "human-inspect":
            return {"operation": "human-inspect", "found": True, "human": {
                "id": principal, "username": PROFILE["principal"], "disabled": identity["disabled"],
                "generation": identity["generation"]}}
        assert request == {"operation": "human-router-identity", "principal": principal,
                           "expected_generation": identity["generation"]}
        return {"operation": "human-router-identity", "principal": principal,
                "generation": identity["generation"], "epoch": identity["fence"]}

    def issue(_data, _manifest, username, subject, *, apply, expected_container):
        assert expected_container == "a" * 64
        assert lock_held[0] and apply and username == PROFILE["principal"] and subject == OIDC_SUBJECT
        key_calls.append(True)
        return {"applied": True, "default_bank": PROFILE["bank"], "key_id": "key_" + "a" * 16}

    data["memory"]["router"] = {"container": "router", "store_path": "/keys/store"}
    route = SimpleNamespace(alias="memory.user", backend="hindsight", principal="connect",
                            access_file="/view/access.json", auth_env="MEMORY_AUTH", base_url=data["memory"]["base_url"])
    mounted = SimpleNamespace(memory_routes=[route], memory_policy=SimpleNamespace(
        directory="/policy", witness_directory="/witness", reader_gid=store.gid))
    server = SimpleNamespace(api_keys_path="/keys/store", connect_check_env="CHECK")
    mounts = [{"source": str(path), "destination": destination, "type": "bind", "read_only": True}
              for destination, path in (("/policy", directory), ("/witness", witness),
                                        ("/view", Path(data["memory"]["access_file"]).parent))]
    identity.update(route=route, mounts=mounts, network="host", generation_id=1)
    monkeypatch.setattr(human.key_transport, "_container_id", lambda *_: "a" * 64)
    monkeypatch.setattr(human, "subprocess", SimpleNamespace(run=lambda *_args, **_kw: SimpleNamespace(stdout=identity["network"])))
    monkeypatch.setattr(human.router_manage, "_restart_custody", lambda *_: {
        "container_id": "a" * 64, "started_at": "start", "restart_count": identity["generation_id"], "mounts": mounts})
    monkeypatch.setattr(human.router_manage, "_mounted_router_boot_config", lambda *_a, **_kw: b"router")
    monkeypatch.setattr(human, "_parse_snapshot", lambda *_a, **_kw: (mounted, server))
    monkeypatch.setattr(human, "read_manifest", lambda _: data)
    monkeypatch.setattr(manage, "_deployment_lock", lock)
    monkeypatch.setattr(manage, "_require_no_authelia_upgrade", lambda _: None)
    monkeypatch.setattr(manage, "_verify_owned_tree", lambda _: None)
    monkeypatch.setattr(human, "_authelia", lambda _: "fixture")
    original_regular = manage._read_regular
    monkeypatch.setattr(manage, "_read_regular", lambda path, size: b"fixture" if str(path).endswith("authelia/configuration.yml") else original_regular(path, size))
    monkeypatch.setattr(manage, "_component_lock", lambda: {"authelia": "verified"})
    monkeypatch.setattr(manage, "_digest", lambda _: "verified")
    monkeypatch.setattr(users, "_read_users", lambda _: (b"fixture", None))
    monkeypatch.setattr(users, "_database", lambda _: {"users": {"member": {"disabled": False}}})
    monkeypatch.setattr(users, "_oidc_subject", lambda *_: OIDC_SUBJECT)
    monkeypatch.setattr(users, "_human_admin_read", read_identity)
    monkeypatch.setattr(user_memory_key, "provision", issue)
    return store, principal, identity, key_calls


def test_confirm_and_repeat_use_exact_bank_and_manage_existing_receipt(enrollment, personal_memory):
    store, principal, _, key_calls = enrollment
    start = len(personal_memory.calls)
    prepared = human.prepare(PROFILE, store, MANAGER, NOW)
    assert prepared["subject"] == human_subject(principal, FENCE)
    assert prepared["operations"] == ["recall", "reflect", "retain"]
    assert prepared["bank_verified"] is False and FENCE not in str(prepared)
    assert all(method == "GET" for _, method in personal_memory.calls[start:])
    human.activate(PROFILE, prepared, store, MANAGER, NOW, store.snapshot().revision)
    revision = store.snapshot().revision
    retry = human.prepare(PROFILE, store, MANAGER, NOW)
    assert retry["bank_verified"] is True
    human.activate(PROFILE, retry, store, MANAGER, NOW, revision)
    assert store.snapshot().revision == revision
    result = user_memory.provision(personal_memory.data, "member", OIDC_SUBJECT, admin=True, publish=False)
    assert result["creation_fence"] == FENCE and result["grant"]["admin"] is False
    assert memory_access.resolve(personal_memory.data["memory"]["access_file"], principal, "banks")[0] == PROFILE["bank"]
    assert [call for call in personal_memory.calls[start:] if call[1] != "GET"] == [
        ("/anvil/protected-banks/" + PROFILE["bank"], "PUT")]
    assert len(key_calls) == 2


@pytest.mark.parametrize("change", ["generation", "fence", "disabled", "wrong bank"])
def test_identity_changes_prevent_any_binding_or_creation(enrollment, personal_memory, change):
    store, _, identity, key_calls = enrollment
    prepared = human.prepare(PROFILE, store, MANAGER, NOW)
    profile = PROFILE.copy()
    if change == "generation":
        identity[change] += 1
    elif change == "fence":
        identity[change] = "e" * 64
    elif change == "disabled":
        identity[change] = True
    else:
        profile["bank"] = "user-" + "d" * 48
    start = len(personal_memory.calls)
    with pytest.raises(manage.ManageError if change == "disabled" else storage.StoreError):
        human.activate(profile, prepared, store, MANAGER, NOW, store.snapshot().revision)
    assert not key_calls and not store.snapshot().banks
    assert all(method == "GET" for _, method in personal_memory.calls[start:])


def test_lost_response_resumes_exact_protected_bank(enrollment, personal_memory, monkeypatch):
    store, principal, _, key_calls = enrollment
    request = user_memory.memory_backend.request

    def lose_response(*args, **kwargs):
        result = request(*args, **kwargs)
        if kwargs["method"] == "PUT":
            raise TimeoutError("private details")
        return result

    prepared = human.prepare(PROFILE, store, MANAGER, NOW)
    revision = store.snapshot().revision
    monkeypatch.setattr(user_memory.memory_backend, "request", lose_response)
    with pytest.raises(manage.ManageError, match="access remains closed"):
        human.activate(PROFILE, prepared, store, MANAGER, NOW, revision)
    assert not key_calls and not store.snapshot().banks
    assert principal not in memory_access.read(personal_memory.data["memory"]["access_file"])["users"]
    retry = human.prepare(PROFILE, store, MANAGER, NOW)
    assert retry["bank_verified"] is True
    human.activate(PROFILE, retry, store, MANAGER, NOW, revision)
    assert len(key_calls) == 1
    assert personal_memory.calls.count(("/anvil/protected-banks/" + PROFILE["bank"], "PUT")) == 1


def test_matching_backend_name_without_local_intent_refuses_adoption(enrollment, personal_memory):
    store, principal, _, key_calls = enrollment
    bank = PROFILE["bank"]
    personal_memory.banks[bank] = {"bank_id": bank, "name": "anvil-connect:" + principal}
    with pytest.raises(manage.ManageError, match="bank access remains closed"):
        human.prepare(PROFILE, store, MANAGER, NOW)
    assert not key_calls and not store.snapshot().banks
    assert not list(Path(personal_memory.data["memory"]["access_file"]).parent.glob("." + principal[6:] + "*"))


@pytest.mark.parametrize("change", ["backend", "shadow", "writable", "namespace", "restart"])
def test_router_authority_must_match_before_any_creation(enrollment, personal_memory, change):
    store, _, identity, keys = enrollment
    prepared = human.prepare(PROFILE, store, MANAGER, NOW)
    start = len(personal_memory.calls)
    if change == "backend":
        identity["route"].base_url = "http://127.0.0.1:9898"
    elif change == "shadow":
        identity["mounts"].append({**identity["mounts"][0], "destination": "/policy/policy.json"})
    elif change == "writable":
        identity["mounts"][1]["read_only"] = False
    elif change == "namespace":
        identity["network"] = "bridge"
    else:
        identity["generation_id"] += 1
    with pytest.raises(storage.StoreError):
        human.activate(PROFILE, prepared, store, MANAGER, NOW, store.snapshot().revision)
    assert not keys and not store.snapshot().banks
    assert all(method == "GET" for _, method in personal_memory.calls[start:])


def test_router_change_after_creation_holds_grant_and_key(enrollment, monkeypatch):
    store, _, identity, keys = enrollment
    request = user_memory.memory_backend.request

    def change_network(*args, **kwargs):
        response = request(*args, **kwargs)
        if kwargs["method"] == "PUT":
            identity["network"] = "bridge"
        return response

    prepared = human.prepare(PROFILE, store, MANAGER, NOW)
    monkeypatch.setattr(user_memory.memory_backend, "request", change_network)
    with pytest.raises(storage.StoreError, match="authorities"):
        human.activate(PROFILE, prepared, store, MANAGER, NOW, store.snapshot().revision)
    assert identity["network"] == "bridge"
    assert not keys and not store.snapshot().banks


def test_unsettled_creation_cannot_be_adopted_on_retry(enrollment, personal_memory, monkeypatch):
    store, principal, _, issued = enrollment
    request = user_memory.memory_backend.request
    prepared = human.prepare(PROFILE, store, MANAGER, NOW)

    def unsettled(url, *args, **kwargs):
        if "/anvil/protected-banks/" in url and kwargs["method"] == "GET":
            raise TimeoutError
        return request(url, *args, **kwargs)

    monkeypatch.setattr(user_memory.memory_backend, "request", unsettled)
    with pytest.raises(manage.ManageError):
        human.activate(PROFILE, prepared, store, MANAGER, NOW, store.snapshot().revision)
    assert PROFILE["bank"] in personal_memory.banks
    with pytest.raises(manage.ManageError):
        human.prepare(PROFILE, store, MANAGER, NOW)
    assert not issued and not store.snapshot().banks
    assert principal not in memory_access.read(personal_memory.data["memory"]["access_file"])["users"]
    assert personal_memory.calls.count(("/anvil/protected-banks/" + PROFILE["bank"], "PUT")) == 1


def test_docker_alias_cannot_establish_common_origin(enrollment, personal_memory):
    store, _, identity, issued = enrollment
    origin = "http://HOST.DOCKER.INTERNAL:8888"
    identity["route"].base_url = origin
    personal_memory.data["memory"]["base_url"] = origin
    with pytest.raises(storage.StoreError, match="authorities"):
        human.prepare(PROFILE, store, MANAGER, NOW)
    assert not issued and not store.snapshot().grants

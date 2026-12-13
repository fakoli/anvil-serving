"""Offline scoped-memory behavior with independently verified identities."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from anvil_serving.memory.identity import human_subject
from anvil_serving.memory.policy import Bank, BotBinding, Grant, Policy
from anvil_serving.router.config import MemoryRoute
from anvil_serving.router.keys import Principal
from anvil_serving.router.memory import MemoryError, MemoryRouter
from anvil_serving.router.memory_mcp import MemoryMCP
from anvil_serving.router.tailscale import Requirement

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
OWNER = "human:" + "a" * 64
FENCE = "b" * 64
SUBJECT = human_subject(OWNER, FENCE)
PATHS = ("/v1/memory", "/v1/memory/mcp")
PERSON = Principal("key-human", ("memory.user",), PATHS, (OWNER, "1", FENCE), memory_owner_recheck=lambda: True)
ROUTE = MemoryRoute("memory.user", "connect", "hindsight", "connect", "http://127.0.0.1:9010", "TOKEN", access_file="/unused")
BANKS = (Bank("home", SUBJECT, "human"), Bank("shared", "human:other", "human"))
GRANTS = (Grant("home-grant", SUBJECT, "human", "home", NOW, permanent=True),
          Grant("borrow", SUBJECT, "human", "shared", NOW, expires_at=NOW + timedelta(hours=2)))


class Reader:
    def __init__(self, snapshot):
        self.policy = snapshot
    def snapshot(self):
        return self.policy


def setup_router(*, transport=None):
    reader = Reader(Policy("1", BANKS, GRANTS))
    clock = [NOW]
    calls = []
    def respond(url, **kwargs):
        calls.append((url, kwargs))
        return json.dumps({"results": [{"id": "private-id", "text": "safe fact", "source": "secret"}],
                           "source_facts": ["secret"], "attachments": ["secret"]}).encode()
    router = MemoryRouter((ROUTE,), env={"TOKEN": "synthetic"}, transport=transport or respond,
                          policy_reader=reader, clock=lambda: clock[0])
    return router, reader, clock, calls


def request(operation="recall", grant_id="borrow", **fields):
    return {"grant_id": grant_id, "operation": operation, "arguments": {"query": "find"}, **fields}


def test_borrowed_discovery_expiry_and_fact_only_projection():
    router, reader, clock, calls = setup_router()
    assert router.granted_operations(PERSON) == {"recall": ["borrow"]}
    result = router.dispatch(request(), principal=PERSON)
    assert result == {"grant_id": "borrow", "operation": "recall", "result": {
        "results": [{"text": "safe fact"}], "truncated": False, "omitted_results": 0}}
    assert "/banks/shared/memories/recall" in calls[0][0]
    with pytest.raises(MemoryError) as own:
        router.dispatch(request(grant_id="home-grant"), principal=PERSON)
    assert own.value.status == 403
    with pytest.raises(MemoryError) as forbidden:
        router.dispatch(request("reflect"), principal=PERSON)
    assert forbidden.value.status == 403
    for fields in ({"bank": "home"}, {"alias": "memory.user"}):
        with pytest.raises(MemoryError) as invalid:
            router.dispatch(request(**fields), principal=PERSON)
        assert invalid.value.status == 422
    clock[0] += timedelta(hours=2)
    assert router.granted_operations(PERSON) == {}
    with pytest.raises(MemoryError):
        router.dispatch(request(), principal=PERSON)


def test_real_mcp_rechecks_stale_grant_before_call():
    router, reader, _, _ = setup_router()
    mcp = MemoryMCP(router, PERSON, ("memory.user",))
    assert mcp._call("memory_recall", {"grant_id": "borrow", "query": "x"})["ok"]
    reader.policy = replace(reader.policy, grants=(GRANTS[0], replace(GRANTS[1], revoked=True)))
    assert not mcp._call("memory_recall", {"grant_id": "borrow", "query": "x"})["ok"]
    with pytest.raises(MemoryError):
        router.dispatch(request(), principal=PERSON)
    reader.policy = replace(reader.policy, grants=(GRANTS[0], replace(GRANTS[1], revoked=True)))
    assert router.granted_operations(PERSON) == {}


def test_late_revocation_hides_upstream_result():
    router, reader, _, _ = setup_router()
    def revoke_during_call(_url, **_kwargs):
        reader.policy = replace(reader.policy, grants=(GRANTS[0], replace(GRANTS[1], revoked=True)))
        return b'{"results":[{"id":"secret","text":"must not escape"}]}'
    router._transport = revoke_during_call
    with pytest.raises(MemoryError) as error:
        router.dispatch(request(), principal=PERSON)
    assert error.value.status == 403


def test_rechecks_connect_account_and_fence():
    router, _, _, _ = setup_router()
    denied = replace(PERSON, memory_owner_recheck=lambda: False)
    assert router.granted_operations(denied) == {}
    assert router.granted_operations(replace(PERSON, owner=(OWNER, "2", FENCE))) == {"recall": ["borrow"]}
    assert router.granted_operations(replace(PERSON, owner=(OWNER, "1", "c" * 64))) == {}
    with pytest.raises(MemoryError):
        router.dispatch(request(), principal=denied)


def test_memory_owner_rechecks_share_bounded_slots_and_release_on_error():
    from anvil_serving.router.front_door import _bounded_memory_owner_check

    slots = threading.BoundedSemaphore(4)
    release = threading.Event()
    all_entered = threading.Event()
    guard = threading.Lock()
    active = [0]
    maximum = [0]
    def slow(*_identity):
        with guard:
            active[0] += 1
            maximum[0] = max(maximum[0], active[0])
            if active[0] == 4:
                all_entered.set()
        try:
            assert release.wait(5)
            return True
        finally:
            with guard:
                active[0] -= 1
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_bounded_memory_owner_check, slots, slow, PERSON.owner) for _ in range(4)]
        try:
            assert all_entered.wait(5)
            assert _bounded_memory_owner_check(slots, slow, PERSON.owner) is False
            assert maximum[0] == 4
        finally:
            release.set()
        assert all(future.result(timeout=5) is True for future in futures)
    def deny(*_identity):
        raise PermissionError("private identity detail")
    with pytest.raises(PermissionError):
        _bounded_memory_owner_check(slots, deny, PERSON.owner)
    assert _bounded_memory_owner_check(slots, lambda *_: True, PERSON.owner) is True


def test_memory_owner_recheck_permission_error_is_forbidden_not_unavailable():
    from anvil_serving.router.front_door import _bounded_memory_owner_check

    slots = threading.BoundedSemaphore(4)
    def denied(*_identity):
        raise PermissionError("private account state")
    principal = replace(PERSON, memory_owner_recheck=lambda: _bounded_memory_owner_check(slots, denied, PERSON.owner))
    router, _, _, calls = setup_router()
    with pytest.raises(MemoryError) as error:
        router.dispatch(request(), principal=principal)
    assert error.value.status == 403 and error.value.code == "memory_forbidden"
    assert "private" not in str(error.value) and not calls
    with pytest.raises(MemoryError) as home_error:
        router.dispatch({"alias": "memory.user", "operation": "recall", "arguments": {"query": "x"}},
                        principal=principal)
    assert home_error.value.status == 403 and home_error.value.code == "memory_forbidden"


def test_bot_binding_requires_key_login_and_node_specific_capability():
    capability = "example.test/node-one"
    req = Requirement("login", capability, "bot")
    bot = Principal("key_ts_1234567890123456", ("memory.bot",), PATHS, is_bot=True,
                    verified_tailscale=req, verified_device_id="100.64.0.10")
    binding = BotBinding("bot:one", bot.key_id, "login", "100.64.0.10", capability, "bot-home")
    policy = Policy("1", (Bank("bot-home", "bot:one", "bot"), Bank("shared", "human:other", "human")),
                    (Grant("home", "bot:one", "bot", "bot-home", NOW, permanent=True),
                     Grant("borrow", "bot:one", "bot", "shared", NOW, permanent=True)), (binding,))
    route = MemoryRoute("memory.bot", bot.key_id, "hindsight", "bot-home", "http://127.0.0.1:9010", "TOKEN")
    router = MemoryRouter((route,), env={"TOKEN": "synthetic"}, policy_reader=Reader(policy), clock=lambda: NOW)
    assert router.granted_operations(bot) == {"recall": ["borrow"]}
    for wrong in (replace(bot, verified_tailscale=None), replace(bot, key_id="key_ts_0000000000000000"),
                  replace(bot, verified_tailscale=Requirement(None, capability, "bot")),
                  replace(bot, verified_tailscale=Requirement("login", "example.test/node-two", "bot")),
                  replace(bot, verified_device_id="100.64.0.11"), replace(bot, verified_device_id=None)):
        assert router.granted_operations(wrong) == {}
    assert router.aliases(bot) == ("memory.bot",)
    router._policy_reader.policy = replace(policy, grants=(replace(policy.grants[0], revoked=True), policy.grants[1]))
    assert router.aliases(bot) == ()


def test_borrowed_reflect_and_retain_project_only_safe_fields():
    router, reader, _, _ = setup_router()
    reader.policy = replace(reader.policy, grants=(GRANTS[0], replace(GRANTS[1], operations=frozenset({"reflect", "retain"}))))
    router._transport = lambda *_args, **_kwargs: b'{"text":"answer","source":"secret","id":"private","success":true,"bank_id":"shared"}'
    reflected = router.dispatch(request("reflect"), principal=PERSON)
    assert reflected["result"] == {"text": "answer", "truncated": False}
    retained = router.dispatch({"grant_id": "borrow", "operation": "retain", "arguments": {"content": "marker"}}, principal=PERSON)
    assert retained["result"] == {"accepted": True}
    router._transport = lambda *_args, **_kwargs: b'{"success":false,"bank_id":"shared"}'
    with pytest.raises(MemoryError):
        router.dispatch({"grant_id": "borrow", "operation": "retain", "arguments": {"content": "marker"}}, principal=PERSON)


@pytest.mark.parametrize("status,expected_code", [(400, "memory_rejected"), (413, "memory_rejected"),
                                                   (422, "memory_rejected"), (429, "memory_unavailable")])
@pytest.mark.parametrize("version", ["2025-11-25", "2026-07-28"])
def test_borrowed_upstream_rejection_is_preserved_and_redacted(status, expected_code, version):
    from anvil_serving.router.internal import BackendClientError

    calls = []
    def reject(url, **_kwargs):
        calls.append(url)
        raise BackendClientError(status, "private-type", "private upstream rejected content")
    router, reader, _, _ = setup_router(transport=reject)
    reader.policy = replace(reader.policy, grants=(GRANTS[0], replace(GRANTS[1], operations=frozenset({"retain"}))))
    request_body = {"grant_id": "borrow", "operation": "retain", "arguments": {"content": "private content"}}
    with pytest.raises(MemoryError) as caught:
        router.dispatch(request_body, principal=PERSON)
    assert caught.value.status == (status if expected_code == "memory_rejected" else 503)
    assert caught.value.code == expected_code and "private" not in str(caught.value)
    mcp = MemoryMCP(router, PERSON, ("memory.user",))
    params = {"name": "memory_retain", "arguments": {"grant_id": "borrow", "content": "private content"}}
    if version == "2026-07-28":
        params["_meta"] = {"io.modelcontextprotocol/protocolVersion": version,
                           "io.modelcontextprotocol/clientCapabilities": {}}
    response = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
                          {"MCP-Protocol-Version": version})
    assert response["result"]["isError"] is True
    assert json.loads(response["result"]["content"][0]["text"])["code"] == expected_code
    assert "private" not in json.dumps(response)
    assert len(calls) == 2


def test_borrowed_rejection_after_revocation_does_not_disclose_result():
    from anvil_serving.router.internal import BackendClientError

    router, reader, _, _ = setup_router()
    def reject(_url, **_kwargs):
        reader.policy = replace(reader.policy, grants=(GRANTS[0], replace(GRANTS[1], revoked=True)))
        raise BackendClientError(422, "invalid", "private content")
    router._transport = reject
    with pytest.raises(MemoryError) as caught:
        router.dispatch(request(), principal=PERSON)
    assert caught.value.status == 403 and caught.value.code == "memory_forbidden"


def test_no_policy_means_new_grant_denied():
    router = MemoryRouter((ROUTE,), env={"TOKEN": "synthetic"})
    assert router.granted_operations(PERSON) == {}
    with pytest.raises(MemoryError):
        router.dispatch(request(), principal=PERSON)


def test_governed_connect_admin_cannot_read_or_discover_other_bank(tmp_path):
    path = tmp_path / "access.json"
    path.write_text(json.dumps({"schema": "anvil-memory-access/v1", "users": {
        OWNER: {"default_bank": "home", "admin": True, "banks": {"home": ["recall"]}}}}))
    os.chmod(path, 0o600)
    route = replace(ROUTE, access_file=str(path))
    router = MemoryRouter((route,), env={"TOKEN": "synthetic"}, policy_reader=Reader(Policy("1", BANKS, GRANTS)),
                          clock=lambda: NOW, transport=lambda *_args, **_kwargs: b'{"results":[]}')
    banks = router.dispatch({"alias": "memory.user", "operation": "banks", "arguments": {}}, principal=PERSON)
    assert [item["bank_id"] for item in banks["result"]["banks"]] == ["home"]
    with pytest.raises(MemoryError) as error:
        router.dispatch({"alias": "memory.user", "bank": "shared", "operation": "recall", "arguments": {"query": "x"}}, principal=PERSON)
    assert error.value.status == 403
    assert router.dispatch({"alias": "memory.user", "operation": "recall", "arguments": {"query": "x"}}, principal=PERSON)["result"]["results"] == []


def test_governed_home_result_rechecks_revocation(tmp_path):
    path = tmp_path / "access.json"
    path.write_text(json.dumps({"schema": "anvil-memory-access/v1", "users": {
        OWNER: {"default_bank": "home", "admin": False, "banks": {"home": ["recall"]}}}}))
    os.chmod(path, 0o600)
    reader = Reader(Policy("1", BANKS, GRANTS))
    def revoke(_url, **_kwargs):
        reader.policy = replace(reader.policy, grants=(replace(GRANTS[0], revoked=True), GRANTS[1]))
        return b'{"results":[{"id":"hidden","text":"hidden"}]}'
    router = MemoryRouter((replace(ROUTE, access_file=str(path)),), env={"TOKEN": "synthetic"},
                          policy_reader=reader, clock=lambda: NOW, transport=revoke)
    with pytest.raises(MemoryError) as error:
        router.dispatch({"alias": "memory.user", "operation": "recall", "arguments": {"query": "x"}}, principal=PERSON)
    assert error.value.status == 403
    assert router.aliases(PERSON) == ()


@pytest.mark.parametrize("operation", ["invalidate", "restore"])
def test_native_mutation_hides_result_when_detail_revoked_during_patch(tmp_path, operation):
    reader = Reader(Policy("1", BANKS, (replace(GRANTS[0], operations=frozenset({"detail", operation})), GRANTS[1])))
    record = {"id": "00000000-0000-4000-8000-000000000001", "text": "fact", "type": "world", "state": "valid"}
    calls = []
    def transport(_url, **kwargs):
        calls.append(kwargs)
        if kwargs.get("method") == "PATCH":
            reader.policy = replace(reader.policy, grants=(replace(reader.policy.grants[0], operations=frozenset({operation})), GRANTS[1]))
        return json.dumps(record).encode()
    router = MemoryRouter((ROUTE,), env={"TOKEN": "synthetic"}, policy_reader=reader, clock=lambda: NOW, transport=transport)
    arguments = {"id": record["id"]}
    if operation == "invalidate":
        arguments["reason"] = "correction"
    with pytest.raises(MemoryError) as error:
        router.dispatch({"alias": "memory.user", "operation": operation, "arguments": arguments}, principal=PERSON)
    assert error.value.status == 403 and len(calls) == 2


def test_authority_must_be_unique_independent_of_missing_credentials():
    reader = Reader(Policy("1", BANKS, GRANTS))
    other = replace(ROUTE, alias="memory.other", principal="some-other-key", base_url="http://127.0.0.1:9011", auth_env="MISSING")
    router = MemoryRouter((ROUTE, other), env={"TOKEN": "synthetic"}, policy_reader=reader, clock=lambda: NOW)
    assert router.granted_operations(PERSON) == {}
    with pytest.raises(MemoryError):
        router.dispatch(request(), principal=PERSON)
    with pytest.raises(MemoryError):
        router.dispatch({"alias": "memory.user", "operation": "recall", "arguments": {"query": "x"}}, principal=PERSON)
    assert router.aliases(PERSON) == ()
    same_origin = replace(other, base_url=ROUTE.base_url)
    router = MemoryRouter((ROUTE, same_origin), env={"TOKEN": "synthetic"}, policy_reader=reader, clock=lambda: NOW)
    assert router.granted_operations(PERSON) == {}
    no_token = MemoryRouter((ROUTE,), env={}, policy_reader=reader, clock=lambda: NOW)
    assert no_token.granted_operations(PERSON) == {}
    second = replace(ROUTE, alias="memory.second")
    two_models = replace(PERSON, models=("memory.user", "memory.second"))
    ambiguous = MemoryRouter((ROUTE, second), env={"TOKEN": "synthetic"}, policy_reader=reader, clock=lambda: NOW)
    assert ambiguous.granted_operations(two_models) == {}


def test_imported_fixed_route_survives_mixed_governed_authorities():
    imported = replace(ROUTE, alias="memory.imported", principal=PERSON.key_id, bank="fleet-imported", access_file=None)
    other = replace(ROUTE, alias="memory.other", principal="other", base_url="http://127.0.0.1:9011")
    router = MemoryRouter((ROUTE, other, imported), env={"TOKEN": "synthetic"},
                          policy_reader=Reader(Policy("1", BANKS, GRANTS)), clock=lambda: NOW,
                          transport=lambda *_a, **_k: b'{"results":[]}')
    assert router.granted_operations(PERSON) == {}
    result = router.dispatch({"alias": "memory.imported", "operation": "recall", "arguments": {"query": "x"}}, principal=PERSON)
    assert result["alias"] == "memory.imported" and result["result"]["results"] == []


def test_imported_bot_requires_enrolled_node_without_home_grant():
    key = "key_ts_1234567890123456"
    capability = "example.test/node-one"
    bot = Principal(key, ("memory.imported",), PATHS, is_bot=True,
                    verified_tailscale=Requirement("login", capability, "bot"), verified_device_id="100.64.0.10")
    binding = BotBinding("bot:one", key, "login", "100.64.0.10", capability, "bot-home")
    reader = Reader(Policy("1", (Bank("bot-home", "bot:one", "bot"),), (), (binding,)))
    route = MemoryRoute("memory.imported", key, "hindsight", "fleet-imported", "http://127.0.0.1:9010", "TOKEN")
    calls = []
    def transport(url, **_kwargs):
        calls.append(url)
        return b'{"results":[{"id":"fact","text":"shared"}]}'
    router = MemoryRouter((route,), env={"TOKEN": "synthetic"}, policy_reader=reader, clock=lambda: NOW, transport=transport)
    body = {"alias": "memory.imported", "operation": "recall", "arguments": {"query": "x"}}
    assert router.aliases(bot) == ("memory.imported",)
    assert router.dispatch(body, principal=bot)["result"]["results"][0]["text"] == "shared"
    for wrong in (replace(bot, verified_device_id=None), replace(bot, verified_device_id="100.64.0.11")):
        assert router.aliases(wrong) == ()
        with pytest.raises(MemoryError) as error:
            router.dispatch(body, principal=wrong)
        assert error.value.status == 403
    assert len(calls) == 1
    # Legacy fixed routes for ordinary device keys retain their existing behavior.
    device = replace(bot, is_bot=False, verified_tailscale=None, verified_device_id=None)
    assert router.aliases(device) == ("memory.imported",)
    assert router.dispatch(body, principal=device)["result"]["results"][0]["text"] == "shared"
    reader.policy = None
    assert router.aliases(bot) == ()
    with pytest.raises(MemoryError):
        router.dispatch(body, principal=bot)


def test_imported_bot_binding_withdrawal_during_call_hides_result():
    key = "key_ts_1234567890123456"
    capability = "example.test/node-one"
    bot = Principal(key, ("memory.imported",), PATHS, is_bot=True,
                    verified_tailscale=Requirement("login", capability, "bot"), verified_device_id="100.64.0.10")
    binding = BotBinding("bot:one", key, "login", "100.64.0.10", capability, "bot-home")
    reader = Reader(Policy("1", (Bank("bot-home", "bot:one", "bot"),), (), (binding,)))
    route = MemoryRoute("memory.imported", key, "hindsight", "fleet-imported", "http://127.0.0.1:9010", "TOKEN")
    def transport(_url, **_kwargs):
        reader.policy = replace(reader.policy, bot_bindings=())
        return b'{"results":[{"id":"fact","text":"must not escape"}]}'
    router = MemoryRouter((route,), env={"TOKEN": "synthetic"}, policy_reader=reader, clock=lambda: NOW, transport=transport)
    with pytest.raises(MemoryError) as error:
        router.dispatch({"alias": "memory.imported", "operation": "recall", "arguments": {"query": "x"}}, principal=bot)
    assert error.value.status == 403
    assert router.aliases(bot) == ()


@pytest.mark.skipif(os.name != "posix", reason="protected policy storage requires POSIX")
def test_real_policy_withdrawal_holds_inflight_imported_bot_but_not_device(tmp_path, monkeypatch):
    from anvil_serving.memory import store as store_module
    from anvil_serving.memory.policy import Principal as PolicyPrincipal
    from anvil_serving.memory.receipts import ReceiptStore
    from anvil_serving.memory.store import PolicyReader, PolicyStore

    monkeypatch.setattr(store_module, "_OWNER_UID", os.geteuid())
    monkeypatch.setattr(PolicyStore, "_root", lambda _self: None)
    state, witness, receipts = (tmp_path / name for name in ("state", "witness", "receipts"))
    for path in (state, witness):
        path.mkdir(mode=0o750)
        path.chmod(0o750)
    receipts.mkdir(mode=0o700)
    writer = PolicyStore(state, witness, reader_gid=state.stat().st_gid,
                         receipts=ReceiptStore(receipts, initialize=True, clock=lambda: 100))
    owner = PolicyPrincipal("owner", "management", True)
    writer.initialize(owner.subject)

    def change(action, value):
        receipt, scope = writer.preview(owner, action, value, expected_revision=writer.snapshot().revision,
                                        expires_at=110)
        return writer.apply(owner, action, value, receipt=receipt, scope=scope, now=NOW)

    key, device_key, capability = "key_ts_1234567890123456", "key-device", "example.test/node-one"
    binding = BotBinding("bot:one", key, "login", "100.64.0.10", capability, "bot-home")
    change("add-bank", Bank("bot-home", binding.subject, "bot"))
    change("bind-bot", binding)
    change("grant", Grant("home", binding.subject, "bot", "bot-home", NOW, permanent=True))
    reader = PolicyReader(state, witness, reader_gid=state.stat().st_gid)
    bot = Principal(key, ("memory.imported",), PATHS, is_bot=True,
                    verified_tailscale=Requirement("login", capability, "bot"), verified_device_id="100.64.0.10")
    device = Principal(device_key, ("memory.imported",), PATHS)
    routes = tuple(MemoryRoute("memory.imported", item, "hindsight", "fleet-imported",
                               "http://127.0.0.1:9010", "TOKEN") for item in (key, device_key))
    calls = []
    def transport(url, **_kwargs):
        calls.append(url)
        if len(calls) == 1:
            change("withdraw", binding.subject)
        return b'{"results":[{"id":"fact","text":"private in-flight"}]}'

    router = MemoryRouter(routes, env={"TOKEN": "synthetic"}, policy_reader=reader,
                          clock=lambda: NOW, transport=transport)
    body = {"alias": "memory.imported", "operation": "recall", "arguments": {"query": "x"}}
    assert router.aliases(bot) == ("memory.imported",)
    with pytest.raises(MemoryError) as error:
        router.dispatch(body, principal=bot)
    assert error.value.status == 403
    assert reader.snapshot().bot_bindings == ()
    assert router.aliases(bot) == () and router.granted_operations(bot) == {}
    mcp = MemoryMCP(router, bot, router.aliases(bot))
    listed = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, {})
    assert listed["result"]["tools"] == []
    assert mcp._call("memory_recall", {"alias": "memory.imported", "query": "x"})["ok"] is False
    with pytest.raises(MemoryError):
        router.dispatch(body, principal=bot)
    assert len(calls) == 1
    assert router.aliases(device) == ("memory.imported",)
    assert router.dispatch(body, principal=device)["result"]["results"][0]["text"] == "private in-flight"
    assert len(calls) == 2


def test_declared_aliases_remain_distinct_from_live_discovery():
    key = "key-fixed"
    fixed = replace(ROUTE, alias="memory.bot", principal=key, bank="bot-home", access_file=None)
    principal = Principal(key, ("memory.bot",), PATHS, is_bot=True)
    router = MemoryRouter((fixed,), env={"TOKEN": "synthetic"}, policy_reader=Reader(Policy("1", (), ())), clock=lambda: NOW)
    assert router.governed and router.configured_aliases(principal) == ("memory.bot",)
    assert router.aliases(principal) == ()

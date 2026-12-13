"""Borrowed MCP operations are dynamically scoped and preserve fixed clients."""
import json

import pytest

from anvil_serving.control_plane.mcp import protocol
from anvil_serving.router.config import MemoryRoute
from anvil_serving.router.memory import MemoryRouter
from anvil_serving.router.memory_mcp import MemoryMCP


class Memory:
    def __init__(self):
        self.grants = {"recall": ["grant-recall"], "reflect": ["grant-reflect"]}
        self.calls = []

    def granted_operations(self, principal):
        return self.grants

    def aliases(self, principal):
        return ("memory.imported",)

    def dispatch(self, body, *, principal):
        self.calls.append((body, principal))
        return {"operation": body["operation"], "result": {}}


def request(mcp, version, method, params):
    params = dict(params)
    if version == protocol.PROTOCOL_VERSION:
        params["_meta"] = {protocol.PROTOCOL_VERSION_META_KEY: version,
                           protocol.CLIENT_CAPABILITIES_META_KEY: {}}
    return mcp.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                      {"MCP-Protocol-Version": version})


@pytest.mark.parametrize("version", ["2025-11-25", protocol.PROTOCOL_VERSION])
def test_discovery_and_invocation_recheck_grant_per_operation(version):
    memory = Memory()
    principal = object()
    mcp = MemoryMCP(memory, principal, ())
    listed = request(mcp, version, "tools/list", {})["result"]
    tools = {tool["name"]: tool for tool in listed["tools"]}
    assert set(tools) == {"memory_recall", "memory_reflect"}
    assert tools["memory_recall"]["inputSchema"]["properties"]["grant_id"]["enum"] == ["grant-recall"]
    assert "alias" not in tools["memory_recall"]["inputSchema"]["properties"]
    if version == protocol.PROTOCOL_VERSION:
        assert listed["ttlMs"] == 0 and listed["cacheScope"] == "private"
    else:
        assert "ttlMs" not in listed and "cacheScope" not in listed
    reply = request(mcp, version, "tools/call", {"name": "memory_recall",
                    "arguments": {"grant_id": "grant-recall", "query": "facts"}})["result"]
    assert not reply["isError"]
    assert memory.calls == [({"grant_id": "grant-recall", "operation": "recall",
                             "arguments": {"query": "facts"}}, principal)]
    memory.grants = {}
    assert request(mcp, version, "tools/list", {})["result"]["tools"] == []
    denied = request(mcp, version, "tools/call", {"name": "memory_recall",
                     "arguments": {"grant_id": "grant-recall", "query": "facts"}})
    assert "error" in denied or denied["result"]["isError"]
    assert len(memory.calls) == 1


@pytest.mark.parametrize("version", ["2025-11-25", protocol.PROTOCOL_VERSION])
def test_fixed_alias_cannot_be_combined_with_grant_or_bank(version):
    memory = Memory()
    mcp = MemoryMCP(memory, object(), ("memory.imported",))
    schema = {tool["name"]: tool for tool in request(mcp, version, "tools/list", {})["result"]["tools"]}
    assert "grant_id" in schema["memory_recall"]["inputSchema"]["properties"]
    assert "grant_id" not in schema["memory_retain"]["inputSchema"]["properties"]
    for extra in ({"alias": "memory.imported"}, {"bank": "other"}):
        response = request(mcp, version, "tools/call", {"name": "memory_recall", "arguments": {
            "grant_id": "grant-recall", "query": "x", **extra}})["result"]
        assert response["isError"]
    assert not memory.calls


def test_legacy_fixed_only_catalog_is_unchanged():
    class LegacyMemory:
        def aliases(self, principal):
            return ("memory.imported",)

    mcp = MemoryMCP(LegacyMemory(), object(), ("memory.imported",))
    tools = request(mcp, "2025-11-25", "tools/list", {})["result"]["tools"]
    assert {tool["name"] for tool in tools} == {"memory_recall", "memory_reflect", "memory_retain"}
    assert all("grant_id" not in json.dumps(tool) for tool in tools)
    current = request(mcp, protocol.PROTOCOL_VERSION, "tools/list", {})["result"]
    assert current["ttlMs"] == protocol.DEFAULT_CACHE_TTL_MS
    assert current["cacheScope"] == protocol.DEFAULT_CACHE_SCOPE


def test_explicit_legacy_header_accepts_matching_optional_metadata():
    mcp = MemoryMCP(Memory(), object(), ("memory.imported",))
    listed = request(mcp, "2025-11-25", "tools/list", {
        "_meta": {protocol.PROTOCOL_VERSION_META_KEY: "2025-11-25", "progressToken": "fixture"},
    })["result"]
    assert {tool["name"] for tool in listed["tools"]} == {"memory_recall", "memory_reflect", "memory_retain"}


@pytest.mark.parametrize("version", ["2025-11-25", protocol.PROTOCOL_VERSION])
def test_string_principal_cannot_invoke_alias_outside_mcp_allowlist(version):
    calls = []

    def respond(url, **_kwargs):
        calls.append(url)
        return b'{"results":[{"id":"fact","text":"safe fact"}]}'

    routes = tuple(MemoryRoute(alias, key, "hindsight", "fixture-bank", "http://127.0.0.1:9010", "TOKEN")
                   for alias, key in (("memory.allowed", "fixture-key"), ("memory.excluded", "fixture-key"),
                                      ("memory.other", "other-key")))
    router = MemoryRouter(routes, env={"TOKEN": "synthetic"}, transport=respond)
    mcp = MemoryMCP(router, "fixture-key", ("MEMORY.ALLOWED", "memory.stale"))

    def recall(alias):
        response = request(mcp, version, "tools/call", {"name": "memory_recall",
                           "arguments": {"alias": alias, "query": "find"}})["result"]
        return json.loads(response["content"][0]["text"])

    listed = request(mcp, version, "tools/list", {})["result"]["tools"]
    assert all(tool["inputSchema"]["properties"]["alias"]["enum"] == ["memory.allowed"] for tool in listed)
    assert recall(" MEMORY.EXCLUDED ")["code"] == "key_access_denied"
    for alias in ("memory.unknown", "memory.stale", "memory.other"):
        assert recall(alias)["code"] == "memory_forbidden"
    assert not calls
    assert recall(" MEMORY.ALLOWED ")["ok"] is True
    assert len(calls) == 1


@pytest.mark.parametrize("version", ["2025-11-25", protocol.PROTOCOL_VERSION])
def test_borrowed_only_mcp_cannot_invoke_connect_home(version, monkeypatch):
    from tests.router.test_memory_governance import PERSON, setup_router

    router, reader, _, calls = setup_router()
    mcp = MemoryMCP(router, PERSON, ())

    def recall(arguments):
        response = request(mcp, version, "tools/call", {"name": "memory_recall",
                           "arguments": {"query": "find", **arguments}})["result"]
        return json.loads(response["content"][0]["text"])

    listed = request(mcp, version, "tools/list", {})["result"]["tools"]
    assert [tool["name"] for tool in listed] == ["memory_recall"]
    assert "alias" not in listed[0]["inputSchema"]["properties"]

    def unexpected_policy_read():
        pytest.fail("excluded aliases need no live policy lookup")

    with monkeypatch.context() as context:
        context.setattr(reader, "snapshot", unexpected_policy_read)
        assert recall({"alias": " MEMORY.USER "})["code"] == "key_access_denied"
        assert recall({"alias": "memory.unknown"})["code"] == "memory_forbidden"
    assert not calls
    assert recall({"grant_id": "borrow"})["ok"] is True
    assert len(calls) == 1 and "/banks/shared/" in calls[0][0]


@pytest.mark.parametrize("home_active", [False, True])
def test_governed_catalog_expires_immediately_without_borrowed_grants(home_active):
    from dataclasses import replace
    from tests.router.test_memory_governance import GRANTS, PERSON, setup_router

    router, reader, _, _ = setup_router()
    reader.policy = replace(reader.policy, grants=(
        replace(GRANTS[0], revoked=not home_active), replace(GRANTS[1], revoked=True)))
    mcp = MemoryMCP(router, PERSON, ("memory.user",))
    result = request(mcp, protocol.PROTOCOL_VERSION, "tools/list", {})["result"]
    assert bool(result["tools"]) is home_active
    assert result["ttlMs"] == 0 and result["cacheScope"] == "private"


@pytest.mark.parametrize("metadata_version, header, error_code", [
    (None, protocol.PROTOCOL_VERSION, -32602),
    ("2020-01-01", protocol.PROTOCOL_VERSION, protocol.UNSUPPORTED_PROTOCOL_VERSION),
    (protocol.PROTOCOL_VERSION, "2020-01-01", protocol.HEADER_MISMATCH),
    (protocol.PROTOCOL_VERSION, "2025-11-25", protocol.HEADER_MISMATCH),
])
def test_malformed_tools_list_does_not_check_governed_discovery(metadata_version, header, error_code, monkeypatch):
    from tests.router.test_memory_governance import PERSON, setup_router

    router, reader, _, _ = setup_router()

    def unexpected_read():
        pytest.fail("invalid metadata must be rejected before reading governed policy")

    monkeypatch.setattr(reader, "snapshot", unexpected_read)
    mcp = MemoryMCP(router, PERSON, ("memory.user",))
    params = {}
    if metadata_version is not None:
        params["_meta"] = {protocol.PROTOCOL_VERSION_META_KEY: metadata_version,
                           protocol.CLIENT_CAPABILITIES_META_KEY: {}}
    result = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": params},
                        {"MCP-Protocol-Version": header})
    assert result["error"]["code"] == error_code


def test_wrong_operation_and_failed_discovery_fail_closed():
    memory = Memory()
    mcp = MemoryMCP(memory, object(), ("memory.imported",))
    reply = mcp._call("memory_reflect", {"grant_id": "grant-recall", "query": "x"})
    assert not reply["ok"] and not memory.calls
    memory.granted_operations = lambda _: (_ for _ in ()).throw(RuntimeError())
    assert not mcp._call("memory_recall", {"grant_id": "grant-recall", "query": "x"})["ok"]


@pytest.mark.parametrize("version", ["2025-11-25", protocol.PROTOCOL_VERSION])
def test_expired_grant_disappears_and_stale_call_cannot_reach_backend(version):
    from datetime import timedelta
    from tests.router.test_memory_governance import PERSON, setup_router

    router, _, clock, calls = setup_router()
    mcp = MemoryMCP(router, PERSON, ())
    params = {"name": "memory_recall", "arguments": {"grant_id": "borrow", "query": "facts"}}
    listed = request(mcp, version, "tools/list", {})["result"]["tools"]
    assert [item["name"] for item in listed] == ["memory_recall"]
    result = request(mcp, version, "tools/call", params)["result"]
    assert not result["isError"]
    assert "safe fact" in str(result) and "private-id" not in str(result)
    clock[0] += timedelta(hours=2)
    assert request(mcp, version, "tools/list", {})["result"]["tools"] == []
    denied = request(mcp, version, "tools/call", params)
    assert "error" in denied or denied["result"]["isError"]
    assert len(calls) == 1

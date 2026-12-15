"""Offline compatibility baseline for the fixed fleet memory route."""

from contextlib import contextmanager
import http.client
import json
import secrets
import threading

import pytest

from anvil_serving.router.config import MemoryRoute, ServerConfig
from anvil_serving.router.front_door import make_server
from anvil_serving.router.keys import KeyStore
from anvil_serving.router.memory import MemoryRouter
from tests.router.helpers import StaticBackend
from tests.router.key_fixtures import tmp_path as tmp_path


# Keep client addresses independent of server constants so a route rename fails this test.
MEMORY_PATH = "/v1/memory"
MEMORY_MCP_PATH = "/v1/memory/mcp"
ALIAS = "memory.imported"
BANK = "fleet-imported"
VERSIONS = ("2025-11-25", "2026-07-28")


@contextmanager
def fleet_server(tmp_path, *, governed=False):
    store = KeyStore.initialize(tmp_path / "keys.sqlite3")
    metadata, allowed_key = store.create("allowed", [ALIAS], [MEMORY_PATH, MEMORY_MCP_PATH])
    _, other_key = store.create("other", [ALIAS], [MEMORY_PATH, MEMORY_MCP_PATH])
    calls = []

    def transport(url, **kwargs):
        calls.append((url, json.loads(kwargs["data"])))
        if url.endswith("/recall"):
            return json.dumps(
                {
                    "results": [
                        {"id": "fact-one", "text": "a" * 20000},
                        {"id": "fact-two", "text": "b" * 20000},
                    ]
                }
            ).encode()
        return b'{"ok":true}'

    route = MemoryRoute(
        ALIAS, metadata["key_id"], "hindsight", BANK, "http://127.0.0.1:9010", "TEST_MEMORY_TOKEN"
    )
    memory = MemoryRouter(
        (route,), env={"TEST_MEMORY_TOKEN": secrets.token_hex(32)}, transport=transport,
        policy_reader=object() if governed else None,
    )
    httpd = make_server(
        "127.0.0.1",
        0,
        StaticBackend(["unused"]),
        auth_token=secrets.token_hex(32),
        memory=memory,
        server_config=ServerConfig(api_keys_path=str(store.path)),
    )
    httpd.daemon_threads = False
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield httpd.server_address, allowed_key, other_key, calls
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


def post(address, key, path, payload, headers=None):
    connection = http.client.HTTPConnection(*address, timeout=5)
    try:
        connection.request(
            "POST",
            path,
            json.dumps(payload),
            {
                "Authorization": "Bearer " + key,
                "Content-Type": "application/json",
                "Connection": "close",
                **(headers or {}),
            },
        )
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def mcp_request(version, method, params):
    params = dict(params)
    if version == "2026-07-28":
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


def mcp_call(address, key, version, method, params):
    status, response = post(
        address,
        key,
        MEMORY_MCP_PATH,
        mcp_request(version, method, params),
        {"MCP-Protocol-Version": version},
    )
    assert status == 200
    return response["result"]


def test_fixed_route_rest_preserves_payload_bounds_and_isolation(tmp_path):
    with fleet_server(tmp_path) as (address, key, other, calls):

        def invoke(operation, arguments, **extra):
            return post(
                address,
                key,
                MEMORY_PATH,
                {"alias": ALIAS, "operation": operation, "arguments": arguments, **extra},
            )

        status, result = invoke(
            "retain", {"content": "marker", "context": "synthetic", "tags": ["test"]}
        )
        assert status == 200 and result["result"] == {"ok": True}
        assert calls[-1] == (
            "http://127.0.0.1:9010/v1/default/banks/fleet-imported/memories",
            {
                "items": [{"content": "marker", "context": "synthetic", "tags": ["test"]}],
                "async": False,
            },
        )
        status, result = invoke("recall", {"query": "marker", "tags": ["test"], "max_tokens": 1024})
        assert status == 200 and result["result"]["truncated"] is True
        assert result["result"]["omitted_results"] == 1
        assert [fact["id"] for fact in result["result"]["results"]] == ["fact-one"]
        assert calls[-1][1] == {
            "query": "marker",
            "budget": "mid",
            "max_tokens": 1024,
            "tags": ["test"],
            "include": {"entities": None, "chunks": None, "source_facts": None},
        }
        assert invoke("reflect", {"query": "summarize"})[0] == 200
        assert calls[-1] == (
            "http://127.0.0.1:9010/v1/default/banks/fleet-imported/reflect",
            {"query": "summarize", "budget": "low", "max_tokens": 4096},
        )
        count = len(calls)
        assert invoke("recall", {"query": "x"}, bank="other-bank")[0] == 422
        status, denied = post(
            address,
            other,
            MEMORY_PATH,
            {"alias": ALIAS, "operation": "recall", "arguments": {"query": "x"}},
        )
        assert status == 403 and denied["error"]["type"] == "memory_forbidden"
        assert len(calls) == count


@pytest.mark.parametrize("version", VERSIONS)
def test_mcp_discovery_and_calls_use_the_same_fixed_route(tmp_path, version):
    with fleet_server(tmp_path) as (address, key, other, calls):
        if version == "2025-11-25":
            assert (
                mcp_call(address, key, version, "initialize", {"protocolVersion": version})[
                    "protocolVersion"
                ]
                == version
            )
        else:
            assert (
                version
                in mcp_call(address, key, version, "server/discover", {})["supportedVersions"]
            )
        tools = mcp_call(address, key, version, "tools/list", {})["tools"]
        assert {tool["name"] for tool in tools} == {
            "memory_retain",
            "memory_recall",
            "memory_reflect",
        }
        for name, arguments in (
            ("memory_retain", {"content": "marker", "tags": ["test"]}),
            ("memory_recall", {"query": "marker"}),
            ("memory_reflect", {"query": "summary"}),
        ):
            result = mcp_call(
                address,
                key,
                version,
                "tools/call",
                {"name": name, "arguments": {"alias": ALIAS, **arguments}},
            )
            assert not result.get("isError", False)
            value = json.loads(result["content"][0]["text"])
            assert value["operation"] == name.removeprefix("memory_")
            if name == "memory_recall":
                assert value["result"]["truncated"] and value["result"]["omitted_results"] == 1
        assert [url.split("/banks/")[-1] for url, _ in calls] == [
            "fleet-imported/memories",
            "fleet-imported/memories/recall",
            "fleet-imported/reflect",
        ]
        count = len(calls)
        override = mcp_call(
            address,
            key,
            version,
            "tools/call",
            {
                "name": "memory_recall",
                "arguments": {"alias": ALIAS, "query": "x", "bank": "other-bank"},
            },
        )
        assert override["isError"] is True
        denied = mcp_call(
            address,
            other,
            version,
            "tools/call",
            {"name": "memory_recall", "arguments": {"alias": ALIAS, "query": "x"}},
        )
        assert denied["isError"] is True
        assert len(calls) == count


@pytest.mark.parametrize("version", VERSIONS)
def test_fresh_bridge_discovery_with_governance_enabled(tmp_path, version):
    with fleet_server(tmp_path, governed=True) as (address, key, _, calls):
        result = mcp_call(address, key, version, "tools/list", {})
        assert {tool["name"] for tool in result["tools"]} == {
            "memory_retain", "memory_recall", "memory_reflect",
        }
        if version == "2026-07-28":
            assert result["ttlMs"] == 0 and result["cacheScope"] == "private"
        else:
            assert "ttlMs" not in result and "cacheScope" not in result
        assert not calls

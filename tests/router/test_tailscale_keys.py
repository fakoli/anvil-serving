"""Tailscale-bound keys and Connect credentials share a single front door."""
from dataclasses import replace
import http.client
import ipaddress
import json
from pathlib import Path
import secrets
import socket
import sys
import tempfile
import threading

import pytest

from anvil_serving.router import config, connect_keys, keys
from anvil_serving.router.front_door import make_server, MEMORY_PATH, MEMORY_MCP_PATH
from anvil_serving.router.keys import KeyStore
from anvil_serving.router.memory import MemoryRouter
from tests.router.helpers import StaticBackend
from tests.router.key_fixtures import tmp_path as tmp_path
from tests.router.test_connect_keys import OWNER, FENCE
from tests.router.test_memory import ROUTE
from tests.router.test_memory_http import current_request

TEST_IPV6_RANGE = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
LOGIN = "member@example.test"
CAP = "example.test/cap/notes"
HEADERS = {"Tailscale-User-Login": LOGIN, "Tailscale-App-Capabilities": json.dumps({CAP: [{}]})}
RECALL = {"alias": "memory.notes", "operation": "recall", "arguments": {"query": "check"}}
MCP = current_request(1, "tools/call", {"name": "memory_recall", "arguments": {
    "alias": "memory.notes", "query": "check"}})


def send(address, key, path=MEMORY_PATH, body=RECALL, headers=None):
    client = http.client.HTTPConnection("127.0.0.1", timeout=5)
    if isinstance(address, Path):
        client.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.sock.settimeout(5)
        client.sock.connect(str(address))
    else:
        client.port = address[1]
    try:
        try:
            client.request("GET" if body is None else "POST", path,
                           None if body is None else json.dumps(body),
                           {"Authorization": "Bearer " + key, "Content-Type": "application/json",
                            "Connection": "close", **(headers or {})})
        except BrokenPipeError:
            # A denial can close the socket after headers, before the body.
            # Still require the actual HTTP response and its exact status.
            pass
        response = client.getresponse()
        return response.status, response.read()
    finally:
        client.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Serve uses Linux Unix peer credentials")
@pytest.mark.parametrize("version", ["2025-11-25", "2026-07-28"])
def test_bot_imported_route_requires_its_enrolled_serve_node(tmp_path, monkeypatch, version):
    from datetime import datetime, timezone
    from anvil_serving.memory.policy import Bank, BotBinding, Grant, Policy
    from anvil_serving.router import tailscale
    from tests.router.test_memory_governance import Reader

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    store = KeyStore.initialize(tmp_path / "keys.sqlite3")
    prepared = tmp_path / "bot.key"
    assert keys.dispatch(["prepare-tailscale", "--out", str(prepared)]) == 0
    secret = prepared.read_text().strip()
    metadata, _ = store.create("bot", ["memory.imported"], [MEMORY_PATH, MEMORY_MCP_PATH],
                               tailscale_verifier=keys._prepared_verifier(str(prepared)))
    key_id = metadata["key_id"]
    binding = BotBinding("bot:one", key_id, LOGIN, "100.64.0.10", CAP, "notes")
    home = Grant("home", "bot:one", "bot", "notes", now, permanent=True)
    borrowed = Grant("borrow", "bot:one", "bot", "shared", now, permanent=True)
    reader = Reader(Policy("1", (Bank("notes", "bot:one", "bot"), Bank("shared", "human:other", "human")),
                           (home, borrowed), (binding,)))
    calls = []
    def transport(url, **_kwargs):
        calls.append(url)
        return b'{"results":[{"id":"synthetic-id","text":"permitted"}]}'
    memory = MemoryRouter((replace(ROUTE, alias="memory.imported", principal=key_id, bank="imported"),),
                          env={"HINDSIGHT_TOKEN": "synthetic"}, transport=transport,
                          policy_reader=reader, clock=lambda: now)
    monkeypatch.setattr(tailscale, "_root_peer", lambda connection: connection.family == socket.AF_UNIX)
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        ingress = Path(directory) / "serve.sock"
        settings = tmp_path / "router.toml"
        settings.write_text(f'''
[server]
auth_env = "ROUTER_TOKEN"
api_keys_path = "{store.path}"
[server.tailscale]
socket = "{ingress}"
[server.tailscale.keys.{key_id}]
category = "bot"
login = "{LOGIN}"
capability = "{CAP}"
''')
        server = make_server("127.0.0.1", 0, StaticBackend(["ok"]), auth_token=secrets.token_urlsafe(),
                             memory=memory, server_config=config.load_server_config(str(settings)))
        server.daemon_threads = False
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            correct = {**HEADERS, "X-Forwarded-For": "100.64.0.10"}
            wrong = {**HEADERS, "X-Forwarded-For": "100.64.0.11"}
            recall = {"alias": "memory.imported", "operation": "recall", "arguments": {"query": "find"}}
            assert send(ingress, secret, body=recall, headers=wrong)[0] == 403
            body = current_request(1, "tools/list", {}) if version == "2026-07-28" else {
                "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
            status, response = send(ingress, secret, MEMORY_MCP_PATH, body,
                                    {**wrong, "MCP-Protocol-Version": version})
            assert status in (200, 403)
            if status == 200:
                assert json.loads(response)["result"]["tools"] == []
            assert not calls
            assert send(ingress, secret, body=recall, headers=correct)[0] == 200
            assert len(calls) == 1 and "/banks/imported/" in calls[0]
            status, response = send(ingress, secret, MEMORY_MCP_PATH, body,
                                    {**correct, "MCP-Protocol-Version": version})
            assert status == 200
            tools = {item["name"]: item for item in json.loads(response)["result"]["tools"]}
            assert "memory.imported" in tools["memory_recall"]["inputSchema"]["properties"]["alias"]["enum"]
            assert "grant_id" not in tools["memory_recall"]["inputSchema"]["properties"]
            assert len(calls) == 1
        finally:
            server.shutdown()
            thread.join(5)
            server.server_close()


@pytest.mark.skipif(sys.platform != "linux", reason="Serve uses Linux Unix peer credentials")
@pytest.mark.parametrize(("version", "node_address", "other_node"), [
    ("2025-11-25", "100.64.0.10", "100.64.0.11"),
    ("2026-07-28", str(TEST_IPV6_RANGE[16]), str(TEST_IPV6_RANGE[17])),
])
def test_borrowed_access_binds_actual_serve_node_and_survives_home_revocation(
        tmp_path, monkeypatch, version, node_address, other_node):
    from datetime import datetime, timezone
    from anvil_serving.memory.policy import Bank, BotBinding, Grant, Policy
    from anvil_serving.router import tailscale
    from tests.router.test_memory_governance import Reader

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    store = KeyStore.initialize(tmp_path / "keys.sqlite3")
    prepared = tmp_path / "device.key"
    assert keys.dispatch(["prepare-tailscale", "--out", str(prepared)]) == 0
    secret = prepared.read_text().strip()
    metadata, _ = store.create("bot", ["memory.notes"], [MEMORY_PATH, MEMORY_MCP_PATH, "/v1/models"],
                               tailscale_verifier=keys._prepared_verifier(str(prepared)))
    key_id = metadata["key_id"]
    legacy_prepared = tmp_path / "legacy.key"
    assert keys.dispatch(["prepare-tailscale", "--out", str(legacy_prepared)]) == 0
    legacy_secret = legacy_prepared.read_text().strip()
    legacy_metadata, _ = store.create("legacy", ["memory.imported"], [MEMORY_PATH, "/v1/models"],
                                      tailscale_verifier=keys._prepared_verifier(str(legacy_prepared)))
    legacy_id = legacy_metadata["key_id"]
    binding = BotBinding("bot:one", key_id, LOGIN, node_address, CAP, "notes")
    home = Grant("home", "bot:one", "bot", "notes", now, permanent=True)
    borrowed = Grant("borrow", "bot:one", "bot", "shared", now, permanent=True)
    reader = Reader(Policy("1", (Bank("notes", "bot:one", "bot"), Bank("shared", "human:other", "human")),
                           (home, borrowed), (binding,)))
    calls = []
    def transport(url, **_kwargs):
        calls.append(url)
        return b'{"results":[{"id":"synthetic-id","text":"permitted"}]}'
    memory = MemoryRouter((replace(ROUTE, alias="memory.notes", principal=key_id, bank="notes"),
                           replace(ROUTE, alias="memory.imported", principal=legacy_id, bank="imported")),
                          env={"HINDSIGHT_TOKEN": "synthetic"}, transport=transport,
                          policy_reader=reader, clock=lambda: now)
    monkeypatch.setattr(tailscale, "_root_peer", lambda connection: connection.family == socket.AF_UNIX)
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        ingress = Path(directory) / "serve.sock"
        settings = tmp_path / "router.toml"
        settings.write_text(f'''
[server]
auth_env = "ROUTER_TOKEN"
api_keys_path = "{store.path}"
[server.tailscale]
socket = "{ingress}"
[server.tailscale.keys.{key_id}]
category = "bot"
login = "{LOGIN}"
capability = "{CAP}"
[server.tailscale.keys.{legacy_id}]
login = "{LOGIN}"
''')
        server = make_server("127.0.0.1", 0, StaticBackend(["ok"]), auth_token=secrets.token_urlsafe(),
                             model_routes=("memory.notes", "memory.imported"), memory=memory,
                             server_config=config.load_server_config(str(settings)))
        server.daemon_threads = False
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            headers = {**HEADERS, "X-Forwarded-For": node_address}
            recall = {"grant_id": "borrow", "operation": "recall", "arguments": {"query": "find"}}
            assert send(server.server_address, secret, body=recall, headers=headers)[0] == 403
            for forwarded in (None, "invalid", other_node, f"{node_address}, {other_node}",
                              "100.128.0.10", f"{TEST_IPV6_RANGE[16]}%test"):
                bad = dict(HEADERS)
                if forwarded is not None:
                    bad["X-Forwarded-For"] = forwarded
                assert send(ingress, secret, body=recall, headers=bad)[0] == 403
                assert send(ingress, secret, body=RECALL, headers=bad)[0] == 403
            duplicate = http.client.HTTPConnection("127.0.0.1", timeout=5)
            duplicate.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            duplicate.sock.settimeout(5)
            duplicate.sock.connect(str(ingress))
            payload = json.dumps(recall).encode()
            try:
                duplicate.putrequest("POST", MEMORY_PATH)
                for name, value in {**HEADERS, "Authorization": "Bearer " + secret,
                                    "Content-Type": "application/json", "Content-Length": str(len(payload)),
                                    "Connection": "close"}.items():
                    duplicate.putheader(name, value)
                duplicate.putheader("X-Forwarded-For", node_address)
                duplicate.putheader("X-Forwarded-For", other_node)
                duplicate.endheaders(payload)
                response = duplicate.getresponse()
                assert response.status == 403
                response.read()
            finally:
                duplicate.close()
            assert not calls
            status, raw = send(ingress, legacy_secret, "/v1/models", None, HEADERS)
            assert status == 200 and [entry["id"] for entry in json.loads(raw)["data"]] == ["memory.imported"]
            assert send(ingress, legacy_secret, body={**RECALL, "alias": "memory.imported"}, headers=HEADERS)[0] == 200
            assert len(calls) == 1 and "/banks/imported/" in calls[0]
            calls.clear()
            wrong_node = {**headers, "X-Forwarded-For": other_node}
            status, raw = send(ingress, secret, "/v1/models", None, wrong_node)
            assert status == 200 and json.loads(raw)["data"] == []
            status, raw = send(ingress, secret, "/v1/models", None, headers)
            assert status == 200 and [entry["id"] for entry in json.loads(raw)["data"]] == ["memory.notes"]
            assert send(ingress, secret, body=RECALL, headers=headers)[0] == 200
            assert len(calls) == 1 and "/banks/notes/" in calls[0]
            calls.clear()
            reader.policy = replace(reader.policy, grants=(replace(home, revoked=True), borrowed))
            status, raw = send(ingress, secret, "/v1/models", None, headers)
            assert status == 200 and json.loads(raw)["data"] == []
            status, raw = send(ingress, secret, body=recall, headers=headers)
            assert status == 200 and json.loads(raw)["result"]["results"] == [{"text": "permitted"}]

            def mcp(method, params):
                body = current_request(1, method, params) if version == "2026-07-28" else {
                    "jsonrpc": "2.0", "id": 1, "method": method, "params": params}
                status, response = send(ingress, secret, MEMORY_MCP_PATH, body,
                                        {**headers, "MCP-Protocol-Version": version})
                assert status == 200
                return json.loads(response)

            tools = mcp("tools/list", {})["result"]["tools"]
            assert {tool["name"] for tool in tools} == {"memory_recall"}
            assert tools[0]["inputSchema"]["properties"]["grant_id"]["enum"] == ["borrow"]
            call = {"name": "memory_recall", "arguments": {"grant_id": "borrow", "query": "find"}}
            assert mcp("tools/call", call)["result"]["isError"] is False
            assert len(calls) == 2 and all("/banks/shared/" in url for url in calls)
            reader.policy = replace(reader.policy, grants=(replace(home, revoked=True), replace(borrowed, revoked=True)))
            assert send(ingress, secret, body=recall, headers=headers)[0] == 403
            assert mcp("tools/list", {})["result"]["tools"] == []
            stale = mcp("tools/call", call)
            assert "error" in stale or stale["result"]["isError"] is True
            assert len(calls) == 2
        finally:
            server.shutdown()
            thread.join(5)
            server.server_close()


@pytest.mark.skipif(sys.platform != "linux", reason="Serve uses Linux Unix peer credentials")
def test_identity_gate_and_connect_coexist(tmp_path, monkeypatch):
    store = KeyStore.initialize(tmp_path / "keys.sqlite3")
    actor = (OWNER, "1", FENCE)
    store.owner_check = lambda *identity: identity == actor
    connect_keys.ConnectKeys(store, ["memory.user"])
    personal = "ask_" + secrets.token_urlsafe(32)
    connect_keys.provision_memory_key(store, actor, secret=personal, apply=True)
    prepared = tmp_path / "device.key"
    assert keys.dispatch(["prepare-tailscale", "--out", str(prepared)]) == 0
    bot = prepared.read_text().strip()
    metadata, _ = store.create("notes", ["memory.notes"], [MEMORY_PATH, MEMORY_MCP_PATH],
                               tailscale_verifier=keys._prepared_verifier(str(prepared)))
    key_id = metadata["key_id"]
    policy = tmp_path / "access.json"
    policy.write_text(json.dumps({"schema": "anvil-memory-access/v1", "users": {
        OWNER: {"admin": False, "default_bank": "personal", "banks": {"personal": ["recall"]}}}}))
    policy.chmod(0o600)
    calls = []

    def transport(url, **kwargs):
        calls.append(url)
        return b'{"results":[]}'

    memory = MemoryRouter([
        replace(ROUTE, alias="memory.notes", principal=key_id, bank="notes"),
        replace(ROUTE, alias="memory.user", principal="connect", bank="connect", access_file=str(policy)),
    ], env={"HINDSIGHT_TOKEN": secrets.token_urlsafe()}, transport=transport)
    # Even an inconsistent principal carrying a human owner cannot give a bot
    # the Connect alias through discovery or dispatch.
    from anvil_serving.router.memory import MemoryError
    mixed = replace(store.authenticate(personal), is_bot=True)
    assert memory.aliases(mixed) == ()
    with pytest.raises(MemoryError, match="not available"):
        memory.dispatch({**RECALL, "alias": "memory.user"}, principal=mixed)
    categories = []
    dispatch = memory.dispatch

    def record_dispatch(body, *, principal):
        categories.append(principal.category)
        return dispatch(body, principal=principal)

    monkeypatch.setattr(memory, "dispatch", record_dispatch)
    monkeypatch.setattr(connect_keys, "principal_checker", lambda *args: store.owner_check)
    monkeypatch.setenv("SIGNER_TEST", secrets.token_urlsafe(32))
    monkeypatch.setenv("CHECK_TEST", secrets.token_urlsafe(32))
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        ingress = Path(directory) / "serve.sock"
        settings = tmp_path / "router.toml"
        settings.write_text(f"""
[server]
auth_env = "ROUTER_TOKEN"
api_keys_path = "{store.path}"
connect_keys_env = "SIGNER_TEST"
connect_check_env = "CHECK_TEST"
connect_home_url = "https://home.example.test"
[server.tailscale]
socket = "{ingress}"
[server.tailscale.keys.{key_id}]
category = "bot"
login = "{LOGIN}"
capability = "{CAP}"
""")
        server = make_server("127.0.0.1", 0, StaticBackend(["ok"]), auth_token=secrets.token_urlsafe(),
                             memory=memory, server_config=config.load_server_config(str(settings)))
        server.daemon_threads = False
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        tcp = server.server_address
        try:
            assert send(tcp, bot, headers=HEADERS)[0] == 403
            assert send(tcp, bot, "/v1/models", None, HEADERS)[0] == 403
            from anvil_serving.router import tailscale
            monkeypatch.setattr(tailscale, "_root_peer", lambda connection: False)
            assert send(ingress, bot, headers=HEADERS)[0] == 403
            monkeypatch.setattr(tailscale, "_root_peer", lambda connection: connection.family == socket.AF_UNIX)
            for path, body in ((MEMORY_PATH, RECALL), (MEMORY_MCP_PATH, MCP)):
                for headers in ({}, {"Tailscale-User-Login": LOGIN},
                                {**HEADERS, "Tailscale-User-Login": "other@example.test"},
                                {**HEADERS, "Tailscale-App-Capabilities": '{"other":[]}'},
                                {**HEADERS, "Tailscale-App-Capabilities": "invalid-\xff"},
                                {**HEADERS, "Tailscale-App-Capabilities": "invalid"}):
                    assert send(ingress, bot, path, body, headers)[0] == 403
                assert send(tcp, bot, path, body, HEADERS)[0] == 403
            assert calls == []
            assert send(ingress, bot, headers={**HEADERS, "X-Caller-Category": "human"})[0] == 200
            assert send(ingress, bot, MEMORY_MCP_PATH, MCP, HEADERS)[0] == 200
            assert categories == ["bot", "bot"]
            assert len(calls) == 2 and all("/banks/notes/" in url for url in calls)
            with monkeypatch.context() as changed:
                changed.setattr(memory, "aliases", lambda principal: ("memory.changed",))
                assert send(ingress, bot, "/v1/models", None, HEADERS)[0] == 403
                assert send(ingress, bot, headers=HEADERS)[0] == 403
            assert send(ingress, bot, body={**RECALL, "bank": "personal"}, headers=HEADERS)[0] == 422
            assert send(ingress, bot, body={**RECALL, "alias": "memory.user"}, headers=HEADERS)[0] == 403
            assert send(tcp, personal)[0] == 403
            assert len(calls) == 2
            assert send(ingress, personal, body={**RECALL, "alias": "memory.user"})[0] == 403
            assert send(ingress, bot, "/v1/connect/keys", headers=HEADERS)[0] == 403
            assert send(tcp, personal, body={**RECALL, "alias": "memory.user"},
                        headers={"X-Caller-Category": "bot"})[0] == 200
            assert categories[-1] == "human"
            assert "/banks/personal/" in calls[-1]
            store.revoke(key_id)
            assert send(ingress, bot, headers=HEADERS)[0] == 401
        finally:
            server.shutdown()
            thread.join(5)
            server.server_close()
        assert not ingress.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Serve uses Linux Unix peer credentials")
def test_listener_thread_failure_releases_socket_before_restart(monkeypatch):
    from types import SimpleNamespace
    from anvil_serving.router.front_door import _RouterHTTPServer

    def unavailable(thread):
        raise RuntimeError("thread unavailable")

    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        ingress = Path(directory) / "serve.sock"
        policy = SimpleNamespace(socket_path=str(ingress))
        with _RouterHTTPServer(("127.0.0.1", 0), None) as server:
            server.enable_tailscale(policy)
            monkeypatch.setattr(threading.Thread, "start", unavailable)
            with pytest.raises(RuntimeError, match="thread unavailable"):
                server.serve_forever()
            assert not ingress.exists()
            assert server._serve_ingress.fileno() == -1


@pytest.mark.skipif(sys.platform != "linux", reason="Serve uses Linux Unix peer credentials")
@pytest.mark.parametrize("fail_before_identity", [True, False])
def test_failed_socket_setup_only_unlinks_verified_path(monkeypatch, fail_before_identity):
    from types import SimpleNamespace
    from anvil_serving.router import tailscale

    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        ingress = Path(directory) / "serve.sock"
        listener = tailscale.socketserver.UnixStreamServer(str(ingress), None, bind_and_activate=False)
        with monkeypatch.context() as patch:
            patch.setattr(tailscale.socketserver, "UnixStreamServer", lambda *args, **kwargs: listener)
            original = Path.lstat

            def fail_identity(path):
                if path == ingress:
                    raise OSError("unverified socket")
                return original(path)

            def fail_activation():
                raise OSError("socket activation")

            if fail_before_identity:
                patch.setattr(Path, "lstat", fail_identity)
            else:
                patch.setattr(listener, "server_activate", fail_activation)
            router = SimpleNamespace(RequestHandlerClass=None, process_request=None)
            with pytest.raises(OSError, match="socket"):
                tailscale.bind_ingress(SimpleNamespace(socket_path=str(ingress)), router)
        assert listener.fileno() == -1 and ingress.is_socket() == fail_before_identity


def _listening(path):
    with socket.socket(socket.AF_UNIX) as client:
        return client.connect_ex(str(path)) == 0


@pytest.mark.skipif(sys.platform != "linux", reason="Serve uses Linux Unix peer credentials")
def test_ingress_replaces_only_a_socket_without_a_listener():
    from types import SimpleNamespace
    from anvil_serving.router import tailscale

    router = SimpleNamespace(RequestHandlerClass=None, process_request=None)
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        ingress = Path(directory) / "serve.sock"
        policy = SimpleNamespace(socket_path=str(ingress))
        killed, _never_closed = tailscale.bind_ingress(policy, router)
        try:
            inode = ingress.lstat().st_ino
            with pytest.raises(ValueError, match="live listener"):
                tailscale.bind_ingress(policy, router)
            assert ingress.lstat().st_ino == inode and _listening(ingress)
        finally:
            killed.server_close()  # An unclean exit leaves the socket file behind.
        assert ingress.is_socket() and not _listening(ingress)
        _listener, close = tailscale.bind_ingress(policy, router)
        try:
            assert _listening(ingress)
        finally:
            close()
        assert not ingress.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Serve uses Linux Unix peer credentials")
@pytest.mark.parametrize("occupant", ["file", "symlink"])
def test_ingress_refuses_and_keeps_a_path_that_is_not_a_socket(occupant):
    from types import SimpleNamespace
    from anvil_serving.router import tailscale

    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        ingress, stale = Path(directory) / "serve.sock", Path(directory) / "other.sock"
        with socket.socket(socket.AF_UNIX) as abandoned:
            abandoned.bind(str(stale))
        if occupant == "file":
            ingress.write_text("kept")
        else:
            ingress.symlink_to(stale)  # Never reclaim another path through a link.
        inode = ingress.lstat().st_ino
        router = SimpleNamespace(RequestHandlerClass=None, process_request=None)
        with pytest.raises(ValueError, match="not a socket"):
            tailscale.bind_ingress(SimpleNamespace(socket_path=str(ingress)), router)
        assert ingress.lstat().st_ino == inode and stale.is_socket()


@pytest.mark.skipif(sys.platform != "linux", reason="Serve uses Linux Unix peer credentials")
def test_unusable_ingress_is_refused_before_router_ownership(tmp_path, monkeypatch):
    from anvil_serving.router import serve
    from tests.router.test_durable_state import _CONFIG_TEMPLATE

    store = KeyStore.initialize(tmp_path / "keys.sqlite3")
    monkeypatch.setattr(serve, "managed_router_admission",
                        lambda *args: pytest.fail("the owner registered before the socket was checked"))
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        ingress = Path(directory) / "serve.sock"
        ingress.write_text("kept")
        settings = tmp_path / "router.toml"
        settings.write_text(_CONFIG_TEMPLATE.format(server_keys=f'''
auth_env = "ROUTER_TOKEN"
api_keys_path = "{store.path}"
[server.tailscale]
socket = "{ingress}"
[server.tailscale.keys.key_ts_0123456789abcdef]
login = "{LOGIN}"
'''))
        with pytest.raises(ValueError, match="not a socket"):
            serve.build_server(str(settings), port=0, backends={"primary": StaticBackend(["ok"])},
                               env={"ROUTER_TOKEN": secrets.token_urlsafe()})
        assert ingress.read_text() == "kept"


def test_preparation_and_enrollment_require_the_new_key_type(tmp_path, capsys, monkeypatch):
    import hashlib
    import io
    from anvil_serving.router import key_container
    from tests.router.test_route_state import memory_configuration

    path = tmp_path / "prepared.key"
    settings = tmp_path / "router.toml"
    store = KeyStore.initialize(tmp_path / "keys.sqlite3")
    settings.write_text('[server]\nauth_env="ROUTER_TOKEN"\napi_keys_path=' + json.dumps(str(store.path)))
    prepare = ["prepare-tailscale", "--out", str(path)]
    assert keys.dispatch(prepare) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert not receipt["enrolled"] and not store.list_keys()
    assert keys.dispatch(prepare) == 2
    secret = path.read_text().strip()
    assert secret not in str(receipt)
    # A file prepared on Windows can be enrolled on either platform.
    path.write_bytes(secret.encode("ascii") + b"\r\n")
    enroll = ["create", "--config", str(settings), "--name", "notes", "--model", "memory.notes",
              "--path", MEMORY_PATH, "--prepared-tailscale", str(path)]
    assert keys.dispatch(enroll) == 2

    def configure(database):
        raw = memory_configuration(("memory.notes", receipt["key_id"], "notes"))
        raw = raw.replace(b'"/protected/keys.sqlite3"', json.dumps(str(database.path)).encode())
        settings.write_bytes(raw + f'''
[server.tailscale]
socket = "/run/private/serve.sock"
[server.tailscale.keys.{receipt["key_id"]}]
login = "{LOGIN}"
'''.encode())

    configure(store)
    # Two individually incompatible revisions must never be combined during enrollment.
    with monkeypatch.context() as patch:
        good = settings.read_bytes()
        reads = iter((good.replace(b"memory.notes", b"memory.changed"),
                      good.split(b"[server.tailscale]")[0]))
        patch.setattr(config, "open", lambda *_: io.BytesIO(next(reads)), raising=False)
        assert keys.dispatch(enroll) == 2
        assert next(reads).endswith(b"\n")
    mismatched = ["llm.primary" if arg == "memory.notes" else arg for arg in enroll]
    assert keys.dispatch(mismatched) == 2
    assert not store.list_keys()
    assert keys.dispatch(enroll + ["--out", str(tmp_path / "new")]) == 2
    assert keys.dispatch(enroll + ["--path", "/v1/chat/completions"]) == 2
    assert keys.dispatch(enroll + ["--model", "memory.other"]) == 2
    assert keys.dispatch(enroll) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["key_id"] == receipt["key_id"] and secret not in str(result)
    assert store.authenticate(secret) is None
    with pytest.raises(keys.KeyStoreError, match="invalid authentication"):
        store.authenticate(secret, include_tailscale="false")
    with pytest.raises(keys.KeyStoreError, match="ordinary credential"):
        store.grant_models(result["key_id"], ["memory.other"], ["memory.notes"], frozenset({"memory.other"}))
    from anvil_serving.router.usage_store import UsageStore
    UsageStore(store).migrate()
    for kind in ("service", "human"):
        with pytest.raises(keys.KeyStoreError, match="ordinary credential"):
            store.bind_owner(result["key_id"], kind, kind + ":fixture", 0)
    assert store.authenticate(secret, include_tailscale=True, snapshot=True).key_id == result["key_id"]
    assert store.authenticate(secret, include_tailscale=True).category == "device"
    with store._connect() as db:
        assert db.execute("SELECT token_hash FROM keys").fetchone()[0] != hashlib.sha256(secret.encode()).digest()
    server = make_server("127.0.0.1", 0, StaticBackend(["ok"]), auth_token=secrets.token_urlsafe(),
                         server_config=replace(config.load_server_config(str(settings)), tailscale=None))
    server.daemon_threads = False
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        assert send(server.server_address, secret, "/v1/models", None, HEADERS)[0] == 403
    finally:
        server.shutdown()
        thread.join(5)
        server.server_close()
    assert keys.dispatch(enroll) == 2
    assert len(store.list_keys()) == 1

    # Exercise the managed worker pipe with an independent store.
    remote = KeyStore.initialize(tmp_path / "worker.sqlite3")
    configure(remote)
    monkeypatch.setattr(key_container, "_runtime_config", lambda: str(settings))
    monkeypatch.setattr(key_container, "_container_id", lambda *args: "worker")

    def invoke(container, payload):
        assert payload["action"] == "create-tailscale"
        assert secret not in str(payload) and str(path) not in str(payload)
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({**payload, "model": ["llm.primary"]})))
        assert key_container.main() == 2 and not remote.list_keys()
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        assert key_container.main() == 0
        answer = json.loads(capsys.readouterr().out)
        assert set(answer) == {"data"}
        return answer

    monkeypatch.setattr(key_container, "_invoke", invoke)
    assert keys.dispatch(enroll + ["--container", "router"]) == 0
    assert remote.list_keys()[0]["key_id"] == result["key_id"]
    assert secret not in capsys.readouterr().out


def test_requirements_are_explicit_and_unambiguous():
    from email.message import Message
    from anvil_serving.router.tailscale import parse_policy
    key_id = "key_ts_" + "a" * 16
    def policy(entry):
        return parse_policy({"socket": "/run/private/serve.sock", "keys": {key_id: entry}})

    for invalid in ({}, {"category": "bot"}, {"category": "human", "login": LOGIN},
                    {"login": ""}, {"login": LOGIN, "capabilty": CAP},
                    {"capability": "*"}, {"login": "user\n"}, {"login": LOGIN, "capability": ""}):
        with pytest.raises(ValueError):
            policy(invalid)
    headers = Message()
    headers["Tailscale-User-Login"] = LOGIN
    assert policy({"login": LOGIN}).keys[key_id].allows(headers)
    assert not policy({"capability": CAP}).keys[key_id].allows(headers)
    headers["Tailscale-App-Capabilities"] = json.dumps({CAP: [{}]})
    assert policy({"capability": CAP}).keys[key_id].allows(headers)
    required = policy({"login": LOGIN, "capability": CAP}).keys[key_id]
    assert required.allows(headers)
    headers["tailscale-user-login"] = LOGIN
    assert not required.allows(headers)
    del headers["tailscale-user-login"]
    headers["tailscale-user-login"] = LOGIN
    headers["tailscale-app-capabilities"] = json.dumps({CAP: [{}]})
    assert not required.allows(headers)
    del headers["tailscale-app-capabilities"]
    headers["tailscale-app-capabilities"] = json.dumps({CAP: [{"role": "other"}]})
    assert not required.allows(headers)

"""Memory-route configuration and closed device-key grants."""
from __future__ import annotations

from pathlib import Path
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from anvil_serving.memory import store
import anvil_serving.router.serve as router_serve
from anvil_serving.router.config import ConfigError, MemoryPolicyConfig, load, load_bytes, load_snapshot
from anvil_serving.router.keys import KeyStore
from tests.router.helpers import StaticBackend
from tests.router.key_fixtures import tmp_path as tmp_path


_BASE = '''
[router]
[[router.tiers]]
id = "primary"
base_url = "http://127.0.0.1:30000/v1"
model = "primary-model"
dialect = "openai"
context_limit = 4096
privacy = "local"
tool_support = true
auth_env = "ANVIL_PRIMARY_KEY"
[router.model_routes]
llm.primary = "primary"
'''


def _config(tmp_path: Path, memory: str = "", server: bool = True) -> Path:
    path = tmp_path / "router.toml"
    server_text = (
        f'\n[server]\nauth_env = "ROUTER_TOKEN"\napi_keys_path = {json.dumps(str(tmp_path / "keys.sqlite3"))}\n'
        if server else ""
    )
    path.write_text(_BASE + memory + server_text, encoding="utf-8")
    return path


_ROUTE = '''
[[router.memory_routes]]
alias = "Memory.Primary"
principal = "phone_1"
backend = "hindsight"
bank = "phone_bank"
base_url = "http://127.0.0.1:4318"
auth_env = "HINDSIGHT_TOKEN"
'''



_POLICY = '''
[router.memory_policy]
directory = "/run/memory-governance/policy"
witness_directory = "/run/memory-governance/witness"
reader_gid = 42
'''


def test_optional_memory_policy_roundtrips_with_fixed_route(tmp_path):
    source = _config(tmp_path, _ROUTE + _POLICY)
    config, _, raw = load_snapshot(source)
    assert config.memory_policy == MemoryPolicyConfig(
        "/run/memory-governance/policy", "/run/memory-governance/witness", 42
    )
    assert raw == source.read_bytes()
    assert load_bytes(raw) == config == load(source)
    legacy = load(_config(tmp_path, _ROUTE))
    assert config.memory_routes == legacy.memory_routes
    assert legacy.memory_policy is None


@pytest.mark.parametrize("directory,witness", [
    ("/run/memory/policy", "/run/memory/policy/witness"),
    ("/run/memory/witness/policy", "/run/memory/witness"),
    ("/run/memory/policy/../witness", "/run/memory/witness"),
    ("/run/memory/policy", "/run/memory/witness/../policy"),
    ("/", "/run/memory/witness"),
])
def test_memory_policy_rejects_overlapping_or_traversal_paths(tmp_path, directory, witness):
    policy = _POLICY.replace("/run/memory-governance/policy", directory).replace(
        "/run/memory-governance/witness", witness)
    with pytest.raises(ConfigError):
        load(_config(tmp_path, _ROUTE + policy))


@pytest.mark.parametrize(("replacement", "error"), [
    (('directory = "/run/memory-governance/policy"', ""), r"\.directory"),
    (('directory = "/run/memory-governance/policy"', 'directory = "policy"'), r"\.directory"),
    (('directory = "/run/memory-governance/policy"', 'directory = "//policy"'), r"\.directory"),
    (('directory = "/run/memory-governance/policy"', 'directory = "/run/../policy"'), r"\.directory"),
    (('witness_directory = "/run/memory-governance/witness"', ""), r"\.witness_directory"),
    (('witness_directory = "/run/memory-governance/witness"',
      'witness_directory = "/run/memory-governance//./policy/"'), "distinct"),
    (('reader_gid = 42', 'reader_gid = true'), r"\.reader_gid"),
    (('reader_gid = 42', 'reader_gid = -1'), r"\.reader_gid"),
    (('reader_gid = 42', 'reader_gid = 42.0'), r"\.reader_gid"),
    (('reader_gid = 42', ''), r"\.reader_gid"),
    (('reader_gid = 42', 'reader_gid = 42\nfallback = true'), "unknown field"),
])
def test_memory_policy_rejects_missing_unknown_or_unsafe_fields(tmp_path, replacement, error):
    original, invalid = replacement
    with pytest.raises(ConfigError, match=error):
        load(_config(tmp_path, _ROUTE + _POLICY.replace(original, invalid)))


def _build_memory_server(config_path):
    return router_serve.build_server(
        str(config_path),
        backends={"primary": StaticBackend(["fixture"])},
        env={"ROUTER_TOKEN": "fixture-router-token"},
        observe_workloads=False,
    )


@pytest.mark.parametrize("governed", [True, False])
def test_router_passes_verified_memory_policy_reader_only_when_configured(tmp_path, monkeypatch, governed):
    config_path = _config(tmp_path, _ROUTE + (_POLICY if governed else ""))
    events = []
    policy = Mock()
    policy.snapshot.side_effect = lambda: events.append("verified")
    reader = Mock(return_value=policy)
    memory = Mock(side_effect=lambda *args, **kwargs: events.append("memory"))
    monkeypatch.setattr(store, "PolicyReader", reader)
    monkeypatch.setattr(router_serve, "MemoryRouter", memory)
    monkeypatch.setattr(router_serve, "make_server", lambda *args, **kwargs: SimpleNamespace(server_close=lambda: None))
    server = _build_memory_server(config_path)
    try:
        if governed:
            reader.assert_called_once_with("/run/memory-governance/policy", "/run/memory-governance/witness", reader_gid=42)
            policy.snapshot.assert_called_once_with()
            assert memory.call_args.kwargs["policy_reader"] is policy
            assert events == ["verified", "memory"]
        else:
            reader.assert_not_called()
            assert "policy_reader" not in memory.call_args.kwargs
            assert events == ["memory"]
    finally:
        server.server_close()


def test_configured_unavailable_memory_policy_prevents_router_startup(tmp_path, monkeypatch):
    absent = _POLICY.replace('"/run/memory-governance/policy"', json.dumps("/anvil-test-missing/" + tmp_path.name))
    config_path = _config(tmp_path, _ROUTE + absent)
    memory, listener = Mock(), Mock()
    monkeypatch.setattr(router_serve, "MemoryRouter", memory)
    monkeypatch.setattr(router_serve, "make_server", listener)
    with pytest.raises(ConfigError, match=r"^\[router\.memory_policy\] is unavailable or invalid$"):
        _build_memory_server(config_path)
    memory.assert_not_called()
    listener.assert_not_called()


def test_invalid_memory_policy_snapshot_is_redacted_at_startup(tmp_path, monkeypatch):
    config_path = _config(tmp_path, _ROUTE + _POLICY)
    policy = Mock()
    policy.snapshot.side_effect = store.StoreError("private policy witness detail")
    memory = Mock()
    monkeypatch.setattr(store, "PolicyReader", Mock(return_value=policy))
    monkeypatch.setattr(router_serve, "MemoryRouter", memory)
    with pytest.raises(ConfigError, match=r"^\[router\.memory_policy\] is unavailable or invalid$") as caught:
        _build_memory_server(config_path)
    assert caught.value.__suppress_context__
    memory.assert_not_called()


def test_memory_route_rejects_unknown_duplicate_unsafe_and_missing_server_auth(tmp_path):
    with pytest.raises(ConfigError, match="unknown field"):
        load(_config(tmp_path, _ROUTE + 'unknown = "no"\n'))
    with pytest.raises(ConfigError, match="duplicate memory route"):
        load(_config(tmp_path, _ROUTE + _ROUTE.replace('alias = "Memory.Primary"', 'alias = "memory.primary"')))
    with pytest.raises(ConfigError, match="never localhost"):
        load(_config(tmp_path, _ROUTE.replace("127.0.0.1", "localhost")))
    with pytest.raises(ConfigError, match=r"require \[server\]"):
        load(_config(tmp_path, _ROUTE, server=False))


@pytest.mark.parametrize("replacement", [
    ('principal = "phone_1"', 'principal = "_legacy"'),
    ('bank = "phone_bank"', 'bank = "1bank"'),
    ('backend = "hindsight"', 'backend = ["hindsight"]'),
    ('127.0.0.1:4318', '127.0.0.1:4318/v1'),
    ('timeout = 120.0', 'timeout = true'),
    ('timeout = 120.0', 'timeout = 301'),
])
def test_memory_route_rejects_invalid_identity_or_timeout(tmp_path, replacement):
    memory = _ROUTE + "timeout = 120.0\n"
    old, new = replacement
    with pytest.raises(ConfigError):
        load(_config(tmp_path, memory.replace(old, new)))


def test_memory_paths_remain_explicit_key_grants(tmp_path):
    store = KeyStore.initialize(tmp_path / "keys.sqlite3")
    _, secret = store.create("phone", ["memory.primary"], ["/v1/memory", "/v1/memory/mcp"])
    principal = store.authenticate(secret)
    assert principal is not None and principal.allows_model("MEMORY.PRIMARY")
    assert principal.allows_path("POST", "/v1/memory")
    assert principal.allows_path("POST", "/v1/memory/mcp?transport=sse")
    assert not principal.allows_path("GET", "/v1/memory")
    assert not principal.allows_path("POST", "/v1/audio/speech")


def test_optional_workflow_directory_roundtrips_and_default_is_disabled(tmp_path):
    configured = _config(tmp_path, _ROUTE + _POLICY + '\nworkflow_directory = "/run/memory-governance/workflows"\n')
    config, _, raw = load_snapshot(configured)
    assert config.memory_policy.workflow_directory == '/run/memory-governance/workflows'
    assert load_bytes(raw) == config
    assert load(_config(tmp_path, _ROUTE + _POLICY)).memory_policy.workflow_directory is None


@pytest.mark.parametrize('path', [
    '', 'relative', '//run/workflows', '/run/../workflows', '/run/memory-governance/policy',
    '/run/memory-governance/witness/child', '/run/memory-governance',
    '/run/memory-governance//./policy/', '/',
])
def test_workflow_directory_rejects_unsafe_or_overlapping_paths(tmp_path, path):
    policy = _POLICY + '\nworkflow_directory = ' + json.dumps(path) + '\n'
    with pytest.raises(ConfigError):
        load(_config(tmp_path, _ROUTE + policy))


def test_workflow_directory_requires_memory_routes(tmp_path):
    policy = _POLICY + '\nworkflow_directory = "/run/memory-governance/workflows"\n'
    with pytest.raises(ConfigError, match='requires memory routes'):
        load(_config(tmp_path, policy))


@pytest.mark.parametrize('enabled', [False, True])
def test_workflow_service_is_initialized_only_when_enabled(tmp_path, monkeypatch, enabled):
    import sys
    policy = _POLICY + ('\nworkflow_directory = "/run/memory-governance/workflows"\n' if enabled else '')
    config_path = _config(tmp_path, _ROUTE + policy)
    reader = Mock()
    monkeypatch.setattr(store, 'PolicyReader', Mock(return_value=reader))
    memory = SimpleNamespace()
    monkeypatch.setattr(router_serve, 'MemoryRouter', Mock(return_value=memory))
    service = object()
    factory = Mock(return_value=service)
    monkeypatch.setitem(sys.modules, 'anvil_serving.router.memory_workflows', SimpleNamespace(AssistantWorkflows=factory))
    listener = Mock(return_value=SimpleNamespace(server_close=lambda:None))
    monkeypatch.setattr(router_serve, 'make_server', listener)
    server = _build_memory_server(config_path)
    try:
        if enabled:
            factory.assert_called_once_with(memory, '/run/memory-governance/workflows', bot_bindings=())
            assert memory.workflows is service
            assert listener.call_args.kwargs['memory'] is memory
        else:
            factory.assert_not_called()
            assert not hasattr(memory, 'workflows')
    finally:
        server.server_close()


def test_workflow_initialization_failure_prevents_listener_and_is_redacted(tmp_path, monkeypatch):
    import sys
    policy = _POLICY + '\nworkflow_directory = "/run/memory-governance/workflows"\n'
    config_path = _config(tmp_path, _ROUTE + policy)
    monkeypatch.setattr(store, 'PolicyReader', Mock(return_value=Mock()))
    monkeypatch.setattr(router_serve, 'MemoryRouter', Mock(return_value=SimpleNamespace()))
    constructor = Mock(side_effect=ValueError('private protected-state detail'))
    monkeypatch.setitem(sys.modules, 'anvil_serving.router.memory_workflows', SimpleNamespace(AssistantWorkflows=constructor))
    listener = Mock()
    monkeypatch.setattr(router_serve, 'make_server', listener)
    with pytest.raises(ConfigError, match=r'^\[router\.memory_policy\]\.workflow_directory is unavailable or invalid$') as caught:
        _build_memory_server(config_path)
    assert caught.value.__suppress_context__ and 'private' not in str(caught.value)
    listener.assert_not_called()


def test_bot_workflow_settings_are_explicit_bounded_and_roundtrip(tmp_path):
    relation = ('{bot_subject="bot:one", source_bank="bot-home", reviewer_subject="human:'
                + 'a' * 64 + '", target_bank="personal"}')
    policy = _POLICY + '\nworkflow_directory = "/run/memory-governance/workflows"\n'
    policy += 'bot_workflows = [' + relation + ']\n'
    loaded = load(_config(tmp_path, _ROUTE + policy))
    binding, = loaded.memory_policy.bot_workflows
    assert (binding.bot_subject, binding.source_bank, binding.reviewer_subject, binding.target_bank) == (
        'bot:one', 'bot-home', 'human:' + 'a' * 64, 'personal')
    assert load_bytes(_config(tmp_path, _ROUTE + policy).read_bytes()).memory_policy.bot_workflows == (binding,)
    with pytest.raises(ConfigError):
        load(_config(tmp_path, _ROUTE + policy.replace('[' + relation + ']', '[' + relation + ',' + relation + ']')))
    with pytest.raises(ConfigError):
        load(_config(tmp_path, _ROUTE + policy.replace('target_bank="personal"', 'target_bank="bot-home"')))
    with pytest.raises(ConfigError):
        load(_config(tmp_path, _ROUTE + policy.replace('workflow_directory = "/run/memory-governance/workflows"\n', '')))


@pytest.mark.parametrize("source, target", [("fleet-imported", "personal"), ("bot-home", "fleet-imported")])
def test_bot_workflow_rejects_fleet_import_as_participant(tmp_path, source, target):
    relation = (f'{{bot_subject="bot:one", source_bank="{source}", reviewer_subject="human:'
                + 'a' * 64 + f'", target_bank="{target}"}}')
    policy = _POLICY + '\nworkflow_directory = "/run/memory-governance/workflows"\n'
    policy += 'bot_workflows = [' + relation + ']\n'
    with pytest.raises(ConfigError):
        load(_config(tmp_path, _ROUTE + policy))

from __future__ import annotations

import itertools
import copy
import json
import os
import subprocess
import sys
import threading
import traceback
from concurrent.futures import Future
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
import anvil_serving.client_catalog_sync as client_catalog_sync

from anvil_serving.control_plane.propagation import effect_scope_digest, parse_contract
from anvil_serving.propagation_fencing import (
    NativeMutationFence,
    PropagationFenceError,
    TrustedNativeOwner,
)
from anvil_serving.client_catalog_sync import (
    ClientCatalogError,
    NativeCatalogTarget,
    native_catalog_effect_targets,
    sync_client_catalog_batch,
    sync_clients,
    sync_hermes_media,
    sync_pi_media,
)
from tests.conftest import isolated_case


CONFIG_SHA = "a" * 64
_UNSET = object()  # sentinel: "parameter not supplied" for _catalog media-limit injection


def _trusted_test_clock() -> datetime:
    return datetime(2026, 9, 27, 13, tzinfo=timezone.utc)


@pytest.fixture
def tmp_path(tmp_path):
    """Use the shared protected Windows tree, independent of pytest temp ACLs."""
    if sys.platform == "win32":
        from tests.bootstrap_windows_fixtures import windows_fixture_tree

        with windows_fixture_tree() as tree:
            yield tree.root
    else:
        os.chmod(tmp_path, 0o700)
        yield tmp_path


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    if os.name == "nt":
        monkeypatch.setenv("USERPROFILE", str(tmp_path))


def _private_file(path: Path) -> None:
    if os.name != "nt":
        os.chmod(path, 0o600)


def _fenced_contract(resource_key: str = "catalog-1") -> bytes:
    value = {"schema": "anvil-propagation/v1", "authority_mode": "effects", "scope": "scope-1", "revision": "revision-1", "generation": 1, "approval_ref": "approval-1", "approval_digest": CONFIG_SHA, "activation_ref": "activation-1", "activation_digest": CONFIG_SHA, "inputs": {"catalog_digest": CONFIG_SHA, "monitoring_inventory_digest": CONFIG_SHA, "execution_profile_digest": CONFIG_SHA, "artifact_digest": CONFIG_SHA, "installation_inventory_digest": CONFIG_SHA}, "effect_set_digest": CONFIG_SHA, "targets": [{"target_id": "target-1", "installation_id": "installation-1", "profile_id": "profile-1", "runtime_id": "runtime-1", "resource_keys": [resource_key], "expected_identity_ref": "identity-1", "expected_identity_digest": CONFIG_SHA, "checks": ["catalog-equal"], "effects": ["catalog-apply"]}], "execution_profile_ref": "profile-1", "execution_profile_digest": CONFIG_SHA, "session_policy": {"preserve_active_conversations": True, "loaded_state_required": True, "idle_reload": False}, "preview_policy": {"all_required_targets": True, "web_runtime_required": True, "monitoring_required": True}, "issued_at": "2026-09-27T12:00:00Z", "deadline_at": "2026-09-28T12:00:00Z"}
    value["effect_set_digest"] = effect_scope_digest(value)
    return parse_contract(value).canonical


def test_pi_media_withdraw_preview_apply_and_idempotence(tmp_path, monkeypatch):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {"anvil-media-mcp": {"url": "https://retired.example"}, "other": {"url": "https://keep.example"}}, "other": True}))
    preview = sync_pi_media(mcp_config=str(path), backup_root=str(tmp_path / "backups"), withdraw=True)
    assert preview["changed"] and preview["dryRun"]
    assert "anvil-media-mcp" in json.loads(path.read_text())["mcpServers"]
    atomic_write = client_catalog_sync._atomic_write
    modes = []

    def record_mode(candidate, value, *, mode=None, **kwargs):
        modes.append(mode)
        atomic_write(candidate, value, mode=mode, **kwargs)

    monkeypatch.setattr(client_catalog_sync, "_atomic_write", record_mode)
    applied = sync_pi_media(mcp_config=str(path), backup_root=str(tmp_path / "backups"), withdraw=True, dry_run=False, confirm=True)
    data = json.loads(path.read_text())
    assert applied["backupCreated"] and data["mcpServers"] == {"other": {"url": "https://keep.example"}} and data["other"] is True
    assert modes[-1] == 0o600
    assert not sync_pi_media(mcp_config=str(path), withdraw=True, dry_run=False, confirm=True)["changed"]


def test_pi_media_withdraw_missing_default_is_not_configured_and_explicit_is_required(tmp_path, monkeypatch):
    monkeypatch.setattr(client_catalog_sync, "DEFAULT_PI_MEDIA_MCP", str(tmp_path / "default.json"))
    missing_default = sync_pi_media(withdraw=True)
    assert missing_default["status"] == "not-configured"
    assert missing_default["changed"] is False
    with pytest.raises(ClientCatalogError, match="does not exist"):
        sync_pi_media(mcp_config=client_catalog_sync.DEFAULT_PI_MEDIA_MCP, withdraw=True)


def test_pi_media_withdraw_rejects_malformed_and_symlink(tmp_path):
    malformed = tmp_path / "bad.json"
    malformed.write_text("[]")
    with pytest.raises(ClientCatalogError):
        sync_pi_media(mcp_config=str(malformed), withdraw=True)
    null_entry = tmp_path / "null.json"
    null_entry.write_text(json.dumps({"mcpServers": {"anvil-media-mcp": None}}))
    with pytest.raises(ClientCatalogError, match="must be an object"):
        sync_pi_media(mcp_config=str(null_entry), withdraw=True)
    target = tmp_path / "target.json"
    target.write_text("{}")
    link = tmp_path / "link.json"; link.symlink_to(target)
    with pytest.raises(ClientCatalogError):
        sync_pi_media(mcp_config=str(link), withdraw=True)


def test_pi_media_withdraw_preserves_concurrent_sibling_addition(tmp_path, monkeypatch):
    path = tmp_path / "mcp.json"
    original = {"mcpServers": {"anvil-media-mcp": {"url": "https://retired.example"}}}
    path.write_text(json.dumps(original))
    backup = client_catalog_sync._backup

    def concurrent_backup(paths, root, digest, **kwargs):
        path.write_text(json.dumps({"mcpServers": {**original["mcpServers"], "other": {"url": "https://keep.example"}}}))
        return backup(paths, root, digest, **kwargs)

    monkeypatch.setattr(client_catalog_sync, "_backup", concurrent_backup)
    with pytest.raises(ClientCatalogError, match="changed before withdrawal"):
        sync_pi_media(mcp_config=str(path), backup_root=str(tmp_path / "backups"), withdraw=True, dry_run=False, confirm=True)
    assert json.loads(path.read_text())["mcpServers"]["other"] == {"url": "https://keep.example"}


def test_pi_media_withdraw_restores_original_after_failed_verification(tmp_path, monkeypatch):
    path = tmp_path / "mcp.json"
    original = {"mcpServers": {"anvil-media-mcp": {"url": "https://retired.example"}, "other": {}}}
    path.write_text(json.dumps(original))
    read_document = client_catalog_sync._read_json_document
    calls = 0

    def verification_mismatch(candidate, *, required=True, **kwargs):
        nonlocal calls
        payload, source, mode = read_document(candidate, required=required, **kwargs)
        if candidate == path and source != path.read_bytes():
            raise AssertionError("source byte invariant failed")
        if candidate == path and "anvil-media-mcp" not in payload.get("mcpServers", {}):
            calls += 1
            if calls == 1:
                return payload, b"verification-mismatch", mode
        return payload, source, mode

    monkeypatch.setattr(client_catalog_sync, "_read_json_document", verification_mismatch)
    with pytest.raises(ClientCatalogError, match="original config restored"):
        sync_pi_media(mcp_config=str(path), backup_root=str(tmp_path / "backups"), withdraw=True, dry_run=False, confirm=True)
    assert json.loads(path.read_text()) == original


class _Response:
    def __init__(self, payload):
        self.raw = json.dumps(payload).encode()
        self.headers = {"Content-Length": str(len(self.raw))}

    def read(self, size=-1):
        return self.raw[:size]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _Opener:
    def __init__(self, status, capabilities):
        self.payloads = [status, capabilities]
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        return _Response(self.payloads.pop(0))


class _HermesRunner:
    def __init__(self, states, *, snapshot=False):
        self.snapshot = snapshot
        self.states = states
        self.sets = []
        self.homes = []
        self.arguments = []

    @staticmethod
    def _completed(*, returncode=0, stdout="", stderr=""):
        return SimpleNamespace(
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
        )

    def __call__(self, argv, **_kwargs):
        self.arguments.append(argv)
        scratch = _kwargs.get("env", {}).get("HERMES_HOME")
        self.homes.append(scratch)
        if scratch:
            assert _kwargs["env"]["HOME"] == scratch
            assert all(_kwargs["env"][key].startswith(scratch + os.sep)
                       for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"))
            if not hasattr(self, "scratch_runners"):
                self.scratch_runners = {}
            runner = self.scratch_runners.setdefault(scratch, _HermesRunner(copy.deepcopy(self.states), snapshot=self.snapshot))
            profile = argv[2]
            path = Path(scratch) / "config.yaml" if profile == "default" else Path(scratch) / "profiles" / profile / "config.yaml"
            runner.states[profile] = yaml.safe_load(path.read_bytes())
            result = runner(argv)
            if argv[3:5] in (["config", "set"], ["config", "unset"]):
                profile = argv[2]
                path = Path(scratch) / "config.yaml" if profile == "default" else Path(scratch) / "profiles" / profile / "config.yaml"
                path.write_text(json.dumps(runner.states[profile]), encoding="utf-8")
            return result
        profile = argv[2]
        command = argv[3:]
        if command == ["config", "get", "--catalog-snapshot"]:
            assert self.snapshot, "snapshot transport must be explicitly enabled"
            state = self.states[profile]
            # Independent fixture for the six-field projected producer contract.
            def pick(row, names):
                return {key: row[key] for key in names if key in row}
            def provider(row, custom=False):
                value = pick(row, ("name", "model") if custom else ("default_model", "context_length"))
                if "models" in row:
                    value["models"] = {name: pick(detail, ("context_length",)) for name, detail in row["models"].items()}
                if not custom and "chat_template_kwargs" in row.get("extra_body", {}):
                    value["extra_body"] = {"chat_template_kwargs": None}
                return value
            values = {key: pick(state[key], names) for key, names in (
                ("model", ("provider", "default", "context_length", "max_tokens")),
                ("compression", ("enabled", "threshold", "target_ratio")),
                ("auxiliary.vision", ("provider", "model", "context_length")),
                ("auxiliary.compression", ("context_length",))) if key in state}
            values["providers"] = {"anvil": provider(state["providers"]["anvil"])}
            values["custom_providers"] = [provider(row, True) for row in state["custom_providers"]
                if row["name"].casefold().startswith("anvil")]
            return self._completed(stdout=json.dumps({"schema": "hermes-catalog-snapshot/v1",
                "values": values, "missing": [key for key in client_catalog_sync.HERMES_PROFILE_KEYS if key not in values]}))
        if command[:2] == ["config", "get"]:
            key = command[2]
            if key not in self.states[profile]:
                return self._completed(returncode=1, stderr="missing")
            if key == "custom_providers" and "--raw" not in command:
                masked = copy.deepcopy(self.states[profile][key])
                for provider in masked:
                    if "api_key" in provider:
                        provider["api_key"] = "MASKED"
                return self._completed(stdout=json.dumps(masked))
            return self._completed(stdout=json.dumps(self.states[profile][key]))
        if command[:2] == ["config", "set"]:
            key, raw = command[2:4]
            try:
                value = json.loads(raw)
            except json.JSONDecodeError:
                value = raw
            if key.startswith("providers."):
                target = self.states[profile].setdefault("providers", {})
                parts = key.split(".")[1:]
                for part in parts[:-1]:
                    target = target.setdefault(part, {})
                target[parts[-1]] = value
            else:
                section, _, field = key.rpartition(".")
                if section:
                    self.states[profile].setdefault(section, {})[field] = value
                else:
                    self.states[profile][key] = value
            self.sets.append((profile, key))
            return self._completed()
        if command[:2] == ["config", "unset"]:
            key = command[2]
            target = self.states[profile]
            if key in target:
                target.pop(key)
            else:
                parts = key.split(".")
                for part in parts[:-1]:
                    target = target[part]
                target.pop(parts[-1], None)
            self.sets.append((profile, key))
            return self._completed()
        if command == ["config", "check"]:
            return self._completed(stdout="valid")
        raise AssertionError("unexpected Hermes command: %r" % argv)


def test_hermes_profile_reads_overlap_with_three_workers_and_keep_key_order():
    keys = client_catalog_sync.HERMES_PROFILE_KEYS
    barrier = threading.Barrier(3, timeout=5)
    vision_done = threading.Event()
    lock = threading.Lock()
    calls, completed, workers = [], [], set()
    active = peak = 0

    def run(argv, **kwargs):
        nonlocal active, peak
        key = argv[5]
        assert argv == ["hermes", "-p", "work", "config", "get", key, "--json"]
        assert kwargs == {"capture_output": True, "text": True, "timeout": 7}
        with lock:
            calls.append(key)
            workers.add(threading.current_thread())
            active += 1
            peak = max(peak, active)
        try:
            barrier.wait()
            if key == "model":
                assert vision_done.wait(5)
            with lock:
                completed.append(key)
            if key == "auxiliary.vision":
                vision_done.set()
            return _HermesRunner._completed(stdout=json.dumps({"key": key}))
        finally:
            with lock:
                active -= 1

    result = client_catalog_sync._read_hermes_profile(
        "hermes", "work", timeout_seconds=7, run=run)
    assert len(calls) == 6 and set(calls) == set(keys)
    assert peak == 3 and active == 0
    assert completed.index("auxiliary.vision") < completed.index("model")
    assert tuple(result) == keys
    assert result == {key: {"key": key} for key in keys}
    assert all(not worker.is_alive() for worker in workers)


_HERMES_PROFILE_PRESERVES_REQUIRED_OPTIONAL_AND_JSON_ERRORS_INVALID_JSON = [False, True]
_HERMES_PROFILE_PRESERVES_REQUIRED_OPTIONAL_AND_JSON_ERRORS_KEY = client_catalog_sync.HERMES_PROFILE_KEYS


def test_hermes_profile_preserves_required_optional_and_json_errors(subtests, tmp_path, monkeypatch):
    cases = itertools.product(_HERMES_PROFILE_PRESERVES_REQUIRED_OPTIONAL_AND_JSON_ERRORS_INVALID_JSON, _HERMES_PROFILE_PRESERVES_REQUIRED_OPTIONAL_AND_JSON_ERRORS_KEY)
    for index, (invalid_json, key) in enumerate(cases):
        with (
            subtests.test(key=key, invalid_json=invalid_json),
            isolated_case(tmp_path, monkeypatch, index),
        ):
            _hermes_profile_preserves_required_optional_and_json_errors(key=key, invalid_json=invalid_json)


def _hermes_profile_preserves_required_optional_and_json_errors(key, invalid_json):
    def run(argv, **_kwargs):
        return _HermesRunner._completed(
            returncode=int(argv[5] == key and not invalid_json),
            stdout="invalid JSON" if argv[5] == key and invalid_json else '{"value": 1}')

    if invalid_json or key in {"model", "compression", "providers"}:
        message = "invalid JSON for " if invalid_json else "has no readable "
        with pytest.raises(ClientCatalogError, match=message + key):
            client_catalog_sync._read_hermes_profile(
                "hermes", "work", timeout_seconds=7, run=run)
    else:
        result = client_catalog_sync._read_hermes_profile(
            "hermes", "work", timeout_seconds=7, run=run)
        assert result[key] is None
        assert all(value == {"value": 1} for name, value in result.items() if name != key)


@pytest.mark.parametrize("failure", ["required", "json", "timeout", "missing"])
def test_hermes_profile_failure_cancels_pending_and_joins_running_reads(monkeypatch, failure):
    started = threading.Barrier(3, timeout=5)
    release = threading.Event()
    cancelled = threading.Event()
    workers, errors = set(), []
    lock = threading.Lock()
    cancel = Future.cancel

    def observe_cancel(future):
        result = cancel(future)
        if result:
            cancelled.set()
        return result

    monkeypatch.setattr(Future, "cancel", observe_cancel)

    def run(argv, **kwargs):
        key = argv[5]
        with lock:
            workers.add(threading.current_thread())
        if key in client_catalog_sync.HERMES_PROFILE_KEYS[:3]:
            started.wait()
        if key == "model":
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            if failure == "missing":
                raise FileNotFoundError("synthetic missing command")
            return _HermesRunner._completed(
                returncode=int(failure == "required"), stdout="invalid JSON")
        assert release.wait(5)
        return _HermesRunner._completed(stdout="null")

    def read():
        try:
            client_catalog_sync._read_hermes_profile(
                "hermes", "work", timeout_seconds=7, run=run)
        except Exception as error:
            errors.append(error)

    reader = threading.Thread(target=read)
    reader.start()
    try:
        assert cancelled.wait(5)
        assert reader.is_alive() and not errors
    finally:
        release.set()
        reader.join(5)
    assert not reader.is_alive()
    assert all(not worker.is_alive() for worker in workers)
    assert len(errors) == 1 and isinstance(errors[0], ClientCatalogError)
    expected = {"required": "has no readable model", "json": "invalid JSON for model",
                "timeout": "command failed for work", "missing": "command failed for work"}
    assert expected[failure] in str(errors[0])
    if failure == "timeout":
        assert isinstance(errors[0].__cause__, subprocess.TimeoutExpired)
        assert errors[0].__cause__.timeout == 7


class _HermesMediaRunner:
    def __init__(self, profiles):
        self.servers = {profile: None for profile in profiles}
        self.sets = []

    def __call__(self, argv, **_kwargs):
        profile = argv[2]
        command = argv[3:]
        if command[:3] == ["config", "get", "mcp_servers.anvil-media"]:
            value = self.servers[profile]
            if value is None:
                return SimpleNamespace(returncode=1, stdout="", stderr="missing")
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(value),
                stderr="",
            )
        if command[:3] == ["config", "set", "mcp_servers.anvil-media"]:
            self.servers[profile] = json.loads(command[3])
            self.sets.append(profile)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if command == ["config", "check"]:
            return SimpleNamespace(returncode=0, stdout="valid", stderr="")
        raise AssertionError("unexpected Hermes media command: %r" % argv)


class _WritingHermesMediaRunner(_HermesMediaRunner):
    def __init__(self, profiles, config_paths, *, fail_profile=None):
        super().__init__(profiles)
        self.config_paths = config_paths
        self.fail_profile = fail_profile

    def __call__(self, argv, **kwargs):
        profile = argv[2]
        command = argv[3:]
        if command[:3] == ["config", "set", "mcp_servers.anvil-media"]:
            if profile == self.fail_profile:
                return SimpleNamespace(returncode=1, stdout="", stderr="failed")
            self.config_paths[profile].write_text(
                "profile: %s\nmedia: configured\n" % profile,
                encoding="utf-8",
            )
        return super().__call__(argv, **kwargs)


def _write_hermes_profiles(root: Path):
    home = root / "hermes-home"
    (home / "profiles").mkdir(parents=True)
    profiles = (
        "default",
        "anvil-primary",
        "anvil-secondary",
        "ox-alpha",
        "work-profile",
    )
    for profile in profiles:
        path = (
            home / "config.yaml"
            if profile == "default"
            else home / "profiles" / profile / "config.yaml"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("profile: %s\n" % profile, encoding="utf-8")

    def anvil_state(alias, max_tokens):
        return {
            "model": {
                "provider": "anvil",
                "default": alias,
                "max_tokens": max_tokens,
            },
            "compression": {
                "enabled": True,
                "threshold": 0.5,
                "target_ratio": 0.2,
            },
            "auxiliary.vision": {
                "provider": "anvil",
                "model": "vision.general",
            },
            "auxiliary.compression": {"provider": "auto"},
            "providers": {
                "anvil": {
                    "default_model": "llm.primary",
                    "context_length": 393_216,
                    "extra_body": {
                        "chat_template_kwargs": {"enable_thinking": False}
                    },
                    "models": {
                        "llm.primary": {"context_length": 393_216},
                        "llm.secondary": {"context_length": 131_072},
                        "retired.alias": {"context_length": 1},
                    },
                }
            },
            "custom_providers": [
                {
                    "name": "anvil-primary",
                    "base_url": "https://router.example.ts.net/v1",
                    "key_env": "ANVIL_ROUTER_TOKEN",
                    "model": "llm.primary",
                    "models": {
                        "llm.primary": {"context_length": 393_216},
                        "retired.alias": {"context_length": 1},
                    },
                }
            ],
        }

    states = {
        "default": anvil_state("llm.primary", 8192),
        "anvil-primary": anvil_state("llm.primary", 5120),
        "anvil-secondary": anvil_state("llm.secondary", 5120),
        "work-profile": anvil_state("llm.secondary", 5120),
        "ox-alpha": {
            "model": {
                "provider": "openrouter",
                "default": "stealth/ox-alpha",
                "max_tokens": 4096,
            },
            "compression": {
                "enabled": True,
                "threshold": 0.5,
                "target_ratio": 0.2,
            },
            "providers": {"openrouter": {}},
        },
    }
    return home, states


def _materialize_hermes_states(home, states):
    for profile, state in states.items():
        path = home / "config.yaml" if profile == "default" else home / "profiles" / profile / "config.yaml"
        path.write_text(json.dumps(state), encoding="utf-8")


def _catalog(
    *,
    missing_output=False,
    config_sha=CONFIG_SHA,
    primary_context=1_048_576,
    include_vision=True,
    secondary_efforts=None,
    images_per_request=None,
    raw_images_per_request=_UNSET,
    raw_video_per_request=_UNSET,
):
    models = [
        ("primary", ["llm.primary"], primary_context, ["text"], True),
        (
            "secondary",
            ["llm.secondary", "vision.general", "vision.ocr"]
            if include_vision else ["llm.secondary"],
            131_072,
            ["text", "image"] if include_vision else ["text"],
            True,
        ),
        ("voice", ["llm.voice"], 32_768, ["text"], False),
        ("aux", ["llm.auxiliary"], 65_536, ["text"], False),
    ]
    rows = []
    aliases = []
    for tier, routed, context, modalities, reasoning in models:
        aliases.extend(routed)
        compat = {"supportsUsageInStreaming": True}
        if tier == "secondary" and secondary_efforts is not None:
            compat["supportedReasoningEfforts"] = secondary_efforts
        limits = {"max_output_tokens": None if missing_output else 8192}
        if images_per_request is not None:
            limits["images_per_request"] = images_per_request
        if raw_images_per_request is not _UNSET:
            limits["images_per_request"] = raw_images_per_request
        if raw_video_per_request is not _UNSET:
            limits["video_per_request"] = raw_video_per_request
        rows.append({
            "object": "model_capabilities",
            "id": tier,
            "aliases": routed,
            "context_limit_tokens": context,
            "modalities": modalities,
            "thinking": {"supported": reasoning},
            "compat": compat,
            "limits": limits,
        })
    return (
        {
            "object": "router_status",
            "package_version": "0.34.3",
            "config_sha256": config_sha,
            "model_aliases": sorted(aliases),
        },
        {"object": "list", "data": rows},
    )


def _write_inputs(root: Path, *, bad_pi_compaction=False):
    openclaw = root / "openclaw.json"
    pi_models = root / "models.json"
    pi_settings = root / "settings.json"
    openclaw.write_text(json.dumps({
        "models": {"mode": "merge", "providers": {
            "anvil": {
                "baseUrl": "https://router.example.ts.net/v1",
                "api": "openai-completions",
                "apiKey": {"source": "env", "id": "ROUTER_TOKEN"},
                "customProviderKey": "preserve",
                "models": [],
            },
            "other": {"models": [{"id": "other"}]},
        }},
        "agents": {"defaults": {
            "models": {"other/model": {}, "anvil/stale": {}},
            "model": {"primary": "anvil/llm.primary"},
            "imageModel": {"primary": "anvil/stale", "fallbacks": ["other/image"]},
            "compaction": {
                "mode": "safeguard",
                "reserveTokens": 50_000,
                "reserveTokensFloor": 50_000,
                "keepRecentTokens": 30_000,
                "memoryFlush": {"model": "anvil/llm.primary"},
            },
        }},
        "unrelated": {"secretRef": {"source": "file", "id": "/key"}},
    }), encoding="utf-8")
    pi_models.write_text(json.dumps({
        "providers": {
            "anvil": {
                "baseUrl": "https://router.example.ts.net/v1",
                "apiKey": "ROUTER_TOKEN",
                "authHeader": True,
                "compat": {"supportsUsageInStreaming": True},
                "models": [{"id": "llm.primary", "name": "Primary name", "custom": 1}],
            },
            "other": {"models": []},
        }
    }), encoding="utf-8")
    pi_settings.write_text(json.dumps({
        "defaultProvider": "anvil",
        "defaultModel": "llm.primary",
        "enabledModels": ["other/model", "anvil/stale"],
        "compaction": {
            "enabled": not bad_pi_compaction,
            "reserveTokens": 16_384,
            "keepRecentTokens": 20_000,
        },
        "theme": "dark",
    }), encoding="utf-8")
    for path in (openclaw, pi_models, pi_settings):
        _private_file(path)
    return openclaw, pi_models, pi_settings


def _write_hermes(root: Path):
    hermes = root / "hermes.yaml"
    hermes.write_text(
        """model:
  default: llm.primary
  provider: anvil
  max_tokens: 5120
custom_providers:
  - name: preserve-me
    model: llm.primary
    models:
      llm.primary:
        context_length: 393216
providers:
  anvil:
    key_env: ANVIL_ROUTER_TOKEN
    default_model: llm.primary
    context_length: 393216
    models:
      llm.primary:
        context_length: 393216
      llm.secondary:
        context_length: 131072
unrelated:
  enabled: true
""",
        encoding="utf-8",
    )
    return hermes


def _run(
    root: Path,
    *,
    opener,
    clients="openclaw,pi",
    confirm=False,
    dry_run=True,
    restart=None,
    refresh=None,
    restart_on_change=False,
):
    openclaw, pi_models, pi_settings = (
        root / "openclaw.json",
        root / "models.json",
        root / "settings.json",
    )
    return sync_clients(
        base_url="https://router.example.ts.net/v1",
        clients=clients,
        openclaw_config=str(openclaw),
        hermes_config=str(root / "hermes.yaml"),
        pi_models=str(pi_models),
        pi_settings=str(pi_settings),
        state_path=str(root / "state.json"),
        backup_root=str(root / "backups"),
        dry_run=dry_run,
        confirm=confirm,
        environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"},
        opener=opener,
        restart=restart,
        refresh_openclaw_service=refresh or (lambda: 0),
        restart_openclaw_on_change=restart_on_change,
    )


def test_preview_is_sanitized_and_never_writes(tmp_path):
    paths = _write_inputs(tmp_path)
    before = [path.read_bytes() for path in paths]
    result = _run(tmp_path, opener=_Opener(*_catalog()))
    assert result["dry_run"] is True
    assert result["config_sha256"] == CONFIG_SHA
    assert {row["id"] for row in result["models"]} >= {"llm.primary", "llm.secondary"}
    assert "secret-never-returned" not in json.dumps(result)
    assert before == [path.read_bytes() for path in paths]
    assert not (tmp_path / "state.json").exists()


def test_fenced_catalog_sync_journals_direct_file_effects_and_refuses_blind_restart(tmp_path):
    openclaw, pi_models, pi_settings = _write_inputs(tmp_path)
    state = tmp_path / "state.json"
    contract = _fenced_contract()
    fence = NativeMutationFence(
        TrustedNativeOwner(
            "owner-1", "catalog-1", tmp_path, backup_root=tmp_path / "backups",
            clock=_trusted_test_clock,
        current_authority=lambda _digest, _generation, _epoch: True, effect_bindings={"catalog-openclaw": ("catalog-apply", openclaw), "catalog-openclaw_env": ("catalog-apply", openclaw.parent / ".env"), "catalog-pi_models": ("catalog-apply", pi_models), "catalog-pi_settings": ("catalog-apply", pi_settings), "catalog-state": ("catalog-apply", state)},
        ), tmp_path / "journal",
    )
    targets = (openclaw, openclaw.parent / ".env", pi_models, pi_settings, state)
    grant = fence.grant(
        canonical_contract=contract, generation=1,
        effects=("catalog-openclaw", "catalog-openclaw_env", "catalog-pi_models", "catalog-pi_settings", "catalog-state"),
        target_paths=targets,
        effect_targets={"catalog-openclaw": openclaw, "catalog-openclaw_env": openclaw.parent / ".env", "catalog-pi_models": pi_models, "catalog-pi_settings": pi_settings, "catalog-state": state},
    )
    result = sync_clients(
        base_url="https://router.example.ts.net/v1", clients="openclaw,pi",
        openclaw_config=str(openclaw), hermes_config=str(tmp_path / "hermes.yaml"),
        pi_models=str(pi_models), pi_settings=str(pi_settings), state_path=str(state),
        backup_root=str(tmp_path / "backups"), dry_run=False, confirm=True,
        environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"},
        opener=_Opener(*_catalog()), fence=fence, grant=grant,
        canonical_contract=contract,
    )
    assert result["dry_run"] is False
    assert all(row["state"] == "verified" for row in fence.journal()["effects"].values())
    with pytest.raises(ClientCatalogError, match="no blind session restart"):
        sync_clients(
            base_url="https://router.example.ts.net/v1", clients="openclaw,pi",
            openclaw_config=str(openclaw), pi_models=str(pi_models), pi_settings=str(pi_settings),
            state_path=str(state), dry_run=False, confirm=True, restart_openclaw_on_change=True,
            fence=fence, grant=grant, canonical_contract=contract,
        )


def test_fenced_preview_refuses_swapped_openclaw_parent_before_read(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX directory-symlink probe")
    client_dir = tmp_path / "clients"
    client_dir.mkdir(mode=0o700)
    openclaw, _, _ = _write_inputs(client_dir)
    state = tmp_path / "state.json"
    contract = _fenced_contract()
    env_path = client_dir / ".env"
    bindings = {"catalog-openclaw": ("catalog-apply", openclaw),
                "catalog-openclaw_env": ("catalog-apply", env_path),
                "catalog-state": ("catalog-apply", state)}
    fence = NativeMutationFence(TrustedNativeOwner(
        "owner-1", "catalog-1", tmp_path, backup_root=tmp_path / "backups",
        clock=_trusted_test_clock, current_authority=lambda *_: True,
        effect_bindings=bindings), tmp_path / "journal")
    targets = (openclaw, env_path, state)
    grant = fence.grant(canonical_contract=contract, generation=1,
                        effects=tuple(bindings), target_paths=targets,
                        effect_targets={name: path for name, (_, path) in bindings.items()})
    options = dict(base_url="https://router.example.ts.net/v1", clients="openclaw",
                   openclaw_config=str(openclaw), state_path=str(state),
                   backup_root=str(tmp_path / "backups"), dry_run=True, confirm=False,
                   environ={"ANVIL_ROUTER_TOKEN": "synthetic-token"},
                   fence=fence, grant=grant, canonical_contract=contract)
    with pytest.raises(ClientCatalogError, match="requires a grant and contract"):
        sync_clients(**{**options, "grant": None})
    assert sync_clients(**options, opener=_Opener(*_catalog()))["dry_run"] is True
    (tmp_path / "openclaw.json").write_bytes(openclaw.read_bytes())
    (tmp_path / ".env").write_text("synthetic-private-value")
    original_fetch = client_catalog_sync.fetch_client_catalog

    def swap_after_lock(**kwargs):
        client_dir.rename(tmp_path / "original-clients")
        client_dir.symlink_to(tmp_path, target_is_directory=True)
        return original_fetch(**kwargs)

    monkeypatch.setattr(client_catalog_sync, "fetch_client_catalog", swap_after_lock)
    with pytest.raises(PropagationFenceError, match="unsafe_custody_path"):
        sync_clients(**options, opener=_Opener(*_catalog()))
    assert fence.journal() is None


def _native_three_client_batch(tmp_path, monkeypatch, *, include_hermes=False):
    value = json.loads(_fenced_contract("client-catalog"))
    second = dict(value["targets"][0])
    second.update(target_id="target-2", installation_id="installation-2",
                  profile_id="profile-2", runtime_id="runtime-2",
                  expected_identity_ref="identity-2")
    value["targets"].append(second)
    third = dict(second)
    third.update(target_id="target-3", installation_id="installation-3",
                 profile_id="profile-3", runtime_id="runtime-3",
                 expected_identity_ref="identity-3")
    value["targets"].append(third)
    if include_hermes:
        for index in (4, 5):
            row = dict(third)
            row.update(target_id=f"target-{index}", installation_id=f"installation-{index}",
                       profile_id=f"profile-{index}", runtime_id=f"runtime-{index}",
                       expected_identity_ref=f"identity-{index}")
            value["targets"].append(row)
    value["effect_set_digest"] = effect_scope_digest(value)
    contract = parse_contract(value).canonical
    targets = []
    for index in (1, 2, 3):
        directory = tmp_path / f"client-{index}"
        directory.mkdir(mode=0o700)
        openclaw, models, settings = _write_inputs(directory)
        identity = {field: value["targets"][index - 1][field] for field in (
            "target_id", "installation_id", "profile_id", "runtime_id",
            "expected_identity_ref", "expected_identity_digest")}
        if index == 3:
            targets.append(NativeCatalogTarget(**identity, client="openclaw",
                state_path=str(directory / "state.json"), openclaw_config=str(openclaw)))
        else:
            targets.append(NativeCatalogTarget(**identity, client="pi",
                state_path=str(directory / "state.json"),
                pi_models=str(models), pi_settings=str(settings)))
    hermes_runner = None
    if include_hermes:
        directory = tmp_path / "client-4"
        home, states = _write_hermes_profiles(directory)
        states["default"]["custom_providers"].append(
            {"name": "cloud-preserved", "model": "cloud-model", "api_key": "synthetic-secret-never-argv"})
        _materialize_hermes_states(home, states)
        hermes_runner = _HermesRunner(states)
        for profile, index in (("default", 4), ("anvil-primary", 5)):
            identity = {field: value["targets"][index - 1][field] for field in (
                "target_id", "installation_id", "profile_id", "runtime_id",
                "expected_identity_ref", "expected_identity_digest")}
            config = home / "config.yaml" if profile == "default" else home / "profiles" / profile / "config.yaml"
            targets.append(NativeCatalogTarget(**identity, client="hermes",
                state_path=str(tmp_path / f"hermes-{profile}-state.json"),
                hermes_home=str(home), hermes_bin=str(tmp_path / "hermes-bin"),
                hermes_profile=profile, hermes_config=str(config)))
        if os.name != "nt":
            directory.chmod(0o700)
            home.chmod(0o700)
            (home / "profiles").chmod(0o700)
            for config in client_catalog_sync._discover_hermes_profile_configs(str(home), "all").values():
                config.parent.chmod(0o700)
                config.chmod(0o600)
    bindings = {name: ("catalog-apply", path)
                for target in targets for name, path in native_catalog_effect_targets(target).items()}
    lock = tmp_path / ".config" / "anvil-serving" / "pi"
    lock.mkdir(parents=True, mode=0o700)
    for parent in (tmp_path / ".config", lock.parent, lock):
        parent.chmod(0o700)
    (lock / "catalog.lock").write_bytes(b"")
    (lock / "catalog.lock").chmod(0o600)
    if os.name == "nt":
        from tests.bootstrap_windows_fixtures import WindowsFixtureTree

        tree = WindowsFixtureTree(tmp_path)
        for path in sorted(tmp_path.rglob("*"), key=lambda path: len(path.parts)):
            tree.establish_full_control(path)
    fence = NativeMutationFence(TrustedNativeOwner(
        "owner-1", "client-catalog", tmp_path, backup_root=tmp_path / "backups",
        clock=_trusted_test_clock, current_authority=lambda *_: True,
        catalog_digest=CONFIG_SHA, effect_bindings=bindings), tmp_path)
    effect_targets = {name: path for name, (_, path) in bindings.items()}
    grant = fence.grant(canonical_contract=contract, generation=1,
                        effects=tuple(bindings), target_paths=tuple(effect_targets.values()),
                        effect_targets=effect_targets)
    status, capabilities = _catalog()
    monkeypatch.setattr(client_catalog_sync, "_fetch_json",
                        lambda _base, endpoint, **_kwargs:
                        status if endpoint == "/router/status" else capabilities)
    options = dict(targets=tuple(targets), base_url="https://router.example.ts.net/v1",
                   backup_root=str(tmp_path / "backups"),
                   expected_config_sha256=CONFIG_SHA,
                   environ={"ANVIL_ROUTER_TOKEN": "synthetic-token"}, fence=fence,
                   grant=grant, canonical_contract=contract)
    if hermes_runner is not None:
        options["hermes_run"] = hermes_runner
    return options, targets, bindings, fence


def test_native_catalog_batch_commits_pi_and_openclaw_installations_once(tmp_path, monkeypatch):
    options, targets, bindings, fence = _native_three_client_batch(tmp_path, monkeypatch)
    with pytest.raises(ClientCatalogError, match="target is not approved"):
        sync_client_catalog_batch(**{**options, "targets": (
            targets[0], replace(targets[1], runtime_id="other-runtime"))})
    with pytest.raises(ClientCatalogError, match="file binding differs"):
        sync_client_catalog_batch(**{**options, "targets": (
            targets[0], replace(targets[1], state_path=targets[0].state_path))})
    with pytest.raises(ClientCatalogError, match="shared home environment"):
        sync_client_catalog_batch(**{**options, "targets": (
            targets[0], targets[1], replace(targets[2], openclaw_config=str(tmp_path / "openclaw.json")))})
    with pytest.raises(ClientCatalogError, match="shared home environment"):
        sync_client_catalog_batch(**{**options, "targets": (
            replace(targets[0], state_path=str(tmp_path / ".ENV")), targets[1], targets[2])})
    service_env = Path(targets[2].openclaw_config).parent / "service-env" / "ai.openclaw.gateway.env"
    with pytest.raises(ClientCatalogError, match="file binding differs"):
        sync_client_catalog_batch(**{**options, "targets": (
            replace(targets[0], state_path=str(service_env)), targets[1], targets[2])})
    if os.name == "nt":
        for leaf in ("state. ", "state:stream"):
            with pytest.raises(ClientCatalogError, match="noncanonical native catalog path"):
                native_catalog_effect_targets(replace(targets[0], state_path=str(tmp_path / leaf)))
    assert [row["target_id"] for row in sync_client_catalog_batch(**options)] == ["target-1", "target-2", "target-3"]
    applied = sync_client_catalog_batch(**options, dry_run=False)
    assert [row["target_id"] for row in applied] == ["target-1", "target-2", "target-3"]
    assert all(row["result"]["dry_run"] is False for row in applied)
    assert all(row["result"]["changed"] == [] for row in sync_client_catalog_batch(**options))
    assert all(row["result"]["state_converged"] for row in sync_client_catalog_batch(**options))
    state = Path(targets[0].state_path)
    original_state = state.read_bytes()
    state.write_bytes(b"{}\n")
    drifted = sync_client_catalog_batch(**options)
    assert drifted[0]["result"]["changed"] == []
    assert drifted[0]["result"]["state_converged"] is False
    state.write_bytes(original_state)
    with pytest.raises(PropagationFenceError, match="already_completed"):
        sync_client_catalog_batch(**options, dry_run=False)
    assert set(fence.journal()["effects"]) == set(bindings)
    assert all(effect["state"] == "verified" for effect in fence.journal()["effects"].values())
    for target in targets[:2]:
        models = json.loads(Path(target.pi_models).read_text())
        assert models["providers"]["anvil"]["models"][0]["id"] == "llm.primary"
    openclaw = json.loads(Path(targets[2].openclaw_config).read_text())
    assert openclaw["models"]["providers"]["anvil"]["models"][0]["id"] == "llm.primary"


@pytest.mark.parametrize("snapshot", [False, True])
def test_native_catalog_batch_binds_distinct_hermes_profiles(tmp_path, monkeypatch, snapshot):
    options, targets, bindings, fence = _native_three_client_batch(
        tmp_path, monkeypatch, include_hermes=True)
    options['hermes_snapshot'] = snapshot
    options['hermes_run'].snapshot = snapshot
    url_secret = 'https://user:synthetic-url-secret@example.test'
    credentials = {'Cookie': 'synthetic-cookie-never-output', 'X-License': 'synthetic-license-never-output'}
    for target in targets[3:]:
        path = Path(target.hermes_config)
        document = yaml.safe_load(path.read_bytes())
        document['custom_providers'][-1]['extra_headers'] = credentials.copy()
        document['providers'][url_secret] = {'default_model': 'cloud-model'}
        if target.hermes_profile == 'default':
            document['custom_providers'][-1]['model'] = url_secret
        # Catalog writes preserve values; YAML presentation may normalize.
        path.write_bytes(yaml.safe_dump(document, sort_keys=False).replace('\n', '\r\n').encode())
    for wrong in (replace(targets[3], hermes_profile="all"),
                  replace(targets[3], hermes_config=targets[4].hermes_config),
                  replace(targets[3], hermes_bin="hermes")):
        with pytest.raises(ClientCatalogError, match="invalid native Hermes profile"):
            native_catalog_effect_targets(wrong)
    with pytest.raises(ClientCatalogError, match="file binding differs"):
        sync_client_catalog_batch(**{**options, "targets": (
            *targets[:4], replace(targets[4], state_path=targets[3].state_path))})
    before = {target.hermes_profile: Path(target.hermes_config).read_bytes()
              for target in targets[3:]}
    assert all(b'\r\n' in raw for raw in before.values())
    Path(targets[3].hermes_config).write_bytes(b"model: {}\nmodel: {}\n")
    with pytest.raises(ClientCatalogError, match="duplicate keys"):
        sync_client_catalog_batch(**options)
    Path(targets[3].hermes_config).write_bytes(before["default"])
    original_file_sha256 = client_catalog_sync._file_sha256

    def no_unfenced_hermes_hash(path):
        if Path(path) in {Path(target.hermes_config) for target in targets[3:]}:
            raise AssertionError("fenced Hermes must hash journal bytes")
        return original_file_sha256(path)

    monkeypatch.setattr(client_catalog_sync, "_file_sha256", no_unfenced_hermes_hash)
    assert [row["target_id"] for row in sync_client_catalog_batch(**options)] == [
        f"target-{index}" for index in range(1, 6)]
    applied = sync_client_catalog_batch(**options, dry_run=False)
    assert [row["target_id"] for row in applied] == [f"target-{index}" for index in range(1, 6)]
    assert url_secret not in json.dumps(applied) and url_secret not in json.dumps(fence.journal())
    assert url_secret not in repr(options['hermes_run'].arguments)
    if snapshot:
        reads = [argv[3:] for argv in options['hermes_run'].arguments if argv[3:5] == ['config', 'get']]
        assert reads and all(command == ['config', 'get', '--catalog-snapshot'] for command in reads)
    assert "synthetic-secret-never-argv" not in json.dumps(applied)
    assert "synthetic-secret-never-argv" not in json.dumps(fence.journal())
    assert all(secret not in json.dumps(applied) and secret not in json.dumps(fence.journal())
               for secret in credentials.values())
    assert options["hermes_run"].sets == []
    assert all("synthetic-secret-never-argv" not in repr(argv)
               for argv in options["hermes_run"].arguments)
    assert all(secret not in repr(options["hermes_run"].arguments) for secret in credentials.values())
    assert all(argv[3:5] != ["config", "set"] for argv in options["hermes_run"].arguments)
    assert options["hermes_run"].homes
    assert all(home is not None and Path(home).name.startswith("anvil-hermes-render-")
               for home in options["hermes_run"].homes)
    assert Path(targets[3].hermes_config).read_bytes() != before["default"]
    assert Path(targets[4].hermes_config).read_bytes() != before["anvil-primary"]
    assert yaml.safe_load(Path(targets[3].hermes_config).read_bytes())["custom_providers"][-1]["api_key"] == "synthetic-secret-never-argv"
    assert all(yaml.safe_load(Path(target.hermes_config).read_bytes())['custom_providers'][-1]['extra_headers'] == credentials
               for target in targets[3:])
    assert all(url_secret in yaml.safe_load(Path(target.hermes_config).read_bytes())['providers']
               for target in targets[3:])
    assert yaml.safe_load(Path(targets[3].hermes_config).read_bytes())['custom_providers'][-1]['model'] == url_secret
    assert all(row["result"]["changed"] == [] for row in sync_client_catalog_batch(**options))
    assert set(fence.journal()["effects"]) == set(bindings)


@pytest.mark.parametrize("failure", [False, True])
def test_snapshot_inspection_overlaps_targets_and_joins_before_unlock(tmp_path, monkeypatch, failure):
    from anvil_serving.propagation_fencing import _HeldFiles

    options, targets, bindings, fence = _native_three_client_batch(
        tmp_path, monkeypatch, include_hermes=True)
    options.update(hermes_snapshot=True, hermes_run_thread_safe=True, read_only="inspect")
    options["hermes_run"].snapshot = True
    before = {path: path.read_bytes() if path.exists() else None for _, path in bindings.values()}
    first_wave, hermes_wave = threading.Barrier(3, timeout=5), threading.Barrier(2, timeout=5)
    lock = threading.Lock()
    active = peak = io_active = 0
    completed = []
    original, original_read = client_catalog_sync._sync_clients, _HeldFiles.read

    def read(files, path, **kwargs):
        nonlocal io_active
        with lock:
            io_active += 1
            assert io_active == 1, "held-directory I/O must remain serialized"
        try:
            return original_read(files, path, **kwargs)
        finally:
            with lock:
                io_active -= 1

    def reconcile(**kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            (hermes_wave if kwargs["clients"] == "hermes" else first_wave).wait()
            if failure and kwargs["clients"] == "hermes" and kwargs["hermes_profiles"] == "default":
                raise ClientCatalogError("synthetic inspection refusal")
            return original(**kwargs)
        finally:
            with lock:
                completed.append(kwargs["state_path"])
                active -= 1

    monkeypatch.setattr(_HeldFiles, "read", read)
    monkeypatch.setattr(client_catalog_sync, "_sync_clients", reconcile)
    if failure:
        with pytest.raises(ClientCatalogError, match="synthetic inspection refusal"):
            sync_client_catalog_batch(**options)
    else:
        results = sync_client_catalog_batch(**options)
        assert [row["target_id"] for row in results] == [target.target_id for target in targets]
        assert "synthetic-secret-never-argv" not in json.dumps(results)
    assert peak == 3 and active == io_active == 0
    assert sorted(completed) == sorted(target.state_path for target in targets)
    assert before == {path: path.read_bytes() if path.exists() else None for _, path in bindings.values()}
    assert all(not Path(home).exists() for home in options["hermes_run"].homes)
    assert fence.journal() is None


@pytest.mark.parametrize("mode", ["legacy", "opener", "runner", "preview", "apply"])
def test_catalog_compatibility_and_mutation_paths_stay_on_caller_thread(tmp_path, monkeypatch, mode):
    options, targets, _, _ = _native_three_client_batch(tmp_path, monkeypatch, include_hermes=True)
    options["hermes_snapshot"] = mode != "legacy"
    options["hermes_run_thread_safe"] = mode != "runner"
    options["hermes_run"].snapshot = mode != "legacy"
    if mode in {"legacy", "opener", "runner"}:
        options["read_only"] = "inspect"
    if mode == "opener":
        options["opener"] = object()
    if mode == "apply":
        options["dry_run"] = False
    caller, original = threading.current_thread(), client_catalog_sync._sync_clients

    def reconcile(**kwargs):
        assert threading.current_thread() is caller
        return original(**kwargs)

    monkeypatch.setattr(client_catalog_sync, "_sync_clients", reconcile)
    assert [row["target_id"] for row in sync_client_catalog_batch(**options)] == [
        target.target_id for target in targets]


def test_native_hermes_rejects_aliases_and_redacts_parser_errors(tmp_path, monkeypatch):
    options, targets, _, fence = _native_three_client_batch(
        tmp_path, monkeypatch, include_hermes=True)
    config = Path(targets[3].hermes_config)
    original = config.read_bytes()
    aliased = yaml.safe_dump(yaml.safe_load(original), sort_keys=False).replace(
        "model:\n", "model: &shared\n", 1) + "unmanaged: *shared\n"
    config.write_text(aliased, encoding="utf-8")
    with pytest.raises(ClientCatalogError, match="aliases are not supported"):
        sync_client_catalog_batch(**options)
    assert config.read_text(encoding="utf-8") == aliased
    assert fence.journal() is None

    marker = "synthetic-private-parser-marker"
    config.write_text("model: [" + marker + "\n", encoding="utf-8")
    with pytest.raises(ClientCatalogError) as error:
        sync_client_catalog_batch(**options)
    assert marker not in "".join(traceback.format_exception(error.value))
    assert fence.journal() is None


def test_native_hermes_rejects_effective_provider_mismatch(tmp_path, monkeypatch):
    options, targets, _, fence = _native_three_client_batch(
        tmp_path, monkeypatch, include_hermes=True)
    original = Path(targets[3].hermes_config).read_bytes()
    run = options["hermes_run"]

    def mismatched_cli(argv, **kwargs):
        if (kwargs.get("env", {}).get("HERMES_HOME") and argv[2] == "default"
                and argv[3:6] == ["config", "get", "model"]):
            return _HermesRunner._completed(stdout=json.dumps({
                "provider": "cloud-selected", "default": "cloud-model"}))
        return run(argv, **kwargs)

    with pytest.raises(ClientCatalogError, match="scratch render failed verification"):
        sync_client_catalog_batch(**{**options, "hermes_run": mismatched_cli})
    assert Path(targets[3].hermes_config).read_bytes() == original
    assert fence.journal() is None


def test_native_catalog_batch_second_failure_retains_original_reservation(tmp_path, monkeypatch):
    options, targets, _, fence = _native_three_client_batch(tmp_path, monkeypatch)
    original_second = Path(targets[1].pi_models).read_bytes()
    status, capabilities = _catalog()
    status_calls = 0

    def stale_second(_base, endpoint, **_kwargs):
        nonlocal status_calls
        if endpoint != "/router/status":
            return capabilities
        status_calls += 1
        return status if status_calls < 4 else {**status, "config_sha256": "0" * 64}

    monkeypatch.setattr(client_catalog_sync, "_fetch_json", stale_second)
    with pytest.raises(ClientCatalogError):
        sync_client_catalog_batch(**options, dry_run=False)
    assert status_calls >= 4
    assert Path(targets[1].pi_models).read_bytes() == original_second
    assert Path(targets[0].pi_models).read_bytes() != original_second
    journal = fence.journal()
    assert journal["status"] == "recovery_required"
    assert all(journal["effects"][name]["state"] == "verified"
               for name in native_catalog_effect_targets(targets[0]))
    assert not set(native_catalog_effect_targets(targets[1])) & set(journal["effects"])
    with pytest.raises(PropagationFenceError, match="unresolved_reservation"):
        sync_client_catalog_batch(**options, dry_run=False)


def test_fenced_catalog_partial_write_retains_verified_and_uncertain_effects(tmp_path, monkeypatch):
    openclaw, pi_models, pi_settings = _write_inputs(tmp_path)
    state = tmp_path / "state.json"
    contract = _fenced_contract()
    fence = NativeMutationFence(TrustedNativeOwner(
        "owner-1", "catalog-1", tmp_path, backup_root=tmp_path / "backups",
        clock=_trusted_test_clock,
    current_authority=lambda _digest, _generation, _epoch: True, effect_bindings={"catalog-openclaw": ("catalog-apply", openclaw), "catalog-openclaw_env": ("catalog-apply", openclaw.parent / ".env"), "catalog-pi_models": ("catalog-apply", pi_models), "catalog-pi_settings": ("catalog-apply", pi_settings), "catalog-state": ("catalog-apply", state)},
        ), tmp_path / "journal")
    targets = (openclaw, openclaw.parent / ".env", pi_models, pi_settings, state)
    grant = fence.grant(
        canonical_contract=contract, generation=1,
        effects=("catalog-openclaw", "catalog-openclaw_env", "catalog-pi_models", "catalog-pi_settings", "catalog-state"),
        target_paths=targets,
        effect_targets={"catalog-openclaw": openclaw, "catalog-openclaw_env": openclaw.parent / ".env", "catalog-pi_models": pi_models, "catalog-pi_settings": pi_settings, "catalog-state": state},
    )
    atomic_write = client_catalog_sync._atomic_write

    def fail_pi(candidate, value, *, mode=None, **kwargs):
        if Path(candidate) == pi_models:
            raise OSError("controlled write failure")
        atomic_write(candidate, value, mode=mode, **kwargs)

    monkeypatch.setattr(client_catalog_sync, "_atomic_write", fail_pi)
    with pytest.raises(ClientCatalogError, match="fenced recovery"):
        sync_clients(
            base_url="https://router.example.ts.net/v1", clients="openclaw,pi",
            openclaw_config=str(openclaw), pi_models=str(pi_models), pi_settings=str(pi_settings),
            state_path=str(state), backup_root=str(tmp_path / "backups"), dry_run=False, confirm=True,
            environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"}, opener=_Opener(*_catalog()),
            fence=fence, grant=grant, canonical_contract=contract,
        )
    effects = fence.journal()["effects"]
    assert fence.journal()["status"] == "recovery_required"
    assert effects["catalog-openclaw"]["state"] == "verified"
    assert effects["catalog-pi_models"]["state"] == "uncertain"


def test_apply_preserves_credentials_and_compaction_and_is_idempotent(tmp_path):
    openclaw_path, pi_models_path, pi_settings_path = _write_inputs(tmp_path)
    result = _run(
        tmp_path,
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
    )
    assert result["changed"] == [
        "openclaw",
        "openclaw_env",
        "pi_models",
        "pi_settings",
    ]
    assert result["backup_created"] is True
    openclaw = json.loads(openclaw_path.read_text())
    provider = openclaw["models"]["providers"]["anvil"]
    assert provider["apiKey"] == {"source": "env", "id": "ROUTER_TOKEN"}
    assert provider["customProviderKey"] == "preserve"
    by_id = {row["id"]: row for row in provider["models"]}
    assert by_id["llm.primary"]["contextWindow"] == 1_048_576
    assert by_id["llm.secondary"]["contextWindow"] == 131_072
    assert by_id["llm.voice"]["contextWindow"] == 32_768
    assert "llm.auxiliary" not in by_id
    assert openclaw["agents"]["defaults"]["compaction"]["memoryFlush"] == {
        "model": "anvil/llm.primary"
    }
    assert openclaw["models"]["providers"]["other"]["models"] == [{"id": "other"}]
    assert (tmp_path / ".env").read_text(encoding="utf-8") == (
        'ROUTER_TOKEN="secret-never-returned"\n'
    )
    pi_models = json.loads(pi_models_path.read_text())
    pi_provider = pi_models["providers"]["anvil"]
    assert pi_provider["apiKey"] == "ROUTER_TOKEN"
    assert pi_provider["authHeader"] is True
    pi_by_id = {row["id"]: row for row in pi_provider["models"]}
    assert pi_by_id["llm.primary"]["name"] == "Primary name"
    assert pi_by_id["llm.primary"]["custom"] == 1
    assert pi_by_id["llm.secondary"]["contextWindow"] == 131_072
    pi_settings = json.loads(pi_settings_path.read_text())
    assert pi_settings["theme"] == "dark"
    assert pi_settings["enabledModels"] == [
        "other/model",
        "anvil/llm.primary",
        "anvil/llm.secondary",
        "anvil/vision.general",
        "anvil/vision.ocr",
    ]

    second = _run(
        tmp_path,
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
    )
    assert second["changed"] == []
    assert second["backup_created"] is False
    assert len(list((tmp_path / "backups").iterdir())) == 1


def test_config_hash_restart_is_retried_once_and_drift_is_repaired(tmp_path):
    openclaw_path, _, _ = _write_inputs(tmp_path)
    restarts = []
    first = _run(
        tmp_path,
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
        restart=lambda: restarts.append("restart") or 0,
        restart_on_change=True,
    )
    assert first["openclaw_restarted"] is True
    second = _run(
        tmp_path,
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
        restart=lambda: restarts.append("restart") or 0,
        restart_on_change=True,
    )
    assert second["openclaw_restarted"] is False
    assert restarts == ["restart"]

    payload = json.loads(openclaw_path.read_text())
    payload["models"]["providers"]["anvil"]["models"][0]["contextWindow"] = 1
    openclaw_path.write_text(json.dumps(payload), encoding="utf-8")
    repaired = _run(
        tmp_path,
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
        restart=lambda: restarts.append("restart") or 0,
        restart_on_change=True,
    )
    assert repaired["changed"] == ["openclaw"]
    assert repaired["openclaw_restarted"] is True
    assert restarts == ["restart", "restart"]


def test_openclaw_state_env_rotation_is_durable_and_preserves_unrelated_entries(
    tmp_path,
):
    _write_inputs(tmp_path)
    _run(
        tmp_path,
        clients="openclaw",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
    )
    state_env = tmp_path / ".env"
    state_env.write_bytes(
        b'UNRELATED="preserve"\r\nexport ROUTER_TOKEN="stale"\r\n'
    )
    (tmp_path / "state.json").write_text(
        json.dumps(
            {
                "config_sha256": CONFIG_SHA,
                "file_sha256": {},
                "openclaw_restarted_sha256": CONFIG_SHA,
            }
        ),
        encoding="utf-8",
    )
    restarts = []
    refreshes = []

    applied = _run(
        tmp_path,
        clients="openclaw",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
        refresh=lambda: refreshes.append("refresh") or 0,
        restart=lambda: restarts.append("restart") or 0,
        restart_on_change=True,
    )

    assert applied["changed"] == ["openclaw_env"]
    assert applied["openclaw_restarted"] is True
    assert refreshes == ["refresh"]
    assert restarts == ["restart"]
    assert state_env.read_bytes() == (
        b'UNRELATED="preserve"\r\nROUTER_TOKEN="secret-never-returned"\r\n'
    )
    second = _run(
        tmp_path,
        clients="openclaw",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
        restart=lambda: pytest.fail("idempotent state env sync restarted OpenClaw"),
        restart_on_change=True,
    )
    assert second["changed"] == []
    assert second["openclaw_restarted"] is False
    assert refreshes == ["refresh"]


def test_openclaw_state_env_rejects_duplicate_assignments_before_write(tmp_path):
    paths = _write_inputs(tmp_path)
    state_env = tmp_path / ".env"
    state_env.write_text(
        "ROUTER_TOKEN=first\nexport ROUTER_TOKEN=second\n",
        encoding="utf-8",
    )
    before = [path.read_bytes() for path in (*paths, state_env)]

    with pytest.raises(ClientCatalogError, match="duplicate router credential"):
        _run(tmp_path, clients="openclaw", opener=_Opener(*_catalog()))

    assert before == [path.read_bytes() for path in (*paths, state_env)]


def test_openclaw_stale_generated_service_env_is_refreshed_after_upgrade(tmp_path):
    _write_inputs(tmp_path)
    _run(
        tmp_path,
        clients="openclaw",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
    )
    service_env = tmp_path / "service-env" / "ai.openclaw.gateway.env"
    service_env.parent.mkdir()
    service_env.write_text(
        "# Generated by OpenClaw.\nexport ROUTER_TOKEN='stale'\n",
        encoding="utf-8",
    )
    state_path = tmp_path / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["openclaw_restarted_sha256"] = CONFIG_SHA
    state_path.write_text(json.dumps(state), encoding="utf-8")
    refreshes = []
    restarts = []

    def refresh():
        refreshes.append("refresh")
        service_env.write_text(
            "# Generated by OpenClaw.\n"
            "export ROUTER_TOKEN='secret-never-returned'\n",
            encoding="utf-8",
        )
        return 0

    applied = _run(
        tmp_path,
        clients="openclaw",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
        refresh=refresh,
        restart=lambda: restarts.append("restart") or 0,
        restart_on_change=True,
    )

    assert applied["changed"] == []
    assert applied["backup_created"] is False
    assert applied["openclaw_restarted"] is True
    assert refreshes == ["refresh"]
    assert restarts == ["restart"]
    written_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert written_state["openclaw_service_restarted_sha256"] == CONFIG_SHA
    second = _run(
        tmp_path,
        clients="openclaw",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
        refresh=lambda: pytest.fail("current service env was refreshed"),
        restart=lambda: pytest.fail("current service env was restarted"),
        restart_on_change=True,
    )
    assert second["openclaw_restarted"] is False


def test_openclaw_unrepaired_generated_service_env_leaves_retry_marker(tmp_path):
    _write_inputs(tmp_path)
    _run(
        tmp_path,
        clients="openclaw",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
    )
    service_env = tmp_path / "service-env" / "ai.openclaw.gateway.env"
    service_env.parent.mkdir()
    service_env.write_text("export ROUTER_TOKEN='stale'\n", encoding="utf-8")

    with pytest.raises(ClientCatalogError, match="next run will retry"):
        _run(
            tmp_path,
            clients="openclaw",
            opener=_Opener(*_catalog()),
            confirm=True,
            dry_run=False,
            refresh=lambda: 1,
            restart_on_change=True,
        )

    pending = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert pending["openclaw_restarted_sha256"] is None
    assert pending["openclaw_service_restarted_sha256"] is None


def test_openclaw_service_refresh_failure_restores_state_env_and_runtime(tmp_path):
    _write_inputs(tmp_path)
    _run(
        tmp_path,
        clients="openclaw",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
    )
    state_env = tmp_path / ".env"
    stale = b'UNRELATED="preserve"\nROUTER_TOKEN="stale"\n'
    state_env.write_bytes(stale)
    state_before = (tmp_path / "state.json").read_bytes()
    refresh_results = iter((1, 0))
    refreshes = []
    restarts = []

    def refresh():
        refreshes.append("refresh")
        return next(refresh_results)

    with pytest.raises(ClientCatalogError, match="restored after service refresh"):
        _run(
            tmp_path,
            clients="openclaw",
            opener=_Opener(*_catalog()),
            confirm=True,
            dry_run=False,
            refresh=refresh,
            restart=lambda: restarts.append("restart") or 0,
            restart_on_change=True,
        )

    assert state_env.read_bytes() == stale
    assert (tmp_path / "state.json").read_bytes() == state_before
    assert refreshes == ["refresh", "refresh"]
    assert restarts == ["restart"]


def test_openclaw_restart_failure_reinstalls_and_restarts_backup(tmp_path):
    _write_inputs(tmp_path)
    _run(
        tmp_path,
        clients="openclaw",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
    )
    state_env = tmp_path / ".env"
    stale = b'ROUTER_TOKEN="stale"\n'
    state_env.write_bytes(stale)
    restart_results = iter((1, 0))
    refreshes = []
    restarts = []

    def restart():
        restarts.append("restart")
        return next(restart_results)

    with pytest.raises(ClientCatalogError, match="restored after gateway restart"):
        _run(
            tmp_path,
            clients="openclaw",
            opener=_Opener(*_catalog()),
            confirm=True,
            dry_run=False,
            refresh=lambda: refreshes.append("refresh") or 0,
            restart=restart,
            restart_on_change=True,
        )

    assert state_env.read_bytes() == stale
    assert refreshes == ["refresh", "refresh"]
    assert restarts == ["restart", "restart"]


def test_openclaw_state_env_requires_an_environment_secret_ref(tmp_path):
    openclaw_path, _, _ = _write_inputs(tmp_path)
    payload = json.loads(openclaw_path.read_text(encoding="utf-8"))
    payload["models"]["providers"]["anvil"]["apiKey"] = "literal-not-managed"
    openclaw_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ClientCatalogError, match="environment SecretRef"):
        _run(tmp_path, clients="openclaw", opener=_Opener(*_catalog()))

    assert not (tmp_path / ".env").exists()


def test_openclaw_only_accepts_current_safeguard_schema_without_pi(tmp_path):
    openclaw_path, pi_models_path, pi_settings_path = _write_inputs(tmp_path)
    payload = json.loads(openclaw_path.read_text())
    payload["agents"]["defaults"]["compaction"] = {
        "mode": "safeguard",
        "keepRecentTokens": 30_000,
        "maxActiveTranscriptBytes": "20mb",
        "memoryFlush": {
            "forceFlushTranscriptBytes": "15mb",
            "model": "anvil/llm.primary",
        },
        "notifyUser": True,
    }
    openclaw_path.write_text(json.dumps(payload), encoding="utf-8")
    pi_models_path.unlink()
    pi_settings_path.unlink()

    result = _run(
        tmp_path,
        clients="openclaw",
        opener=_Opener(*_catalog(primary_context=262_144)),
        confirm=True,
        dry_run=False,
    )

    assert result["clients"] == ["openclaw"]
    assert result["changed"] == ["openclaw", "openclaw_env"]
    rendered = json.loads(openclaw_path.read_text())
    primary = next(
        row
        for row in rendered["models"]["providers"]["anvil"]["models"]
        if row["id"] == "llm.primary"
    )
    assert primary["contextWindow"] == 262_144
    assert rendered["agents"]["defaults"]["compaction"] == payload["agents"]["defaults"]["compaction"]


@pytest.mark.parametrize("compaction", [
    {"keepRecentTokens": 30_000},
    {"enabled": True, "keepRecentTokens": 30_000},
])
def test_openclaw_accepts_compaction_schema_without_mode(tmp_path, compaction):
    openclaw_path, _, _ = _write_inputs(tmp_path)
    payload = json.loads(openclaw_path.read_text())
    payload["agents"]["defaults"]["compaction"] = compaction
    openclaw_path.write_text(json.dumps(payload), encoding="utf-8")

    _run(tmp_path, clients="openclaw", opener=_Opener(*_catalog()), confirm=True, dry_run=False)

    rendered = json.loads(openclaw_path.read_text())
    assert rendered["agents"]["defaults"]["compaction"] == compaction


@pytest.mark.parametrize("change", [{"enabled": False}, {"enabled": None}, {"mode": "off"}])
def test_openclaw_rejects_disabled_compaction(tmp_path, change):
    openclaw_path, _, _ = _write_inputs(tmp_path)
    payload = json.loads(openclaw_path.read_text())
    payload["agents"]["defaults"]["compaction"] = {"keepRecentTokens": 30_000, **change}
    openclaw_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ClientCatalogError, match="OpenClaw compaction"):
        _run(tmp_path, clients="openclaw", opener=_Opener(*_catalog()))


def test_openclaw_current_compaction_requires_positive_recent_budget(tmp_path):
    openclaw_path, _, _ = _write_inputs(tmp_path)
    payload = json.loads(openclaw_path.read_text())
    payload["agents"]["defaults"]["compaction"] = {
        "mode": "safeguard",
        "keepRecentTokens": 0,
    }
    openclaw_path.write_text(json.dumps(payload), encoding="utf-8")
    before = openclaw_path.read_bytes()

    with pytest.raises(ClientCatalogError, match="current compaction keepRecentTokens"):
        _run(tmp_path, clients="openclaw", opener=_Opener(*_catalog()))

    assert openclaw_path.read_bytes() == before


def test_pi_only_does_not_require_or_restart_openclaw(tmp_path):
    openclaw_path, _, _ = _write_inputs(tmp_path)
    openclaw_path.unlink()
    restarts = []

    result = _run(
        tmp_path,
        clients="pi",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
        restart=lambda: restarts.append("restart") or 0,
        restart_on_change=True,
    )

    assert result["clients"] == ["pi"]
    assert result["changed"] == ["pi_models", "pi_settings"]
    assert result["openclaw_restarted"] is False
    assert restarts == []


def test_pi_sync_keeps_missing_enabled_models_unrestricted(tmp_path):
    _, pi_models_path, pi_settings_path = _write_inputs(tmp_path)
    settings = json.loads(pi_settings_path.read_text(encoding="utf-8"))
    del settings["enabledModels"]
    pi_settings_path.write_text(json.dumps(settings), encoding="utf-8")

    _run(tmp_path, clients="pi", opener=_Opener(*_catalog()), confirm=True, dry_run=False)

    assert json.loads(pi_settings_path.read_text(encoding="utf-8")) == settings
    models = json.loads(pi_models_path.read_text(encoding="utf-8"))
    assert "llm.primary" in [row["id"] for row in models["providers"]["anvil"]["models"]]


@pytest.mark.parametrize("value", [None, "anvil/*", {}])
def test_pi_sync_rejects_malformed_enabled_models(tmp_path, value):
    _, _, pi_settings_path = _write_inputs(tmp_path)
    settings = json.loads(pi_settings_path.read_text(encoding="utf-8"))
    settings["enabledModels"] = value
    pi_settings_path.write_text(json.dumps(settings), encoding="utf-8")

    with pytest.raises(ClientCatalogError, match="enabledModels must be a list"):
        _run(tmp_path, clients="pi", opener=_Opener(*_catalog()))


def test_pi_only_seeds_missing_anvil_provider_from_router_contract(tmp_path):
    _, pi_models_path, _ = _write_inputs(tmp_path)
    pi_models = json.loads(pi_models_path.read_text())
    pi_models["providers"].pop("anvil")
    pi_models_path.write_text(json.dumps(pi_models), encoding="utf-8")

    result = _run(
        tmp_path,
        clients="pi",
        opener=_Opener(*_catalog(primary_context=262_144)),
        confirm=True,
        dry_run=False,
    )

    assert result["changed"] == ["pi_models", "pi_settings"]
    rendered = json.loads(pi_models_path.read_text())
    provider = rendered["providers"]["anvil"]
    assert provider["baseUrl"] == "https://router.example.ts.net/v1"
    assert provider["apiKey"] == "$ANVIL_ROUTER_TOKEN"
    assert provider["authHeader"] is True
    assert provider["api"] == "openai-completions"
    assert provider["compat"]["maxTokensField"] == "max_tokens"
    assert provider["compat"]["supportsUsageInStreaming"] is True
    by_id = {row["id"]: row for row in provider["models"]}
    assert by_id["llm.primary"]["contextWindow"] == 262_144
    assert by_id["llm.primary"]["maxTokens"] == 8192


def test_openclaw_rows_do_not_receive_pi_input_limits(tmp_path):
    openclaw_path, pi_models_path, _ = _write_inputs(tmp_path)
    _run(
        tmp_path,
        opener=_Opener(*_catalog(images_per_request=8)),
        confirm=True,
        dry_run=False,
    )
    openclaw = json.loads(openclaw_path.read_text())
    for row in openclaw["models"]["providers"]["anvil"]["models"]:
        assert "inputLimits" not in row
    pi_models = json.loads(pi_models_path.read_text())
    pi_rows = pi_models["providers"]["anvil"]["models"]
    assert all(row["inputLimits"] == {"images": {"maxPerRequest": 8}} for row in pi_rows)


def test_pi_sync_writes_declared_image_limit_into_input_limits(tmp_path):
    _, pi_models_path, _ = _write_inputs(tmp_path)
    _run(
        tmp_path,
        clients="pi",
        opener=_Opener(*_catalog(images_per_request=8)),
        confirm=True,
        dry_run=False,
    )
    rendered = json.loads(pi_models_path.read_text())
    by_id = {row["id"]: row for row in rendered["providers"]["anvil"]["models"]}
    assert by_id["llm.primary"]["inputLimits"] == {"images": {"maxPerRequest": 8}}
    assert by_id["llm.secondary"]["inputLimits"] == {"images": {"maxPerRequest": 8}}

    # A second sync without the declaration removes the managed value.
    _run(
        tmp_path,
        clients="pi",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
    )
    rendered = json.loads(pi_models_path.read_text())
    by_id = {row["id"]: row for row in rendered["providers"]["anvil"]["models"]}
    assert "inputLimits" not in by_id["llm.primary"]
    assert "inputLimits" not in by_id["llm.secondary"]


def test_pi_sync_preserves_user_input_limits_around_managed_image_limit(tmp_path):
    _, pi_models_path, _ = _write_inputs(tmp_path)
    pi_models = json.loads(pi_models_path.read_text())
    for row in pi_models["providers"]["anvil"]["models"]:
        if row["id"] == "llm.primary":
            row["inputLimits"] = {
                "images": {"resize": {"maxWidth": 1568, "maxHeight": 1568}},
                "maxRequestBytes": 3_000_000,
            }
    pi_models_path.write_text(json.dumps(pi_models), encoding="utf-8")

    _run(
        tmp_path,
        clients="pi",
        opener=_Opener(*_catalog(images_per_request=4)),
        confirm=True,
        dry_run=False,
    )
    rendered = json.loads(pi_models_path.read_text())
    primary = next(
        row for row in rendered["providers"]["anvil"]["models"]
        if row["id"] == "llm.primary"
    )
    assert primary["inputLimits"] == {
        "images": {
            "resize": {"maxWidth": 1568, "maxHeight": 1568},
            "maxPerRequest": 4,
        },
        "maxRequestBytes": 3_000_000,
    }

    # Removing the declaration drops only the managed key, preserving the rest.
    _run(
        tmp_path,
        clients="pi",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
    )
    rendered = json.loads(pi_models_path.read_text())
    primary = next(
        row for row in rendered["providers"]["anvil"]["models"]
        if row["id"] == "llm.primary"
    )
    assert primary["inputLimits"] == {
        "images": {"resize": {"maxWidth": 1568, "maxHeight": 1568}},
        "maxRequestBytes": 3_000_000,
    }


def test_openclaw_catalog_replaces_stale_template_reasoning_format(tmp_path):
    openclaw_path, _, _ = _write_inputs(tmp_path)
    before = json.loads(openclaw_path.read_text())
    before["models"]["providers"]["anvil"]["models"] = [{
        "id": "llm.primary", "compat": {
            "thinkingFormat": "qwen-chat-template", "supportsUsageInStreaming": True,
        },
    }]
    openclaw_path.write_text(json.dumps(before))
    _run(tmp_path, opener=_Opener(*_catalog()), confirm=True, dry_run=False)
    rows = json.loads(openclaw_path.read_text())["models"]["providers"]["anvil"]["models"]
    primary = next(row for row in rows if row["id"] == "llm.primary")
    assert primary["compat"] == {"thinkingFormat": "openai", "supportsUsageInStreaming": True}
    assert _run(tmp_path, opener=_Opener(*_catalog()))["changed"] == []


def test_reasoning_effort_metadata_renders_openclaw_and_pi_maps(tmp_path):
    openclaw_path, pi_models_path, _ = _write_inputs(tmp_path)
    efforts = ["low", "medium", "xhigh"]

    result = _run(
        tmp_path,
        opener=_Opener(*_catalog(secondary_efforts=efforts)),
        confirm=True,
        dry_run=False,
    )

    assert result["changed"] == ["openclaw", "openclaw_env", "pi_models", "pi_settings"]
    openclaw = json.loads(openclaw_path.read_text())
    openclaw_secondary = next(
        row for row in openclaw["models"]["providers"]["anvil"]["models"]
        if row["id"] == "llm.secondary"
    )
    assert openclaw_secondary["compat"]["supportedReasoningEfforts"] == efforts

    pi_models = json.loads(pi_models_path.read_text())
    pi_secondary = next(
        row for row in pi_models["providers"]["anvil"]["models"]
        if row["id"] == "llm.secondary"
    )
    assert pi_secondary["compat"]["supportedReasoningEfforts"] == efforts
    assert pi_secondary["thinkingLevelMap"] == {
        "off": None,
        "minimal": "low",
        "low": "low",
        "medium": "medium",
        "high": "xhigh",
        "xhigh": "xhigh",
        "max": "xhigh",
    }

    second = _run(
        tmp_path,
        opener=_Opener(*_catalog(secondary_efforts=efforts)),
        confirm=True,
        dry_run=False,
    )
    assert second["changed"] == []


def test_reasoning_effort_metadata_prefers_an_explicit_high_level(tmp_path):
    _, pi_models_path, _ = _write_inputs(tmp_path)
    _run(
        tmp_path,
        clients="pi",
        opener=_Opener(*_catalog(secondary_efforts=["low", "high", "xhigh"])),
        confirm=True,
        dry_run=False,
    )
    rendered = json.loads(pi_models_path.read_text())
    secondary = next(
        row for row in rendered["providers"]["anvil"]["models"]
        if row["id"] == "llm.secondary"
    )
    assert secondary["thinkingLevelMap"]["high"] == "high"


def test_reasoning_effort_metadata_rejects_unknown_or_duplicate_levels(tmp_path):
    _, pi_models_path, _ = _write_inputs(tmp_path)
    before = pi_models_path.read_bytes()
    with pytest.raises(ClientCatalogError, match="supportedReasoningEfforts"):
        _run(
            tmp_path,
            clients="pi",
            opener=_Opener(*_catalog(secondary_efforts=["low", "unknown"])),
            confirm=True,
            dry_run=False,
        )
    assert pi_models_path.read_bytes() == before

    with pytest.raises(ClientCatalogError, match="supportedReasoningEfforts"):
        _run(
            tmp_path,
            clients="pi",
            opener=_Opener(*_catalog(secondary_efforts="low")),
            confirm=True,
            dry_run=False,
        )
    with pytest.raises(ClientCatalogError, match="supportedReasoningEfforts"):
        _run(
            tmp_path,
            clients="pi",
            opener=_Opener(*_catalog(secondary_efforts=["low", "low"])),
            confirm=True,
            dry_run=False,
        )


def test_reasoning_effort_metadata_maps_max_only_capabilities_for_pi(tmp_path):
    _, pi_models_path, _ = _write_inputs(tmp_path)
    _run(
        tmp_path,
        clients="pi",
        opener=_Opener(*_catalog(secondary_efforts=["max"])),
        confirm=True,
        dry_run=False,
    )
    rendered = json.loads(pi_models_path.read_text())
    secondary = next(
        row for row in rendered["providers"]["anvil"]["models"]
        if row["id"] == "llm.secondary"
    )
    assert secondary["thinkingLevelMap"] == {
        "off": None,
        "minimal": None,
        "low": None,
        "medium": None,
        "high": None,
        "xhigh": "max",
        "max": "max",
    }


def test_pi_sync_enables_session_affinity_only_for_managed_anvil_provider(tmp_path):
    _, pi_models_path, pi_settings_path = _write_inputs(tmp_path)
    pi_models = json.loads(pi_models_path.read_text())
    pi_models["providers"]["anvil"]["compat"].update({
        "sendSessionAffinityHeaders": False,
        "sessionAffinityFormat": "openrouter",
    })
    pi_models["providers"]["other"] = {
        "compat": {
            "sendSessionAffinityHeaders": False,
            "sessionAffinityFormat": "openrouter",
        },
        "models": [{"id": "other/model"}],
    }
    pi_models_path.write_text(json.dumps(pi_models), encoding="utf-8")
    other_provider = pi_models["providers"]["other"]

    _run(
        tmp_path,
        clients="pi",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
    )

    rendered_models = json.loads(pi_models_path.read_text())
    assert rendered_models["providers"]["anvil"]["compat"] == {
        "supportsUsageInStreaming": True,
        "sendSessionAffinityHeaders": True,
        "sessionAffinityFormat": "openai",
    }
    assert rendered_models["providers"]["other"] == other_provider
    assert json.loads(pi_settings_path.read_text())["theme"] == "dark"


def test_pi_only_repairs_bare_api_key_environment_name(tmp_path):
    _, pi_models_path, _ = _write_inputs(tmp_path)
    pi_models = json.loads(pi_models_path.read_text())
    pi_models["providers"]["anvil"]["apiKey"] = "ANVIL_ROUTER_TOKEN"
    pi_models_path.write_text(json.dumps(pi_models), encoding="utf-8")

    _run(
        tmp_path,
        clients="pi",
        opener=_Opener(*_catalog()),
        confirm=True,
        dry_run=False,
    )

    rendered = json.loads(pi_models_path.read_text())
    assert rendered["providers"]["anvil"]["apiKey"] == "$ANVIL_ROUTER_TOKEN"


def test_hermes_only_repairs_selected_limits_and_preserves_other_yaml(tmp_path):
    _write_inputs(tmp_path)
    hermes_path = _write_hermes(tmp_path)

    result = _run(
        tmp_path,
        clients="hermes",
        opener=_Opener(*_catalog(primary_context=262_144)),
        confirm=True,
        dry_run=False,
    )

    assert result["clients"] == ["hermes"]
    assert result["changed"] == ["hermes"]
    rendered = hermes_path.read_text(encoding="utf-8")
    assert "  max_tokens: 8192\n" in rendered
    assert "    context_length: 262144\n" in rendered
    assert "        context_length: 262144\n" in rendered
    assert "      llm.secondary:\n        context_length: 131072\n" in rendered
    assert "  - name: preserve-me" in rendered
    assert "        context_length: 393216\nproviders:" in rendered
    assert "unrelated:\n  enabled: true\n" in rendered

    second = _run(
        tmp_path,
        clients="hermes",
        opener=_Opener(*_catalog(primary_context=262_144)),
        confirm=True,
        dry_run=False,
    )
    assert second["changed"] == []
    assert second["backup_created"] is False


def test_hermes_wrong_selected_provider_fails_before_write(tmp_path):
    _write_inputs(tmp_path)
    hermes_path = _write_hermes(tmp_path)
    source = hermes_path.read_text(encoding="utf-8").replace(
        "  provider: anvil\n", "  provider: other\n"
    )
    hermes_path.write_text(source, encoding="utf-8")

    with pytest.raises(ClientCatalogError, match="selected provider"):
        _run(
            tmp_path,
            clients="hermes",
            opener=_Opener(*_catalog(primary_context=262_144)),
            confirm=True,
            dry_run=False,
        )
    assert hermes_path.read_text(encoding="utf-8") == source


def test_hermes_profile_sync_repairs_each_anvil_contract_and_skips_external(tmp_path):
    _write_inputs(tmp_path)
    home, states = _write_hermes_profiles(tmp_path)
    runner = _HermesRunner(states)

    preview = sync_clients(
        base_url="https://router.example.ts.net/v1",
        clients="hermes",
        hermes_bin="hermes",
        hermes_home=str(home),
        hermes_profiles="all",
        state_path=str(tmp_path / "state.json"),
        backup_root=str(tmp_path / "backups"),
        environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"},
        opener=_Opener(*_catalog(primary_context=262_144)),
        hermes_run=runner,
    )

    assert preview["changed"] == [
        "hermes:default",
        "hermes:anvil-primary",
        "hermes:anvil-secondary",
        "hermes:work-profile",
    ]
    by_profile = {row["profile"]: row for row in preview["hermes_profiles"]}
    assert by_profile["default"]["context_window"] == 262_144
    assert by_profile["anvil-secondary"]["context_window"] == 131_072
    assert by_profile["ox-alpha"] == {
        "profile": "ox-alpha",
        "managed": False,
        "provider": "openrouter",
        "model": "stealth/ox-alpha",
        "changed_keys": [],
    }
    assert "secret-never-returned" not in json.dumps(preview)
    assert runner.sets == []

    restarts = []
    applied = sync_clients(
        base_url="https://router.example.ts.net/v1",
        clients="hermes",
        hermes_bin="hermes",
        hermes_home=str(home),
        hermes_profiles="all",
        state_path=str(tmp_path / "state.json"),
        backup_root=str(tmp_path / "backups"),
        restart_hermes_on_change=True,
        dry_run=False,
        confirm=True,
        environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"},
        opener=_Opener(*_catalog(primary_context=262_144)),
        hermes_run=runner,
        restart_hermes=lambda: restarts.append("default") or 0,
    )

    assert applied["hermes_restarted"] is True
    assert applied["backup_created"] is True
    assert restarts == ["default"]
    assert states["default"]["model"]["context_length"] == 262_144
    assert states["anvil-primary"]["model"]["max_tokens"] == 8192
    assert states["anvil-secondary"]["model"]["context_length"] == 131_072
    assert states["work-profile"]["auxiliary.compression"]["context_length"] == 131_072
    assert states["ox-alpha"]["model"]["max_tokens"] == 4096
    custom = states["anvil-secondary"]["custom_providers"][0]
    assert custom["model"] == "llm.secondary"
    assert custom["models"]["llm.primary"]["context_length"] == 262_144
    assert custom["models"]["vision.general"]["context_length"] == 131_072
    assert "retired.alias" not in custom["models"]
    provider = states["anvil-secondary"]["providers"]["anvil"]
    assert provider["default_model"] == "llm.secondary"
    assert provider["context_length"] == 131_072
    assert provider["models"] == {
        "llm.primary": {"context_length": 262_144},
        "llm.secondary": {"context_length": 131_072},
    }
    assert "extra_body" not in provider

    second = sync_clients(
        base_url="https://router.example.ts.net/v1",
        clients="hermes",
        hermes_bin="hermes",
        hermes_home=str(home),
        hermes_profiles="all",
        state_path=str(tmp_path / "state.json"),
        backup_root=str(tmp_path / "backups"),
        restart_hermes_on_change=True,
        dry_run=False,
        confirm=True,
        environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"},
        opener=_Opener(*_catalog(primary_context=262_144)),
        hermes_run=runner,
        restart_hermes=lambda: pytest.fail("idempotent sync restarted Hermes"),
    )
    assert second["changed"] == []
    assert second["backup_created"] is False
    assert second["hermes_restarted"] is False


def test_hermes_profile_sync_clears_only_anvil_vision_for_text_only_catalog(tmp_path):
    _write_inputs(tmp_path)
    home, states = _write_hermes_profiles(tmp_path)
    states["anvil-secondary"]["auxiliary.vision"] = {
        "provider": "cloud-vision",
        "model": "independent-image-model",
    }
    cloud_vision = dict(states["anvil-secondary"]["auxiliary.vision"])
    runner = _HermesRunner(states)

    applied = sync_clients(
        base_url="https://router.example.ts.net/v1",
        clients="hermes",
        hermes_bin="hermes",
        hermes_home=str(home),
        hermes_profiles="all",
        state_path=str(tmp_path / "state.json"),
        backup_root=str(tmp_path / "backups"),
        dry_run=False,
        confirm=True,
        environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"},
        opener=_Opener(*_catalog(primary_context=327_680, include_vision=False)),
        hermes_run=runner,
    )

    by_profile = {row["profile"]: row for row in applied["hermes_profiles"]}
    for profile in ("default", "anvil-primary", "work-profile"):
        assert "auxiliary.vision" not in states[profile]
        assert by_profile[profile]["vision_model"] is None
        assert (profile, "auxiliary.vision") in runner.sets
    assert states["anvil-secondary"]["auxiliary.vision"] == cloud_vision
    assert ("anvil-secondary", "auxiliary.vision") not in runner.sets
    assert states["ox-alpha"]["model"]["provider"] == "openrouter"
    assert all("vision.general" not in custom["models"]
               for custom in states["default"]["custom_providers"])

    second = sync_clients(
        base_url="https://router.example.ts.net/v1",
        clients="hermes",
        hermes_bin="hermes",
        hermes_home=str(home),
        hermes_profiles="all",
        state_path=str(tmp_path / "state.json"),
        backup_root=str(tmp_path / "backups"),
        dry_run=False,
        confirm=True,
        environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"},
        opener=_Opener(*_catalog(primary_context=327_680, include_vision=False)),
        hermes_run=runner,
    )
    assert second["changed"] == []


def test_openclaw_text_only_catalog_removes_only_anvil_image_selection(tmp_path):
    openclaw_path, _, _ = _write_inputs(tmp_path)

    _run(
        tmp_path,
        clients="openclaw",
        opener=_Opener(*_catalog(include_vision=False)),
        confirm=True,
        dry_run=False,
    )

    rendered = json.loads(openclaw_path.read_text())
    assert rendered["agents"]["defaults"]["imageModel"] == {
        "fallbacks": ["other/image"]
    }
    anvil_models = rendered["models"]["providers"]["anvil"]["models"]
    assert all(row["id"] not in {"vision.general", "vision.ocr"}
               for row in anvil_models)
    assert rendered["models"]["providers"]["other"] == {"models": [{"id": "other"}]}


@pytest.mark.parametrize(("selection", "expected"), [
    ({"primary": "anvil/vision.general",
      "fallbacks": ["anvil/vision.ocr", "cloud/image", "other/image"]},
     {"fallbacks": ["cloud/image", "other/image"]}),
    ({"primary": "cloud/image", "fallbacks": ["anvil/vision.general", "other/image"]},
     {"primary": "cloud/image", "fallbacks": ["other/image"]}),
    ({"primary": "anvil/vision.general", "fallbacks": ["anvil/vision.ocr"]}, None),
])
def test_openclaw_text_only_sync_filters_anvil_vision_fallbacks(tmp_path, selection, expected):
    openclaw_path, _, _ = _write_inputs(tmp_path)
    config = json.loads(openclaw_path.read_text())
    config["agents"]["defaults"]["imageModel"] = selection
    openclaw_path.write_text(json.dumps(config))
    _run(tmp_path, clients="openclaw", opener=_Opener(*_catalog(include_vision=False)),
         confirm=True, dry_run=False)
    rendered = json.loads(openclaw_path.read_text())
    assert rendered["agents"]["defaults"].get("imageModel") == expected


def test_hermes_profile_sync_rejects_unsafe_compaction_before_write(tmp_path):
    _write_inputs(tmp_path)
    home, states = _write_hermes_profiles(tmp_path)
    states["anvil-primary"]["compression"]["target_ratio"] = 0.6
    runner = _HermesRunner(states)

    with pytest.raises(ClientCatalogError, match="target_ratio must remain below"):
        sync_clients(
            base_url="https://router.example.ts.net/v1",
            clients="hermes",
            hermes_bin="hermes",
            hermes_home=str(home),
            hermes_profiles="all",
            state_path=str(tmp_path / "state.json"),
            backup_root=str(tmp_path / "backups"),
            dry_run=False,
            confirm=True,
            environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"},
            opener=_Opener(*_catalog(primary_context=262_144)),
            hermes_run=runner,
        )
    assert runner.sets == []
    assert not (tmp_path / "state.json").exists()


def test_hermes_media_sync_installs_scoped_mcp_and_packaged_skill_idempotently(
    tmp_path,
):
    home, _ = _write_hermes_profiles(tmp_path)
    profiles = ("default", "anvil-primary")
    runner = _HermesMediaRunner(profiles)
    skill_path = home / "skills" / "anvil-media" / "SKILL.md"
    kwargs = {
        "hermes_bin": "hermes",
        "hermes_home": str(home),
        "hermes_profiles": ",".join(profiles),
        "skill_path": str(skill_path),
        "backup_root": str(tmp_path / "backups-media"),
        "run": runner,
    }

    preview = sync_hermes_media(**kwargs)
    assert preview["changed"] == [
        "skill",
        "hermes:default",
        "hermes:anvil-primary",
    ]
    assert preview["dryRun"] is True
    assert preview["tokenEnv"] == "ANVIL_ROUTER_TOKEN"
    assert not skill_path.exists()
    assert runner.sets == []

    restarts = []
    applied = sync_hermes_media(
        **kwargs,
        dry_run=False,
        confirm=True,
        restart_hermes_on_change=True,
        restart_hermes=lambda: restarts.append("restart") or 0,
    )
    assert applied["backupCreated"] is True
    assert applied["hermesRestarted"] is True
    assert restarts == ["restart"]
    assert skill_path.read_bytes() == (
        Path(__file__).parents[1]
        / "examples"
        / "hermes"
        / "skills"
        / "anvil-media"
        / "SKILL.md"
    ).read_bytes()
    server = runner.servers["default"]
    assert server == runner.servers["anvil-primary"]
    assert server["args"][3] == "${ANVIL_MEDIA_MCP_URL}"
    assert server["env"] == {
        "ANVIL_ROUTER_TOKEN": "${ANVIL_ROUTER_TOKEN}"
    }
    assert server["tools"]["resources"] is False
    assert server["tools"]["prompts"] is False
    assert set(server["tools"]["include"]) == set(applied["tools"])

    second = sync_hermes_media(**kwargs, dry_run=False, confirm=True)
    assert second["changed"] == []
    assert second["backupCreated"] is False
    assert second["hermesRestarted"] is False


def test_fenced_hermes_media_sync_refuses_before_lock_or_runner_side_effects(tmp_path):
    home, _ = _write_hermes_profiles(tmp_path)
    profiles = ("default", "anvil-primary")
    configs = tuple(home / "config.yaml" if profile == "default" else home / "profiles" / profile / "config.yaml" for profile in profiles)
    skill = home / "skills" / "anvil-media" / "SKILL.md"
    contract = _fenced_contract("media-1")
    fence = NativeMutationFence(TrustedNativeOwner(
        "owner-1", "media-1", tmp_path, backup_root=tmp_path / "backups",
        clock=_trusted_test_clock,
    current_authority=lambda _digest, _generation, _epoch: True, effect_bindings={"hermes-skill": ("catalog-apply", skill), "hermes-default": ("catalog-apply", configs[0]), "hermes-anvil-primary": ("catalog-apply", configs[1])},
        ), tmp_path / "journal")
    grant = fence.grant(
        canonical_contract=contract, generation=1,
        effects=("hermes-skill", "hermes-default", "hermes-anvil-primary"),
        target_paths=(skill, *configs),
        effect_targets={"hermes-skill": skill, "hermes-default": configs[0], "hermes-anvil-primary": configs[1]},
    )
    before = {path: path.read_bytes() for path in configs}

    def unexpected_hermes_call(*_args, **_kwargs):
        raise AssertionError("fenced Hermes must not invoke the CLI or restart callback")

    for dry_run, confirm in ((True, False), (False, True)):
        with pytest.raises(PropagationFenceError, match="UnsupportedCapability"):
            sync_hermes_media(
                hermes_bin="hermes", hermes_home=str(home), hermes_profiles=",".join(profiles),
                skill_path=str(skill), backup_root=str(tmp_path / "backups"),
                dry_run=dry_run, confirm=confirm, run=unexpected_hermes_call,
                restart_hermes=unexpected_hermes_call,
                fence=fence, grant=grant, canonical_contract=contract,
            )
    assert {path: path.read_bytes() for path in configs} == before
    assert not skill.exists()
    assert not (tmp_path / ".anvil-serving").exists()
    assert not (tmp_path / "backups").exists()


def test_hermes_media_sync_accepts_resolved_values_only_with_raw_env_references(
    tmp_path,
):
    home, _ = _write_hermes_profiles(tmp_path)
    config = home / "config.yaml"
    config.write_text(
        """profile: default
mcp_servers:
  anvil-media:
    command: anvil-serving
    args:
      - mcp
      - serve
      - --controller-url
      - ${ANVIL_MEDIA_MCP_URL}
      - --auth-env
      - ANVIL_ROUTER_TOKEN
    env:
      ANVIL_ROUTER_TOKEN: ${ANVIL_ROUTER_TOKEN}
    tools:
      include:
        - media_capabilities
        - media_workflow_list
        - media_workflow_show
        - media_workflow_validate
        - media_workflow_prepare
        - media_workflow_run
        - media_job_status
        - media_job_cancel
        - media_artifact_inspect
      resources: false
      prompts: false
""",
        encoding="utf-8",
    )
    runner = _HermesMediaRunner(("default",))
    runner.servers["default"] = {
        "command": "anvil-serving",
        "args": [
            "mcp",
            "serve",
            "--controller-url",
            "https://router.example.ts.net/mcp",
            "--auth-env",
            "ANVIL_ROUTER_TOKEN",
        ],
        "env": {"ANVIL_ROUTER_TOKEN": "resolved-secret-never-returned"},
        "tools": {
            "include": [
                "media_capabilities",
                "media_workflow_list",
                "media_workflow_show",
                "media_workflow_validate",
                "media_workflow_prepare",
                "media_workflow_run",
                "media_job_status",
                "media_job_cancel",
                "media_artifact_inspect",
            ],
            "resources": False,
            "prompts": False,
        },
    }
    kwargs = {
        "hermes_bin": "hermes",
        "hermes_home": str(home),
        "hermes_profiles": "default",
        "skill_path": str(home / "skills" / "anvil-media" / "SKILL.md"),
        "backup_root": str(tmp_path / "backups-media"),
        "token_env": "ANVIL_ROUTER_TOKEN",
        "run": runner,
    }

    preview = sync_hermes_media(**kwargs)
    assert preview["profiles"] == [{"profile": "default", "changed": False}]
    assert "resolved-secret-never-returned" not in json.dumps(preview)

    config.write_text(
        config.read_text(encoding="utf-8").replace(
            "ANVIL_ROUTER_TOKEN: ${ANVIL_ROUTER_TOKEN}",
            "ANVIL_ROUTER_TOKEN: literal-is-not-accepted",
        ),
        encoding="utf-8",
    )
    drift = sync_hermes_media(**kwargs)
    assert drift["profiles"] == [{"profile": "default", "changed": True}]


def test_hermes_media_sync_restores_skill_and_profiles_after_partial_write(tmp_path):
    home, _ = _write_hermes_profiles(tmp_path)
    profiles = ("default", "anvil-primary")
    config_paths = {
        "default": home / "config.yaml",
        "anvil-primary": home / "profiles" / "anvil-primary" / "config.yaml",
    }
    originals = {profile: path.read_bytes() for profile, path in config_paths.items()}
    skill_path = home / "skills" / "anvil-media" / "SKILL.md"
    skill_path.parent.mkdir(parents=True)
    skill_path.write_bytes(b"previous skill\n")
    runner = _WritingHermesMediaRunner(
        profiles,
        config_paths,
        fail_profile="anvil-primary",
    )

    with pytest.raises(ClientCatalogError, match="update failed for anvil-primary"):
        sync_hermes_media(
            hermes_bin="hermes",
            hermes_home=str(home),
            hermes_profiles=",".join(profiles),
            skill_path=str(skill_path),
            backup_root=str(tmp_path / "backups-media"),
            dry_run=False,
            confirm=True,
            run=runner,
        )

    assert skill_path.read_bytes() == b"previous skill\n"
    assert {
        profile: path.read_bytes() for profile, path in config_paths.items()
    } == originals


def test_hermes_media_sync_restores_files_and_restarts_after_restart_failure(tmp_path):
    home, _ = _write_hermes_profiles(tmp_path)
    profiles = ("default", "anvil-primary")
    config_paths = {
        "default": home / "config.yaml",
        "anvil-primary": home / "profiles" / "anvil-primary" / "config.yaml",
    }
    originals = {profile: path.read_bytes() for profile, path in config_paths.items()}
    skill_path = home / "skills" / "anvil-media" / "SKILL.md"
    runner = _WritingHermesMediaRunner(profiles, config_paths)
    restart_results = iter((1, 0))
    restart_calls = []

    def restart():
        restart_calls.append("restart")
        return next(restart_results)

    with pytest.raises(ClientCatalogError, match="restored after gateway restart failed"):
        sync_hermes_media(
            hermes_bin="hermes",
            hermes_home=str(home),
            hermes_profiles=",".join(profiles),
            skill_path=str(skill_path),
            backup_root=str(tmp_path / "backups-media"),
            restart_hermes_on_change=True,
            dry_run=False,
            confirm=True,
            run=runner,
            restart_hermes=restart,
        )

    assert restart_calls == ["restart", "restart"]
    assert not skill_path.exists()
    assert {
        profile: path.read_bytes() for profile, path in config_paths.items()
    } == originals


def test_hermes_media_sync_reports_failed_rollback_restart(tmp_path):
    home, _ = _write_hermes_profiles(tmp_path)
    profiles = ("default",)
    config_paths = {"default": home / "config.yaml"}
    original = config_paths["default"].read_bytes()
    runner = _WritingHermesMediaRunner(profiles, config_paths)

    with pytest.raises(ClientCatalogError, match="restored on disk but its restart failed"):
        sync_hermes_media(
            hermes_bin="hermes",
            hermes_home=str(home),
            hermes_profiles="default",
            skill_path=str(home / "skills" / "anvil-media" / "SKILL.md"),
            backup_root=str(tmp_path / "backups-media"),
            restart_hermes_on_change=True,
            dry_run=False,
            confirm=True,
            run=runner,
            restart_hermes=lambda: 1,
        )

    assert config_paths["default"].read_bytes() == original


def test_hermes_media_sync_rejects_paths_and_secret_reference_names_before_write(
    tmp_path,
):
    home, _ = _write_hermes_profiles(tmp_path)
    runner = _HermesMediaRunner(("default",))

    with pytest.raises(ClientCatalogError, match="under the Hermes skills directory"):
        sync_hermes_media(
            hermes_bin="hermes",
            hermes_home=str(home),
            hermes_profiles="default",
            skill_path=str(tmp_path / "outside" / "SKILL.md"),
            run=runner,
        )
    with pytest.raises(ClientCatalogError, match="environment reference is invalid"):
        sync_hermes_media(
            hermes_bin="hermes",
            hermes_home=str(home),
            hermes_profiles="default",
            skill_path=str(home / "skills" / "anvil-media" / "SKILL.md"),
            token_env="TOKEN=value",
            run=runner,
        )
    assert runner.sets == []


def test_hermes_profile_sync_requires_anvil_custom_provider_before_write(tmp_path):
    _write_inputs(tmp_path)
    home, states = _write_hermes_profiles(tmp_path)
    states["anvil-primary"]["custom_providers"] = []
    runner = _HermesRunner(states)

    with pytest.raises(ClientCatalogError, match="no Anvil custom provider"):
        sync_clients(
            base_url="https://router.example.ts.net/v1",
            clients="hermes",
            hermes_bin="hermes",
            hermes_home=str(home),
            hermes_profiles="all",
            state_path=str(tmp_path / "state.json"),
            backup_root=str(tmp_path / "backups"),
            dry_run=False,
            confirm=True,
            environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"},
            opener=_Opener(*_catalog(primary_context=262_144)),
            hermes_run=runner,
        )
    assert runner.sets == []


def test_invalid_client_selection_fails_before_metadata_request(tmp_path):
    opener = _Opener(*_catalog())
    with pytest.raises(ClientCatalogError, match="clients must select"):
        _run(tmp_path, clients="openclaw,unknown", opener=opener)
    assert opener.requests == []


def test_pi_still_requires_explicit_compaction_reserve(tmp_path):
    _, _, pi_settings_path = _write_inputs(tmp_path)
    payload = json.loads(pi_settings_path.read_text())
    payload["compaction"].pop("reserveTokens")
    pi_settings_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ClientCatalogError, match="Pi compaction reserveTokens"):
        _run(tmp_path, clients="pi", opener=_Opener(*_catalog()))


def test_invalid_media_limits_are_rejected_before_write(tmp_path):
    """Fail-closed: bool/float/negative/string media limits must never reach clients."""
    paths = _write_inputs(tmp_path)
    before = [path.read_bytes() for path in paths]
    bad_values = [True, 8.0, -1, "eight"]
    for value in bad_values:
        with pytest.raises(ClientCatalogError, match="images_per_request"):
            _run(
                tmp_path,
                opener=_Opener(*_catalog(raw_images_per_request=value)),
                confirm=True,
                dry_run=False,
            )
    for value in (True, 2.5, -3, "1"):
        with pytest.raises(ClientCatalogError, match="video_per_request"):
            _run(
                tmp_path,
                opener=_Opener(*_catalog(raw_video_per_request=value)),
                confirm=True,
                dry_run=False,
            )
    assert before == [path.read_bytes() for path in paths]


@pytest.mark.parametrize("restored_limit", [None, 8])
@pytest.mark.parametrize("preserve_siblings", [False, True])
def test_pi_zero_image_limit_is_text_only_and_recovers(
    tmp_path, restored_limit, preserve_siblings,
):
    openclaw_path, pi_models_path, _ = _write_inputs(tmp_path)
    openclaw_before = openclaw_path.read_bytes()
    # Seed all managed aliases before adding user-owned sibling fields.
    _run(
        tmp_path, clients="pi",
        opener=_Opener(*_catalog(images_per_request=8)),
        confirm=True, dry_run=False,
    )
    payload = json.loads(pi_models_path.read_text())
    siblings = {"images": {"maxPerMessage": 2}, "maxRequestBytes": 3_000_000}
    for row in payload["providers"]["anvil"]["models"]:
        row["inputLimits"] = json.loads(json.dumps(siblings)) if preserve_siblings else {}
        row["inputLimits"].setdefault("images", {})["maxPerRequest"] = 4
    pi_models_path.write_text(json.dumps(payload), encoding="utf-8")

    for _ in range(2):
        _run(
            tmp_path, clients="pi",
            opener=_Opener(*_catalog(images_per_request=0)),
            confirm=True, dry_run=False,
        )
        payload = json.loads(pi_models_path.read_text())
        for row in payload["providers"]["anvil"]["models"]:
            assert row["input"] == ["text"]
            # Pi's schema requires maxPerRequest >= 1; never serialize zero.
            if preserve_siblings:
                assert row["inputLimits"] == siblings
            else:
                assert "inputLimits" not in row
    assert openclaw_path.read_bytes() == openclaw_before

    _run(
        tmp_path, clients="pi",
        opener=_Opener(*_catalog(images_per_request=restored_limit)),
        confirm=True, dry_run=False,
    )
    payload = json.loads(pi_models_path.read_text())
    by_id = {row["id"]: row for row in payload["providers"]["anvil"]["models"]}
    # The fixture's primary is text-only; only secondary advertises images.
    assert by_id["llm.primary"]["input"] == ["text"]
    assert "image" in by_id["llm.secondary"]["input"]
    images = by_id["llm.secondary"].get("inputLimits", {}).get("images", {})
    if restored_limit is None:
        assert "maxPerRequest" not in images
    else:
        assert images["maxPerRequest"] == restored_limit


def test_missing_output_or_incompatible_compaction_fails_before_write(tmp_path):
    paths = _write_inputs(tmp_path)
    before = [path.read_bytes() for path in paths]
    with pytest.raises(ClientCatalogError, match="max_output_tokens"):
        _run(
            tmp_path,
            opener=_Opener(*_catalog(missing_output=True)),
            confirm=True,
            dry_run=False,
        )
    assert before == [path.read_bytes() for path in paths]

    _write_inputs(tmp_path, bad_pi_compaction=True)
    with pytest.raises(ClientCatalogError, match="Pi compaction"):
        _run(
            tmp_path,
            opener=_Opener(*_catalog()),
            confirm=True,
            dry_run=False,
        )


def test_public_https_hostname_is_refused_before_credential_dispatch(tmp_path):
    _write_inputs(tmp_path)
    opener = _Opener(*_catalog())
    with pytest.raises(ClientCatalogError, match="tailnet"):
        sync_clients(
            base_url="https://public.example/v1",
            openclaw_config=str(tmp_path / "openclaw.json"),
            pi_models=str(tmp_path / "models.json"),
            pi_settings=str(tmp_path / "settings.json"),
            state_path=str(tmp_path / "state.json"),
            backup_root=str(tmp_path / "backups"),
            environ={"ANVIL_ROUTER_TOKEN": "never-dispatched"},
            opener=opener,
        )
    assert opener.requests == []


@pytest.mark.parametrize("observed,second", [("b" * 64, None), (CONFIG_SHA, "b" * 64)])
def test_promotion_binding_refuses_drift_before_client_files(tmp_path, observed, second):
    _write_inputs(tmp_path)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    status, capabilities = _catalog(config_sha=observed)
    opener = _Opener(status, capabilities)
    if second is not None:
        opener.payloads.append({"config_sha256": second})
    with pytest.raises(ClientCatalogError, match="router configuration"):
        sync_clients(
            base_url="https://router.example.ts.net/v1", clients="pi",
            expected_config_sha256=CONFIG_SHA, confirm=True, dry_run=False,
            pi_models=str(tmp_path / "models.json"),
            pi_settings=str(tmp_path / "settings.json"),
            environ={"ANVIL_ROUTER_TOKEN": "test-token"}, opener=opener,
        )
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before


def test_promotion_binding_matches_and_preserves_idempotency(tmp_path):
    _write_inputs(tmp_path)
    for apply in (True, False):
        status, capabilities = _catalog()
        opener = _Opener(status, capabilities)
        opener.payloads.extend(([status, status, capabilities] if apply else [status]))
        result = sync_clients(
            base_url="https://router.example.ts.net/v1", clients="pi",
            expected_config_sha256=CONFIG_SHA, confirm=apply, dry_run=not apply,
            pi_models=str(tmp_path / "models.json"),
            pi_settings=str(tmp_path / "settings.json"),
            state_path=str(tmp_path / "state.json"), backup_root=str(tmp_path / "backups"),
            environ={"ANVIL_ROUTER_TOKEN": "test-token"}, opener=opener,
        )
        assert result["config_sha256"] == CONFIG_SHA
        if not apply:
            assert result["changed"] == []


def test_invalid_promotion_hash_never_fetches():
    opener = _Opener({}, {})
    with pytest.raises(ClientCatalogError, match="lowercase SHA-256"):
        sync_clients(base_url="https://router.example.ts.net/v1",
                     expected_config_sha256="not-a-hash", opener=opener, environ={})
    assert opener.requests == []


@pytest.mark.parametrize("enabled", [True, False])
def test_explicit_reserve_alignment_preserves_policy_and_requires_capacity(tmp_path, enabled):
    from anvil_serving.client_catalog_sync import fetch_client_catalog, _render_pi_documents
    _write_inputs(tmp_path)
    catalog = fetch_client_catalog(base_url="https://router.example.ts.net/v1",
        environ={"ANVIL_ROUTER_TOKEN": "test-token"}, opener=_Opener(*_catalog()))
    models = json.loads((tmp_path / "models.json").read_text())
    settings = json.loads((tmp_path / "settings.json").read_text())
    settings["compaction"].update(enabled=enabled, reserveTokens=1)
    kwargs = dict(base_url="https://router.example.ts.net/v1", api_key_env="ANVIL_ROUTER_TOKEN")
    with pytest.raises(ClientCatalogError):
        _render_pi_documents(catalog, models, settings, **kwargs)
    if not enabled:
        with pytest.raises(ClientCatalogError):
            _render_pi_documents(catalog, models, settings, align_compaction_reserve=True, **kwargs)
        return
    _, aligned = _render_pi_documents(catalog, models, settings, align_compaction_reserve=True, **kwargs)
    assert settings["compaction"]["reserveTokens"] == 1
    assert aligned["compaction"]["reserveTokens"] == 8192
    assert aligned["compaction"]["keepRecentTokens"] == settings["compaction"]["keepRecentTokens"]
    settings["compaction"]["keepRecentTokens"] = 1_048_576
    with pytest.raises(ClientCatalogError, match="fit"):
        _render_pi_documents(catalog, models, settings, align_compaction_reserve=True, **kwargs)


def test_openclaw_reserve_alignment_is_monotonic_and_preserves_policy(tmp_path):
    from anvil_serving.client_catalog_sync import fetch_client_catalog, _render_openclaw_document
    _write_inputs(tmp_path)
    catalog = fetch_client_catalog(base_url="https://router.example.ts.net/v1",
        environ={"ANVIL_ROUTER_TOKEN": "test-token"}, opener=_Opener(*_catalog()))
    original = json.loads((tmp_path / "openclaw.json").read_text())
    policy = original["agents"]["defaults"]["compaction"]
    policy.update(reserveTokens=1, reserveTokensFloor=1)
    updated = _render_openclaw_document(catalog, original, align_compaction_reserve=True)
    aligned = updated["agents"]["defaults"]["compaction"]
    assert aligned == {**policy, "reserveTokens": 8192, "reserveTokensFloor": 8192}
    assert policy["reserveTokens"] == 1
    policy.update(reserveTokens=50_000, reserveTokensFloor=55_000)
    unchanged = _render_openclaw_document(catalog, original, align_compaction_reserve=True)
    assert unchanged["agents"]["defaults"]["compaction"] == policy


@pytest.mark.parametrize("existing_state", [False, True])
@pytest.mark.parametrize("final_hash", ["b" * 64, None])
def test_promotion_drift_after_reload_never_certifies_success(tmp_path, existing_state, final_hash):
    _write_inputs(tmp_path)
    state_path = tmp_path / "state.json"
    prior = {"config_sha256": "c" * 64, "file_sha256": {},
             "openclaw_restarted_sha256": "d" * 64,
             "openclaw_service_restarted_sha256": None}
    if existing_state:
        state_path.write_text(json.dumps(prior))
    status, capabilities = _catalog()
    opener = _Opener(status, capabilities)
    opener.payloads.append(status)
    reloads = []

    def restarted():
        reloads.append(True)
        # The router changes only after the client write/service-refresh sequence.
        opener.payloads.extend([{"config_sha256": final_hash}, capabilities])
        return 0

    before = (tmp_path / "models.json").read_bytes()
    with pytest.raises(ClientCatalogError, match="during client reconciliation"):
        sync_clients(
            base_url="https://router.example.ts.net/v1", clients="openclaw,pi",
            expected_config_sha256=CONFIG_SHA, confirm=True, dry_run=False,
            openclaw_config=str(tmp_path / "openclaw.json"),
            pi_models=str(tmp_path / "models.json"), pi_settings=str(tmp_path / "settings.json"),
            state_path=str(state_path), backup_root=str(tmp_path / "backups"),
            restart_openclaw_on_change=True, restart=restarted,
            refresh_openclaw_service=lambda: 0,
            environ={"ANVIL_ROUTER_TOKEN": "test-token"}, opener=opener,
        )
    assert reloads == [True]
    assert (tmp_path / "models.json").read_bytes() != before
    if existing_state:
        assert json.loads(state_path.read_text()) == prior
    else:
        assert not state_path.exists()


def test_hot_route_change_after_reload_never_certifies_config_hash_only_success(tmp_path):
    _write_inputs(tmp_path)
    status, capabilities = _catalog()
    status.update(route_revision=4, effective_route_sha256="a" * 64)
    capabilities.update(route_revision=4, effective_route_sha256="a" * 64)
    opener = _Opener(status, capabilities)
    opener.payloads.append(status)
    changed_status = dict(status, route_revision=5, effective_route_sha256="b" * 64)
    changed_capabilities = dict(capabilities, route_revision=5, effective_route_sha256="b" * 64)

    def restarted():
        opener.payloads.extend([changed_status, changed_capabilities])
        return 0

    with pytest.raises(ClientCatalogError, match="during client reconciliation"):
        sync_clients(
            base_url="https://router.example.ts.net/v1", clients="openclaw,pi",
            expected_config_sha256=CONFIG_SHA, confirm=True, dry_run=False,
            openclaw_config=str(tmp_path / "openclaw.json"),
            pi_models=str(tmp_path / "models.json"), pi_settings=str(tmp_path / "settings.json"),
            state_path=str(tmp_path / "state.json"), backup_root=str(tmp_path / "backups"),
            restart_openclaw_on_change=True, restart=restarted,
            refresh_openclaw_service=lambda: 0,
            environ={"ANVIL_ROUTER_TOKEN": "test-token"}, opener=opener,
        )


def test_fenced_catalog_rejects_router_snapshot_that_differs_from_contract(tmp_path):
    openclaw, pi_models, pi_settings = _write_inputs(tmp_path)
    state = tmp_path / "state.json"
    contract = _fenced_contract()
    fence = NativeMutationFence(TrustedNativeOwner(
        "owner-1", "catalog-1", tmp_path, backup_root=tmp_path / "backups",
        clock=_trusted_test_clock,
    current_authority=lambda _digest, _generation, _epoch: True, effect_bindings={"catalog-openclaw": ("catalog-apply", openclaw), "catalog-openclaw_env": ("catalog-apply", openclaw.parent / ".env"), "catalog-pi_models": ("catalog-apply", pi_models), "catalog-pi_settings": ("catalog-apply", pi_settings), "catalog-state": ("catalog-apply", state)},
        ), tmp_path / "journal")
    targets = (openclaw, openclaw.parent / ".env", pi_models, pi_settings, state)
    grant = fence.grant(
        canonical_contract=contract, generation=1,
        effects=("catalog-openclaw", "catalog-openclaw_env", "catalog-pi_models", "catalog-pi_settings", "catalog-state"),
        target_paths=targets,
        effect_targets={"catalog-openclaw": openclaw, "catalog-openclaw_env": openclaw.parent / ".env", "catalog-pi_models": pi_models, "catalog-pi_settings": pi_settings, "catalog-state": state},
    )
    with pytest.raises(ClientCatalogError, match="fenced contract"):
        sync_clients(
            base_url="https://router.example.ts.net/v1", clients="openclaw,pi",
            openclaw_config=str(openclaw), pi_models=str(pi_models), pi_settings=str(pi_settings), state_path=str(state),
            backup_root=str(tmp_path / "backups"), dry_run=False, confirm=True,
            environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"}, opener=_Opener(*_catalog(config_sha="b" * 64)),
            fence=fence, grant=grant, canonical_contract=contract,
        )
    assert fence.journal()["effects"] == {}


def test_fenced_catalog_rejects_drift_found_immediately_before_write(tmp_path, monkeypatch):
    openclaw, pi_models, pi_settings = _write_inputs(tmp_path)
    state = tmp_path / "state.json"
    contract = _fenced_contract()
    fence = NativeMutationFence(TrustedNativeOwner(
        "owner-1", "catalog-1", tmp_path, backup_root=tmp_path / "backups",
        clock=_trusted_test_clock,
    current_authority=lambda _digest, _generation, _epoch: True, effect_bindings={"catalog-openclaw": ("catalog-apply", openclaw), "catalog-openclaw_env": ("catalog-apply", openclaw.parent / ".env"), "catalog-pi_models": ("catalog-apply", pi_models), "catalog-pi_settings": ("catalog-apply", pi_settings), "catalog-state": ("catalog-apply", state)},
        ), tmp_path / "journal")
    targets = (openclaw, openclaw.parent / ".env", pi_models, pi_settings, state)
    grant = fence.grant(
        canonical_contract=contract, generation=1,
        effects=("catalog-openclaw", "catalog-openclaw_env", "catalog-pi_models", "catalog-pi_settings", "catalog-state"),
        target_paths=targets,
        effect_targets={"catalog-openclaw": openclaw, "catalog-openclaw_env": openclaw.parent / ".env", "catalog-pi_models": pi_models, "catalog-pi_settings": pi_settings, "catalog-state": state},
    )
    from anvil_serving.propagation_fencing import NativeMutationJournal
    original = NativeMutationJournal.require_before_bytes

    def drift_at_last_read(self, effect_id, observed):
        if effect_id == "catalog-pi_models":
            pi_models.write_bytes(b'{"external":true}')
            observed = pi_models.read_bytes()
        return original(self, effect_id, observed)

    monkeypatch.setattr(NativeMutationJournal, "require_before_bytes", drift_at_last_read)
    with pytest.raises(PropagationFenceError, match="external_drift"):
        sync_clients(
            base_url="https://router.example.ts.net/v1", clients="openclaw,pi",
            openclaw_config=str(openclaw), pi_models=str(pi_models), pi_settings=str(pi_settings), state_path=str(state),
            backup_root=str(tmp_path / "backups"), dry_run=False, confirm=True,
            environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"}, opener=_Opener(*_catalog()),
            fence=fence, grant=grant, canonical_contract=contract,
        )
    assert pi_models.read_bytes() == b'{"external":true}'
    assert fence.journal()["effects"]["catalog-pi_models"]["state"] in {"drift", "uncertain"}


def test_fenced_catalog_preserves_an_edit_made_after_render_before_effect_prepare(tmp_path, monkeypatch):
    openclaw, pi_models, pi_settings = _write_inputs(tmp_path)
    state = tmp_path / "state.json"
    contract = _fenced_contract()
    fence = NativeMutationFence(TrustedNativeOwner(
        "owner-1", "catalog-1", tmp_path, backup_root=tmp_path / "backups",
        clock=_trusted_test_clock,
    current_authority=lambda _digest, _generation, _epoch: True, effect_bindings={"catalog-openclaw": ("catalog-apply", openclaw), "catalog-openclaw_env": ("catalog-apply", openclaw.parent / ".env"), "catalog-pi_models": ("catalog-apply", pi_models), "catalog-pi_settings": ("catalog-apply", pi_settings), "catalog-state": ("catalog-apply", state)},
        ), tmp_path / "journal")
    targets = (openclaw, openclaw.parent / ".env", pi_models, pi_settings, state)
    grant = fence.grant(
        canonical_contract=contract, generation=1,
        effects=("catalog-openclaw", "catalog-openclaw_env", "catalog-pi_models", "catalog-pi_settings", "catalog-state"),
        target_paths=targets,
        effect_targets={"catalog-openclaw": openclaw, "catalog-openclaw_env": openclaw.parent / ".env", "catalog-pi_models": pi_models, "catalog-pi_settings": pi_settings, "catalog-state": state},
    )
    render = client_catalog_sync._render_pi_documents

    def render_then_external_edit(*args, **kwargs):
        result = render(*args, **kwargs)
        pi_models.write_bytes(b'{"external":"must-preserve"}')
        return result

    monkeypatch.setattr(client_catalog_sync, "_render_pi_documents", render_then_external_edit)
    with pytest.raises(PropagationFenceError, match="backup_binding_mismatch"):
        sync_clients(
            base_url="https://router.example.ts.net/v1", clients="openclaw,pi",
            openclaw_config=str(openclaw), pi_models=str(pi_models), pi_settings=str(pi_settings), state_path=str(state),
            backup_root=str(tmp_path / "backups"), dry_run=False, confirm=True,
            environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"}, opener=_Opener(*_catalog()),
            fence=fence, grant=grant, canonical_contract=contract,
        )
    assert pi_models.read_bytes() == b'{"external":"must-preserve"}'
    assert fence.journal()["status"] == "recovery_required"


def test_fenced_hermes_profile_sync_renders_in_scratch_then_journals_exact_bytes(tmp_path):
    home, states = _write_hermes_profiles(tmp_path)
    _materialize_hermes_states(home, states)
    home.chmod(0o700)
    configs = client_catalog_sync._discover_hermes_profile_configs(str(home), "all")
    (home / "profiles").chmod(0o700)
    for config in configs.values():
        config.parent.chmod(0o700)
        config.chmod(0o600)
    config = configs["default"]
    state = tmp_path / "state.json"
    bindings = {"catalog-hermes:" + profile: ("catalog-apply", path) for profile, path in configs.items()}
    bindings["catalog-state"] = ("catalog-apply", state)
    contract = _fenced_contract()
    fence = NativeMutationFence(
        TrustedNativeOwner(
            "owner-1", "catalog-1", tmp_path, backup_root=tmp_path / "backups",
            clock=_trusted_test_clock,
        current_authority=lambda _digest, _generation, _epoch: True, effect_bindings=bindings,
        ),
        tmp_path / "journal",
    )
    grant = fence.grant(
        canonical_contract=contract, generation=1,
        effects=tuple(bindings), target_paths=(*configs.values(), state),
        effect_targets={effect: path for effect, (_, path) in bindings.items()},
    )
    runner = _HermesRunner(states)
    before = {profile: path.read_bytes() for profile, path in configs.items()}
    result = sync_clients(
        base_url="https://router.example.ts.net/v1", clients="hermes",
        hermes_home=str(home), hermes_profiles="all", state_path=str(state),
        backup_root=str(tmp_path / "backups"), dry_run=False, confirm=True,
        environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"}, opener=_Opener(*_catalog()),
        hermes_run=runner, fence=fence, grant=grant, canonical_contract=contract,
    )
    assert "hermes:default" in result["changed"]
    assert "hermes:ox-alpha" not in result["changed"]
    assert config.read_bytes() != before["default"]
    assert configs["ox-alpha"].read_bytes() == before["ox-alpha"]
    assert runner.sets == []  # No command was allowed to mutate the real profile.
    journal = fence.journal()
    assert journal["status"] == "completed"
    assert all(journal["effects"]["catalog-" + name]["state"] == "verified"
               for name in result["changed"] if name.startswith("hermes:"))


def test_fenced_hermes_profile_sync_preserves_external_edit_during_preview(tmp_path, monkeypatch):
    home, states = _write_hermes_profiles(tmp_path)
    _materialize_hermes_states(home, states)
    home.chmod(0o700)
    config = home / "config.yaml"
    config.chmod(0o600)
    state = tmp_path / "state.json"
    contract = _fenced_contract()
    fence = NativeMutationFence(TrustedNativeOwner(
        "owner-1", "catalog-1", tmp_path, backup_root=tmp_path / "backups",
        clock=_trusted_test_clock, current_authority=lambda *_: True,
        effect_bindings={"catalog-hermes:default": ("catalog-apply", config),
                         "catalog-state": ("catalog-apply", state)}), tmp_path / "journal")
    grant = fence.grant(canonical_contract=contract, generation=1,
        effects=("catalog-hermes:default", "catalog-state"), target_paths=(config, state),
        effect_targets={"catalog-hermes:default": config, "catalog-state": state})
    original_plan = client_catalog_sync.plan_hermes_profiles

    def concurrent_edit(*args, **kwargs):
        result = original_plan(*args, **kwargs)
        config.write_bytes(b"external edit\n")
        return result

    monkeypatch.setattr(client_catalog_sync, "plan_hermes_profiles", concurrent_edit)
    with pytest.raises(ClientCatalogError, match="changed during preview"):
        sync_clients(base_url="https://router.example.ts.net/v1", clients="hermes",
            hermes_home=str(home), hermes_profiles="default", state_path=str(state),
            backup_root=str(tmp_path / "backups"), dry_run=False, confirm=True,
            environ={"ANVIL_ROUTER_TOKEN": "secret-never-returned"}, opener=_Opener(*_catalog()),
            hermes_run=_HermesRunner(states), fence=fence, grant=grant, canonical_contract=contract)
    assert config.read_bytes() == b"external edit\n"
    assert fence.journal()["status"] == "recovery_required"


def test_router_metadata_bound_uses_declared_default_not_64k():
    over_64k = {"padding": "x" * (64 * 1024)}
    response = _Response(over_64k)
    assert client_catalog_sync._bounded_json_response(
        response, max_bytes=client_catalog_sync.DEFAULT_MAX_RESPONSE_BYTES,
    ) == over_64k
    oversized = _Response({"padding": "x" * client_catalog_sync.DEFAULT_MAX_RESPONSE_BYTES})
    with pytest.raises(ClientCatalogError, match="exceeds the size limit"):
        client_catalog_sync._bounded_json_response(
            oversized, max_bytes=client_catalog_sync.DEFAULT_MAX_RESPONSE_BYTES,
        )

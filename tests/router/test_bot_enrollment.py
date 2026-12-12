"""Run enrollment against real synthetic device storage and the container worker."""
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from anvil_serving.router import bot_enrollment as bot, key_container, keys
from tests.router.test_route_state import memory_configuration
from tests.router.test_tailscale_keys import LOGIN, CAP

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux bot enrollment")


@pytest.fixture
def device(tmp_path, monkeypatch, capsys):
    store = keys.KeyStore.initialize(tmp_path / "keys.sqlite3")
    key = tmp_path / "device.key"
    assert keys.dispatch(["prepare-tailscale", "--out", str(key)]) == 0
    kid = json.loads(capsys.readouterr().out)["key_id"]
    config = tmp_path / "router.toml"
    raw = memory_configuration(("memory.notes", kid, "notes"))
    config.write_bytes(raw.replace(b"/protected/keys.sqlite3", str(store.path).encode()) + f'''
[server.tailscale]
socket = "/run/private/serve.sock"
[server.tailscale.keys.{kid}]
category = "bot"
login = "{LOGIN}"
capability = "{CAP}"
'''.encode())
    calls = []
    state = SimpleNamespace(ready=False, store=store, key=key, kid=kid, config=config, calls=calls)
    monkeypatch.setattr(bot.router_manage, "_restart_custody",
                        lambda *a: {"container_id": "worker", "mounts": []})
    monkeypatch.setattr(bot.router_manage, "_mounted_router_boot_config", lambda *a, **kw: config.read_bytes())
    monkeypatch.setattr(bot, "_container_id", lambda *a: "worker")
    monkeypatch.setattr(key_container, "_runtime_config", lambda: str(config))

    def invoke(container, payload):
        assert container == "worker"
        if payload["action"] != "list":
            assert state.ready and payload["action"] == "create-tailscale"
            calls.append("activate")
        with monkeypatch.context() as capture:
            out = io.StringIO()
            capture.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
            capture.setattr(sys, "stdout", out)
            assert key_container.main() == 0
            return json.loads(out.getvalue())

    def owner(program, binding, action):
        calls.append(action)
        if action == "provision":
            assert not state.ready
            state.ready = True
        return state.ready

    monkeypatch.setattr(bot, "_invoke", invoke)
    monkeypatch.setattr(bot, "_owner", owner)
    state.owner = owner
    state.invoke = invoke
    state.run = lambda confirm=True: bot.enroll("notes", Path("/protected/owner.py"), key, confirm=confirm)
    return state


def test_preview_apply_repeat_and_revocation(device):
    preview = device.run(False)
    assert preview["status"] == "preview" and not preview["bank_verified"]
    assert device.calls == ["preview"] and not device.store.list_keys()
    applied = device.run()
    assert applied["status"] == "active" and applied["changed"]
    assert device.calls == ["preview", "preview", "provision", "preview", "activate"]
    assert applied["binding"]["key_id"] == device.kid
    assert LOGIN not in str(applied) and device.key.read_text().strip() not in str(applied)
    assert device.run() == {**applied, "changed": False}
    assert device.store.revoke(device.kid)
    assert device.run()["status"] == "hold"
    assert device.calls.count("activate") == device.calls.count("provision") == 1


@pytest.mark.parametrize("stage", ["blocked", "lost", "drift", "uncertain"])
def test_failures_are_resumable(device, monkeypatch, stage):
    def interrupted(program, binding, action):
        if action == "provision":
            if stage == "blocked":
                raise ValueError(LOGIN)
            if stage == "drift":
                device.config.write_text(device.config.read_text().replace(LOGIN, "other@example.test"))
            if stage == "lost":
                device.ready = True
                raise TimeoutError
        return device.owner(program, binding, action)

    def uncertain(container, payload):
        data = device.invoke(container, payload)
        if payload["action"] != "list":
            raise TimeoutError
        return data

    with monkeypatch.context() as patch:
        patch.setattr(bot, "_owner", interrupted)
        if stage == "uncertain":
            patch.setattr(bot, "_invoke", uncertain)
        result = device.run()
    assert result["status"] == "hold" and LOGIN not in str(result)
    assert bool(device.store.list_keys()) == (stage == "uncertain")
    if stage in ("lost", "uncertain"):
        previous = device.calls.count("provision")
        assert device.run()["status"] == "active"
        assert device.calls.count("activate") == 1 and device.calls.count("provision") == previous


@pytest.mark.parametrize("case", ["bank", "login", "capability", "category", "alias", "key"])
def test_conflicts_never_call_owner(device, case):
    if case == "key":
        device.store.create("notes", ["llm.primary"], ["/v1/chat/completions"])
    elif case == "bank":
        with device.config.open("ab") as output:
            output.write(memory_configuration(("memory.other", "another", "notes"))[len(memory_configuration()):])
    else:
        value = device.config.read_text()
        if case == "alias":
            value = value.replace("memory.notes", "memory.other")
        else:
            value = "\n".join(line for line in value.splitlines() if not line.startswith(case + " ="))
        device.config.write_text(value)
    assert device.run()["status"] == "hold" and not device.calls


@pytest.mark.parametrize("admin", [False, True])
def test_connect_policy_conflict_and_unchanged_readback(tmp_path, admin):
    policy = tmp_path / "access.json"
    raw = json.dumps({"schema": "anvil-memory-access/v1", "users": {"human:" + "a" * 64: {
        "default_bank": "notes", "banks": {"notes": ["recall"]}, "admin": admin}}})
    policy.write_text(raw)
    policy.chmod(0o600)
    custody = {"mounts": [{"destination": "/run/access", "source": str(tmp_path),
                           "type": "bind", "read_only": True}]}
    assert bot._check_access(custody, "/run/access/access.json", "other") is admin
    with pytest.raises(ValueError):
        bot._check_access(custody, "/run/access/access.json", "notes")
    assert policy.read_text() == raw


def test_owner_receipt_is_bound_and_requires_both_proofs(monkeypatch):
    binding = {"bank": "notes"}
    result = {"state": "verified", "binding": binding, "defense_verified": True, "journaled": True}
    monkeypatch.setattr(bot.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        returncode=0, stdout=json.dumps(result).encode()))
    program = Path("/usr/bin/true").resolve()
    assert bot._owner(program, binding, "preview")
    for key, value in [("journaled", 1), ("defense_verified", False), ("binding", {"bank": "other"})]:
        with monkeypatch.context() as patch:
            patch.setitem(result, key, value)
            with pytest.raises(ValueError):
                bot._owner(program, binding, "preview")

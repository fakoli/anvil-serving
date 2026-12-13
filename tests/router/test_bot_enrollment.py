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
            assert len(out.getvalue()) <= 1024 * 1024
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
    assert applied["status"] == "grant_present" and applied["changed"]
    assert device.calls == ["preview", "preview", "provision", "preview", "activate"]
    assert applied["binding"]["key_id"] == device.kid
    assert LOGIN not in str(applied) and device.key.read_text().strip() not in str(applied)
    assert applied["credential_verified"] is False
    assert device.run() == {**applied, "changed": False}
    assert device.store.revoke(device.kid)
    assert device.run()["status"] == "hold"
    assert device.calls.count("activate") == device.calls.count("provision") == 1


def test_governed_inspection_rejects_ungoverned_router(device):
    verifier = keys._prepared_verifier(str(device.key))
    with pytest.raises(ValueError, match="precondition"):
        bot.inspect_governed("notes", verifier, SimpleNamespace(gid=0))
    assert not device.calls


def test_pinned_route_drift_holds_before_bank_or_key_creation(device):
    verifier = keys._prepared_verifier(str(device.key))
    initial = bot._inspect("notes", verifier)
    device.config.write_text(device.config.read_text().replace(LOGIN, "other@example.test"))
    with pytest.raises(ValueError, match="precondition"):
        bot._process("notes", Path("/protected/owner.py"), device.key, verifier, {}, True, expected_initial=initial)
    assert not device.calls and not device.store.list_keys()


def test_verified_callback_precedes_provision_and_requires_matching_state(device):
    verifier = keys._prepared_verifier(str(device.key))
    initial = bot._inspect("notes", verifier)
    with pytest.raises(ValueError):
        bot._process("notes", Path("/protected/owner.py"), device.key, verifier, {}, True,
                     expected_initial=initial, expected_ready=True, on_verified=lambda: device.calls.append("intent"))
    assert device.calls == ["preview"]
    device.calls.clear()
    bot._process("notes", Path("/protected/owner.py"), device.key, verifier, {}, True,
                 expected_initial=initial, expected_ready=False, on_verified=lambda: device.calls.append("intent"))
    assert device.calls == ["preview", "intent", "provision", "preview", "activate"]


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
        assert device.run()["status"] == "grant_present"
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
    monkeypatch.setattr(bot, "_owner_reply", lambda *args: result)
    program = Path("/usr/bin/true").resolve()
    assert bot._owner(program, binding, "preview")
    for key, value in [("journaled", 1), ("defense_verified", False), ("binding", {"bank": "other"})]:
        with monkeypatch.context() as patch:
            patch.setitem(result, key, value)
            with pytest.raises(ValueError):
                bot._owner(program, binding, "preview")


def test_changed_route_after_activation_retires_only_new_key(device, monkeypatch):
    original, _ = device.store.create("other", ["llm.primary"], ["/v1/chat/completions"])

    def change(container, payload):
        if payload["action"] == "revoke":
            assert payload["key_id"] == device.kid
            return {"data": {"revoked": device.store.revoke(device.kid), "key_id": device.kid}}
        result = device.invoke(container, payload)
        if payload["action"] == "create-tailscale":
            device.config.write_text(device.config.read_text().replace(LOGIN, "other@example.test"))
        return result

    monkeypatch.setattr(bot, "_invoke", change)
    result = device.run()
    assert result["status"] == "hold" and result["grant_present"] is False
    rows = {r["key_id"]: r for r in device.store.list_keys()}
    assert rows[device.kid]["revoked_at"] is not None
    assert rows[original["key_id"]] == original


def test_only_provision_passes_confirmation(tmp_path):
    program = tmp_path / "owner.py"
    program.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    assert bot._owner_reply(program, {}, "preview") == ["preview"]
    assert bot._owner_reply(program, {}, "provision") == ["provision", "--confirm"]


def test_owner_pipe_has_bounded_input_and_output(tmp_path):
    program = tmp_path / "adapter.py"
    program.write_text("import sys\nprint(sys.stdin.read())\n")
    assert bot._owner_reply(program, {"bank": "notes"}, "preview") == {"bank": "notes"}
    with pytest.raises(ValueError):
        bot._owner_reply(program, {"extra": "x" * 4097}, "preview")
    program.write_text("print('{}' + ' ' * 4096)\n")
    with pytest.raises(ValueError):
        bot._owner_reply(program, {}, "preview")


@pytest.mark.parametrize(("origin", "backend", "checked"), [
    ("http://127.0.0.1:4318/", "hindsight", True),
    ("http://127.0.0.1:4319", "hindsight", False),
    ("http://127.0.0.1:4318", "hermes", False),
])
def test_connect_admin_report_is_scoped_to_backend(device, monkeypatch, origin, backend, checked):
    with device.config.open("a") as config:
        config.write(f'''
[[router.memory_routes]]
alias = "memory.user"
access_file = "/run/access/access.json"
backend = "{backend}"
base_url = "{origin}"
auth_env = "HINDSIGHT_TOKEN"
''')
    monkeypatch.setattr(bot, "_check_access", lambda *_: True)
    assert device.run(False)["connect_admin_access"] is checked


def test_busy_prepared_key_holds_before_provisioning(device):
    import fcntl
    with device.key.open("rb") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert device.run()["status"] == "hold"
        assert not device.calls

def test_large_unrelated_inventory_and_multiple_conflicts(device, monkeypatch):
    original = keys.KeyStore.list_keys
    models = [f"other{i:03}" + "x" * 120 for i in range(64)]
    rows = [{"key_id": f"key_{i:016x}", "name": "other", "models": models, "revoked_at": None} for i in range(140)]
    assert len(json.dumps(rows)) > 1024 * 1024
    monkeypatch.setattr(keys.KeyStore, "list_keys", lambda store: rows + original(store))
    assert device.run(False)["status"] == "preview"
    assert device.run()["changed"]
    assert not device.run()["changed"]
    rows[-1]["models"] = ["memory.notes"]
    assert device.run(False)["status"] == "hold"

def test_replacement_requires_retired_predecessors_and_fresh_key(device):
    for name, model in [("notes", "memory.other"), ("alias", "MEMORY.NOTES")]:
        row, _ = device.store.create(name, [model], ["/v1/memory"])
        assert device.run(False)["status"] == "hold"
        assert device.store.revoke(row["key_id"])
    assert not device.calls
    assert device.run()["changed"]
    assert not device.run()["changed"]
    assert device.store.revoke(device.kid)
    assert device.run()["status"] == "hold"
    assert device.calls.count("activate") == 1


def test_governed_mounts_require_owner_enrollment(device, monkeypatch):
    with device.config.open("a") as config:
        config.write("""
[router.memory_policy]
directory = "/run/policy"
witness_directory = "/run/witness"
reader_gid = 42
""")
    assert device.run()["status"] == "hold"
    assert not device.calls and not device.store.list_keys()
    mounts = [{"source": "/host/" + name, "destination": "/run/" + name, "type": "bind", "read_only": True}
              for name in ("policy", "witness")]
    monkeypatch.setattr(bot.router_manage, "_restart_custody", lambda *_: {"container_id": "worker", "mounts": mounts})
    store = SimpleNamespace(gid=42, directory=Path("/host/policy"), witness_directory=Path("/host/witness"))
    verifier = keys._prepared_verifier(str(device.key))
    initial, rule = bot.inspect_governed("notes", verifier, store)
    assert rule.login == LOGIN and initial[0]["key_id"] == device.kid
    mounts[1]["read_only"] = False
    with pytest.raises(ValueError):
        bot.inspect_governed("notes", verifier, store)

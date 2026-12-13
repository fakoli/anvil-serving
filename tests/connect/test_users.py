"""Account isolation, rollback, secret boundaries and the public CLI contract."""
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import stat
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import pytest

from anvil_serving.connect import manage, user_purge, users
from anvil_serving.operator_output import UsageError

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="local Linux account administration")
_HASH = "$argon2id$v=19$m=65536,t=3,p=4$" + "A" * 22 + "$" + "B" * 43
_PASSWORD = "generated" + "X" * 31


def record(email="owner@example.test"):
    return {"displayname": "Existing owner", "password": _HASH, "email": email, "groups": ["owners"]}


@pytest.fixture
def environment(tmp_path, monkeypatch):
    monkeypatch.setattr(users, "_require_root", lambda: None)
    monkeypatch.setattr(manage, "_safe_root_ancestors", lambda *args: None)
    monkeypatch.setattr(manage, "_verify_owned_tree", lambda *_: None)
    root = tmp_path / "rendered"
    (root / "authelia").mkdir(parents=True)
    (root / "systemd").mkdir()
    unit_root = tmp_path / "units"
    unit_root.mkdir()
    private = tmp_path / "auth"
    private.mkdir(mode=0o700)
    db = private / "users.yml"
    db.write_text(json.dumps({"users": {"owner": record()}}))
    db.chmod(0o600)
    binary = tmp_path / "authelia"
    binary.write_bytes(b"synthetic executable")
    binary.chmod(0o755)
    source = f"[Service]\nExecStart={binary} --config {root}/authelia/configuration.yml\n".encode()
    (root / "systemd" / users._UNIT).write_bytes(source)
    (unit_root / users._UNIT).write_bytes(source)
    auth = {"users_file": str(db), "state_directory": str(private), "host": "auth.example.test", "listen": "127.0.0.1:19091"}
    data = {"authelia": auth, "config_root": str(root), "components": {"authelia": str(binary)},
            "service_identities": {"idp": {"uid": os.geteuid(), "gid": os.getegid()}}, "service_limits": {}}
    monkeypatch.setattr(users, "read_manifest", lambda _: data)
    monkeypatch.setattr(users, "_authelia", lambda _: "test configuration")
    notification = private / "notifications.txt"
    notification.write_bytes(b"")
    notification.chmod(0o600)
    monkeypatch.setattr(users, "_password_setup_url", lambda *_: "https://auth.example.test/reset-password/step2?token=a.b.c")
    (root / "authelia/configuration.yml").write_text("test configuration")
    monkeypatch.setattr(manage, "_component_lock", lambda: {"authelia": hashlib.sha256(binary.read_bytes()).hexdigest()})
    monkeypatch.setattr(manage, "_role_service_identity", lambda *args: None)
    state = {"active": True, "calls": [], "fail_start": False, "fail_factor": False}

    def runner(argv, timeout, identity):
        assert timeout <= 30
        assert _PASSWORD not in " ".join(argv)
        state["calls"].append(argv)
        if argv[:3] == (manage._SYSTEMCTL, "show", "--property=LoadState,FragmentPath,DropInPaths"):
            return manage.RunResult(0, f"LoadState=loaded\nFragmentPath={unit_root / users._UNIT}\nDropInPaths=\n".encode())
        if argv[:3] == (manage._SYSTEMCTL, "show", "--property=ActiveState,UnitFileState"):
            return manage.RunResult(0, f"ActiveState={'active' if state['active'] else 'inactive'}\nUnitFileState=enabled\n".encode())
        if argv[:2] == (manage._SYSTEMCTL, "stop"):
            state["active"] = False
        if argv[:2] == (manage._SYSTEMCTL, "start"):
            if state["fail_start"]:
                state["fail_start"] = False
                return manage.RunResult(1, b"sensitive-startup-output")
            state["active"] = True
        interrupt = state.get("interrupt")
        if interrupt and (argv[:2] == (manage._SYSTEMCTL, interrupt) or (interrupt == "factor" and argv[1:3] == ("storage", "user"))):
            state.pop("interrupt")
            raise KeyboardInterrupt
        if argv[1:3] == ("crypto", "hash"):
            return manage.RunResult(0, f"Random Password: {_PASSWORD}\nDigest: {_HASH}\n".encode())
        if argv[1:3] == ("storage", "user") and state["fail_factor"]:
            return manage.RunResult(1, b"sensitive-factor-output")
        return manage.RunResult(0)

    def run(operation, username="dev", **kwargs):
        return users.operate(str(tmp_path / "deployment.json"), operation, username,
                             runner=runner, unit_root=unit_root, **kwargs)
    state["runner"] = runner
    state["unit_root"] = unit_root
    return run, db, state, private


def test_create_reset_preserve_other_accounts_and_secrets(environment):
    run, db, state, _ = environment
    original = json.loads(db.read_text())["users"]["owner"]
    preview = run("create", email="dev@example.test")
    assert not preview["applied"] and not Path(preview["handoff_file"]).exists()
    assert preview["preview"] == "Preview only. No account was created and no password setup email was sent. Run again with --confirm to apply."
    assert not state["calls"]
    created = run("create", email="dev@example.test", apply=True)
    handoff = Path(created["handoff_file"])
    assert "Setup URL: https://auth.example.test/reset-password/step2?token=a.b.c" in handoff.read_text()
    assert "Password:" not in handoff.read_text()
    assert _PASSWORD not in json.dumps(created) and _PASSWORD not in db.read_text()
    assert stat.S_IMODE(handoff.stat().st_mode) == 0o600
    assert stat.S_IMODE(handoff.parent.stat().st_mode) == 0o700
    accounts = json.loads(db.read_text())["users"]
    assert accounts["owner"] == original and accounts["dev"]["groups"] == ["members"]
    assert state["active"]
    reset = run("reset-password", apply=True)
    assert reset["handoff_file"] != created["handoff_file"]
    assert not handoff.exists()
    assert reset["password_setup_required"] and not reset["initial_password_saved"]
    assert json.loads(db.read_text())["users"]["owner"] == original
    before = db.read_bytes()
    with pytest.raises(UsageError):
        run("create", email="dev@example.test", apply=True)
    assert db.read_bytes() == before


def test_create_and_access_send_the_authoritative_username_with_human_set(environment, monkeypatch):
    run, _, _, _ = environment
    data = users.read_manifest("unused")
    data["gateway"] = {
        "oidc": {"issuer": "https://auth.example.test"},
        "gateway": {"resources": [{"rule": {"id": "workbench", "access": "browser"}}]},
    }
    data["authelia"]["smtp"] = {
        "address": "smtp.example.test:465", "username": "smtp-user",
        "password_file": "/private/smtp-password", "sender": "Connect <connect@example.test>",
    }
    subject = "00000000-0000-4000-8000-000000000001"
    requests = []
    monkeypatch.setattr(
        users, "_oidc_subject",
        lambda _data, _config, _username, _runner, *, missing_ok=False: None if missing_ok else subject,
    )
    monkeypatch.setattr(
        users, "_human_admin",
        lambda _data, _manifest, payload, _runner: requests.append(payload) or {"applied": True},
    )
    monkeypatch.setattr(users, "_start_password_setup", lambda *_args: None)

    run("create", "developer", email="developer@example.test", grants=["workbench:member"], apply=True)
    run("access", "developer", grants=["workbench:admin"], apply=True)

    human_sets = [payload for payload in requests if payload["operation"] == "human-set"]
    assert len(human_sets) == 2
    assert all(payload["username"] == "developer" for payload in human_sets)
    assert human_sets[1]["subject"] == subject


def test_governed_unenrolled_create_and_access_do_not_create_memory(environment, tmp_path, monkeypatch):
    from anvil_serving import memory_access
    from anvil_serving.connect import user_memory, user_memory_key
    from anvil_serving.memory import lifecycle, store as policy_module
    from anvil_serving.memory.receipts import ReceiptStore
    from anvil_serving.memory.store import PolicyStore

    run, db, _, _ = environment
    data = users.read_manifest('unused')
    data['gateway'] = {'oidc': {'issuer':'https://auth.example.test'}, 'gateway': {
        'resources':[{'rule':{'id':'workbench', 'access':'browser'}}]}}
    access, state, witness, receipts = (tmp_path / name for name in ('access', 'policy', 'witness', 'receipts'))
    for path in (access, state, witness):
        path.mkdir(mode=0o750); path.chmod(0o750)
    receipts.mkdir(mode=0o700)
    projection = access / 'access.json'
    projection.write_text(json.dumps({'schema':memory_access.SCHEMA, 'users':{}})); projection.chmod(0o640)
    monkeypatch.setattr(policy_module, '_OWNER_UID', os.geteuid())
    monkeypatch.setattr(PolicyStore, '_root', lambda self: None)
    store = PolicyStore(state, witness, reader_gid=os.getegid(), receipts=ReceiptStore(receipts, initialize=True))
    store.initialize('owner')
    data['memory'] = {'policy':{}, 'router':{}, 'access_file':str(projection), 'reader_gid':os.getegid()}
    monkeypatch.setattr(lifecycle, '_store', lambda _: (store, policy_module.Principal('owner', 'management', True)))
    monkeypatch.setattr(user_memory, 'provision', lambda *_a, **_k: pytest.fail('unexpected bank provisioning'))
    monkeypatch.setattr(user_memory_key, 'provision', lambda *_a, **_k: pytest.fail('unexpected key issuance'))
    monkeypatch.setattr(users, '_start_password_setup', lambda *_: None)
    data['authelia']['smtp'] = {'address':'smtp.example.test:465', 'username':'smtp-user',
        'password_file':'/private/smtp-password', 'sender':'Connect <connect@example.test>'}
    subject = '00000000-0000-4000-8000-000000000001'
    monkeypatch.setattr(users, '_oidc_subject', lambda *_a, **kw: None if kw.get('missing_ok') else subject)
    native = []
    monkeypatch.setattr(users, '_human_admin', lambda _d, _m, payload, _r: native.append(payload) or {'applied':True})
    created = run('create', 'developer', email='developer@example.test', grants=['workbench:member'], apply=True)
    updated = run('access', 'developer', grants=['workbench:admin'], apply=True)
    assert created['applied'] and updated['applied'] and 'developer' in json.loads(db.read_text())['users']
    assert [item['operation'] for item in native] == ['human-set', 'human-set']
    assert store._document().get('humans', []) == [] and memory_access.read(str(projection))['users'] == {}


@pytest.mark.parametrize('operator', [False, True])
@pytest.mark.parametrize('disabled', [False, True])
def test_memory_backfill_uses_declared_operator_inspection_and_preserves_suspension(environment, monkeypatch, operator, disabled):
    run, database, _, _ = environment
    data = users.read_manifest('unused')
    issuer, subject = 'https://auth.example.test', 'synthetic-owner'
    principal = users._principal(issuer, subject)
    data['memory'] = {}
    data['gateway'] = {'oidc': {'issuer': issuer}, 'gateway': {
        'resources': [{'rule': {'id': 'workbench', 'access': 'browser'}}],
        'browser_administration': {'operators': [principal] if operator else []}}}
    monkeypatch.setattr(users, '_oidc_subject', lambda *a: subject)
    expected = 'operator-inspect' if operator else 'human-inspect'
    def inspect(data, manifest, request, runner):
        assert request == {'operation': expected, 'principal': principal}
        return {'operation': expected, 'found': True, 'human': {'id': principal, 'username': 'owner',
            'disabled': disabled, 'resources': ['workbench'], 'application_roles': {'workbench': 'admin'}}}
    monkeypatch.setattr(users, '_human_admin_read', inspect)
    writes = []
    monkeypatch.setattr(users, '_set_user_access', lambda *a: writes.append(a[5]))
    before = database.read_bytes()
    if disabled:
        with pytest.raises(UsageError, match='Account is disabled'):
            run('memory', 'owner', apply=True)
        assert writes == []
    else:
        assert run('memory', 'owner', apply=True)['applied'] is True
        assert writes == [{'workbench': 'admin'}]
    assert database.read_bytes() == before


def test_suspended_resume_memory_failure_happens_before_authelia_stop(environment, monkeypatch):
    run, database, state, _ = environment
    record = json.loads(database.read_text()); record["users"]["owner"]["disabled"] = True
    database.write_text(json.dumps(record))
    data = users.read_manifest("unused"); data["memory"] = {}
    data["gateway"] = {"oidc": {"issuer": "https://auth.example.test"},
                       "gateway": {"resources": [{"rule": {"id": "workbench", "access": "browser"}}]}}
    monkeypatch.setattr(users, "_oidc_subject", lambda *_args, **_kwargs: "subject")
    def timeout(*_args):
        assert state["active"]
        raise manage.ManageError("memory unavailable")
    monkeypatch.setattr(users, "_prepare_user_memory", timeout)
    with pytest.raises(manage.ManageError, match="memory unavailable"): run("access", "owner", grants=["workbench:member"], apply=True)
    assert state["active"] and not any(call[:2] == (manage._SYSTEMCTL, "stop") for call in state["calls"])


def test_factor_reset_is_explicit_native_and_partial_failures_restart(environment):
    run, db, state, _ = environment
    before = db.read_bytes()
    result = run("reset-mfa", "owner", apply=True)
    calls = [c for c in state["calls"] if c[1:3] == ("storage", "user")]
    assert len(calls) == 2
    assert calls[0][3:7] == ("webauthn", "delete", "owner", "--all")
    assert calls[1][3:6] == ("totp", "delete", "owner")
    assert db.read_bytes() == before and "handoff_file" not in result
    assert not result["existing_connect_sessions_revoked"]
    state["fail_factor"] = True
    with pytest.raises(manage.ManageError) as failure:
        run("reset-mfa", "owner", apply=True)
    assert failure.value.may_have_executed and state["active"]


def test_restart_failure_rolls_back_and_inactive_service_stays_inactive(environment):
    run, db, state, _ = environment
    before = db.read_bytes()
    state["fail_start"] = True
    with pytest.raises(manage.ManageError) as failure:
        run("create", email="dev@example.test", apply=True)
    assert failure.value.may_have_executed and db.read_bytes() == before and state["active"]
    assert not list((db.parent.parent / "handoffs").glob("*.txt"))
    state["active"] = False
    state["calls"].clear()
    with pytest.raises(UsageError, match="must be active"):
        run("create", email="dev@example.test", apply=True)
    assert not state["active"]
    assert not any(c[:2] == (manage._SYSTEMCTL, "start") for c in state["calls"])


def test_symlink_duplicate_email_and_invalid_operands_do_not_mutate(environment, tmp_path):
    run, db, state, _ = environment
    for op, name, options in (
        ("create", "dev", {"email": "owner@example.test"}),
        ("create", "../owner", {"email": "dev@example.test"}),
        ("create", "dev", {"email": "a@example.test\nsecond@example.test"}),
        ("reset-password", "missing", {}),
    ):
        with pytest.raises(UsageError):
            run(op, name, apply=True, **options)
    original = db.read_bytes()
    db.rename(db.with_suffix(".original"))
    db.symlink_to(db.with_suffix(".original"))
    with pytest.raises(manage.ManageError):
        run("reset-password", "owner", apply=True)
    assert db.read_bytes() == original and not state["calls"]


def test_simple_yaml_adoption_and_ambiguous_yaml_rejected():
    raw = f'''users:
  owner:
    displayname: 'An existing owner'
    password: "{_HASH}"
    email: owner@example.test
    groups:
      - owners
'''.encode()
    assert users._database(raw)["users"]["owner"] == {**record(), "displayname": "An existing owner"}
    for bad in (raw + b"users:\n", raw.replace(b"  owner:", b"  owner: &alias"),
                raw.replace(b"    groups:", b"    email: second@example.test\n    groups:"),
                b'{"users":{},"users":{}}', b'{"users":[]}'):
        with pytest.raises((UsageError, ValueError)):
            users._database(bad)


def notice(email, when, recipient=None):
    recipient = recipient or "{Existing owner " + email + "}"
    return (f"Date: {when.strftime('%Y-%m-%d %H:%M:%S %z')} UTC\nRecipient: {recipient}\nSubject: Confirm your identity\n"
            "A ONE-TIME CODE HAS BEEN GENERATED TO COMPLETE A REQUESTED ACTION\n"
            "----------------------------------------\n\nABCDEFGH\n\n----------------------------------------\n").encode()


def reset_notice(email, when, recipient=None, url="https://auth.example.test/reset-password/step2?token=a.b.c"):
    recipient = recipient or "{Existing owner " + email + "}"
    return (f"Date: {when.strftime('%Y-%m-%d %H:%M:%S %z')} UTC\nRecipient: {recipient}\nSubject: Reset your password\n"
            f"Use this link:\n{url}\nhttps://auth.example.test/revoke/reset-password?token=a.b.c\n").encode()


def test_code_is_recent_exact_recipient_and_never_returned(environment):
    run, _, state, private = environment
    now = datetime.now(timezone.utc)
    path = private / "notifications.txt"
    path.write_bytes(notice("owner@example.test", now))
    path.chmod(0o600)
    result = run("code", "owner", apply=True)
    assert Path(result["handoff_file"]).read_text().strip() == "ABCDEFGH"
    assert "ABCDEFGH" not in json.dumps(result) and not state["calls"]
    for email, when in (("other@example.test", now), ("owner@example.test", now - timedelta(minutes=6))):
        with pytest.raises(UsageError):
            users._notification(notice(email, when), "owner@example.test", now)


def test_code_accepts_one_authelia_brace_recipient_only():
    now = datetime.now(timezone.utc)
    assert users._notification(
        notice("owner@example.test", now, "{Existing owner owner@example.test}"),
        "owner@example.test",
        now,
    ) == "ABCDEFGH"

    assert users._notification(notice("owner@example.test", now, "<owner@example.test>"), "owner@example.test", now) == "ABCDEFGH"
    for recipient in (
        "{Existing owner other@example.test}",
        "{Existing owner other@example.test owner@example.test}",
        "<owner@example.test>, <other@example.test>",
        "{Existing owner <owner@example.test>}",
    ):
        with pytest.raises(UsageError):
            users._notification(notice("owner@example.test", now, recipient), "owner@example.test", now)


def test_code_exports_a_fresh_password_setup_link(environment):
    run, _, state, private = environment
    path = private / "notifications.txt"
    path.write_bytes(reset_notice("owner@example.test", datetime.now(timezone.utc)))
    path.chmod(0o600)
    result = run("code", "owner", apply=True)
    handoff = Path(result["handoff_file"]).read_text()
    assert result["handoff_kind"] == "password-setup"
    assert "Username: owner\nSetup URL: https://auth.example.test/reset-password/step2?token=a.b.c\n" == handoff
    assert not state["calls"]


def test_product_cli_forwards_users_operands_and_confirmation(monkeypatch, capsys):
    from anvil_serving import cli
    calls = []
    monkeypatch.setattr(users, "operate", lambda *args, **kwargs: calls.append((args, kwargs)) or {})
    assert cli.main(["connect", "users", "create", "dev", "--email", "dev@example.test", "--role", "admin", "--grant", "dash:member", "--grant", "pi:admin", "--confirm", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert calls == [((users.DEFAULT_MANIFEST, "create", "dev"), {
        "email": "dev@example.test", "role": "admin", "grants": ["dash:member", "pi:admin"], "output": None, "apply": True})]


def test_operator_group_projection_requires_current_native_authority_and_removes_stale_members(monkeypatch):
    active = "human:" + "a" * 64
    no_grant = "human:" + "b" * 64
    disabled = "human:" + "c" * 64
    deleting = "human:" + "d" * 64
    data = {
        "authelia": {"additional_oidc_clients": [{"groups_scope": True}]},
        "gateway": {"gateway": {"browser_administration": {
            "browser_resource": "dashboard", "operators": [active, no_grant, disabled, deleting],
        }}},
    }
    accounts = {
        "active": {"disabled": False},
        "no-grant": {"disabled": False, "groups": [users._OPERATOR_GROUP]},
        "disabled": {"disabled": True, "groups": [users._OPERATOR_GROUP]},
        "deleting": {"disabled": False, "groups": [users._OPERATOR_GROUP]},
        "nonoperator": {"disabled": False, "groups": ["members", users._OPERATOR_GROUP]},
    }
    records = {
        active: {"id": active, "username": "active", "generation": 2, "disabled": False,
                 "resources": ["dashboard"], "application_roles": {"dashboard": "member"}},
        no_grant: {"id": no_grant, "username": "no-grant", "generation": 2, "disabled": False,
                   "resources": [], "application_roles": {}},
        disabled: {"id": disabled, "username": "disabled", "generation": 2, "disabled": True,
                   "resources": ["dashboard"], "application_roles": {"dashboard": "admin"}},
        deleting: {"id": deleting, "username": "deleting", "generation": 2, "disabled": False,
                   "deletion_request": "pending", "resources": ["dashboard"], "application_roles": {"dashboard": "admin"}},
    }
    monkeypatch.setattr(users, "_human_admin_read", lambda _data, _manifest, payload, _runner: {
        "operation": "operator-inspect", "found": True, "human": records[payload["principal"]],
    })
    desired = users._operator_usernames(data, "manifest", accounts, None)
    assert desired == {"active"}
    updated, additions, removals = users._operator_group_changes(accounts, desired)
    assert (additions, removals) == (1, 4)
    assert users._OPERATOR_GROUP in updated["active"]["groups"]
    assert all(users._OPERATOR_GROUP not in updated[name]["groups"] for name in accounts if name != "active")
    without_administration = {"authelia": data["authelia"], "gateway": {"gateway": {}}}
    assert users._operator_usernames(without_administration, "manifest", accounts, None) == set()
    cleared, additions, removals = users._operator_group_changes(updated, set())
    assert (additions, removals) == (0, 1)
    assert all(users._OPERATOR_GROUP not in account["groups"] for account in cleared.values())


def test_operator_projection_recovery_stops_before_restore_and_verifies_restart(environment, monkeypatch):
    from anvil_serving.connect import user_backup
    _, db, state, _ = environment
    data = users.read_manifest("unused")
    principal = "human:" + "a" * 64
    data["authelia"]["additional_oidc_clients"] = [{"groups_scope": True}]
    data["gateway"] = {"gateway": {"browser_administration": {
        "browser_resource": "dashboard", "operators": [principal],
    }}}
    monkeypatch.setattr(users, "_human_admin_read", lambda *_args: {
        "operation": "operator-inspect", "found": True,
        "human": {"id": principal, "username": "owner", "generation": 1,
                  "disabled": False, "resources": ["dashboard"], "application_roles": {}},
    })
    monkeypatch.setattr(user_backup, "snapshot", lambda *_args, **_kwargs: {"file": "protected", "sha256": "a" * 64})
    before = db.read_bytes()
    state["fail_start"] = True
    with pytest.raises(manage.ManageError, match="rolled back"):
        users.sync_operators("/deployment.json", apply=True, runner=state["runner"], unit_root=state["unit_root"])
    assert db.read_bytes() == before
    assert state["active"]
    lifecycle = [call[1] for call in state["calls"] if call[:1] == (manage._SYSTEMCTL,) and call[1] in {"stop", "start"}]
    assert lifecycle == ["stop", "start", "stop", "start"]


def test_backup_retention_and_verified_restore_without_activation(environment, monkeypatch):
    from anvil_serving.connect import user_backup
    run, db, state, private = environment
    key = private / "storage-key"
    key.write_bytes(b"synthetic-backup-key")
    key.chmod(0o600)
    users.read_manifest("unused")["authelia"]["storage_encryption_key_file"] = str(key)
    database = private / "authelia.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE example (value TEXT)")
        connection.execute("INSERT INTO example VALUES ('synthetic-personal-data')")
    database.chmod(0o600)
    for _ in range(8):
        result = run("backup", None, apply=True)
    archive = Path(result["backup"]["file"])
    assert result["backup"]["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert len(list(archive.parent.glob("auth-*.zip"))) == 7
    members = user_backup.read_snapshot(archive)
    assert members["users.yml"] == db.read_bytes()
    assert members["storage-key"] == key.read_bytes()
    assert result["backup"]["classification"] == "restricted-authentication" and not result["backup"]["encrypted"]
    recovered = private / "recovery"
    checksum = result["backup"]["sha256"]
    preview = user_backup.restore(str(archive), str(recovered), sha256=checksum)
    assert not preview["applied"] and not recovered.exists()
    restored = user_backup.restore(str(archive), str(recovered), sha256=checksum, apply=True)
    assert restored["applied"] and not restored["activated"]
    with sqlite3.connect(recovered / "authelia.sqlite3") as connection:
        assert connection.execute("SELECT value FROM example").fetchone() == ("synthetic-personal-data",)
    with pytest.raises(UsageError):
        user_backup.restore(str(archive), str(recovered), sha256=checksum, apply=True)
    assert state["active"]

    # Even a matching archive name is not sufficient authority to prune it.
    foreign = archive.parent / "auth-20000101T000000000000Z-000000000000.zip"
    foreign.write_bytes(b"not our archive")
    foreign.chmod(0o600)
    assert run("backup", None, apply=True)["backup"]["unrecognized_archives_preserved"] == 1
    assert foreign.exists()
    # Recomputed member checksums cannot disguise an invalid SQLite database.
    with zipfile.ZipFile(archive) as source:
        contents = {name: source.read(name) for name in source.namelist()}
    contents["authelia.sqlite3"] = b"invalid database"
    record = json.loads(contents["record.json"])
    record["files"]["authelia.sqlite3"] = hashlib.sha256(contents["authelia.sqlite3"]).hexdigest()
    contents["record.json"] = json.dumps(record).encode()
    with zipfile.ZipFile(foreign, "w") as target:
        for name, raw in contents.items():
            target.writestr(name, raw)
    with pytest.raises(UsageError):
        user_backup.restore(str(foreign), str(private / "invalid-recovery"), sha256=hashlib.sha256(foreign.read_bytes()).hexdigest())
    assert not (private / "invalid-recovery").exists()
    with pytest.raises(UsageError):
        user_backup.restore(str(archive), str(private / "wrong-digest"), sha256="0" * 64, apply=True)
    assert not (private / "wrong-digest").exists()
    original = users._exclusive
    def interrupt_extract(*args, **kwargs):
        monkeypatch.setattr(users, "_exclusive", original)
        raise KeyboardInterrupt
    monkeypatch.setattr(users, "_exclusive", interrupt_extract)
    with pytest.raises(manage.ManageError) as failure:
        user_backup.restore(str(archive), str(private / "interrupted-recovery"), sha256=checksum, apply=True)
    assert failure.value.may_have_executed
    assert failure.value.recovery["destination"] == str(private / "interrupted-recovery")


def test_password_setup_accepts_near_deadline_with_full_request_timeout(monkeypatch):
    connect_timeouts, socket_timeouts = [], []

    class Response:
        status = 200

        def read(self, _size):
            return b""

    class Connection:
        def __init__(self, *_args, timeout, **_kwargs):
            connect_timeouts.append(timeout)
            self.sock = type("Socket", (), {"settimeout": socket_timeouts.append})()

        def connect(self):
            pass

        def request(self, *_args, **_kwargs):
            pass

        def getresponse(self):
            return Response()

        def close(self):
            pass

    moments = iter((0.0, 4.99))
    monkeypatch.setattr(users.http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(users.time, "monotonic", lambda: next(moments))
    users._start_password_setup({"listen": "127.0.0.1:19091", "host": "auth.example.test"}, "dev")
    assert connect_timeouts == [pytest.approx(0.01)] and socket_timeouts == [users._SETUP_TIMEOUT]


def test_password_setup_does_not_replay_an_ambiguous_post(monkeypatch):
    attempts, requests = [], []

    class Connection:
        def __init__(self, *_args, **_kwargs):
            attempts.append(self)
            self.sock = type("Socket", (), {"settimeout": lambda _self, _timeout: None})()

        def connect(self):
            pass

        def request(self, *args, **kwargs):
            requests.append((args, kwargs))
            raise OSError("synthetic ambiguous write")

        def close(self):
            pass

    monkeypatch.setattr(users.http.client, "HTTPConnection", Connection)
    with pytest.raises(manage.ManageError, match="password setup request failed"):
        users._start_password_setup({"listen": "127.0.0.1:19091", "host": "auth.example.test"}, "dev")
    assert len(attempts) == len(requests) == 1


def test_password_setup_refusal_timeout_is_bounded(monkeypatch):
    attempts, sleeps = [], []

    class Connection:
        def __init__(self, *_args, **_kwargs):
            attempts.append(self)

        def connect(self):
            raise ConnectionRefusedError

        def close(self):
            pass

    moments = iter((0.0, 0.0, 0.0, 6.0))
    monkeypatch.setattr(users.http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(users.time, "monotonic", lambda: next(moments))
    monkeypatch.setattr(users.time, "sleep", sleeps.append)
    with pytest.raises(manage.ManageError, match="password setup request failed"):
        users._start_password_setup({"listen": "127.0.0.1:19091", "host": "auth.example.test"}, "dev")
    assert len(attempts) == 1 and sleeps == [users._SETUP_RETRY_DELAY]


@pytest.mark.parametrize(("passkey_login", "passkey_uv_two_factors"), ((False, False), (True, False), (True, True)))
def test_real_authelia_password_setup_links_complete_in_a_fresh_session(
        environment, monkeypatch, capsys, passkey_login, passkey_uv_two_factors):
    """Opt-in real provider smoke, isolated files/loopback; no live systemd calls."""
    binary = os.environ.get("ANVIL_CONNECT_TEST_AUTHELIA")
    if not binary:
        pytest.skip("set ANVIL_CONNECT_TEST_AUTHELIA to the pinned executable")
    binary_path = Path(binary)
    lock = json.loads((Path(__file__).parents[2] / "anvil_serving/connect/components.lock.json").read_text())
    expected_digest = next(item["binary_sha256"] for item in lock["components"] if item["name"] == "authelia")
    assert hashlib.sha256(binary_path.read_bytes()).hexdigest() == expected_digest
    run, db, state, private = environment
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    data = users.read_manifest("unused")
    data["components"]["authelia"] = binary
    data["authelia"]["listen"] = f"127.0.0.1:{port}"
    data["authelia"]["webauthn"] = {
        "enable_passkey_login": passkey_login,
        "experimental_enable_passkey_uv_two_factors": passkey_uv_two_factors,
    }
    legacy = private.parent / "legacy-users.yml"
    legacy.write_bytes(db.read_bytes())
    legacy.chmod(0o600)
    data["authelia"]["users_file"] = str(legacy)
    monkeypatch.setattr(manage, "_component_lock", lambda: {"authelia": expected_digest})
    root = Path(data["config_root"])
    key = private / "storage-key"
    key.write_text("synthetic-storage-secret-for-isolated-test")
    key.chmod(0o600)
    data["authelia"]["storage_encryption_key_file"] = str(key)
    config = json.dumps({
        "server": {"address": f"tcp://127.0.0.1:{port}"},
        "authentication_backend": {"file": {"path": str(legacy)}},
        "access_control": {"default_policy": "deny", "rules": [{"domain": "auth.example.test", "policy": "one_factor"}]},
        "session": {"secret": "synthetic-session-secret-for-isolated-test", "cookies": [{
            "domain": "auth.example.test", "authelia_url": "https://auth.example.test",
            **({"remember_me": -1} if passkey_login else {}),
        }]},
        "identity_validation": {"reset_password": {"jwt_secret": "synthetic-reset-secret-for-isolated-test"}},
        "storage": {"encryption_key": "synthetic-storage-secret-for-isolated-test", "local": {"path": str(private / "authelia.sqlite3")}},
        "notifier": {"filesystem": {"filename": str(private / "notifications.txt")}},
        "webauthn": {"disable": False, "enable_passkey_login": passkey_login,
                      "experimental_enable_passkey_uv_two_factors": passkey_uv_two_factors,
                      "selection_criteria": {"discoverability": "required", "user_verification": "required"}},
    })
    monkeypatch.setattr(users, "_authelia", lambda _: config)
    (root / "authelia/configuration.yml").write_text(config)
    unit_root = private.parent / "units"
    source = f"[Service]\nExecStart={binary} --config {root}/authelia/configuration.yml\n".encode()
    (root / "systemd" / users._UNIT).write_bytes(source)
    (unit_root / users._UNIT).write_bytes(source)
    original_run = manage._run

    def provider_run(runner, argv, timeout, identity=None):
        if argv[0] == binary:
            return original_run(None, argv, timeout)
        return original_run(runner, argv, timeout, identity)

    monkeypatch.setattr(manage, "_run", provider_run)

    def running():
        process = subprocess.Popen([binary, "--config", str(root / "authelia/configuration.yml")],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            assert process.poll() is None, "isolated Authelia startup failed"
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=0.2):
                    return process
            except (OSError, urllib.error.URLError):
                time.sleep(0.05)
        process.terminate()
        process.wait(timeout=10)
        raise AssertionError("isolated Authelia did not become healthy")

    def starting():
        process = subprocess.Popen([binary, "--config", str(root / "authelia/configuration.yml")],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert process.poll() is None, "isolated Authelia startup failed"
        return process

    start_setup = users._start_password_setup

    def password_setup_url(auth, uid, gid, username, email):
        # Exercise the production helper immediately after startup. The other
        # provider checks intentionally wait for health before authenticating.
        process = starting()
        try:
            start_setup(auth, username)
            return users._setup_url(users._notification_file(auth, uid, gid), email, auth["host"], datetime.now(timezone.utc))
        finally:
            process.terminate()
            process.wait(timeout=10)

    monkeypatch.setattr(users, "_password_setup_url", password_setup_url)

    def authenticate(password):
        payload = json.dumps({"username": "dev", "password": password, "keepMeLoggedIn": False,
                              "targetURL": "https://auth.example.test/", "requestMethod": "GET"}).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{port}/api/firstfactor", data=payload,
                                         headers={"Content-Type": "application/json", "Host": "auth.example.test"})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code

    def check_passwords(allowed, denied=None):
        process = running()
        try:
            if allowed is not None:
                assert authenticate(allowed) == 200
            if denied:
                assert authenticate(denied) == 401
        finally:
            process.terminate()
            process.wait(timeout=10)

    def complete_setup(handoff, chosen_password):
        setup_url = handoff.split("Setup URL: ", 1)[1].splitlines()[0]
        parsed = urllib.parse.urlsplit(setup_url)
        path = parsed.path + "?" + parsed.query
        cookies = {}

        def call(method, path, body=None):
            headers = {"Host": "auth.example.test", "Origin": "https://auth.example.test", "X-Forwarded-Proto": "https"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            if cookies:
                headers["Cookie"] = "; ".join(name + "=" + value for name, value in cookies.items())
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            status, headers = response.status, response.getheaders()
            response.read()
            connection.close()
            for name, value in headers:
                if name.lower() == "set-cookie":
                    key, value = value.split(";", 1)[0].split("=", 1)
                    cookies[key] = value
            return status

        process = running()
        try:
            assert call("GET", path) == 200
            token = urllib.parse.parse_qs(parsed.query, strict_parsing=True)["token"][0]
            assert call("POST", "/api/reset-password/identity/finish", json.dumps({"token": token}).encode()) == 200
            assert call("POST", "/api/reset-password", json.dumps({"password": chosen_password}).encode()) == 200
            assert authenticate(chosen_password) == 200
        finally:
            process.terminate()
            process.wait(timeout=10)

    created = run("create", email="dev@example.test", apply=True)
    assert created["password_setup_required"]
    create_handoff = Path(created["handoff_file"]).read_text()
    assert "Password:" not in create_handoff and "Random Password:" not in create_handoff
    assert "Password:" not in json.dumps(created) and not capsys.readouterr().out
    first_password = "chosen-password-" + "A" * 30
    complete_setup(create_handoff, first_password)
    check_passwords(first_password)
    reset = run("reset-password", apply=True)
    assert reset["password_setup_required"]
    assert "Registered factors are preserved" in reset["impact"]
    assert ("registered qualifying passkey" in reset["impact"]) is passkey_uv_two_factors
    reset_handoff = Path(reset["handoff_file"]).read_text()
    assert "Password:" not in reset_handoff and "Random Password:" not in reset_handoff
    check_passwords(None, first_password)
    second_password = "chosen-password-" + "B" * 30
    complete_setup(reset_handoff, second_password)
    check_passwords(second_password, first_password)
    # Native generation without --force succeeds only when the factor is absent.
    # Keep the generated TOTP secret out of assertion diagnostics and logs.
    def generate_totp():
        completed = subprocess.run([binary, "storage", "user", "totp", "generate", "dev", "--config", str(root / "authelia/configuration.yml")],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        assert completed.returncode == 0
    generate_totp()
    run("reset-mfa", "dev", apply=True)
    generate_totp()
    run("reset-mfa", "dev", apply=True)
    # Repeating the reset with missing factors is idempotent.
    run("reset-mfa", "dev", apply=True)
    check_passwords(second_password)
    # Exercise suspension and explicit access restoration against the pinned
    # provider. Permanent deletion is a native-authorized worker lifecycle and
    # is covered with an isolated fake runner in test_user_delete.py.
    subject = "00000000-0000-4000-8000-000000000001"
    added = subprocess.run([binary, "storage", "user", "identifiers", "add", "dev", "--identifier", subject,
                            "--service", "openid", "--sector", "", "--config", str(root / "authelia/configuration.yml")],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    assert added.returncode == 0
    data["gateway"] = {"oidc": {"issuer": "https://auth.example.test"}, "gateway": {"resources": [
        {"rule": {"id": "pi", "access": "browser"}},
    ]}}
    requests = []
    monkeypatch.setattr(users, "_human_admin", lambda data, manifest, payload, runner: requests.append(payload) or {"applied": True})
    generate_totp()
    assert run("suspend", "dev", apply=True)["account_disabled"]
    check_passwords(None, second_password)
    retained = subprocess.run([binary, "storage", "user", "totp", "generate", "dev", "--config", str(root / "authelia/configuration.yml")],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    assert retained.returncode != 0
    run("access", "dev", grants=["pi:member"], apply=True)
    check_passwords(second_password)
    assert [request["operation"] for request in requests] == ["human-suspend", "human-set"]
    retained = subprocess.run([binary, "storage", "user", "totp", "generate", "dev", "--config", str(root / "authelia/configuration.yml")],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    assert retained.returncode != 0  # Restored access preserves the retained factor.
    with sqlite3.connect(f"file:{private / 'authelia.sqlite3'}?mode=ro", uri=True) as connection:
        user_purge._schema(connection)


def test_real_authelia_schema24_migrates_to_schema29_without_losing_authentication_data(tmp_path):
    """Opt-in migration proof using disposable state and the two pinned binaries."""
    current = os.environ.get("ANVIL_CONNECT_TEST_AUTHELIA")
    previous = os.environ.get("ANVIL_CONNECT_TEST_AUTHELIA_PREVIOUS")
    if not current or not previous:
        pytest.skip("set ANVIL_CONNECT_TEST_AUTHELIA and ANVIL_CONNECT_TEST_AUTHELIA_PREVIOUS")
    lock = json.loads((Path(__file__).parents[2] / "anvil_serving/connect/components.lock.json").read_text())
    current_digest = next(item["binary_sha256"] for item in lock["components"] if item["name"] == "authelia")
    assert hashlib.sha256(Path(current).read_bytes()).hexdigest() == current_digest
    assert hashlib.sha256(Path(previous).read_bytes()).hexdigest() == "d6ef74f039b89d0eb8873dd0e8219ea2016ee25c4ddb6695acd56ebb72b7c3f8"
    database, users_file, config_path = tmp_path / "authelia.sqlite3", tmp_path / "users.yml", tmp_path / "authelia.yml"
    users_file.write_text("users: {}\n")
    config_path.write_text(json.dumps({
        "server": {"address": "tcp://127.0.0.1:19091"},
        "authentication_backend": {"file": {"path": str(users_file)}},
        "access_control": {"default_policy": "deny", "rules": [{"domain": "auth.example.test", "policy": "one_factor"}]},
        "session": {"secret": "synthetic-session-secret-for-schema-migration", "cookies": [{"domain": "auth.example.test", "authelia_url": "https://auth.example.test"}]},
        "identity_validation": {"reset_password": {"jwt_secret": "synthetic-reset-secret-for-schema-migration"}},
        "storage": {"encryption_key": "synthetic-storage-secret-for-schema-migration", "local": {"path": str(database)}},
        "notifier": {"filesystem": {"filename": str(tmp_path / "notifications.txt")}},
    }))
    def migrate(binary: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [binary, "storage", "migrate", "up", "--config", str(config_path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
        )
    assert migrate(previous).returncode == 0
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO authentication_logs (successful, username) VALUES (?, ?)",
            (True, "preserved-user"),
        )
    assert migrate(current).returncode == 0
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        user_purge._schema(connection)
        assert connection.execute("SELECT username FROM authentication_logs").fetchone() == ("preserved-user",)

@pytest.mark.parametrize(
    ("operation", "username", "kwargs"),
    (
        ("create", "developer", {"email": "developer@example.test"}),
        ("access", "owner", {"grants": ["workbench:member"]}),
        ("suspend", "owner", {}),
        ("reset-password", "owner", {}),
        ("reset-mfa", "owner", {}),
        ("code", "owner", {}),
        ("backup", None, {}),
    ),
)
def test_pending_authelia_upgrade_blocks_confirmed_account_operations_before_actions(
        environment, operation, username, kwargs):
    run, database, state, private = environment
    users.read_manifest("unused")["gateway"] = {
        "gateway": {"resources": [{"rule": {"id": "workbench", "access": "browser"}}]},
    }
    root = private.parent / "rendered"
    marker = manage._authelia_upgrade_marker(root)
    marker.write_text("pending\n")
    before = database.read_bytes()

    with pytest.raises(manage.ManageError, match="Authelia migration recovery is pending"):
        run(operation, username, apply=True, **kwargs)

    assert database.read_bytes() == before
    assert state["calls"] == []

@pytest.mark.parametrize("failure", ["fence", "publication", "key"])
def test_governed_resume_reports_recovery_for_exact_failed_phase(environment, monkeypatch, failure):
    from anvil_serving.connect import user_memory, user_memory_key

    run, database, _, _ = environment
    stored = json.loads(database.read_text())
    stored["users"]["owner"]["disabled"] = True
    database.write_text(json.dumps(stored))
    data = users.read_manifest("unused")
    data["memory"] = {"policy": {}, "router": {}}
    data["gateway"] = {"oidc": {"issuer": "https://auth.example.test"},
                       "gateway": {"resources": [{"rule": {"id": "workbench", "access": "browser"}}]}}
    monkeypatch.setattr(users, "_oidc_subject", lambda *_args, **_kwargs: "subject")
    monkeypatch.setattr(users, "_prepare_user_memory", lambda *_: {"principal": "principal", "expected_revision": "7"})
    monkeypatch.setattr(users, "_human_set", lambda *_: {})
    def fail(*_args, **_kwargs):
        raise manage.ManageError("private error detail")
    monkeypatch.setattr(users, "_memory_identity_fence", fail if failure == "fence" else lambda *_: "fence")
    monkeypatch.setattr(user_memory, "publish_grant", fail if failure == "publication" else lambda *_a, **_k: {"ready": True})
    monkeypatch.setattr(user_memory_key, "provision", fail)
    with pytest.raises(manage.ManageError) as caught:
        run("access", "owner", grants=["workbench:member"], apply=True)
    assert caught.value.may_have_executed
    assert not json.loads(database.read_text())["users"]["owner"]["disabled"]
    assert "private error detail" not in str(caught.value) + str(caught.value.recovery)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    if failure == "key":
        assert "users memory-key" in str(caught.value)
        assert "Bank access is ready" in str(caught.value)
    else:
        assert "policy and receipts" in str(caught.value)
        assert "memory remains closed" not in str(caught.value)

def test_governed_resume_unit_preflight_after_quarantine_reports_partial(environment, monkeypatch):
    run, database, state, _ = environment
    stored = json.loads(database.read_text())
    stored["users"]["owner"]["disabled"] = True
    database.write_text(json.dumps(stored))
    data = users.read_manifest("unused")
    data["memory"] = {"policy": {}}
    data["gateway"] = {"oidc": {"issuer": "https://auth.example.test"},
                       "gateway": {"resources": [{"rule": {"id": "workbench", "access": "browser"}}]}}
    events = []
    monkeypatch.setattr(users, "_oidc_subject", lambda *_args, **_kwargs: "subject")
    monkeypatch.setattr(users, "_prepare_user_memory", lambda *_: events.append("quarantine") or {"principal": "principal"})
    def fail(*_args, **_kwargs):
        raise manage.ManageError("private unit failure")
    monkeypatch.setattr(manage, "_verify_unit", fail)
    with pytest.raises(manage.ManageError) as caught:
        run("access", "owner", grants=["workbench:member"], apply=True)
    assert events == ["quarantine"] and caught.value.may_have_executed
    assert "policy and receipts" in str(caught.value) and "private unit failure" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert state["active"] and json.loads(database.read_text())["users"]["owner"]["disabled"]

@pytest.mark.parametrize("failure_phase", ["unit_state", "users_read", "backup"])
def test_inactive_governed_resume_after_quarantine_reports_partial(environment, monkeypatch, failure_phase):
    from anvil_serving.connect import user_backup

    run, database, state, private = environment
    stored = json.loads(database.read_text())
    stored["users"]["owner"]["disabled"] = True
    database.write_text(json.dumps(stored))
    before = database.read_bytes()
    state["active"] = False
    data = users.read_manifest("unused")
    data["memory"] = {"policy": {}}
    data["gateway"] = {"oidc": {"issuer": "https://auth.example.test"},
                       "gateway": {"resources": [{"rule": {"id": "workbench", "access": "browser"}}]}}
    marker = private / "quarantined"
    original_state = manage._unit_state
    state_calls = []
    monkeypatch.setattr(users, "_oidc_subject", lambda *_args, **_kwargs: "subject")
    def fail(*_args, **_kwargs):
        raise manage.ManageError("private failure detail")
    def prepare(*_args):
        marker.write_text("quarantined")
        if failure_phase == "users_read":
            monkeypatch.setattr(users, "_read_users", fail)
        if failure_phase == "backup":
            monkeypatch.setattr(user_backup, "snapshot", fail)
        return {"principal": "principal", "expected_revision": "7"}
    def unit_state(*args):
        state_calls.append(True)
        if failure_phase == "unit_state" and len(state_calls) == 2:
            fail()
        return original_state(*args)
    monkeypatch.setattr(users, "_prepare_user_memory", prepare)
    monkeypatch.setattr(manage, "_unit_state", unit_state)
    with pytest.raises(manage.ManageError) as caught:
        run("access", "owner", grants=["workbench:member"], apply=True)
    assert marker.read_text() == "quarantined"
    assert caught.value.may_have_executed and "policy and receipts" in str(caught.value)
    assert "private failure detail" not in str(caught.value) + str(caught.value.recovery)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert not state["active"] and database.read_bytes() == before
    assert not any(call[:2] == (manage._SYSTEMCTL, "stop") for call in state["calls"])

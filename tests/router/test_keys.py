from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import sqlite3
import sys
import threading
import time

import pytest

from anvil_serving.router import keys
from anvil_serving.router.keys import KeyStore, KeyStoreError, dispatch
from tests.router.key_fixtures import tmp_path as tmp_path


def _store(tmp_path):
    return KeyStore.initialize(tmp_path / "keys.sqlite3")


def _key(store, **kwargs):
    return store.create("phone", ["LLM.Primary"], ["/v1/chat/completions"], **kwargs)


def test_authentication_is_digest_only_revocable_and_closed(tmp_path):
    store = _store(tmp_path)
    metadata, secret = _key(store)
    assert secret not in repr(store.list_keys())
    assert secret.encode() not in (tmp_path / "keys.sqlite3").read_bytes()
    principal = store.authenticate(secret)
    assert principal and principal.key_id == metadata["key_id"]
    assert principal.allows_model("llm.primary")
    assert principal.allows_model("LLM.Primary", normalize=False)
    assert not principal.allows_model("llm.primary", normalize=False)
    assert principal.allows_path("GET", "/v1/models")
    assert not principal.allows_path("POST", "/v1/audio/speech")
    assert store.authenticate("wrong" * 20) is None
    assert store.revoke(metadata["key_id"])
    assert store.authenticate(secret) is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX ownership and symlink contract")
def test_store_refuses_unsafe_permissions_and_symlinks(tmp_path):
    unsafe = tmp_path / "unsafe"
    unsafe.mkdir(mode=0o700)
    unsafe.chmod(0o755)
    with pytest.raises(KeyStoreError, match="owner-only"):
        KeyStore.initialize(unsafe / "keys.sqlite3")
    safe = tmp_path / "safe"
    safe.mkdir(mode=0o700)
    target = safe / "target.sqlite3"
    target.write_bytes(b"not a database")
    target.chmod(0o600)
    link = safe / "keys.sqlite3"
    link.symlink_to(target)
    with pytest.raises(KeyStoreError, match="unsafe"):
        KeyStore(link)


def test_store_path_is_absolute_and_model_grants_are_closed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = KeyStore.initialize("relative.sqlite3")
    assert store.path.is_absolute()
    with pytest.raises(KeyStoreError):
        store.create("phone", ["llm.*"], ["/v1/chat/completions"])
    with pytest.raises(KeyStoreError):
        store.create("phone", ["llm\nprimary"], ["/v1/chat/completions"])


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows ACL contract")
def test_windows_protected_fixture_allows_database_and_secret_output():
    from tests.bootstrap_windows_fixtures import windows_fixture_tree

    with windows_fixture_tree() as tree:
        store = KeyStore.initialize(tree.root / "keys.sqlite3")
        _key(store)
        output = tree.root / "device.key"
        keys._write_secret(str(output), "ask_test")
        assert output.read_text(encoding="utf-8") == "ask_test\n"


def test_rate_limit_is_atomic_and_persists(tmp_path):
    store = _store(tmp_path)
    metadata, _ = _key(store, rpm=2)
    with ThreadPoolExecutor(max_workers=8) as workers:
        answers = list(workers.map(lambda _: store.admit(metadata["key_id"]), range(8)))
    assert answers.count(0) == 2
    assert all(answer >= 1 for answer in answers if answer)
    assert KeyStore(tmp_path / "keys.sqlite3").admit(metadata["key_id"]) >= 1


def test_authentication_waits_for_a_short_audit_lock(tmp_path):
    store = _store(tmp_path)
    metadata, secret = _key(store)
    lock = sqlite3.connect(store.path, isolation_level=None)
    lock.execute("BEGIN EXCLUSIVE")
    started = threading.Event()

    def authenticate():
        started.set()
        principal = store.authenticate(secret)
        assert principal.key_id == metadata["key_id"]
        return store.admit(principal.key_id)

    with ThreadPoolExecutor(max_workers=1) as workers:
        future = workers.submit(authenticate)
        try:
            assert started.wait(2)
            # A normal audit can outlast the former 100 ms busy timeout.
            time.sleep(0.25)
            assert not future.done()
        finally:
            lock.execute("ROLLBACK")
            lock.close()
        assert future.result(timeout=2) == 0


def test_audit_is_bounded_and_supports_legacy_and_unknown_principals(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(keys, "_MAX_AUDIT", 5)
    for number in range(7):
        store.record("_legacy", "req_%d" % number, "POST", "/v1/chat/completions", 200, 1)
    with store._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 5
    rows = store.usage("_legacy", 2)
    assert [row["request_id"] for row in rows] == ["req_6", "req_5"]
    store.record(None, None, "ATTACKER\nMETHOD", "/secret?token=bad", 401, 0)
    assert store.usage(None, 1)[0]["key_id"] is None
    assert store.usage(None, 1)[0]["path"] == "[other]"


def test_cli_writes_secret_only_to_exclusive_output(tmp_path, capsys):
    config = tmp_path / "router.toml"
    database = tmp_path / "keys.sqlite3"
    config.write_text("[server]\nauth_env = 'TEST_ROUTER_TOKEN'\napi_keys_path = %s\n" % json.dumps(str(database)), encoding="utf-8")
    assert dispatch(["init", "--config", str(config)]) == 0
    output = tmp_path / "device.json"
    assert dispatch(["create", "--config", str(config), "--name", "phone", "--model", "llm.primary", "--path", "/v1/chat/completions", "--out", str(output)]) == 0
    public = capsys.readouterr().out
    delivered = output.read_text().strip()
    assert delivered not in public
    if os.name != "nt":
        assert output.stat().st_mode & 0o077 == 0
    assert dispatch(["create", "--config", str(config), "--name", "phone", "--model", "llm.primary", "--path", "/v1/chat/completions", "--out", str(output)]) == 2


@pytest.mark.skipif(os.name == "nt", reason="POSIX open-file replacement semantics")
def test_failed_secret_write_never_removes_a_replaced_output(tmp_path, monkeypatch):
    output = tmp_path / "device.key"

    class ReplacingWriter:
        def __enter__(self):
            return self

        def write(self, _value):
            output.unlink()
            output.write_text("competing\n", encoding="utf-8")
            raise OSError("write failed")

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(keys.os, "fdopen", lambda *_args, **_kwargs: ReplacingWriter())
    with pytest.raises(OSError):
        keys._write_secret(str(output), "secret")
    assert output.read_text(encoding="utf-8") == "competing\n"


def test_cli_unknown_revocation_fails_but_known_revocation_is_idempotent(tmp_path, capsys):
    config = tmp_path / "router.toml"
    config.write_text("[server]\nauth_env='TEST_MASTER'\napi_keys_path=%s\n" % json.dumps(str(tmp_path / "keys.sqlite3")))
    store = _store(tmp_path)
    meta, _ = _key(store)
    assert dispatch(["revoke", "--config", str(config), "--key-id", "key_missing"]) == 2
    for _ in range(2):
        assert dispatch(["revoke", "--config", str(config), "--key-id", meta["key_id"]]) == 0


def test_model_grant_is_additive_routable_and_compare_and_swap(tmp_path):
    store = _store(tmp_path)
    meta, secret = store.create("phone", ["llm.secondary"], ["/v1/chat/completions"], rpm=30, expires_days=7)
    routable = frozenset({"llm.primary", "llm.secondary"})
    request = (meta["key_id"], ["llm.primary"], ["llm.secondary"], routable)
    stale = store.authenticate(secret, snapshot=True)

    preview = store.grant_models(*request, dry_run=True)
    assert preview["models_after"] == ["llm.secondary", "llm.primary"]
    assert preview["policy_digest_before"] != preview["policy_digest_after"]
    assert store.authenticate(secret).models == ("llm.secondary",)

    assert store.grant_models(*request) == {**preview, "dry_run": False}
    after = store.list_keys()[0]
    assert after == {**meta, "models": ["llm.secondary", "llm.primary"]}
    # A request admitted on the old policy is refused once instead of running on a changed grant.
    with pytest.raises(KeyStoreError, match="admission_policy_changed"):
        store.admit(stale, "/v1/chat/completions", "llm.secondary")
    store.admit(store.authenticate(secret, snapshot=True), "/v1/chat/completions", "llm.primary")

    current = ["llm.secondary", "llm.primary"]
    for models, expected, names in (
        (["vision.ocr"], ["llm.secondary"], {"vision.ocr"}),   # stale expected list
        (["llm.primary"], current, {"llm.primary"}),           # already granted
        (["llm.unknown"], current, {"llm.primary"}),           # not routable in this config
        (["llm.*"], current, {"llm.*"}),                       # wildcards stay rejected
        ([], current, set()),                                  # nothing to add
    ):
        with pytest.raises(KeyStoreError):
            store.grant_models(meta["key_id"], models, expected, frozenset(names))
    assert store.list_keys()[0] == after

    assert store.revoke(meta["key_id"])
    with pytest.raises(KeyStoreError, match="unavailable"):
        store.grant_models(meta["key_id"], ["vision.ocr"], current, frozenset({"vision.ocr"}))


def test_routable_models_include_realtime_route_ids(tmp_path):
    # `router keys grant` checks names against this set, so a configured
    # realtime route must be grantable alongside chat, purpose and audio names.
    config = tmp_path / "router.toml"
    config.write_text(
        '[server]\nauth_env = "TEST_MASTER"\n\n[router]\nmodel_routes = { "llm.primary" = "chat" }\n\n'
        '[[router.tiers]]\nid = "chat"\nbase_url = "http://127.0.0.1:30000/v1"\nmodel = "chat"\n'
        'dialect = "openai"\ncontext_limit = 4096\nprivacy = "local"\ntool_support = true\n'
        'auth_env = "ANVIL_CHAT_KEY"\n\n'
        '[[router.realtime_routes]]\nid = "voice-proxy"\nbase_url = "http://127.0.0.1:8765/v1"\n'
        'auth_env = "ANVIL_VOICE_PROXY_TOKEN"\n', encoding="utf-8")
    assert {"llm.primary", "voice-proxy"} <= keys._routable_models(str(config))


def test_model_grant_refuses_connect_owned_and_expired_keys(tmp_path, monkeypatch):
    from anvil_serving.router import connect_keys
    store = _store(tmp_path)
    connect_keys.migrate(store)
    store.owner_check = lambda *_: True
    owner = ("human:" + "a" * 64, "1", "f" * 64)
    models, paths = store._grants(["llm.secondary", "llm.primary"], ["/v1/chat/completions"])
    with store._write() as connection:
        connection.execute("INSERT INTO connect_accounts VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            *owner, 1, "approved", json.dumps(models), json.dumps(paths), 60, 90, int(time.time()), owner[0]))
    owned, secret = store.create("owned", ["llm.secondary"], ["/v1/chat/completions"], expires_days=7, owner=(*owner, 1))
    assert store.authenticate(secret).owner is not None
    # A Connect-owned key takes its grants from its approved account, even one that allows the name.
    with pytest.raises(KeyStoreError, match="ordinary credential key is unavailable"):
        store.grant_models(owned["key_id"], ["llm.primary"], ["llm.secondary"], frozenset({"llm.primary"}))

    plain, _ = store.create("plain", ["llm.secondary"], ["/v1/chat/completions"], expires_days=1)
    monkeypatch.setattr(keys.time, "time", lambda: plain["expires_at"] + 1.0)
    with pytest.raises(KeyStoreError, match="ordinary credential key is unavailable"):
        store.grant_models(plain["key_id"], ["llm.primary"], ["llm.secondary"], frozenset({"llm.primary"}))
    assert {row["key_id"]: row["models"] for row in store.list_keys()} == {
        owned["key_id"]: ["llm.secondary"], plain["key_id"]: ["llm.secondary"]}


def test_cli_grant_checks_the_selected_config_and_prints_both_digests(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from anvil_serving.router import config as router_config
    config = tmp_path / "router.toml"
    config.write_text("[server]\nauth_env='TEST_MASTER'\napi_keys_path=%s\n" % json.dumps(str(tmp_path / "keys.sqlite3")))
    monkeypatch.setattr(router_config, "load", lambda path: SimpleNamespace(
        model_routes={"llm.primary": "tier", "llm.secondary": "other"},
        purpose_models=(SimpleNamespace(model="embed-small"),), audio_routes=(SimpleNamespace(id="stt-main"),),
        realtime_routes=(SimpleNamespace(id="voice-proxy"),)))
    meta, _ = _store(tmp_path).create("phone", ["llm.secondary"], ["/v1/chat/completions"])
    base = ["grant", "--config", str(config), "--key-id", meta["key_id"], "--expected-model", "llm.secondary"]
    assert dispatch([*base, "--model", "llm.missing"]) == 2
    assert dispatch([*base, "--model", "llm.primary", "--model", "embed-small", "--model", "stt-main",
                     "--model", "voice-proxy", "--dry-run"]) == 0
    assert dispatch([*base, "--model", "llm.primary"]) == 0
    preview, applied = (json.loads(line) for line in capsys.readouterr().out.splitlines())
    assert preview["dry_run"] and preview["models_after"] == [
        "llm.secondary", "llm.primary", "embed-small", "stt-main", "voice-proxy"]
    assert applied["models_after"] == ["llm.secondary", "llm.primary"] and len(applied["policy_digest_after"]) == 64
    assert dispatch([*base, "--model", "stt-main"]) == 2  # the expected list is now stale


def test_chat_alias_uniqueness_is_case_insensitive_while_exact_routes_preserve_case(tmp_path):
    import hashlib
    import sqlite3

    store = _store(tmp_path)
    # Write paths reject case-variant duplicates on chat/memory keys.
    with pytest.raises(KeyStoreError, match="unique"):
        store.create("dup", ["LLM.Primary", "llm.primary"], ["/v1/chat/completions"])
    meta, _ = store.create("phone", ["LLM.Primary"], ["/v1/chat/completions"])
    with pytest.raises(KeyStoreError, match="unique"):
        store.grant_models(meta["key_id"], ["llm.primary"], ["LLM.Primary"], frozenset({"llm.primary"}))
    with pytest.raises(KeyStoreError, match="unique"):
        store.grant_models(
            meta["key_id"],
            ["Vision.OCR", "vision.ocr"],
            ["LLM.Primary"],
            frozenset({"Vision.OCR", "vision.ocr"}),
        )

    # Pre-saved legacy rows holding case-variant chat aliases remain readable on
    # authenticate() and list_keys(), and can still receive unrelated grants.
    legacy_secret = "ask_" + "L" * 43
    legacy_hash = hashlib.sha256(legacy_secret.encode("ascii")).digest()
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "INSERT INTO keys VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
            (
                "key_legacycase0001",
                "legacy-phone",
                legacy_hash,
                json.dumps(["LLM.Primary", "llm.primary"]),
                json.dumps(["/v1/models", "/v1/chat/completions"]),
                60,
                int(time.time()),
            ),
        )
        conn.commit()
    principal = store.authenticate(legacy_secret)
    assert principal is not None and principal.models == ("LLM.Primary", "llm.primary")
    listed = {row["key_id"]: row["models"] for row in store.list_keys()}
    assert listed["key_legacycase0001"] == ["LLM.Primary", "llm.primary"]
    with pytest.raises(KeyStoreError, match="unique"):
        store.grant_models(
            "key_legacycase0001",
            ["LLM.PRIMARY"],
            ["LLM.Primary", "llm.primary"],
            frozenset({"LLM.PRIMARY"}),
        )
    widened = store.grant_models(
        "key_legacycase0001",
        ["vision.ocr"],
        ["LLM.Primary", "llm.primary"],
        frozenset({"vision.ocr"}),
    )
    assert widened["models_after"] == ["LLM.Primary", "llm.primary", "vision.ocr"]

    # Non-chat exact-case route paths still allow distinct case spellings.
    for path in ("/v1/realtime", "/v1/audio/transcriptions", "/v1/embeddings"):
        models, _ = keys.KeyStore._grants(["voice", "Voice"], [path], strict_case=True)
        assert models == ("voice", "Voice")
    rt_meta, _ = store.create("rt", ["voice"], ["/v1/realtime"])
    granted = store.grant_models(rt_meta["key_id"], ["Voice"], ["voice"], frozenset({"Voice"}))
    assert granted["models_after"] == ["voice", "Voice"]


def test_workflow_binding_tracks_current_connect_snapshot_and_revocation(tmp_path):
    import re
    import secrets
    from dataclasses import replace
    from anvil_serving.router.connect_keys import ConnectKeys, provision_memory_key

    store = _store(tmp_path)
    ConnectKeys(store, ["memory.user"])
    actor = ("human:" + "a" * 64, "1", "e" * 64)
    store.owner_check = lambda *value: value == actor
    secret = "ask_" + secrets.token_urlsafe(32)
    key = provision_memory_key(store, actor, secret=secret, apply=True)
    principal = store.authenticate(secret, snapshot=True)
    binding = store.workflow_binding(principal)
    assert re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", binding)
    assert binding.startswith(key["key_id"] + ".") and secret not in binding
    assert store.workflow_author(binding) == principal
    store.owner_check = lambda *_: pytest.fail("local workflow lookup must not invoke native account checks")
    assert store.workflow_author(binding).memory_owner_recheck is None
    store.owner_check = lambda *value: value == actor
    assert store.workflow_binding(replace(principal, caller_snapshot=None)) == binding
    with pytest.raises(KeyStoreError):
        store.workflow_binding(replace(principal, models=("memory.other",)))
    with pytest.raises(KeyStoreError):
        store.workflow_author(binding + "x")
    # A change to the approved account invalidates the full frozen snapshot,
    # even if the key's own model/path grants remain unchanged.
    with store._write() as db:
        db.execute("UPDATE connect_accounts SET rpm=rpm+1 WHERE owner=?", (actor[0],))
    with pytest.raises(KeyStoreError):
        store.workflow_author(binding)
    with pytest.raises(KeyStoreError):
        store.workflow_binding(principal)
    fresh = store.authenticate(secret, snapshot=True)
    new_binding = store.workflow_binding(fresh)
    assert new_binding != binding
    assert store.workflow_author(new_binding) == fresh
    assert store.revoke(key["key_id"])
    with pytest.raises(KeyStoreError):
        store.workflow_author(new_binding)


def test_workflow_binding_rejects_unowned_and_non_memory_credentials(tmp_path):
    import secrets
    from anvil_serving.router.connect_keys import ConnectKeys, provision_memory_key

    store = _store(tmp_path)
    ConnectKeys(store, ["memory.user"])
    actor = ("human:" + "b" * 64, "1", "d" * 64)
    store.owner_check = lambda *value: value == actor
    metadata, secret = _key(store)
    with pytest.raises(KeyStoreError):
        store.workflow_binding(store.authenticate(secret, snapshot=True))
    memory_secret = "ask_" + secrets.token_urlsafe(32)
    memory_key = provision_memory_key(store, actor, secret=memory_secret, apply=True)
    valid = store.authenticate(memory_secret, snapshot=True)
    with store._write() as db:
        db.execute("UPDATE keys SET paths=? WHERE key_id=?", (json.dumps(["/v1/memory"]), memory_key["key_id"]))
    with pytest.raises(KeyStoreError):
        store.workflow_binding(valid)
    with pytest.raises(KeyStoreError):
        store.workflow_binding(store.authenticate(memory_secret, snapshot=True))
    assert metadata["key_id"] != memory_key["key_id"]

from datetime import datetime, timezone
import os
from types import SimpleNamespace

import pytest

from anvil_serving.memory import bot, store as module
from anvil_serving.memory.policy import Principal
from anvil_serving.memory.receipts import ReceiptStore
from anvil_serving.memory.store import PolicyStore, StoreError


@pytest.fixture
def setup(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("protected policy store requires POSIX")
    tmp_path = tmp_path.resolve()
    monkeypatch.setattr(module, "_OWNER_UID", os.geteuid())
    monkeypatch.setattr(PolicyStore, "_root", lambda self: None)
    state, witness, receipts = (tmp_path / name for name in ("state", "witness", "receipts"))
    for path in (state, witness):
        path.mkdir(mode=0o750)
        path.chmod(0o750)
    receipts.mkdir(mode=0o700)
    store = PolicyStore(state, witness, reader_gid=state.stat().st_gid, receipts=ReceiptStore(receipts, initialize=True))
    store.initialize("owner")
    key = tmp_path / "key"
    key.write_text("synthetic")
    profile = {"kind": "bot", "principal": "bot:one", "bank": "notes", "device_id": "100.64.0.10",
               "program": str(tmp_path / "program"), "key_file": str(key), "operations": ["recall", "retain"]}
    state = SimpleNamespace(active=False, ready=False, fail=False)
    def inspect(bank, verifier, _store):
        assert bank == "notes" and verifier == b"verifier"
        return ({"key_id": "key_ts_" + "0" * 16}, "container", "/key", b"a" * 32, False, state.active), SimpleNamespace(login="login@example.test", capability="example.test/bot")
    def owner(_program, _binding, action):
        assert action == "preview"
        return state.ready
    def process(*_args, **_kwargs):
        state.ready = state.active = True
        if state.fail:
            raise OSError("interrupted")
        return {"status": "grant_present"}
    monkeypatch.setattr(bot, "_protected", lambda *_args, **_kwargs: "a" * 64)
    monkeypatch.setattr(bot, "_prepared_verifier", lambda _: b"verifier")
    monkeypatch.setattr(bot.bot_enrollment, "inspect_governed", inspect)
    monkeypatch.setattr(bot.bot_enrollment, "_owner", owner)
    monkeypatch.setattr(bot.bot_enrollment, "_process", process)
    return profile, store, Principal("owner", "management", True), state


def test_interrupted_activation_resumes_and_revocation_never_revives(setup):
    profile, store, owner, state = setup
    now = datetime.now(timezone.utc)
    plan = bot.prepare(profile, store, owner, now)
    assert "login@example.test" not in str(plan)
    state.fail = True
    with pytest.raises(OSError):
        bot.activate(profile, plan, store, owner, now, plan["revision"])
    assert not store.snapshot().banks
    state.fail = False
    with pytest.raises(StoreError, match="protections changed"):
        bot.activate(profile, plan, store, owner, now, plan["revision"])
    plan = bot.prepare(profile, store, owner, now)
    bot.activate(profile, plan, store, owner, now, plan["revision"])
    assert len(store.snapshot().banks) == len(store.snapshot().bot_bindings) == len(store.snapshot().grants) == 1
    repeated = bot.prepare(profile, store, owner, now)
    bot.activate(profile, repeated, store, owner, now, repeated["revision"])
    receipt, scope = store.preview(owner, "revoke", plan["grant_id"], expected_revision=store.snapshot().revision,
                                   expires_at=int(now.timestamp()) + 300)
    store.apply(owner, "revoke", plan["grant_id"], receipt=receipt, scope=scope, now=now)
    with pytest.raises(StoreError):
        bot.prepare(profile, store, owner, now)


def test_changed_device_or_stale_revision_refuses_before_key_activation(setup):
    profile, store, owner, state = setup
    now = datetime.now(timezone.utc)
    plan = bot.prepare(profile, store, owner, now)
    with pytest.raises(StoreError, match="stale"):
        bot.activate({**profile, "device_id": "100.64.0.11"}, plan, store, owner, now, plan["revision"])
    with pytest.raises(StoreError, match="stale"):
        bot.activate(profile, plan, store, owner, now, "100")
    assert not state.active


def test_inconsistent_governed_origins_are_held_before_provisioning(monkeypatch):
    import hashlib
    adapter = bot.bot_enrollment
    raw = b"config"
    initial = ({"key_id": "key"}, "worker", "/path", hashlib.sha256(raw).digest(), False, False)
    monkeypatch.setattr(adapter, "_inspect", lambda *_: initial)
    monkeypatch.setattr(adapter.router_manage, "_restart_custody", lambda *_: {"container_id": "worker"})
    monkeypatch.setattr(adapter.router_manage, "_mounted_router_boot_config", lambda *_, **kw: raw)
    monkeypatch.setattr(adapter, "verify_policy_mounts", lambda *_: None)
    routes = [SimpleNamespace(backend="hindsight", alias="memory." + name, auth_env=name, base_url="https://example.test")
              for name in ("one", "two")]
    router = SimpleNamespace(memory_policy=object(), memory_routes=routes)
    monkeypatch.setattr(adapter, "_parse_snapshot", lambda *_, **kw: (router, None))
    with pytest.raises(ValueError, match="precondition"):
        adapter.inspect_governed("one", b"", None)


def test_internal_publish_receipt_starts_after_slow_bank_provisioning(setup, monkeypatch):
    profile, store, owner, state = setup
    now = datetime.now(timezone.utc)
    plan = bot.prepare(profile, store, owner, now)
    monkeypatch.setattr(store.receipts, "clock", lambda: now.timestamp() + (360 if state.ready else 0))
    bot.activate(profile, plan, store, owner, now, plan["revision"])
    assert len(store.snapshot().bot_bindings) == 1

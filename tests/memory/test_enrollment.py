"""Owner confirmations exercise protected state and scoped grant checks."""
import json
from types import SimpleNamespace

import pytest

from .test_human import PROFILE, MANAGER, enrollment as enrollment, personal_memory as personal_memory

from anvil_serving.memory import bot, owner
from anvil_serving.memory.policy import Bank
from anvil_serving.memory.receipts import ReceiptError
from anvil_serving.memory.store import StoreError
from tests.connect.test_user_memory import connect_native
from .test_owner import environment as environment, SUBJECT
from tests.router.key_fixtures import tmp_path as tmp_path


@pytest.fixture
def staged(environment, tmp_path, monkeypatch):
    store, change, config = environment
    key = tmp_path / "prepared"
    key.touch(mode=0o600)
    profile = {"kind": "bot", "principal": "bot:scribe", "bank": "scribe", "device_id": "100.64.0.10",
               "operations": ["recall"], "program": "/opt/owner.py", "key_file": str(key)}
    config._private_file = lambda _: json.dumps({"schema": "anvil-memory-enrollment/v1", "profiles": [profile]}).encode()
    state = {"banks": 0, "key": False, "interrupt": False}
    monkeypatch.setattr(bot, "_protected", lambda *a, **kw: "a" * 64)
    monkeypatch.setattr(bot, "_prepared_verifier", lambda _: bytes(32))
    rule = SimpleNamespace(login="member@example.test", capability="example.test/read")
    def inspect(*_):
        return ({"key_id": "key"}, "container", "path", state.get("router", bytes(32)), False, state["key"]), rule
    def provision(*_, **kwargs):
        if kwargs.get('on_verified'):
            kwargs['on_verified']()
        if not state["banks"]:
            state["banks"] += 1
        if state["interrupt"]:
            raise TimeoutError("private failure")
        state["key"] = True
        return {"status": "grant_present"}
    monkeypatch.setattr(bot.bot_enrollment, "inspect_governed", inspect)
    monkeypatch.setattr(bot.bot_enrollment, "_owner", lambda *_: bool(state["banks"]))
    monkeypatch.setattr(bot.bot_enrollment, "_process", provision)
    return store, change, profile, state


def preview():
    return owner.run("bank create", principal="bot:scribe")


def apply(plan):
    return owner.run("bank create", confirm=True, receipt=plan["receipt"])


def test_interruption_then_fresh_confirmation_and_readback(staged):
    store, _, profile, state = staged
    plan = preview()
    assert plan["potential_readers"] == ["bot:scribe"] and plan["required_protection"] == "sensitive-data:BLOCK"
    assert not state["banks"] and not store.snapshot().bot_bindings
    assert all(value not in str(plan) for value in [profile["program"], profile["key_file"], "member@example.test"])
    state["interrupt"] = True
    with pytest.raises(StoreError, match="uncertain"):
        apply(plan)
    assert not store.snapshot().bot_bindings and not state["key"] and state["banks"] == 1
    assert owner.run("bank show", receipt=plan["receipt"])["receipt"]["status"] == "unknown"
    with pytest.raises(ReceiptError):
        apply(plan)
    state["interrupt"] = False
    fresh = preview()
    result = apply(fresh)
    assert result["policy_verified"] and not result["client_verified"]
    assert owner.run("bank show", receipt=fresh["receipt"])["receipt"]["status"] == "applied"
    assert apply(preview())["revision"] == result["revision"]
    assert state["banks"] == 1 and len(store.snapshot().bot_bindings) == 1
    assert owner.run("access show", principal="bot:scribe")["grants"][0]["policy_effective_operations"] == ["recall"]


def test_profile_and_policy_changes_do_not_dispatch(staged):
    _, change, profile, state = staged
    plan = preview()
    profile["device_id"] = "100.64.0.11"
    with pytest.raises(ReceiptError):
        apply(plan)
    plan = preview()
    change("add-bank", Bank("scribe", SUBJECT, "human"))
    with pytest.raises((StoreError, ReceiptError)):
        apply(plan)
    assert preview()["status"] == "hold" and not state["banks"]
    assert owner.run("bank create", principal="absent")["status"] == "hold"


def test_adapter_cannot_claim_success_without_policy_readback(staged, monkeypatch):
    monkeypatch.setattr(bot, "activate", lambda *_args, **_kwargs: None)
    with pytest.raises(StoreError, match="uncertain"):
        apply(preview())


def test_owner_rejects_cross_command_and_stale_access_receipts(staged):
    grant = owner.run("access grant", bank="shared", principal=SUBJECT, duration="2h")
    with pytest.raises(StoreError):
        apply(grant)
    with pytest.raises(StoreError):
        owner.run("bank create", receipt=preview()["receipt"], confirm=True, principal="bot:scribe")
    with pytest.raises(StoreError):
        owner.run("bank create", principal="/etc/runtime")


@connect_native
def test_human_confirmation_uses_native_identity_and_scoped_policy(enrollment, monkeypatch):
    from anvil_serving.memory import owner_config

    store, _, identity, issued = enrollment
    monkeypatch.setattr(owner_config, "load_owner", lambda: (store, MANAGER, None))
    config = {"schema": "anvil-memory-enrollment/v1", "profiles": [PROFILE]}
    monkeypatch.setattr(owner_config, "_private_file", lambda _: json.dumps(config).encode())
    plan = owner.run("bank create", principal=PROFILE["principal"])
    assert plan["potential_readers"] == [plan["subject"]] and not plan["existing_bank_verified"]
    identity["generation"] += 1
    with pytest.raises(StoreError, match="uncertain"):
        apply(plan)
    assert not store.snapshot().banks and not issued
    current = owner.run("bank create", principal=PROFILE["principal"])
    assert apply(current)["policy_verified"] and len(issued) == 1
    repeat = owner.run("bank create", principal=PROFILE["principal"])
    assert repeat["existing_bank_verified"] and apply(repeat)["policy_verified"]
    assert len(store.snapshot().grants) == 1


def test_existing_backend_needs_prior_confirmed_bot_intent(staged):
    _, _, _, state = staged
    plan = preview()
    state["banks"] = 1
    assert preview()["status"] == "hold"
    with pytest.raises(StoreError):
        apply(plan)
    assert not state["key"]
    assert preview()["status"] == "hold"


@pytest.mark.parametrize("lost", ["key", "banks"])
def test_missing_enrolled_resource_requires_reconciliation(staged, lost):
    _, _, _, state = staged
    apply(preview())
    state[lost] = False
    assert preview()["status"] == "hold"
    assert not state[lost]


def test_router_and_program_updates_require_new_preview_but_preserve_identity(staged, monkeypatch):
    store, _, _, state = staged
    plan = preview()
    state["router"] = b"r" * 32
    with pytest.raises(StoreError):
        apply(plan)
    assert not state["banks"]
    state["interrupt"] = True
    with pytest.raises(StoreError):
        apply(preview())
    state["interrupt"] = False
    state["router"] = b"s" * 32
    result = apply(preview())
    monkeypatch.setattr(bot, "_protected", lambda *a, **kw: "b" * 64)
    assert apply(preview())["revision"] == result["revision"]
    assert state["banks"] == 1 and len(store.snapshot().grants) == 2

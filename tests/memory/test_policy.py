"""Synthetic decisions for the versioned memory access contract."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from anvil_serving.memory.policy import Bank, BotBinding, EmergencyRead, Grant, Policy, Principal, decide

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
ALICE = Principal("human:a", "human", True)
BOB = Principal("human:b", "human", True)
MANAGER = Principal("owner:management", "management", True)
BOT = Principal("bot:a", "bot", True, "key-1", "login-1", "device-1", "memory", True)
BANKS = (Bank("personal", ALICE.subject, "human"), Bank("bot-home", BOT.subject, "bot"),
         Bank("other-bot-bank", BOT.subject, "bot"))
BINDING = BotBinding(BOT.subject, "key-1", "login-1", "device-1", "memory", "bot-home")
OWNER = Grant("owner", ALICE.subject, "human", "personal", NOW, permanent=True)
BORROW = Grant("borrow", BOB.subject, "human", "personal", NOW, expires_at=NOW + timedelta(hours=2))
BOT_HOME = Grant("bot-home-grant", BOT.subject, "bot", "bot-home", NOW, permanent=True)
BOT_OTHER = Grant("bot-other-grant", BOT.subject, "bot", "other-bot-bank", NOW, permanent=True)
POLICY = Policy("revision-1", BANKS, (OWNER, BORROW, BOT_HOME, BOT_OTHER), (BINDING,))


def access(principal=BOB, bank="personal", operation="recall", *, now=NOW, grant_id="borrow", policy=POLICY, emergency=None):
    return decide(policy, principal, bank, operation, now=now, grant_id=grant_id, emergency=emergency)


def test_temporary_default_recall_and_exact_deadline():
    assert access()["allowed"]
    assert access(now=NOW + timedelta(hours=2) - timedelta(microseconds=1))["allowed"]
    assert not access(now=NOW + timedelta(hours=2))["allowed"]
    assert not access(now=NOW - timedelta(microseconds=1))["allowed"]
    for operation in ("reflect", "source", "retain", "export"):
        assert not access(operation=operation)["allowed"]
    assert not access(bank="bot-home")["allowed"]
    assert access(grant_id=None)["reason"] == "grant_reference_required"


def test_reference_revocation_and_overlap_are_independent():
    permanent = Grant("permanent", BOB.subject, "human", "personal", NOW, permanent=True)
    policy = replace(POLICY, grants=POLICY.grants + (permanent,))
    assert access(now=NOW + timedelta(hours=3), policy=policy, grant_id="permanent")["allowed"]
    assert not access(now=NOW + timedelta(hours=3), policy=policy)["allowed"]
    revoked = replace(BORROW, revoked=True)
    policy = replace(policy, grants=(OWNER, revoked, BOT_HOME, BOT_OTHER, permanent))
    assert not access(policy=policy)["allowed"]
    assert access(policy=policy, grant_id="permanent")["allowed"]


def test_owner_requires_explicit_grant_and_management_has_no_inherited_read():
    assert access(ALICE, grant_id=None)["allowed"]
    assert not access(ALICE, grant_id=None, policy=replace(POLICY, grants=()))["allowed"]
    assert not access(MANAGER, grant_id=None)["allowed"]
    assert not access(replace(ALICE, kind="service"), grant_id=None)["allowed"]


def test_bot_requires_all_verified_binding_facts_and_reference_for_non_home():
    assert access(BOT, "bot-home", grant_id=None)["allowed"]
    for actor in (replace(BOT, key_id="other"), replace(BOT, login="other"),
                  replace(BOT, device_id="other"), replace(BOT, capability="other"),
                  replace(BOT, login_verified=False), replace(BOT, authenticated=False)):
        assert not access(actor, "bot-home", grant_id=None)["allowed"]
    assert not access(BOT, "other-bot-bank", grant_id=None)["allowed"]
    assert access(BOT, "other-bot-bank", grant_id="bot-other-grant")["allowed"]


def test_emergency_requires_exact_committed_bounded_record():
    event = EmergencyRead("audit-1", MANAGER.subject, "personal", "incident", NOW,
                          NOW + timedelta(minutes=10), True)
    assert access(MANAGER, grant_id=None, emergency=event)["reason"] == "emergency_read"
    for changed in (replace(event, audit_committed=False), replace(event, bank_id="bot-home"),
                    replace(event, reason=""), replace(event, actor_subject="someone-else")):
        assert not access(MANAGER, grant_id=None, emergency=changed)["allowed"]
    assert not access(MANAGER, grant_id=None, emergency=event, now=event.expires_at)["allowed"]
    assert not access(MANAGER, operation="source", grant_id=None, emergency=event)["allowed"]
    assert not access(ALICE, grant_id=None, emergency=event)["allowed"]


def test_bad_clock_invalid_policy_and_kind_collisions_fail_closed():
    assert access(now=None)["reason"] == "untrusted_time"
    assert access(now=NOW.replace(tzinfo=None))["reason"] == "untrusted_time"
    assert not access(now=NOW.astimezone(timezone(timedelta(hours=1))))["allowed"]
    assert access(policy=None)["reason"] == "invalid_policy"
    assert access(policy=replace(POLICY, grants=POLICY.grants + (BORROW,)))["reason"] == "invalid_policy"
    collision = replace(BORROW, grant_id="collision", subject_kind="bot")
    assert access(policy=replace(POLICY, grants=POLICY.grants + (collision,)))["reason"] == "invalid_policy"
    assert access(policy=replace(POLICY, grants=(replace(BORROW, expires_at=None),)))["reason"] == "invalid_policy"
    assert access(policy=replace(POLICY, grants=(replace(BORROW, starts_at=NOW.replace(tzinfo=None)),)))["reason"] == "invalid_policy"


def test_recall_never_expands_to_source_material():
    assert access()["constraints"] == {"recall_scope": "facts"}
    with_source = replace(BORROW, operations=frozenset({"recall", "source"}))
    policy = replace(POLICY, grants=(with_source,))
    assert access(policy=policy, operation="source")["allowed"]
    for snapshot in (POLICY, policy):
        for scope in ("documents", "passages", "expanded_evidence", None, True):
            result = decide(snapshot, BOB, "personal", "recall", now=NOW,
                            grant_id="borrow", recall_scope=scope)
            assert not result["allowed"]
            assert result["reason"] == "unsupported_recall_scope"

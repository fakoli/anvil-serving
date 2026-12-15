"""Synthetic, offline comparison of actual v1 policy shapes and fixed routes."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from anvil_serving.memory.migration import compare
from anvil_serving.memory.policy import Bank, BotBinding, Grant, Policy, Principal
from anvil_serving.router.config import MemoryRoute

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
USER = "human:" + "a" * 64
ADMIN = "human:" + "b" * 64
KEY = "key_synthetic"
PERSON = Principal(USER, "human", True)
ADMIN_ACTOR = Principal(ADMIN, "human", True)
FLEET_ACTOR = Principal("service:fleet", "service", True)
LEGACY = {"schema": "anvil-memory-access/v1", "users": {
    USER: {"default_bank": "personal", "admin": False, "banks": {"personal": ["recall", "retain"], "shared": ["recall"]}},
    ADMIN: {"default_bank": "personal", "admin": True, "banks": {"personal": ["recall"]}},
}}
ROUTE = MemoryRoute("memory.imported", KEY, "hindsight", "fleet-imported", "http://127.0.0.1:9010", "SYNTHETIC")
ROUTE_KEY = (ROUTE.alias, ROUTE.principal, ROUTE.bank)
BANKS = (Bank("personal", USER, "human"), Bank("shared", "human:owner", "human"),
         Bank("fleet-imported", FLEET_ACTOR.subject, "service"))
GRANTS = (
    Grant("personal", USER, "human", "personal", NOW, frozenset({"recall", "retain"}), permanent=True),
    Grant("shared", USER, "human", "shared", NOW, frozenset({"recall"}), permanent=True),
    Grant("admin-explicit", ADMIN, "human", "personal", NOW, permanent=True),
    Grant("fleet", FLEET_ACTOR.subject, "service", "fleet-imported", NOW,
          frozenset({"recall", "retain", "reflect"}), permanent=True),
)
POLICY = Policy("revision-1", BANKS, GRANTS)


def comparison(**overrides):
    params = {"proposed_defaults": {USER: "personal", ADMIN: "personal"},
              "legacy_policy": LEGACY, "fixed_routes": [ROUTE],
              "principal_map": {USER: PERSON, ADMIN: ADMIN_ACTOR, KEY: FLEET_ACTOR},
              "known_banks": frozenset({"personal", "shared", "fleet-imported"}),
              "inventory_complete": True, "connect_user_activity": {USER: True, ADMIN: True},
              "fixed_route_activity": {ROUTE_KEY: True},
              "proposed_fixed_routes": frozenset({ROUTE_KEY}), "proposed_policy": POLICY,
              "revoked_grant_ids": frozenset(), "revocations_complete": True, "now": NOW}
    params.update(overrides)
    return compare(**params)


def test_reports_inherited_admin_losses_and_preserves_explicit_shared_and_fleet():
    report = comparison()
    admin_loss = [c for c in report["changes"] if c.get("legacy_principal") == ADMIN]
    assert {(c["bank"], c["operation"]) for c in admin_loss} == {
        ("personal", "retain"), ("personal", "reflect"),
        ("shared", "retain"), ("shared", "recall"), ("shared", "reflect"),
        ("fleet-imported", "retain"), ("fleet-imported", "recall"), ("fleet-imported", "reflect")}
    assert all(c["legacy_inherited_admin"] and c["change"] == "loss" for c in admin_loss)
    assert not [c for c in report["changes"] if c.get("legacy_principal") in {USER, KEY}]
    assert not report["comparison_complete"] and report["cutover_authorized"] is False
    approvals = {c["id"]: "Owner reviewed removal." for c in report["changes"]}
    assert comparison(dispositions=approvals)["comparison_complete"]
    assert comparison(dispositions=approvals, now=NOW + timedelta(seconds=1))["comparison_complete"]


def test_unresolved_identity_inventory_and_revocation_fail_closed():
    assert any(item.startswith("principal:") for item in comparison(principal_map={USER: PERSON})["unresolved"])
    assert "bank_inventory_incomplete" in comparison(inventory_complete=False)["unresolved"]
    assert "bank_inventory_missing_entries" in comparison(known_banks=frozenset({"personal"}))["unresolved"]
    assert "revocation_inventory_incomplete" in comparison(revocations_complete=False)["unresolved"]
    assert "revocation:fleet" in comparison(revoked_grant_ids=frozenset({"fleet"}))["unresolved"]
    assert "revocation:missing" in comparison(revoked_grant_ids=frozenset({"missing"}))["unresolved"]
    assert any(item.startswith("connect_activity:") for item in comparison(connect_user_activity={})["unresolved"])
    assert any(item.startswith("route_activity:") for item in comparison(fixed_route_activity={})["unresolved"])


def test_expansion_and_missing_imported_route_cannot_be_silently_approved():
    expansion = Grant("new-write", USER, "human", "shared", NOW, frozenset({"retain"}), permanent=True)
    policy = replace(POLICY, grants=POLICY.grants + (expansion,))
    report = comparison(proposed_policy=policy, proposed_fixed_routes=frozenset())
    assert any(c["change"] == "expansion" and c.get("operation") == "retain" and c.get("bank") == "shared" for c in report["changes"])
    assert any(c["change"] == "route_loss" and c["alias"] == "memory.imported" for c in report["changes"])
    assert any(x.startswith("imported_route:") for x in report["unresolved"])
    approvals = {c["id"]: "reviewed" for c in report["changes"]}
    assert not comparison(proposed_policy=policy, proposed_fixed_routes=frozenset(), dispositions=approvals)["comparison_complete"]


def test_imported_grant_loss_and_expired_grants_are_not_masked():
    policy = replace(POLICY, grants=POLICY.grants[:-1] + (replace(GRANTS[-1], permanent=False, expires_at=NOW + timedelta(seconds=1)),))
    before = comparison(proposed_policy=policy)
    assert len([c for c in before["changes"] if c["change"] == "duration_reduction"]) == 3
    approvals = {c["id"]: "reviewed" for c in before["changes"]}
    report = comparison(proposed_policy=policy, now=NOW + timedelta(seconds=1))
    assert report["snapshot_sha256"] != before["snapshot_sha256"]
    assert comparison(proposed_policy=policy, now=NOW + timedelta(seconds=1), dispositions=approvals)["missing_dispositions"]
    assert len([x for x in report["unresolved"] if x.startswith("imported_access:")]) == 3
    revoked = replace(GRANTS[-1], revoked=True)
    policy = replace(POLICY, grants=POLICY.grants[:-1] + (revoked,))
    report = comparison(proposed_policy=policy, revoked_grant_ids=frozenset({"fleet"}))
    assert "revocation:fleet" not in report["unresolved"]
    assert any(x.startswith("imported_access:") for x in report["unresolved"])


def test_new_alias_to_existing_bank_is_a_reviewable_expansion():
    new_route = ("memory.extra", KEY, "fleet-imported")
    report = comparison(proposed_fixed_routes=frozenset({ROUTE_KEY, new_route}))
    assert any(c["change"] == "route_expansion" and c["alias"] == "memory.extra" for c in report["changes"])
    approvals = {c["id"]: "reviewed" for c in report["changes"]}
    assert comparison(proposed_fixed_routes=frozenset({ROUTE_KEY, new_route}), dispositions=approvals)["comparison_complete"]


def test_validation_rejects_bad_inputs():
    with pytest.raises(ValueError):
        comparison(now=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError):
        comparison(fixed_route_activity={ROUTE_KEY: "true"})
    with pytest.raises(ValueError):
        comparison(legacy_policy={"schema": "bad", "users": {}})


@pytest.mark.parametrize("field,value", [
    ("login_verified", False), ("login_verified", "yes"), ("key_id", "wrong"),
    ("login", "wrong"), ("device_id", "wrong"), ("capability", "wrong"),
])
def test_unverified_bot_binding_cannot_hide_grant_expansion(field, value):
    binding = BotBinding("bot:alpha", "bot-key", "login", "device", "memory", "bot-home")
    actor = Principal("bot:alpha", "bot", True, key_id="bot-key", login="login",
                      device_id="device", capability="memory", login_verified=True)
    proposed = replace(POLICY, banks=POLICY.banks + (Bank("bot-home", actor.subject, "bot"),),
                       grants=POLICY.grants + (Grant("bot-shared", actor.subject, "bot", "shared", NOW,
                                                     frozenset({"retain"}), permanent=True),),
                       bot_bindings=(binding,))
    kwargs = {"principal_map": {USER: PERSON, ADMIN: ADMIN_ACTOR, KEY: FLEET_ACTOR,
                                "bot-key": replace(actor, **{field: value})},
              "known_banks": frozenset({"personal", "shared", "fleet-imported", "bot-home"}),
              "proposed_policy": proposed}
    report = comparison(**kwargs)
    assert "bot_binding:bot-key" in report["unresolved"]
    assert not report["comparison_complete"]
    kwargs["principal_map"]["bot-key"] = actor
    verified = comparison(**kwargs)
    assert "bot_binding:bot-key" not in verified["unresolved"]
    assert any(change.get("legacy_principal") == "bot-key" and change.get("bank") == "shared"
               and change.get("operation") == "retain" and change["change"] == "expansion"
               for change in verified["changes"])


@pytest.mark.parametrize("position", range(3))
def test_whitespace_only_fixed_route_binding_is_rejected(position):
    binding = list(ROUTE_KEY)
    binding[position] = "   "
    with pytest.raises(ValueError, match="binding"):
        comparison(proposed_fixed_routes=frozenset({tuple(binding)}))
    route = replace(ROUTE, **{("alias", "principal", "bank")[position]: "   "})
    with pytest.raises(ValueError, match="binding"):
        comparison(fixed_routes=[route], fixed_route_activity={})


def test_default_change_is_reviewable_even_with_unchanged_grants():
    original = comparison()
    changed = comparison(proposed_defaults={USER: "shared", ADMIN: "personal"})
    assert changed["rights"] == original["rights"]
    default, = [change for change in changed["changes"] if change["change"] == "default_bank"]
    assert (default["legacy_principal"], default["old"], default["new"]) == (USER, "personal", "shared")
    assert default["id"] in changed["missing_dispositions"]
    assert "missing_default:" + USER in comparison(proposed_defaults={ADMIN: "personal"})["unresolved"]


@pytest.mark.parametrize("operation", ["invalidate", "restore"])
def test_old_mutation_without_detail_is_not_effective(operation):
    from copy import deepcopy

    legacy = deepcopy(LEGACY)
    legacy["users"][USER]["banks"]["personal"].append(operation)
    policy = replace(POLICY, grants=(replace(GRANTS[0], operations=GRANTS[0].operations | {operation}), *GRANTS[1:]))
    report = comparison(legacy_policy=legacy, proposed_policy=policy)
    assert not any(change.get("operation") == operation and change["legacy_principal"] == USER
                   for change in report["changes"])
    legacy["users"][USER]["banks"]["personal"].append("detail")
    report = comparison(legacy_policy=legacy, proposed_policy=policy)
    assert any(change["change"] == "loss" and change.get("operation") == operation
               and change["legacy_principal"] == USER for change in report["changes"])


@pytest.mark.parametrize("operation", ["invalidate", "restore"])
def test_mutation_requires_active_detail_and_tracks_shorter_prerequisite(operation):
    from copy import deepcopy
    legacy = deepcopy(LEGACY)
    legacy["users"][USER]["banks"]["personal"] += [operation, "detail"]
    mutation = replace(GRANTS[0], operations=GRANTS[0].operations | {operation})
    detail = Grant("detail", USER, "human", "personal", NOW, frozenset({"detail"}),
                   expires_at=NOW + timedelta(hours=1))
    policy = replace(POLICY, grants=(mutation, detail, *GRANTS[1:]))
    report = comparison(legacy_policy=legacy, proposed_policy=policy)
    assert any(change["change"] == "duration_reduction" and change.get("operation") == operation
               and change["legacy_principal"] == USER for change in report["changes"])
    report = comparison(legacy_policy=legacy, proposed_policy=policy, now=NOW + timedelta(hours=1))
    assert any(change["change"] == "loss" and change.get("operation") == operation
               and change["legacy_principal"] == USER for change in report["changes"])
    policy = replace(policy, grants=(mutation, replace(detail, permanent=True, expires_at=None), *GRANTS[1:]))
    assert not any(change.get("operation") == operation and change["legacy_principal"] == USER
                   for change in comparison(legacy_policy=legacy, proposed_policy=policy)["changes"])


def test_borrowed_native_and_unsupported_operations_are_not_exposed():
    from copy import deepcopy
    legacy = deepcopy(LEGACY)
    legacy["users"][USER]["banks"]["shared"] += ["list", "detail"]
    grant = replace(GRANTS[1], operations=frozenset({"recall", "list", "detail", "source", "publish"}))
    report = comparison(legacy_policy=legacy, proposed_policy=replace(POLICY, grants=(GRANTS[0], grant, *GRANTS[2:])))
    changes = [change for change in report["changes"] if change.get("legacy_principal") == USER
               and change.get("bank") == "shared"]
    assert {(change["operation"], change["change"]) for change in changes} == {("list", "loss"), ("detail", "loss")}


def test_multiple_human_homes_are_unreachable_but_borrowed_rights_remain():
    extra = Bank("second-home", USER, "human")
    policy = replace(POLICY, banks=POLICY.banks + (extra,), grants=POLICY.grants + (
        Grant("second-home-grant", USER, "human", extra.bank_id, NOW,
              frozenset({"recall", "detail"}), permanent=True),))
    report = comparison(proposed_policy=policy,
                        known_banks=frozenset({"personal", "shared", "fleet-imported", "second-home"}))
    rows = [row for row in report["rights"] if row["legacy_principal"] == USER]
    assert all(not row["new"] for row in rows if row["bank"] == "personal")
    assert not any(row["bank"] == "second-home" for row in rows)
    assert any(row["bank"] == "shared" and row["operation"] == "recall" and row["new"] for row in rows)


def test_bot_second_owned_bank_is_not_borrowed_and_native_grants_are_unusable():
    actor = Principal("bot:alpha", "bot", True, key_id="bot-key", login="login",
                      device_id="device", capability="memory", login_verified=True)
    binding = BotBinding(actor.subject, "bot-key", "login", "device", "memory", "bot-home")
    policy = replace(POLICY, banks=POLICY.banks + (Bank("bot-home", actor.subject, "bot"),
                                                  Bank("bot-second", actor.subject, "bot")),
        grants=POLICY.grants + (Grant("home", actor.subject, "bot", "bot-home", NOW,
                                     frozenset({"recall", "detail"}), permanent=True),
                                Grant("second", actor.subject, "bot", "bot-second", NOW,
                                      frozenset({"recall"}), permanent=True),
                                Grant("borrowed", actor.subject, "bot", "shared", NOW,
                                      frozenset({"recall", "detail"}), permanent=True)),
        bot_bindings=(binding,))
    report = comparison(proposed_policy=policy,
        principal_map={USER: PERSON, ADMIN: ADMIN_ACTOR, KEY: FLEET_ACTOR, "bot-key": actor},
        known_banks=frozenset({"personal", "shared", "fleet-imported", "bot-home", "bot-second"}))
    rows = [row for row in report["rights"] if row["legacy_principal"] == "bot-key"]
    assert {(row["bank"], row["operation"]) for row in rows if row["new"]} == {
        ("bot-home", "recall"), ("shared", "recall")}


@pytest.mark.parametrize("alias", ["Memory.Imported", " memory.imported", "memory.imported "])
def test_noncanonical_imported_routes_cannot_evade_comparison(alias):
    route = replace(ROUTE, alias=alias)
    key = (alias, KEY, ROUTE.bank)
    with pytest.raises(ValueError):
        comparison(fixed_routes=[route], fixed_route_activity={key: True})
    with pytest.raises(ValueError):
        comparison(proposed_fixed_routes=frozenset({key}))


def test_one_alias_and_principal_cannot_select_two_fixed_banks():
    other = replace(ROUTE, bank="shared")
    with pytest.raises(ValueError, match="duplicate fixed route"):
        comparison(fixed_routes=[ROUTE, other])
    with pytest.raises(ValueError, match="duplicate fixed route"):
        comparison(proposed_fixed_routes=frozenset({ROUTE_KEY, (ROUTE.alias, KEY, other.bank)}))

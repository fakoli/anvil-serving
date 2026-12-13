"""Read-only effective-access comparison; this module never performs cutover.

Inputs must be complete, verified snapshots from one backend and one instant.
Caller remains responsible for client key validity, recovery and activation gates.
"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime
import hashlib
import json
from collections.abc import Mapping, Sequence

from .. import memory_access
from ..router.config import MemoryRoute, normalize_model_alias
from .policy import OPERATIONS, Policy, Principal, _utc, _valid_policy, decide

SCHEMA = "anvil-memory-migration-comparison/v1"


def _canonical(value):
    if is_dataclass(value):
        return _canonical(asdict(value))
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {key: _canonical(item) for key, item in sorted(value.items())}
    if isinstance(value, (set, frozenset)):
        return sorted(_canonical(item) for item in value)
    if isinstance(value, (tuple, list)):
        return [_canonical(item) for item in value]
    return value


def _digest(value):
    return hashlib.sha256(json.dumps(_canonical(value), sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode()).hexdigest()


def compare(legacy_policy: dict, fixed_routes: Sequence[MemoryRoute], *,
            principal_map: Mapping[str, Principal], known_banks: frozenset[str],
            inventory_complete: bool, connect_user_activity: Mapping[str, bool],
            proposed_defaults: Mapping[str, str | None],
            fixed_route_activity: Mapping[tuple[str, str, str], bool],
            proposed_fixed_routes: frozenset[tuple[str, str, str]], proposed_policy: Policy,
            revoked_grant_ids: frozenset[str], revocations_complete: bool, now: datetime,
            dispositions: Mapping[str, str] | None = None) -> dict:
    """Compare one complete backend inventory and require exact reviewed deltas.

    Fixed-route identifiers are (alias, legacy key ID, bank). Activity is an
    independently verified bool per configured route, including explicit False
    for inactive keys; missing activity blocks comparison. Mapping keys identify
    legacy users or key IDs, and values are trusted authenticated principals.
    Connect activity means the account, route, key, alias and endpoint grants
    were independently verified; an absent entry is unresolved.
    Map each legacy Connect user to its proposed personal default, explicitly
    specifying None for removal. Missing accounts remain unresolved.
    Revocation IDs are an independently supplied complete tombstone inventory.
    Disposition keys are per-change hashes bound to inputs and grant time states;
    their values must be nonempty owner dispositions. They are not authorization.
    """
    try:
        memory_access.validate(legacy_policy)
    except (ValueError, TypeError, KeyError):
        raise ValueError("invalid legacy policy") from None
    if not _valid_policy(proposed_policy) or not _utc(now):
        raise ValueError("invalid proposed policy or untrusted time")
    if (type(inventory_complete) is not bool or type(revocations_complete) is not bool or type(known_banks) is not frozenset
            or any(type(bank) is not str or not memory_access.BANK.fullmatch(bank) for bank in known_banks)
            or type(proposed_fixed_routes) is not frozenset or type(revoked_grant_ids) is not frozenset
            or any(type(item) is not str or not item for item in revoked_grant_ids)
            or not isinstance(principal_map, Mapping) or not isinstance(connect_user_activity, Mapping)
            or any(type(key) is not str or type(value) is not bool for key, value in connect_user_activity.items())
            or set(connect_user_activity) - set(legacy_policy["users"])
            or not isinstance(proposed_defaults, Mapping)
            or any(key not in legacy_policy["users"] or (bank is not None and
                   (type(bank) is not str or not memory_access.BANK.fullmatch(bank)))
                   for key, bank in proposed_defaults.items())
            or not isinstance(fixed_route_activity, Mapping)
            or not isinstance(fixed_routes, (list, tuple))):
        raise ValueError("invalid inventory")
    if dispositions is None:
        dispositions = {}
    if not isinstance(dispositions, Mapping):
        raise ValueError("invalid dispositions")
    unresolved = []
    routes = {}
    for route in fixed_routes:
        if not isinstance(route, MemoryRoute):
            raise ValueError("invalid fixed route")
        if route.access_file:
            continue
        identifier = (route.alias, route.principal, route.bank)
        if identifier in routes:
            raise ValueError("duplicate fixed route")
        routes[identifier] = route
    def valid_binding(value):
        return (type(value) is tuple and len(value) == 3
                and all(type(part) is str and part and part.strip() == part for part in value)
                and value[0] == normalize_model_alias(value[0]))
    if (any(not valid_binding(key) or type(value) is not bool for key, value in fixed_route_activity.items())
            or any(not valid_binding(key) for key in proposed_fixed_routes)
            or any(not valid_binding(key) for key in routes)
            or set(fixed_route_activity) - set(routes)):
        raise ValueError("invalid route activity or binding")
    for inventory in (routes, proposed_fixed_routes):
        if len({(alias, key) for alias, key, _ in inventory}) != len(inventory):
            raise ValueError("duplicate fixed route")
    if not inventory_complete:
        unresolved.append("bank_inventory_incomplete")
    if not revocations_complete:
        unresolved.append("revocation_inventory_incomplete")
    for legacy_id in legacy_policy["users"]:
        if legacy_id not in connect_user_activity:
            unresolved.append("connect_activity:" + legacy_id)
    for route_id in routes:
        if route_id not in fixed_route_activity:
            unresolved.append("route_activity:" + ":".join(route_id))
    required_ids = set(legacy_policy["users"]) | {key for _, key, _ in routes} | {key for _, key, _ in proposed_fixed_routes}
    for legacy_id in sorted(required_ids):
        actor = principal_map.get(legacy_id)
        if not isinstance(actor, Principal) or actor.authenticated is not True:
            unresolved.append("principal:" + legacy_id)
        elif legacy_id in legacy_policy["users"] and actor.kind != "human":
            unresolved.append("principal_kind:" + legacy_id)
    if any(type(key) is not str or not isinstance(value, Principal) for key, value in principal_map.items()):
        raise ValueError("invalid principal mapping")
    invalid_principals = set()
    for legacy_id, actor in principal_map.items():
        if (type(actor.subject) is not str or not actor.subject.strip() or len(actor.subject) > 256
                or type(actor.kind) is not str or actor.kind not in {"human", "bot", "service", "management"}
                or actor.authenticated is not True):
            unresolved.append("principal:" + legacy_id)
            invalid_principals.add(legacy_id)
            continue
        if actor.kind == "bot":
            binding = next((item for item in proposed_policy.bot_bindings if item.subject == actor.subject), None)
            if (binding is None or actor.login_verified is not True
                    or (actor.key_id, actor.login, actor.device_id, actor.capability)
                    != (binding.key_id, binding.login, binding.device_id, binding.capability)):
                unresolved.append("bot_binding:" + legacy_id)
                invalid_principals.add(legacy_id)
        elif type(actor.login_verified) is not bool:
            unresolved.append("principal:" + legacy_id)
            invalid_principals.add(legacy_id)
    mapped = {(actor.subject, actor.kind) for key, actor in principal_map.items()
              if key not in invalid_principals}
    for grant in proposed_policy.grants:
        if (grant.subject, grant.subject_kind) not in mapped:
            unresolved.append("proposed_principal:" + grant.subject + ":" + grant.subject_kind)
        if not grant.revoked and now < grant.starts_at:
            unresolved.append("future_grant:" + grant.grant_id)
    tombstones = {grant.grant_id: grant.revoked for grant in proposed_policy.grants}
    for grant_id in sorted(revoked_grant_ids):
        if tombstones.get(grant_id) is not True:
            unresolved.append("revocation:" + grant_id)
    all_banks = set(known_banks) | {bank for grant in legacy_policy["users"].values() for bank in grant["banks"]}
    all_banks.update(bank for bank in proposed_defaults.values() if bank is not None)
    all_banks.update(bank.bank_id for bank in proposed_policy.banks)
    all_banks.update(route.bank for route in routes.values())
    all_banks.update(bank for _, _, bank in proposed_fixed_routes)
    if not all_banks <= known_banks:
        unresolved.append("bank_inventory_missing_entries")
    snapshot = {"legacy": legacy_policy, "routes": [asdict(routes[key]) for key in sorted(routes)],
                "principals": dict(principal_map), "banks": known_banks,
                "inventory_complete": inventory_complete,
                "proposed_defaults": dict(proposed_defaults),
                "connect_user_activity": dict(connect_user_activity),
                "route_activity": [[*key, value] for key, value in sorted(fixed_route_activity.items())],
                "proposed_routes": sorted(proposed_fixed_routes), "policy": proposed_policy,
                "revoked_grant_ids": revoked_grant_ids, "revocations_complete": revocations_complete,
                "grant_states": {grant.grant_id: ("revoked" if grant.revoked else
                                 "future" if now < grant.starts_at else
                                 "active" if grant.permanent or now < grant.expires_at else "expired")
                                 for grant in proposed_policy.grants}}
    # Route snapshots include configuration metadata only in this digest, not in output.
    snapshot_id = _digest(snapshot)
    changes, rights = [], []
    for legacy_id in sorted(required_ids | set(principal_map)):
        actor = principal_map.get(legacy_id)
        if not isinstance(actor, Principal) or actor.authenticated is not True or legacy_id in invalid_principals:
            continue
        old_user = legacy_policy["users"].get(legacy_id) if connect_user_activity.get(legacy_id) is True else None
        if legacy_id in legacy_policy["users"]:
            old_default = old_user["default_bank"] if old_user else None
            new_default = proposed_defaults.get(legacy_id)
            if legacy_id not in proposed_defaults:
                unresolved.append("missing_default:" + legacy_id)
            elif old_default != new_default:
                change = {"change": "default_bank", "legacy_principal": legacy_id,
                          "old": old_default, "new": new_default}
                change["id"] = _digest({"snapshot": snapshot_id, "change": change})
                changes.append(change)
        for bank in sorted(all_banks):
            fixed = [key for key in routes if key[1] == legacy_id and key[2] == bank
                     and fixed_route_activity.get(key) is True]
            for operation in sorted(OPERATIONS):
                legacy_ops = old_user["banks"].get(bank, []) if old_user else []
                # The old router also requires detail for mutation preflight
                # and reconciliation, even for a legacy administrator.
                explicit = operation in legacy_ops and (
                    operation not in {"invalidate", "restore"} or "detail" in legacy_ops)
                inherited = bool(old_user and old_user["admin"] and operation in memory_access.LEGACY_OPERATIONS)
                fixed_old = bool(fixed and operation in memory_access.LEGACY_OPERATIONS)
                old = bool(explicit or inherited or fixed_old)
                matching_grants = [grant for grant in proposed_policy.grants
                                   if grant.subject == actor.subject and grant.subject_kind == actor.kind
                                   and grant.bank_id == bank]
                bank_owner = next((item for item in proposed_policy.banks if item.bank_id == bank), None)
                owned = (bank_owner is not None and
                         (bank_owner.owner_subject, bank_owner.owner_kind) == (actor.subject, actor.kind))
                homes = [item for item in proposed_policy.banks
                         if (item.owner_subject, item.owner_kind) == (actor.subject, actor.kind)]
                human_home = owned and actor.kind == "human" and len(homes) == 1
                bot_home = (owned and actor.kind == "bot" and any(
                    binding.subject == actor.subject and binding.home_bank == bank
                    for binding in proposed_policy.bot_bindings))
                # Owned grant references are rejected by the borrowed route.
                # A human home also needs the unique personal-view binding;
                # a bot home must match its verified device binding.
                reachable = not owned or human_home or bot_home or actor.kind == "service"
                supported = operation in memory_access.LEGACY_OPERATIONS or (
                    human_home and operation in memory_access.NATIVE_OPERATIONS)
                decisions = [decide(proposed_policy, actor, bank, operation, now=now, grant_id=grant.grant_id)
                             for grant in matching_grants]
                active_grants = [grant for grant, decision in zip(matching_grants, decisions)
                                 if reachable and supported and decision["allowed"]]
                detail_grants = [grant for grant in matching_grants if decide(
                    proposed_policy, actor, bank, "detail", now=now, grant_id=grant.grant_id)["allowed"]]
                if operation in {"invalidate", "restore"} and not detail_grants:
                    active_grants = []
                new = bool(active_grants)
                if not old and not new:
                    continue
                row = {"legacy_principal": legacy_id, "subject": actor.subject, "bank": bank,
                       "operation": operation, "old": old, "new": new,
                       "legacy_inherited_admin": inherited, "legacy_explicit": bool(explicit),
                       "legacy_fixed": fixed_old, "proposed_grants": sorted(grant.grant_id for grant in active_grants)}
                rights.append(row)
                if old != new:
                    change = {**row, "change": "expansion" if new else "loss"}
                    change["id"] = _digest({"snapshot": snapshot_id, "change": change})
                    changes.append(change)
                elif old and new and (not any(grant.permanent for grant in active_grants)
                        or operation in {"invalidate", "restore"} and not any(grant.permanent for grant in detail_grants)):
                    change = {**row, "change": "duration_reduction"}
                    change["id"] = _digest({"snapshot": snapshot_id, "change": change})
                    changes.append(change)
    active_routes = {key for key in routes if fixed_route_activity.get(key) is True}
    for key in sorted(active_routes ^ proposed_fixed_routes):
        change = {"change": "route_loss" if key in active_routes else "route_expansion",
                  "alias": key[0], "legacy_principal": key[1], "bank": key[2]}
        change["id"] = _digest({"snapshot": snapshot_id, "change": change})
        changes.append(change)
    missing_fleet = sorted(key for key in routes if key[0] == "memory.imported"
                           and fixed_route_activity.get(key) is True and key not in proposed_fixed_routes)
    for key in missing_fleet:
        unresolved.append("imported_route:" + ":".join(key))
    # Imported content access itself is an invariant, even with a disposition.
    for row in changes:
        if row["change"] in {"loss", "duration_reduction"} and row["legacy_fixed"] and any(
                key[0] == "memory.imported" and key[1] == row["legacy_principal"] and key[2] == row["bank"]
                and fixed_route_activity.get(key) is True for key in routes):
            unresolved.append("imported_access:" + row["legacy_principal"] + ":" + row["operation"])
    change_ids = {change["id"] for change in changes}
    unknown_dispositions = set(dispositions) - change_ids
    missing_dispositions = [change["id"] for change in changes
                            if type(dispositions.get(change["id"])) is not str or not dispositions[change["id"]].strip()]
    if unknown_dispositions:
        unresolved.append("unknown_dispositions")
    return {"schema": SCHEMA, "snapshot_sha256": snapshot_id, "policy_revision": proposed_policy.revision,
            "rights": rights, "changes": changes, "unresolved": sorted(set(unresolved)),
            "missing_dispositions": missing_dispositions,
            "comparison_complete": not unresolved and not missing_dispositions,
            "cutover_authorized": False}

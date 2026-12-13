"""Pure, fail-closed memory access decisions over a trusted policy snapshot.

Authentication, snapshot integrity, clock trust, and audit persistence belong to
calling services. Request fields must never be treated as verified facts. Re-read
and decide again at dispatch and result access; a decision is not a durable lease.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

SCHEMA = "anvil-memory-decision/v1"
OPERATIONS = frozenset({"recall", "reflect", "retain", "list", "detail", "source",
                        "invalidate", "restore", "export", "publish", "delegate"})


@dataclass(frozen=True)
class Principal:
    subject: str
    kind: str  # human, bot, service, or management
    authenticated: bool
    key_id: str | None = None
    login: str | None = None
    device_id: str | None = None
    capability: str | None = None
    login_verified: bool = False


@dataclass(frozen=True)
class BotBinding:
    subject: str
    key_id: str
    login: str
    device_id: str
    capability: str
    home_bank: str


@dataclass(frozen=True)
class Bank:
    bank_id: str
    owner_subject: str
    owner_kind: str


@dataclass(frozen=True)
class Grant:
    grant_id: str
    subject: str
    subject_kind: str
    bank_id: str
    starts_at: datetime
    # Permanent must be explicit. A temporary omitted operation defaults to
    # recall only; source material and synthesis require separate grants.
    operations: frozenset[str] = frozenset({"recall"})
    expires_at: datetime | None = None
    permanent: bool = False
    revoked: bool = False


@dataclass(frozen=True)
class Policy:
    revision: str
    banks: tuple[Bank, ...]
    grants: tuple[Grant, ...]
    bot_bindings: tuple[BotBinding, ...] = ()


@dataclass(frozen=True)
class EmergencyRead:
    audit_id: str
    actor_subject: str
    bank_id: str
    reason: str
    starts_at: datetime
    expires_at: datetime
    audit_committed: bool


def _text(value: object) -> bool:
    return type(value) is str and bool(value.strip()) and len(value) <= 256


def _utc(value: object) -> bool:
    try:
        return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() == timedelta(0)
    except (ValueError, OverflowError, TypeError):
        return False


def _valid_policy(policy: object) -> bool:
    if not isinstance(policy, Policy) or not _text(policy.revision):
        return False
    if type(policy.banks) is not tuple or type(policy.grants) is not tuple or type(policy.bot_bindings) is not tuple:
        return False
    bank_ids, grant_ids, bot_subjects = set(), set(), set()
    subject_kinds = {}

    def register(subject, kind):
        if type(kind) is not str or kind not in {"human", "bot", "service"} or (subject in subject_kinds and subject_kinds[subject] != kind):
            return False
        subject_kinds[subject] = kind
        return True

    for bank in policy.banks:
        if (not isinstance(bank, Bank) or not _text(bank.bank_id) or not _text(bank.owner_subject)
                or bank.bank_id in bank_ids or not register(bank.owner_subject, bank.owner_kind)):
            return False
        bank_ids.add(bank.bank_id)
    for grant in policy.grants:
        if (not isinstance(grant, Grant) or not all(_text(x) for x in (grant.grant_id, grant.subject, grant.bank_id))
                or grant.grant_id in grant_ids or grant.bank_id not in bank_ids or not _utc(grant.starts_at)
                or not register(grant.subject, grant.subject_kind)
                or type(grant.permanent) is not bool or type(grant.revoked) is not bool
                or type(grant.operations) is not frozenset or not grant.operations or not grant.operations <= OPERATIONS
                or (grant.permanent and grant.expires_at is not None)
                or (not grant.permanent and (not _utc(grant.expires_at) or grant.expires_at <= grant.starts_at))):
            return False
        grant_ids.add(grant.grant_id)
    for binding in policy.bot_bindings:
        if (not isinstance(binding, BotBinding)
                or not all(_text(x) for x in (binding.subject, binding.key_id, binding.login, binding.device_id, binding.capability, binding.home_bank))
                or binding.subject in bot_subjects or not register(binding.subject, "bot")
                or not any(bank.bank_id == binding.home_bank and bank.owner_subject == binding.subject
                           and bank.owner_kind == "bot" for bank in policy.banks)):
            return False
        bot_subjects.add(binding.subject)
    return True


def decide(policy: Policy | None, principal: Principal, bank_id: str, operation: str, *,
           now: datetime | None, grant_id: str | None = None,
           emergency: EmergencyRead | None = None, recall_scope: str = "facts") -> dict:
    """Decide one bank operation, binding borrowed access to its grant ID.

    Recall returns facts only. Raw material requires a distinct source decision,
    even when the selected grant includes both operations.

    A reference selects exactly one grant: revoked or expired references cannot
    fall through to overlapping rights. Without a reference only explicit grants
    to the bank's owner are considered. Management is not content access; an
    emergency recall additionally requires a committed, bounded audit record.
    """
    result = {"schema": SCHEMA, "policy_revision": None, "subject": None,
              "bank": bank_id, "operation": operation, "grant_id": grant_id,
              "allowed": False, "reason": "invalid_policy"}
    if not _valid_policy(policy):
        return result
    result["policy_revision"] = policy.revision
    if not _utc(now):
        result["reason"] = "untrusted_time"
        return result
    if (not isinstance(principal, Principal) or not _text(principal.subject)
            or type(principal.kind) is not str or principal.kind not in {"human", "bot", "service", "management"}
            or principal.authenticated is not True or type(principal.login_verified) is not bool):
        result["reason"] = "unauthenticated"
        return result
    result["subject"] = principal.subject
    bot_binding = None
    if principal.kind == "bot":
        bindings = [binding for binding in policy.bot_bindings if binding.subject == principal.subject]
        if (len(bindings) != 1 or principal.login_verified is not True
                or (principal.key_id, principal.login, principal.device_id, principal.capability)
                != (bindings[0].key_id, bindings[0].login, bindings[0].device_id, bindings[0].capability)):
            result["reason"] = "bot_binding_unverified"
            return result
        bot_binding = bindings[0]
    if not _text(bank_id) or not isinstance(operation, str) or operation not in OPERATIONS:
        result["reason"] = "invalid_request"
        return result
    if type(recall_scope) is not str or recall_scope != "facts":
        result["reason"] = "unsupported_recall_scope"
        return result
    result["constraints"] = {"recall_scope": "facts"} if operation == "recall" else {}
    bank = next((bank for bank in policy.banks if bank.bank_id == bank_id), None)
    if bank is None:
        result["reason"] = "not_granted"
        return result
    if emergency is not None:
        if (principal.kind == "management" and grant_id is None and operation == "recall"
                and isinstance(emergency, EmergencyRead) and emergency.audit_committed is True
                and all(_text(x) for x in (emergency.audit_id, emergency.actor_subject, emergency.bank_id, emergency.reason))
                and emergency.actor_subject == principal.subject and emergency.bank_id == bank_id
                and _utc(emergency.starts_at) and _utc(emergency.expires_at)
                and emergency.starts_at <= now < emergency.expires_at):
            result.update(allowed=True, reason="emergency_read", audit_id=emergency.audit_id,
                          valid_until=emergency.expires_at.isoformat(), relationship="management")
        else:
            result["reason"] = "emergency_unverified"
        return result
    if principal.kind == "management":
        result["reason"] = "not_granted"
        return result
    if grant_id is not None and not _text(grant_id):
        result["reason"] = "invalid_request"
        return result
    if grant_id is None and (bank.owner_subject != principal.subject or bank.owner_kind != principal.kind
                             or (bot_binding is not None and bot_binding.home_bank != bank_id)):
        result["reason"] = "grant_reference_required"
        return result
    matches = (grant for grant in policy.grants if grant.subject == principal.subject and grant.subject_kind == principal.kind and grant.bank_id == bank_id
               and (grant_id is None or grant.grant_id == grant_id) and not grant.revoked
               and grant.starts_at <= now and (grant.permanent or now < grant.expires_at)
               and operation in grant.operations)
    grant = next(matches, None)
    if grant is None:
        result["reason"] = "not_granted"
        return result
    result.update(allowed=True, reason="explicit_grant", grant_id=grant.grant_id,
                  valid_until=None if grant.permanent else grant.expires_at.isoformat(),
                  relationship="owner" if (bank.owner_subject, bank.owner_kind) == (principal.subject, principal.kind) else "grantee")
    return result

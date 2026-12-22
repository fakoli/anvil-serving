"""Bounded serving-owner bank and access journeys.

Connect, account and bot authority is resolved from witnessed policy state;
root-local provisioning verifies that the caller is the serving owner.
"""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import re
import secrets

from . import plans
from .policy import Grant, OPERATIONS, Principal, decide
from .receipts import Scope
from .store import StoreError, _canonical

_LIMIT = 100
_WARNING = "Expiry or revocation cannot retract content already returned."


def _now():
    return datetime.now(timezone.utc)


def _environment():
    from .owner_config import load_owner
    store, actor, backend = load_owner()
    store._root()
    document = store._document()
    store._actor(actor, document)
    return store, actor, backend, document


def _name(value):
    if type(value) is not str or not 1 <= len(value) <= 256 or not value.strip():
        raise StoreError("invalid policy identifier")
    return value


def _duration(value):
    if type(value) is not str:
        raise StoreError("duration is required")
    match = re.fullmatch(r"([1-9][0-9]{0,5})([mhd])", value)
    if not match:
        raise StoreError("invalid duration")
    seconds = int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]]
    if seconds > 365 * 86400:
        raise StoreError("duration exceeds one year")
    return timedelta(seconds=seconds)


def _subject(document, snapshot, principal):
    """Return only enrolled active humans or bots, never unbound identities."""
    _name(principal)
    bindings = [item for item in document.get("humans", []) if principal in {item["principal"], item["subject"]}]
    bots = [item for item in snapshot.bot_bindings if item.subject == principal]
    if len(bindings) + len(bots) != 1:
        raise StoreError("principal is not uniquely enrolled")
    if bindings:
        subject = bindings[0]["subject"]
        if subject in document["withdrawn"]:
            raise StoreError("principal is withdrawn")
        return Principal(subject, "human", True)
    bot = bots[0]
    return Principal(bot.subject, "bot", True, bot.key_id, bot.login, bot.device_id, bot.capability, True)


def _rows(document, snapshot, now, *, bank=None, principal=None, history=False):
    rows = []
    for grant in snapshot.grants:
        if bank is not None and grant.bank_id != bank:
            continue
        if principal is not None and grant.subject != principal:
            continue
        if not history and (grant.revoked or (grant.expires_at is not None and grant.expires_at <= now)):
            continue
        try:
            actor = _subject(document, snapshot, grant.subject)
            active = [op for op in sorted(grant.operations)
                      if decide(snapshot, actor, grant.bank_id, op, now=now, grant_id=grant.grant_id)["allowed"]]
            bound = True
        except StoreError:
            active, bound = [], False
        rows.append({"grant_id": grant.grant_id, "principal": grant.subject, "kind": grant.subject_kind,
                     "bank": grant.bank_id, "operations": sorted(grant.operations),
                     "starts_at": grant.starts_at.isoformat(),
                     "expires_at": None if grant.expires_at is None else grant.expires_at.isoformat(),
                     "permanent": grant.permanent, "revoked": grant.revoked,
                     "policy_binding_present": bound, "policy_effective_operations": active,
                     "credential_status": "unverified"})
    rows.sort(key=lambda row: (not row["policy_effective_operations"], row["grant_id"]))
    return rows


def _scope_dict(scope):
    return asdict(scope)


def _grant_from(value):
    if type(value) is not dict or set(value) != {"grant_id", "subject", "subject_kind", "bank_id", "starts_at", "operations", "expires_at", "permanent", "revoked"}:
        raise StoreError("invalid saved policy plan")
    try:
        item = dict(value)
        item["starts_at"] = datetime.fromisoformat(item["starts_at"])
        item["expires_at"] = None if item["expires_at"] is None else datetime.fromisoformat(item["expires_at"])
        item["operations"] = frozenset(item["operations"])
        return Grant(**item)
    except (ValueError, TypeError, KeyError) as exc:
        raise StoreError("invalid saved policy plan") from exc


def _check_fleet_grant(snapshot, grant, *, existing=False):
    """Keep fixed fleet access separate from explicit, revocable bot grants."""
    if grant.bank_id != "fleet-imported":
        return
    if (grant.subject_kind != "bot"
            or (grant.permanent and grant.expires_at is not None)
            or (not grant.permanent and (grant.expires_at is None
                or (not existing and not timedelta(0) < grant.expires_at - grant.starts_at <= timedelta(hours=24))))
            or not grant.operations or not grant.operations <= {"recall", "retain"}
            or not any(bank.bank_id == grant.bank_id and bank.owner_kind == "service" for bank in snapshot.banks)
            or not any(binding.subject == grant.subject and binding.home_bank != grant.bank_id
                       for binding in snapshot.bot_bindings)):
        raise StoreError("fleet import access is protected")


def _revocable_grant(snapshot, grant_id):
    matches = [grant for grant in snapshot.grants if grant.grant_id == grant_id]
    if len(matches) != 1 or matches[0].revoked:
        raise StoreError("grant unavailable")
    _check_fleet_grant(snapshot, matches[0], existing=True)
    return matches[0]


def _deadline(value):
    # Require a calendar date and explicit offset, even on a host with local TZ.
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-5][0-9]"
                        r"(?::[0-5][0-9](?:[.][0-9]{1,6})?)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
                        _name(value)):
        raise StoreError("deadline requires an explicit UTC offset")
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise StoreError("invalid extension deadline") from exc


def extension_horizon(bank_id):
    return timedelta(days=7 if bank_id == "fleet-imported" else 365)


def _extension(document, snapshot, now, reference, deadline):
    current = _revocable_grant(snapshot, reference)
    actor = _subject(document, snapshot, current.subject)
    horizon = extension_horizon(current.bank_id)
    if (current.permanent or not current.starts_at <= now < current.expires_at < deadline <= now + horizon
            or not all(decide(snapshot, actor, current.bank_id, op, now=now, grant_id=reference)["allowed"]
                       for op in current.operations)):
        raise StoreError("only active grants can be extended to a later bounded deadline")
    return current, replace(current, expires_at=deadline)


def _confirmation(store, actor, command, receipt, now, snapshot, document):
    plan = plans.load(store.receipts, receipt)
    if set(plan) != {"command", "action", "payload", "scope"} or plan["command"] != command:
        raise StoreError("policy plan does not match command")
    action = plan["action"]
    if (command, action) not in {("access grant", "grant"), ("access extend", "extend"), ("access revoke", "revoke")}:
        raise StoreError("invalid saved policy plan")
    try:
        scope = Scope(**plan["scope"])
        payload = _name(plan["payload"]) if action == "revoke" else _grant_from(plan["payload"])
        precommit = None
        if action == "grant":
            _check_fleet_grant(snapshot, payload)
            if not payload.permanent and now >= payload.expires_at:
                raise StoreError("grant expired before confirmation")
        elif action == "extend":
            previous, expected = _extension(document, snapshot, now, payload.grant_id, payload.expires_at)
            if expected != payload:
                raise StoreError("extension scope changed")
            # Applying can wait behind a concurrent writer. Do not resurrect a loan.
            def precommit():
                return previous.starts_at <= _now() < previous.expires_at
        else:
            _revocable_grant(snapshot, payload)
        result = store.apply(actor, action, payload, receipt=receipt, scope=scope, now=now, precommit=precommit)
    except (ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, StoreError):
            raise
        raise StoreError("policy confirmation unavailable") from exc
    document = store._document()
    snapshot = store.snapshot()
    if str(document["revision"]) != result["revision"] or snapshot.revision != result["revision"]:
        raise StoreError("policy changed during confirmation readback")
    if action == "extend":
        if payload not in snapshot.grants:
            raise StoreError("extension readback unavailable")
        return {"applied": True, "receipt": receipt, "revision": result["revision"],
                "grant_id": payload.grant_id, "expires_at": payload.expires_at.isoformat(),
                "previous_expires_at": previous.expires_at.isoformat(), "warning": _WARNING}
    residual = []
    if action == "revoke":
        revoked = next((grant for grant in snapshot.grants if grant.grant_id == payload), None)
        if revoked is None or not revoked.revoked:
            raise StoreError("revocation readback unavailable")
        rows = _rows(document, snapshot, now, bank=revoked.bank_id, principal=revoked.subject)
        residual = [row["grant_id"] for row in rows if row["policy_effective_operations"]]
    return {"applied": True, "receipt": receipt, "revision": result["revision"],
            "grant_id": payload.grant_id if action == "grant" else payload,
            "residual_grant_ids": residual[:_LIMIT], "residual_truncated": len(residual) > _LIMIT,
            "credential_status": "unverified", "warning": _WARNING}


def run(command, **options):
    """Run a scoped owner journey; mutations require a persisted preview receipt."""
    if command not in {"bank create", "bank check", "bank show", "access show", "access grant", "access extend", "access revoke", "notes transfer", "notes publish"}:
        raise StoreError("unsupported owner command")
    store, actor, backend, document = _environment()
    snapshot = store.snapshot()
    if snapshot.revision != str(document["revision"]):
        raise StoreError("policy changed during inspection")
    now = _now()
    if command == "notes publish":
        from . import publication_jobs
        from .refresh_owner import run_owner
        if set(options) == {"confirm", "receipt"} and options["confirm"] is True:
            try:
                plans.load(store.receipts, options["receipt"])
            except plans.PlanNotFound:
                # A refresh job receipt is separate from the enablement
                # preview. This path has no dispatch operation.
                return publication_jobs.settle(store, actor, backend, options["receipt"])
        result = run_owner(store, actor, snapshot, now, **options)
        if result["status"] == "owner_authorized":
            try:
                jobs = publication_jobs.dispatch(store, actor, backend, result["receipt"])
            except Exception:
                # Consent is durable even if the worker lost its acknowledgment.
                jobs = {"status": "unresolved"}
            result["jobs"] = jobs
            result["content_written"] = (None if jobs["status"] == "unresolved" else bool(jobs.get("applied")))
        return result
    if command == "bank check":
        from .quality_owner import check
        if set(options) != {"set"}:
            raise StoreError("an approved question set is required")
        return check(store, snapshot, options["set"])
    if command == "notes transfer":
        from .transfer import run_owner
        if set(options) == {"retire_copy"}:
            _name(options["retire_copy"])
        elif set(options) == {"plan"}:
            _name(options["plan"])
        elif set(options) == {"confirm", "receipt"} and options["confirm"] is True:
            _name(options["receipt"])
        else:
            raise StoreError("invalid transfer request")
        return run_owner(store, actor, snapshot, **options)
    if command == "bank create":
        from .enrollment import create
        return create(store, actor, snapshot, now, backend=backend, **options)
    if command == "bank show":
        if set(options) - {"bank", "receipt"}:
            raise StoreError("invalid bank inspection")
        bank_id, receipt = options.get("bank"), options.get("receipt")
        if bank_id is not None:
            _name(bank_id)
        banks = [bank for bank in snapshot.banks if bank_id is None or bank.bank_id == bank_id]
        if bank_id is not None and not banks:
            raise StoreError("bank unavailable")
        items = [{"bank": bank.bank_id, "owner": bank.owner_subject, "owner_kind": bank.owner_kind,
                  "grant_count": sum(grant.bank_id == bank.bank_id for grant in snapshot.grants),
                  "recovery": "unverified"} for bank in banks[:_LIMIT]]
        if bank_id is not None:
            from .health import bank_health
            items[0]["health"] = bank_health(backend, bank_id)
        result = {"revision": snapshot.revision, "banks": items, "truncated": len(banks) > _LIMIT}
        if receipt is not None:
            from .receipts import ReceiptError
            try:
                result["receipt"] = store.receipts.show(receipt, actor=actor.subject)
            except ReceiptError:
                from .refresh import inspect_owner
                result["receipt"] = inspect_owner(receipt, store, actor)
            else:
                if result["receipt"]["status"] in {"unknown", "applied"}:
                    from .transfer import status
                    transfer = status(store, actor, receipt)
                    if transfer is not None:
                        result["transfer"] = transfer
                        result["receipt"] = store.receipts.show(receipt, actor=actor.subject)
        return result
    if command == "access show":
        if set(options) - {"bank", "principal"}:
            raise StoreError("invalid access inspection")
        bank_id, principal = options.get("bank"), options.get("principal")
        if bank_id is not None:
            _name(bank_id)
        result = {"revision": snapshot.revision}
        if principal is not None:
            _name(principal)
            # Withdrawn identities stay reserved in the witnessed document
            # but deliberately disappear from the active bot catalog.
            subjects = [item["subject"] for item in document.get("humans", [])
                        if principal in {item["principal"], item["subject"]}]
            subjects.extend(item["subject"] for item in document["bots"] if item["subject"] == principal)
            if len(subjects) != 1:
                raise StoreError("principal is not uniquely enrolled")
            principal = subjects[0]
            result.update(principal=principal, withdrawn=principal in document["withdrawn"])
        rows = _rows(document, snapshot, now, bank=bank_id, principal=principal, history=True)
        return {**result, "grants": rows[:_LIMIT], "truncated": len(rows) > _LIMIT}
    if options.get("confirm") is True:
        if set(options) != {"confirm", "receipt"}:
            raise StoreError("confirmation accepts only its receipt")
        return _confirmation(store, actor, command, options["receipt"], now, snapshot, document)
    if "confirm" in options or "receipt" in options:
        raise StoreError("invalid mutation preview")
    if command == "access grant":
        if set(options) - {"bank", "principal", "duration", "permanent", "operations"}:
            raise StoreError("invalid grant preview")
        bank_id = _name(options.get("bank"))
        if not any(bank.bank_id == bank_id for bank in snapshot.banks):
            raise StoreError("bank unavailable")
        principal = _subject(document, snapshot, options.get("principal"))
        permanent = options.get("permanent", False)
        if type(permanent) is not bool or (permanent and "duration" in options):
            raise StoreError("choose permanent or a duration")
        deadline = None if permanent else now + _duration(options.get("duration"))
        operations = options.get("operations", ["recall"])
        if (type(operations) is not list or not operations or any(type(op) is not str for op in operations)
                or len(operations) != len(set(operations)) or not set(operations) <= OPERATIONS):
            raise StoreError("invalid grant operations")
        payload = Grant("grant-" + secrets.token_hex(16), principal.subject, principal.kind, bank_id, now,
                        frozenset(operations), expires_at=deadline, permanent=permanent)
        _check_fleet_grant(snapshot, payload)
        existing = _rows(document, snapshot, now, bank=bank_id, principal=principal.subject)
        remaining = [] if permanent else _rows(document, snapshot, deadline, bank=bank_id, principal=principal.subject)
        if len(existing) >= _LIMIT:
            raise StoreError("too many existing grants for a complete preview")
        result = {"grant_id": payload.grant_id, "bank": bank_id, "principal": principal.subject,
                  "operations": sorted(operations), "expires_at": None if deadline is None else deadline.isoformat(),
                  "existing": existing[:_LIMIT], "after_expiry": remaining[:_LIMIT], "warning": _WARNING}
        action = "grant"
    elif command == "access extend":
        if set(options) != {"grant", "until"}:
            raise StoreError("extension requires one grant and a deadline")
        grant, payload = _extension(document, snapshot, now, _name(options["grant"]), _deadline(options["until"]))
        result = {"grant_id": grant.grant_id, "bank": grant.bank_id, "principal": grant.subject,
                  "operations": sorted(grant.operations), "previous_expires_at": grant.expires_at.isoformat(),
                  "expires_at": payload.expires_at.isoformat(), "warning": _WARNING}
        action = "extend"
    else:
        if set(options) != {"grant"}:
            raise StoreError("invalid revoke preview")
        payload = _name(options["grant"])
        grant = _revocable_grant(snapshot, payload)
        existing = _rows(document, snapshot, now, bank=grant.bank_id, principal=grant.subject)
        remaining = [row for row in existing if row["grant_id"] != payload]
        result = {"grant_id": payload, "existing": existing[:_LIMIT], "truncated": len(existing) > _LIMIT,
                  "after_revoke": remaining[:_LIMIT], "after_revoke_truncated": len(remaining) > _LIMIT,
                  "warning": _WARNING}
        action = "revoke"
    receipt, scope = store.preview(actor, action, payload, expected_revision=snapshot.revision,
                                   expires_at=int(now.timestamp()) + 300)
    plans.save(store.receipts, receipt, {"command": command, "action": action,
               "payload": _canonical(payload), "scope": _scope_dict(scope)})
    return {"applied": False, "receipt": receipt, "revision": snapshot.revision, **result}

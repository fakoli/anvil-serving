"""Receipt-bound enrollment via installed Connect and bot authorities."""
from __future__ import annotations

import os
from pathlib import Path
import re
import secrets

from ..memory_access import BANK
from . import plans
from .policy import OPERATIONS, decide
from .receipts import Scope
from .store import StoreError, _decode, _hash

_PROFILES = Path("/etc/anvil-serving/memory-enrollment.json")


def _profile(principal):
    from .owner_config import _private_file

    config = _decode(_private_file(_PROFILES))
    if (type(config) is not dict or set(config) != {"schema", "profiles"}
            or config["schema"] != "anvil-memory-enrollment/v1"
            or type(config["profiles"]) is not list or len(config["profiles"]) > 256):
        raise StoreError("invalid enrollment profiles")
    matches = [row for row in config["profiles"] if row["principal"] == principal]
    if len(matches) != 1 or matches[0]["kind"] not in ("human", "bot"):
        raise StoreError("unique enrollment profile required")
    return matches[0]


def _authority(kind):
    if kind == "human":
        from . import human
        return human
    if kind == "bot":
        from . import bot
        return bot
    raise StoreError("unsupported enrollment")


def _scope(actor, revision, profile, plan):
    return Scope(actor.subject, "bank-create", "enroll." + plan["attempt"], revision,
                 plan["prepared"]["identity_sha256"], _hash([profile, plan]))


def _readers(snapshot, prepared, kind):
    bank, subject = prepared["bank"], prepared["subject"]
    operations = prepared["operations"]
    if (type(bank) is not str or not BANK.fullmatch(bank)
            or bank == "fleet-imported" or not isinstance(subject, str) or not subject
            or type(operations) is not list or not operations or len(set(operations)) != len(operations)
            or not set(operations) <= OPERATIONS or not re.fullmatch("[0-9a-f]{64}", prepared["identity_sha256"])
            or any(b.bank_id == bank and (b.owner_subject, b.owner_kind) != (subject, kind) for b in snapshot.banks)):
        raise StoreError("invalid or conflicting enrollment")
    readers = {g.subject for g in snapshot.grants if g.bank_id == bank and not g.revoked}
    readers.add(subject)
    if len(readers) > 100:
        raise StoreError("enrollment audience too large")
    return sorted(readers)


def _verify(store, prepared, kind):
    from .owner import _subject, _now

    document = store._document()
    policy = store.snapshot()
    subject, bank = prepared["subject"], prepared["bank"]
    now = _now()
    identity = _subject(document, policy, subject)
    if (policy.revision != str(document["revision"]) or identity.kind != kind
            or not any(b.bank_id == bank and b.owner_subject == subject and b.owner_kind == kind for b in policy.banks)
            or not any(g.subject == subject and g.bank_id == bank and g.permanent and not g.revoked
                       and g.operations == frozenset(prepared["operations"])
                       and all(decide(policy, identity, bank, op, now=now, grant_id=g.grant_id)["allowed"]
                               for op in g.operations) for g in policy.grants)):
        raise StoreError("enrollment readback unavailable")
    return policy.revision


def _bot_intent(store, actor, profile, prepared, *, receipt=None):
    """Existing credentials or banks require a matching confirmed intent."""
    if profile["kind"] != "bot":
        return
    digest = _hash(["bot-intent", actor.subject, profile, prepared["identity_sha256"]])
    marker = digest[:32]
    if os.path.lexists(plans._path(store.receipts, marker)):
        intent = plans.load(store.receipts, marker)
        previous = store.receipts.show(intent["receipt"], actor=actor.subject)
        if intent["digest"] != digest or previous["status"] not in {"unknown", "applied"}:
            raise StoreError("bot intent unavailable")
    elif prepared["bank_verified"] or prepared["grant_present"]:
        raise StoreError("existing bot requires an earlier confirmed enrollment")
    elif receipt is not None:
        plans.save(store.receipts, marker, {"digest": digest, "receipt": receipt})


def _confirm(store, actor, snapshot, now, receipt):
    import fcntl

    # Serialize attempts including post-timeout reconciliation. The adapters
    # also hold the native deployment/key lock and compare policy revisions.
    fd = os.open(store.receipts.directory, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan = plans.load(store.receipts, receipt)
        if set(plan) != {"principal", "prepared", "attempt"} or store.snapshot().revision != snapshot.revision:
            raise StoreError("stale enrollment")
        profile = _profile(plan["principal"])
        prepared = plan["prepared"]
        scope = _scope(actor, snapshot.revision, profile, plan)
        _readers(snapshot, prepared, profile["kind"])
        authority = _authority(profile["kind"])
        store.receipts.begin(receipt, scope)
        try:
            options = {}
            if profile["kind"] == "bot":
                options["on_verified"] = lambda: _bot_intent(store, actor, profile, prepared, receipt=receipt)
            authority.activate(profile, prepared, store, actor, now, snapshot.revision, **options)
            revision = _verify(store, prepared, profile["kind"])
            store.receipts.reconcile(receipt, scope, outcome="applied")
        except Exception:
            # A fresh preview must reconcile the protected bank marker,
            # authority and current route. Never replay an uncertain request.
            raise StoreError("enrollment uncertain; inspect receipt and repeat preview") from None
        return {"applied": True, "status": "verified", "bank": prepared["bank"], "revision": revision,
                "receipt": receipt, "policy_verified": True, "client_verified": False,
                "next": "Verify access from the enrolled client."}
    finally:
        os.close(fd)


def create(store, actor, snapshot, now, *, backend=None, **options):
    if set(options) == {'rehearsal'}:
        from .rehearsal import run as run_rehearsal
        return run_rehearsal(options['rehearsal'])
    if set(options) == {'template'}:
        from .templates import create as create_template
        return create_template(store, actor, snapshot, now, backend, template=options['template'])
    if set(options) == {'confirm', 'receipt'} and options['confirm'] is True:
        saved = plans.load(store.receipts, options['receipt'])
        if saved.get('action') == 'role-template':
            from .templates import create as create_template
            return create_template(store, actor, snapshot, now, backend, **options)
    if set(options) == {"confirm", "receipt"} and options["confirm"] is True:
        return _confirm(store, actor, snapshot, now, options["receipt"])
    principal = options.get("principal")
    if (set(options) != {"principal"} or type(principal) is not str
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", principal)):
        raise StoreError("one installed principal required")
    stage = "installed_profile"
    try:
        profile = _profile(principal)
        stage = "connect_identity_and_bank" if profile["kind"] == "human" else "bot_binding_and_bank"
        prepared = _authority(profile["kind"]).prepare(profile, store, actor, now)
        stage = "ownership_and_audience"
        readers = _readers(snapshot, prepared, profile["kind"])
        stage = "prior_enrollment"
        _bot_intent(store, actor, profile, prepared)
    except Exception:
        return {"applied": False, "status": "hold", "phase": stage,
                "next": "Check the installed profile, identity, protected bank ownership and mounted route."}
    if store.snapshot().revision != snapshot.revision:
        raise StoreError("stale enrollment")
    # A receipt tracks one attempt. Bank ownership is stable across attempts
    # and is reconciled by the provisioner before any subsequent mutation.
    plan = {"principal": principal, "prepared": prepared, "attempt": secrets.token_hex(16)}
    scope = _scope(actor, snapshot.revision, profile, plan)
    receipt = store.receipts.create(scope, expires_at=int(now.timestamp()) + 300)
    plans.save(store.receipts, receipt, plan)
    return {"applied": False, "status": "preview", "kind": profile["kind"], "subject": prepared["subject"],
            "bank": prepared["bank"], "operations": prepared["operations"], "potential_readers": readers,
            "existing_bank_verified": prepared.get("bank_verified") is True,
            "required_protection": "sensitive-data:BLOCK", "receipt": receipt, "revision": snapshot.revision,
            "next": "Review the bank and readers before confirming this receipt."}

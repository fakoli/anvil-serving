"""Apply one approved source change through a recovery-qualified adapter.

Only the service calls this module. The adapter must atomically fence dispatch
by the generation, deadline, current source digest/revision and receipt. Its
readback must match the durable write journal, current source, observation
refresh and a fresh independent query. No bare backend PATCH is sufficient.
"""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256

from . import capabilities, plans, publication
from .policy import _utc
from .proposals import _digest, _identifier
from .receipts import Scope
from .store import StoreError


class CurationError(ValueError):
    """A reviewed source change is held or needs read-only reconciliation."""


_DOCUMENT = "/v1/default/banks/{bank_id}/documents/{document_id}"
_FACT = "/v1/default/banks/{bank_id}/memories/{memory_id}"
_PATHS = {"correction": _DOCUMENT, "invalidate": _FACT, "restore": _FACT}


def _approval(service, session, proposal_id):
    reviewer = service._actor(session, human=True)
    record = service._get(proposal_id)
    if (record["action"] not in _PATHS or record["source_bank"] != record["target_bank"]
            or record["status"] != "approved" or record["reviewer"] != reviewer.subject):
        raise ValueError
    decision = Scope(**record["receipt_scope"])
    service.receipts.require_applied(record["receipt"], decision)
    scope = Scope(reviewer.subject, record["action"],
                  "curate-" + _digest([record["source_bank"], record["source_id"]]),
                  decision.policy_revision, record["source_revision"], record["digest"])
    return record, scope


def _fence(service, session, record, *, writing):
    """The generation covers object, reviewer, policy, backend and recovery facts.

    curation_allowed independently reauthorizes the reviewer for the exact
    item and result, including after the original version has been replaced.
    """
    authority = service.authority
    generation = authority.generation()
    now = authority.now()
    deadline = authority.curation_deadline(session, deepcopy(record))
    if (not _identifier(generation) or not _utc(now) or not _utc(deadline) or now >= deadline
            or authority.curation_allowed(session, deepcopy(record)) is not True):
        raise ValueError
    if writing:
        # Owner-only capability information stays inside this service. Human
        # authority is independently checked by use() and the commit fence.
        capability = capabilities.resolve("PATCH", _PATHS[record["action"]], owner=True,
                                          authorized=True, **authority.deployment())
        if not capability or capability["status"] != "available":
            raise ValueError
        service.use(session, record["id"])
    if service._get(record["id"]) != record or not _current(service, session, record, generation, deadline, since=now):
        raise ValueError
    return generation, deadline


def _current(service, session, record, generation, deadline, *, since=None):
    # Receipt reconciliation calls this under its write lock. Reauthorize
    # through the trusted authority without accessing either local store.
    authority = service.authority
    if (service._actor(session, human=True).subject != record["reviewer"]
            or authority.curation_allowed(session, deepcopy(record)) is not True
            or authority.curation_deadline(session, deepcopy(record)) != deadline
            or authority.generation() != generation):
        return False
    now = authority.now()
    return _utc(now) and (since is None or since <= now) and now < deadline


def _binding(fence):
    generation, deadline = fence
    return {"generation": generation, "deadline": deadline.isoformat()}


def _bound(scope, binding):
    return replace(scope, selection_digest=_digest([scope.selection_digest, binding]))


def _stored_binding(service, receipt):
    try:
        binding = plans.load(service.receipts, receipt)
    except StoreError as error:
        if not isinstance(error.__cause__, FileNotFoundError):
            raise
        # Accept only the old record shape when a prior preview used the
        # proposal table. Every new preview uses protected plan storage.
        legacy = service._get(receipt)
        if set(legacy) != {"id", "status", "digest", "curation_binding"} or legacy["status"] != "pending":
            raise ValueError
        binding = legacy["curation_binding"]
    if (type(binding) is not dict or set(binding) != {"generation", "deadline"}
            or not _identifier(binding["generation"]) or type(binding["deadline"]) is not str
            or not _utc(datetime.fromisoformat(binding["deadline"]))):
        raise ValueError
    return binding


def prepare(service, session, proposal_id, *, expires_at):
    """Bind a second, single-use dispatch receipt to the approved decision."""
    try:
        record, scope = _approval(service, session, proposal_id)
        fence = _fence(service, session, record, writing=True)
        binding = _binding(fence)
        if type(expires_at) is not int:
            raise ValueError
        receipt = service.receipts.create(_bound(scope, binding), expires_at=min(expires_at, int(fence[1].timestamp())))
        plans.save(service.receipts, receipt, binding)
        if _fence(service, session, record, writing=True) != fence:
            raise ValueError
        return {"receipt": receipt, "action": record["action"], "applied": False}
    except Exception:
        raise CurationError("source change unavailable or held for recovery") from None


def reconcile(service, session, proposal_id, receipt):
    """Reconcile without another write. Copy corrections need separate decisions."""
    try:
        record, scope = _approval(service, session, proposal_id)
        fence = _fence(service, session, record, writing=False)
        receipts = service.receipts
        scope = _bound(scope, _stored_binding(service, receipt))
        status = receipts.show(receipt, actor=scope.actor)["status"]
        if status == "unknown":
            receipts.require_unknown(receipt, scope)
        else:
            receipts.require_applied(receipt, scope)
        observed = service.authority.curation_readback(session, deepcopy(record), receipt)
        if (type(observed) is not dict or not _identifier(observed.get("revision"))
                or observed["revision"] == record["source_revision"] or observed.get("observations_current") is not True
                or observed.get("query_verified") is not True
                or observed != {"receipt": receipt, "bank": record["source_bank"], "id": record["source_id"],
                                "previous_revision": record["source_revision"], "revision": observed["revision"],
                                "action": record["action"], "observations_current": True, "query_verified": True,
                                "verified_text_sha256": sha256(record["reviewed_text"].encode()).hexdigest()}):
            raise ValueError
        if _fence(service, session, record, writing=False) != fence:
            raise ValueError
        if status == "unknown":
            receipts.reconcile(receipt, scope, outcome="applied",
                               precommit=lambda: _current(service, session, record, *fence))
        receipts.require_applied(receipt, scope)

        def source_guard():
            if _fence(service, session, record, writing=False) != fence:
                raise ValueError
            return fence[1]

        try:
            impact = publication.impact(record["source_bank"], record["source_id"], session,
                                        service.authority, receipts, service.store, source_guard=source_guard)
        except publication.PublicationError:
            source_guard()
            impact = {"status": "unavailable", "unmanaged_copies": "unknown"}
        return {"status": "verified", "receipt": receipt, "action": record["action"], "impact": impact}
    except Exception:
        raise CurationError("source change unresolved or result unavailable") from None


def apply(service, session, proposal_id, receipt):
    """Dispatch at most once. A lost acknowledgment never triggers a retry."""
    try:
        record, scope = _approval(service, session, proposal_id)
        generation, deadline = _fence(service, session, record, writing=True)
        binding = _binding((generation, deadline))
        if _stored_binding(service, receipt) != binding:
            raise ValueError
        scope = _bound(scope, binding)
        service.receipts.begin(receipt, scope)
    except Exception:
        raise CurationError("source change unavailable or stale") from None
    try:
        service.receipts.require_unknown(receipt, scope)
        state = service.receipts.show(receipt, actor=scope.actor)
        expires_at = state["expires_at"]
        if state["status"] != "unknown" or type(expires_at) is not int:
            raise ValueError
        dispatch_deadline = min(deadline, datetime.fromtimestamp(expires_at, timezone.utc))
        if _fence(service, session, record, writing=True) != (generation, deadline):
            raise ValueError
        dispatch = service.authority.apply_curation
        payload = deepcopy(record)
        now = service.authority.now()
        if not _utc(now) or now >= dispatch_deadline or service.receipts._now() >= expires_at:
            raise ValueError
    except Exception:
        try:
            service.receipts.reconcile(receipt, scope, outcome="not_applied")
        except Exception:
            raise CurationError("dispatch withheld; receipt reconciliation unavailable") from None
        raise CurationError("source change withheld before dispatch") from None
    try:
        dispatch(session, payload, receipt, generation=generation, deadline=dispatch_deadline)
    except Exception:
        raise CurationError("source change uncertain; reconcile before retrying") from None
    return reconcile(service, session, proposal_id, receipt)

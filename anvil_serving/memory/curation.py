"""Apply one approved source change through a recovery-qualified adapter.

Only the service calls this module. The adapter must atomically fence dispatch
by the generation, deadline, current source digest/revision and receipt. Its
readback must match the durable write journal, current source, observation
refresh and a fresh independent query. No bare backend PATCH is sufficient.
"""
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256

from . import capabilities, publication
from .policy import _utc
from .proposals import _digest, _identifier, _seal
from .receipts import Scope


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
    if (service._actor(session, human=True).subject != record["reviewer"]
            or service._get(record["id"]) != record
            or authority.curation_deadline(session, deepcopy(record)) != deadline
            or authority.generation() != generation):
        raise ValueError
    end = authority.now()
    if not _utc(end) or not now <= end < deadline:
        raise ValueError
    return generation, deadline


def _binding(fence):
    generation, deadline = fence
    return {"generation": generation, "deadline": deadline.isoformat()}


def _bound(scope, binding):
    return replace(scope, selection_digest=_digest([scope.selection_digest, binding]))


def prepare(service, session, proposal_id, *, expires_at):
    """Bind a second, single-use dispatch receipt to the approved decision."""
    try:
        record, scope = _approval(service, session, proposal_id)
        fence = _fence(service, session, record, writing=True)
        binding = _binding(fence)
        receipt = service.receipts.create(_bound(scope, binding), expires_at=expires_at)
        service.store.create(receipt, _seal({"id": receipt, "status": "pending",
                                             "curation_binding": binding}))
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
        scope = _bound(scope, service._get(receipt)["curation_binding"])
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
            receipts.reconcile(receipt, scope, outcome="applied")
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
        if service._get(receipt)["curation_binding"] != binding:
            raise ValueError
        service.receipts.begin(receipt, _bound(scope, binding))
    except Exception:
        raise CurationError("source change unavailable or stale") from None
    try:
        if _fence(service, session, record, writing=True) != (generation, deadline):
            raise ValueError
        dispatch = service.authority.apply_curation
        payload = deepcopy(record)
    except Exception:
        try:
            service.receipts.reconcile(receipt, _bound(scope, binding), outcome="not_applied")
        except Exception:
            raise CurationError("dispatch withheld; receipt reconciliation unavailable") from None
        raise CurationError("source change withheld before dispatch") from None
    try:
        dispatch(session, payload, receipt, generation=generation, deadline=deadline)
    except Exception:
        raise CurationError("source change uncertain; reconcile before retrying") from None
    return reconcile(service, session, proposal_id, receipt)

"""Receipt-bound subset transfer. No whole-bank or re-extraction fallback.

A deployment adapter must pin the reviewed selection and both banks, guard
authority and object revisions atomically when queuing each job, and retain
job/readback records keyed by receipt. Its export custody expires even if
the coordinator is interrupted. Only screened immutable bytes reach merge.
"""
from copy import deepcopy
from datetime import datetime
import re

from . import plans
from .policy import Principal, _utc, decide
from .receipts import Scope
from .recipes import _digest, _id
from .store import StoreError
from .transfer_archive import MAX_DOCUMENTS, screen_archive

_HASH = re.compile(r"[0-9a-f]{64}")
_PLAN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_REQUIRED = ("subset_export", "merge_import")
_HOLD = {"status": "held_for_recovery", "applied": False, "missing": list(_REQUIRED)}


class TransferError(ValueError):
    """Content-free transfer failure."""


def run_owner(store, actor, snapshot, *, plan=None, confirm=False, receipt=None):
    """Report the installed recovery gate before touching any source or archive."""
    if (actor.kind != "management" or actor.authenticated is not True
            or store.snapshot() != snapshot or type(confirm) is not bool):
        raise StoreError("transfer authority unavailable")
    if confirm:
        if plan is not None or type(receipt) is not str or not re.fullmatch("[a-f0-9]{32}", receipt):
            raise StoreError("invalid transfer receipt")
    elif receipt is not None or type(plan) is not str or not _PLAN.fullmatch(plan):
        raise StoreError("invalid transfer plan")
    # Installed policy storage has no qualified transfer journal. A profile
    # or user-supplied flag can never stand in for a recovery adapter.
    adapter = getattr(store, "transfer_adapter", None)
    if adapter is None:
        return deepcopy(_HOLD)
    service = Transfer(store, actor, adapter)
    return service.confirm(receipt) if confirm else service.preview(plan)


def _validate(plan):
    if (type(plan) is not dict or set(plan) != {"source", "destination", "documents", "archive_sha256",
            "destination_revision", "principal", "revision"}
            or not all(_id(plan[key]) for key in ("source", "destination", "destination_revision", "principal", "revision"))
            or plan["source"] == plan["destination"] or "fleet-imported" in (plan["source"], plan["destination"])
            or type(plan["archive_sha256"]) is not str or not _HASH.fullmatch(plan["archive_sha256"])
            or type(plan["documents"]) is not dict or not 1 <= len(plan["documents"]) <= min(128, MAX_DOCUMENTS)
            or not all(_id(key) and type(value) is str and _HASH.fullmatch(value)
                       for key, value in plan["documents"].items())):
        raise TransferError("invalid transfer selection")


class Transfer:
    """Owner orchestration with separate content authority and recovery."""
    def __init__(self, store, owner, adapter):
        self.store, self.owner, self.adapter = store, owner, adapter
        self.receipts = store.receipts

    def _check(self, record):
        adapter = self.adapter
        plan = record["selection"]
        _validate(plan)
        started = adapter.now()
        generation = adapter.generation()
        if (not _utc(started) or not _id(generation) or self.owner.kind != "management"
                or self.owner.authenticated is not True or adapter.owner_valid(self.owner) is not True
                or adapter.selection(record["name"]) != plan or adapter.approved(deepcopy(plan)) is not True
                or adapter.same_trust(plan["source"], plan["destination"]) is not True
                or any(adapter.recovered(action) is not True for action in _REQUIRED)):
            raise TransferError("transfer authorization unavailable")
        actor = adapter.principal(plan["principal"])
        snapshot = self.store.snapshot()
        if (not isinstance(actor, Principal) or actor.subject != plan["principal"]
                or actor.kind != "human" or snapshot.revision != record["policy"]):
            raise TransferError("transfer authority changed")
        deadline = adapter.deadline(deepcopy(plan))
        if not _utc(deadline):
            raise TransferError("transfer deadline unavailable")
        for bank, operation in ((plan["source"], "source"), (plan["source"], "export"),
                                (plan["destination"], "detail"), (plan["destination"], "retain")):
            reference = None if bank == plan["source"] else adapter.grant(actor, bank, operation)
            decision = decide(snapshot, actor, bank, operation, now=started, grant_id=reference)
            if not decision["allowed"]:
                raise TransferError("transfer not authorized")
            if decision["valid_until"]:
                deadline = min(deadline, datetime.fromisoformat(decision["valid_until"]))
        if (adapter.authorized(actor, deepcopy(plan)) is not True or self.store.snapshot() != snapshot
                or adapter.generation() != generation):
            raise TransferError("transfer authority changed")
        end = adapter.now()
        if not _utc(end) or not started <= end < deadline:
            raise TransferError("transfer expired")
        return generation, deadline

    def _scope(self, record):
        plan = record["selection"]
        return Scope(self.owner.subject, "transfer", "transfer-" + _digest(plan["destination"]),
                     record["policy"], plan["destination_revision"], _digest(record))

    def _ready(self, record):
        guard = self._check(record)
        plan = record["selection"]
        state = self.adapter.inventory(deepcopy(plan))
        if self._check(record) != guard or type(state) is not dict:
            raise TransferError("inventory unavailable")
        if (state.get("source") != plan["documents"] or state.get("revision") != plan["destination_revision"]
                or state.get("existing") is not True or type(state.get("collisions")) is not list):
            raise TransferError("inventory changed")
        return guard, bool(state["collisions"])

    def preview(self, name):
        try:
            if type(name) is not str or not _PLAN.fullmatch(name):
                raise ValueError
            if any(self.adapter.recovered(action) is not True for action in _REQUIRED):
                return deepcopy(_HOLD)
            record = {"name": name, "selection": deepcopy(self.adapter.selection(name)),
                      "policy": self.store.snapshot().revision}
            guard, collision = self._ready(record)
            if collision:
                return {"status": "collision", "applied": False}
            expires = min(int(guard[1].timestamp()), int(self.receipts._now()) + 300)
            record["cleanup_by"] = expires
            receipt = self.receipts.create(self._scope(record), expires_at=expires)
            plans.save(self.receipts, receipt, record)
            if self._check(record) != guard:
                raise ValueError
            plan = record["selection"]
            return {"status": "preview", "receipt": receipt, "source": plan["source"],
                    "destination": plan["destination"], "document_count": len(plan["documents"]),
                    "selection_digest": _digest(plan), "mode": "merge", "overwrite": False, "cleanup_by": expires}
        except Exception:
            raise TransferError("transfer preview unavailable") from None

    def confirm(self, receipt):
        try:
            record = plans.load(self.receipts, receipt)
            guard, collision = self._ready(record)
            if collision:
                return {"status": "collision", "applied": False}
            scope = self._scope(record)
            self.receipts.begin(receipt, scope)
        except Exception:
            raise TransferError("transfer unavailable or stale") from None
        try:
            if self._check(record) != guard or self.receipts._now() >= record["cleanup_by"]:
                raise ValueError
            export = self.adapter.export_subset
        except Exception:
            self.receipts.reconcile(receipt, scope, outcome="not_applied")
            raise TransferError("transfer withheld before export") from None
        try:
            raw = export(receipt, deepcopy(record), guard)
            plan = record["selection"]
            summary = screen_archive(raw, plan["source"], plan["documents"])
            if summary["archive_sha256"] != plan["archive_sha256"]:
                raise ValueError
            if self._ready(record) != (guard, False) or self.receipts._now() >= record["cleanup_by"]:
                raise ValueError
            self.adapter.merge(receipt, deepcopy(record), raw, guard, overwrite=False)
        except Exception:
            raise TransferError("transfer interrupted; reconcile receipt before retry") from None
        return self.reconcile(receipt)

    def reconcile(self, receipt):
        """Poll by existing receipt only. Never export, import or remove sources."""
        try:
            record = plans.load(self.receipts, receipt)
            guard = self._check(record)
            scope = self._scope(record)
            state = self.receipts.show(receipt, actor=self.owner.subject)["status"]
            if state == "unknown":
                self.receipts.require_unknown(receipt, scope)
            else:
                self.receipts.require_applied(receipt, scope)
            job = deepcopy(self.adapter.job(receipt, deepcopy(record)))
            if (self._check(record) != guard or type(job) is not dict or job.get("receipt") != receipt
                    or job.get("selection_digest") != scope.selection_digest):
                raise ValueError
            status = job["status"]
            if status in {"pending", "failed", "partial"} and state == "unknown":
                return {"status": status, "receipt": receipt, "source_retained": True,
                        "cleanup_by": record["cleanup_by"], "verified": False}
            if status != "completed" or job.get("archive_removed") is not True:
                raise ValueError
            plan = record["selection"]
            observed = self.adapter.readback(receipt, deepcopy(plan))
            if (observed != {"destination": plan["destination"], "documents": plan["documents"],
                             "archive_sha256": plan["archive_sha256"], "observation": "independent_readback"}
                    or self._check(record) != guard):
                raise ValueError
            if state == "unknown":
                self.receipts.reconcile(receipt, scope, outcome="applied")
            self.receipts.require_applied(receipt, scope)
            if self._check(record) != guard:
                raise ValueError
            return {"status": "verified_copy", "receipt": receipt, "source_retained": True,
                    "document_count": len(plan["documents"])}
        except Exception:
            raise TransferError("transfer unresolved or readback unavailable") from None

"""Isolated native merge custody. Persist job references, never ZIP bytes."""
from . import plans
from .recipes import _digest, _id
from .transfer_native import NativeTransfer


class Custody:
    def __init__(self, store, owner, authority):
        self.store = store
        self.owner = owner
        self.authority = authority
        self.native = NativeTransfer(authority.origin, authority.token)

    def __getattr__(self, name):
        return getattr(self.authority, name)

    def inventory(self, plan):
        ids = sorted(plan["documents"])
        source = self.native.inventory(plan["source"], ids)
        collisions = self.native.inventory(plan["destination"], ids)
        if source != set(ids):
            raise ValueError
        # The isolated installation attests the frozen destination revision.
        # Original text, chunks and facts are checked from the exported bytes.
        return {"source": plan["documents"], "revision": plan["destination_revision"],
                "existing": True, "collisions": sorted(collisions)}

    def _guard(self, record, expected, *, dispatch=True):
        from .transfer import Transfer
        return (Transfer(self.store, self.owner, self)._check(record, dispatch=dispatch) == expected
                and self.now() < expected[1])

    def export_subset(self, receipt, record, guard):
        plan = record["selection"]
        return self.native.export(plan["source"], sorted(plan["documents"]),
                                  before_dispatch=lambda: self._guard(record, guard))

    @staticmethod
    def _job_key(receipt):
        return _digest(["transfer-job", receipt])[:32]

    def merge(self, receipt, record, raw, guard, *, overwrite):
        if overwrite is not False:
            raise ValueError
        plan = record["selection"]
        if self.native.inventory(plan["destination"], sorted(plan["documents"])):
            raise ValueError
        operation = self.native.merge(plan["destination"], raw,
                                      before_dispatch=lambda: self._guard(record, guard))
        if not _id(operation):
            raise ValueError
        plans.save(self.store.receipts, self._job_key(receipt),
                   {"receipt": receipt, "selection_digest": _digest(record), "operation": operation})

    def job(self, receipt, record):
        saved = plans.load(self.store.receipts, self._job_key(receipt))
        if (saved.get("receipt") != receipt or saved.get("selection_digest") != _digest(record)
                or not _id(saved.get("operation"))):
            raise ValueError
        state = self.native.status(record["selection"]["destination"], saved["operation"])
        return {**saved, "status": state, "local_archive_released": True}

    def readback(self, receipt, record, guard):
        plan = record["selection"]
        return self.native.export(plan["destination"], sorted(plan["documents"]),
                                  before_dispatch=lambda: self._guard(record, guard, dispatch=False))

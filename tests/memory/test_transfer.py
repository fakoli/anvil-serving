"""Real native ZIP and protected receipts, with isolated job and bank state."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
from types import SimpleNamespace

import pytest

from anvil_serving.memory.policy import Bank, Grant, Policy, Principal
from anvil_serving.memory.receipts import ReceiptStore
from anvil_serving.memory.recipes import _digest
from anvil_serving.memory.transfer import Transfer, TransferError, run_owner
from tests.memory.test_transfer_archive import sample_archive

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires protected POSIX storage")
OWNER = Principal("owner", "management", True)
ACTOR = Principal("reader", "human", True)


class Isolated:
    def __init__(self):
        self.raw, bank, documents = sample_archive()
        self.plan = {"source": bank, "destination": "existing-destination", "documents": documents,
                     "archive_sha256": sha256(self.raw).hexdigest(), "destination_revision": "rev1",
                     "principal": ACTOR.subject, "revision": "approved"}
        self.current = datetime.now(timezone.utc)
        self.expires = self.current + timedelta(hours=1)
        self.policy = Policy("7", (Bank(bank, "reader", "human"), Bank(self.plan["destination"], "team", "service")),
            (Grant("source", "reader", "human", bank, self.current, frozenset({"source", "export"}), permanent=True),
             Grant("destination", "reader", "human", self.plan["destination"], self.current,
                   frozenset({"detail", "retain"}), self.expires)))
        self.calls = []
        self.destination = {}
        self.status = "completed"
        self.removed = True
        self.enabled = True
        self.revision = "rev1"

    def now(self):
        return self.current

    def generation(self):
        return "generation1"

    def owner_valid(self, owner):
        return owner == OWNER

    def selection(self, name):
        assert name == "selected"
        return deepcopy(self.plan)

    def approved(self, plan):
        return self.enabled and plan == self.plan

    def authorized(self, actor, plan):
        return actor == ACTOR and plan == self.plan

    def same_trust(self, source, target):
        return (source, target) == (self.plan["source"], self.plan["destination"])

    def recovered(self, action):
        return self.enabled

    def principal(self, subject):
        return ACTOR

    def deadline(self, plan):
        return self.expires

    def grant(self, actor, bank, op):
        return "destination"

    def inventory(self, plan):
        return {"source": self.plan["documents"], "existing": True, "revision": self.revision,
                "collisions": list(set(self.destination) & set(plan["documents"]))}

    def export_subset(self, receipt, record, guard):
        self.calls.append("export")
        self.job_id = receipt
        self.digest = _digest(record)
        self.cleanup_by = record["cleanup_by"]
        return self.raw

    def merge(self, receipt, record, raw, guard, *, overwrite):
        assert receipt == self.job_id and _digest(record) == self.digest and raw == self.raw
        assert overwrite is False
        self.calls.append("merge")
        if self.status == "completed":
            self.destination.update(record["selection"]["documents"])

    def job(self, receipt, record):
        return {"receipt": self.job_id, "selection_digest": self.digest, "status": self.status,
                "archive_removed": self.removed}

    def readback(self, receipt, plan):
        return {"destination": self.plan["destination"], "documents": dict(self.destination),
                "archive_sha256": sha256(self.raw).hexdigest(), "observation": "independent_readback"}


@pytest.fixture
def service(tmp_path):
    adapter = Isolated()
    receipts = ReceiptStore(tmp_path, initialize=True)
    store = SimpleNamespace(receipts=receipts, snapshot=lambda: adapter.policy, transfer_adapter=adapter)
    return Transfer(store, OWNER, adapter)


def test_owner_preview_confirm_merge_and_reconcile(service):
    adapter = service.adapter
    preview = run_owner(service.store, OWNER, adapter.policy, plan="selected")
    assert preview["mode"] == "merge" and preview["overwrite"] is False and not adapter.calls
    receipt = preview["receipt"]
    result = run_owner(service.store, OWNER, adapter.policy, receipt=receipt, confirm=True)
    assert result == service.reconcile(receipt)
    assert result["status"] == "verified_copy" and result["source_retained"]
    assert adapter.cleanup_by == preview["cleanup_by"]
    assert adapter.calls == ["export", "merge"]
    assert service.receipts.show(receipt, actor=OWNER.subject)["status"] == "applied"
    adapter.enabled = False
    with pytest.raises(TransferError):
        service.reconcile(receipt)


def test_recovery_hold_precedes_export_and_no_fallback(service):
    service.adapter.enabled = False
    assert service.preview("selected")["status"] == "held_for_recovery"
    del service.store.transfer_adapter
    assert run_owner(service.store, OWNER, service.adapter.policy, plan="selected")["applied"] is False
    assert service.adapter.calls == []


@pytest.mark.parametrize("failure", ["expired", "disabled", "source", "revision", "authority"])
def test_drift_does_not_start_export(service, failure):
    receipt = service.preview("selected")["receipt"]
    adapter = service.adapter
    if failure == "expired":
        adapter.current = adapter.expires
    if failure == "disabled":
        adapter.enabled = False
    if failure == "source":
        adapter.plan["documents"]["another"] = "b" * 64
    if failure == "revision":
        adapter.revision = "rev2"
    if failure == "authority":
        adapter.policy = replace(adapter.policy, grants=adapter.policy.grants[:1])
    with pytest.raises(TransferError):
        service.confirm(receipt)
    assert adapter.calls == []


def test_collision_is_explicit_and_never_overwrites(service):
    receipt = service.preview("selected")["receipt"]
    service.adapter.destination.update(service.adapter.plan["documents"])
    assert service.preview("selected")["status"] == service.confirm(receipt)["status"] == "collision"
    assert not service.adapter.calls


@pytest.mark.parametrize("status", ["partial", "failed", "pending"])
def test_unfinished_job_is_not_a_copy_and_never_retried(service, status):
    receipt = service.preview("selected")["receipt"]
    service.adapter.status = status
    result = service.confirm(receipt)
    assert result["status"] == status and not result["verified"]
    with pytest.raises(TransferError):
        service.confirm(receipt)
    assert service.adapter.calls == ["export", "merge"]
    assert service.receipts.show(receipt, actor=OWNER.subject)["status"] == "unknown"


@pytest.mark.parametrize("failure", ["malformed", "digest", "cleanup", "lost_ack", "drift"])
def test_archive_or_job_uncertainty_withholds_success(service, failure):
    adapter = service.adapter
    if failure == "digest":
        adapter.plan["archive_sha256"] = "0" * 64
    receipt = service.preview("selected")["receipt"]
    if failure == "malformed":
        adapter.raw = b"not a zip"
    elif failure == "cleanup":
        adapter.removed = False
    elif failure == "lost_ack":
        merge = adapter.merge
        def lost_ack(*args, **kwargs):
            merge(*args, **kwargs)
            raise TimeoutError
        adapter.merge = lost_ack
    elif failure == "drift":
        export = adapter.export_subset
        def revoke(*args):
            raw = export(*args)
            adapter.enabled = False
            return raw
        adapter.export_subset = revoke
    with pytest.raises(TransferError):
        service.confirm(receipt)
    if failure in {"malformed", "digest", "drift"}:
        assert adapter.calls == ["export"]
    else:
        assert adapter.calls == ["export", "merge"]
    assert service.receipts.show(receipt, actor=OWNER.subject)["status"] == "unknown"
    if failure == "lost_ack":
        assert service.reconcile(receipt)["status"] == "verified_copy"
        assert adapter.calls == ["export", "merge"]

"""Protected proposal storage, transitions, and rollback boundaries."""
from concurrent.futures import ThreadPoolExecutor
import os
import shutil
import threading

import pytest

from anvil_serving.memory.proposal_store import ProposalStore, ProposalStoreError, record_digest
from anvil_serving.memory.receipts import ReceiptStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="protected store requires POSIX")


def record(status="pending", **fields):
    value = {"id": "proposal-1", "status": status, "author": "person", "text": "sensitive content", **fields}
    value["digest"] = record_digest(value)
    return value


@pytest.fixture
def stores(tmp_path):
    receipts = ReceiptStore(tmp_path, initialize=True)
    return receipts, ProposalStore(receipts, initialize=True)


def test_reopen_pending_and_one_way_decision(stores):
    receipts, store = stores
    pending = record()
    store.create("proposal-1", pending)
    reopened = ProposalStore(ReceiptStore(receipts.directory))
    assert reopened.get("proposal-1") == pending
    assert reopened.pending() == ["proposal-1"]
    approved = record("approved", reviewer="owner", reviewed_text="safe")
    reopened.replace("proposal-1", pending["digest"], approved)
    assert ProposalStore(ReceiptStore(receipts.directory)).get("proposal-1") == approved
    assert reopened.pending() == []
    with pytest.raises(ProposalStoreError, match="stale or finalized"):
        reopened.replace("proposal-1", approved["digest"], record("rejected", reviewer="owner"))
    with pytest.raises(ProposalStoreError):
        reopened.create("proposal-1", pending)


def test_review_cannot_change_original_fields_or_use_stale_digest(stores):
    _, store = stores
    before = record()
    store.create("proposal-1", before)
    changed = record("approved", text="replacement")
    with pytest.raises(ProposalStoreError, match="content changed"):
        store.replace("proposal-1", before["digest"], changed)
    with pytest.raises(ProposalStoreError, match="stale"):
        store.replace("proposal-1", "0" * 64, record("rejected"))
    with pytest.raises(ProposalStoreError):
        store.replace("proposal-1", before["digest"], record())
    assert store.get("proposal-1") == before


def test_concurrent_decisions_only_one_wins(stores):
    receipts, store = stores
    before = record()
    store.create("proposal-1", before)
    barrier = threading.Barrier(2)
    def decide(status):
        client = ProposalStore(ReceiptStore(receipts.directory))
        barrier.wait()
        try:
            client.replace("proposal-1", before["digest"], record(status, reviewer="owner"))
            return status
        except ProposalStoreError:
            return "stale"
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(decide, ("approved", "rejected")))
    assert outcomes.count("stale") == 1
    assert store.get("proposal-1")["status"] in {"approved", "rejected"}


def test_database_rollback_and_missing_store_fail_closed(stores, tmp_path):
    receipts, store = stores
    initial = record()
    store.create("proposal-1", initial)
    backup = tmp_path / "before.sqlite3"
    shutil.copy2(store.path, backup)
    store.replace("proposal-1", initial["digest"], record("approved"))
    shutil.copyfile(backup, store.path)
    with pytest.raises(ProposalStoreError, match="identity"):
        ProposalStore(ReceiptStore(receipts.directory))
    with pytest.raises(ProposalStoreError, match="identity"):
        store.get("proposal-1")
    store.path.unlink()
    with pytest.raises(ProposalStoreError):
        ProposalStore(ReceiptStore(receipts.directory))
    with pytest.raises(ProposalStoreError):
        ProposalStore(ReceiptStore(receipts.directory), initialize=True)


def test_malformed_unbounded_and_unsafe_paths_refused(stores, tmp_path):
    receipts, store = stores
    for invalid in (record(status="approved"), {**record(), "text": "x" * (128 * 1024)},
                    {**record(), "digest": "0" * 64}, {**record(), "status": []}):
        with pytest.raises(ProposalStoreError):
            store.create("proposal-1", invalid)
    with pytest.raises(ProposalStoreError):
        store.pending(True)
    with pytest.raises(ProposalStoreError):
        store.create("../escape", record())
    store.path.rename(tmp_path / "other")
    store.path.symlink_to(tmp_path / "other")
    with pytest.raises(ProposalStoreError):
        ProposalStore(ReceiptStore(receipts.directory))


def test_witness_written_before_failed_commit_never_reopens_old_state(stores, monkeypatch):
    receipts, store = stores
    before = record()
    store.create("proposal-1", before)
    def fail_sync():
        raise OSError("injected post-witness failure")
    monkeypatch.setattr(receipts, "_sync_directory", fail_sync)
    with pytest.raises(ProposalStoreError):
        store.replace("proposal-1", before["digest"], record("approved"))
    with pytest.raises(ProposalStoreError, match="identity"):
        store.get("proposal-1")
    with pytest.raises(ProposalStoreError, match="identity"):
        ProposalStore(ReceiptStore(receipts.directory))

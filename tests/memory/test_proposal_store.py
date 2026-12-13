"""Protected proposal storage, transitions, and rollback boundaries."""
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError
import os
import shutil
import sqlite3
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


@pytest.mark.parametrize(("original", "changed"), [(False, 0), (True, 1), (1, 1.0), (1.0, 1)])
def test_review_preserves_json_types_in_nested_immutable_content(stores, original, changed):
    _, store = stores
    before = record(value={"nested": [original]})
    store.create("proposal-1", before)
    with pytest.raises(ProposalStoreError, match="content changed"):
        store.replace("proposal-1", before["digest"], record("approved", value={"nested": [changed]}))
    assert store.get("proposal-1") == before


def test_reader_finishes_before_writer_changes_witness(stores):
    _, store = stores
    before = record()
    store.create("proposal-1", before)
    reader = store._connect()
    identity = store._begin(reader, write=False)
    started = threading.Event()
    def write():
        started.set()
        store.replace("proposal-1", before["digest"], record("approved"))
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(write)
            assert started.wait(2)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.2)
            assert store._witness() == identity
            assert reader.execute("SELECT status FROM proposals").fetchone()[0] == "pending"
            reader.commit()
            future.result(timeout=5)
    finally:
        reader.close()
    assert store.get("proposal-1")["status"] == "approved"


def test_non_rollback_journal_mode_is_rejected(stores):
    receipts, store = stores
    with sqlite3.connect(store.path) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    with pytest.raises(ProposalStoreError, match="journal mode"):
        ProposalStore(ReceiptStore(receipts.directory))
    with pytest.raises(ProposalStoreError, match="journal mode"):
        store.pending()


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

"""Offline contracts for the private deferred memory outbox."""

import os
import sqlite3

import pytest

from anvil_serving.router.memory_outbox import MemoryOutbox, MemoryOutboxError


def outbox_path(tmp_path):
    return tmp_path / "private" / "memory-outbox.sqlite3"


def counts(pending, sending, rejected=0):
    return {"pending": pending, "sending": sending, "rejected": rejected,
            "total": pending + sending + rejected}


def test_fifo_claims_and_acknowledgements_are_atomic(tmp_path):
    with MemoryOutbox(outbox_path(tmp_path)) as outbox:
        first = outbox.enqueue("fleet-imported", {"operation": "retain", "payload": {"n": 1}})
        second = outbox.enqueue("dot", {"operation": "retain", "payload": {"n": 2}})
        third = outbox.enqueue("fleet-imported", {"operation": "retain", "payload": {"n": 3}})
        assert outbox.counts() == counts(3, 0)
        claimed = [outbox.claim_next(), outbox.claim_next()]
        assert [(entry.entry_id, entry.bank, entry.body["payload"]["n"]) for entry in claimed] == [
            (first, "fleet-imported", 1), (second, "dot", 2),
        ]
        # A subsequent retain for the first bank cannot pass its unacknowledged
        # predecessor, even if another bank has already been claimed.
        assert outbox.claim_next() is None
        outbox.acknowledge(first)
        third_entry = outbox.claim_next()
        assert (third_entry.entry_id, third_entry.bank, third_entry.body["payload"]["n"]) == (third, "fleet-imported", 3)
        claimed.append(third_entry)
        assert outbox.claim_next() is None
        assert outbox.counts() == counts(0, 2)
        for entry in claimed[1:]:
            outbox.acknowledge(entry.entry_id)
        assert outbox.counts() == counts(0, 0)


def test_claimed_entry_is_stranded_across_restart_and_never_replayed(tmp_path):
    path = outbox_path(tmp_path)
    with MemoryOutbox(path) as outbox:
        claimed_id = outbox.enqueue("fleet-imported", {"opaque": "first"})
        outbox.enqueue("fleet-imported", {"opaque": "second"})
        assert outbox.claim_next().entry_id == claimed_id
    with MemoryOutbox(path) as outbox:
        assert outbox.counts() == counts(1, 1)
        # The later same-bank item is blocked by the stranded sender record.
        assert outbox.claim_next() is None


def test_invalid_or_full_enqueue_has_no_partial_row(tmp_path):
    with MemoryOutbox(outbox_path(tmp_path), max_entries=1) as outbox:
        with pytest.raises(MemoryOutboxError):
            outbox.enqueue("not/a-bank", {"opaque": 1})
        with pytest.raises(MemoryOutboxError):
            outbox.enqueue("fleet-imported", {"opaque": float("nan")})
        assert outbox.counts() == counts(0, 0)
        outbox.enqueue("fleet-imported", {"opaque": 1})
        with pytest.raises(MemoryOutboxError, match="full"):
            outbox.enqueue("fleet-imported", {"opaque": 2})
        assert outbox.counts() == counts(1, 0)


@pytest.mark.skipif(os.name != "posix", reason="owner-only file modes are POSIX-specific")
def test_unsafe_database_and_directory_refuse_before_sqlite(tmp_path):
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    path = directory / "memory-outbox.sqlite3"
    path.write_bytes(b"not a database")
    path.chmod(0o644)
    with pytest.raises(MemoryOutboxError, match="owner-only"):
        MemoryOutbox(path)
    path.unlink()
    path.symlink_to(tmp_path / "other")
    with pytest.raises(MemoryOutboxError, match="regular"):
        MemoryOutbox(path)
    path.unlink()
    directory.chmod(0o755)
    with pytest.raises(MemoryOutboxError, match="directory"):
        MemoryOutbox(path)


def test_corrupt_database_fails_closed(tmp_path):
    path = outbox_path(tmp_path)
    path.parent.mkdir(mode=0o700)
    path.write_bytes(b"corrupt")
    path.chmod(0o600)
    with pytest.raises(MemoryOutboxError, match="unsafe"):
        MemoryOutbox(path)


def test_acknowledgement_rejects_pending_or_unknown_receipts(tmp_path):
    with MemoryOutbox(outbox_path(tmp_path)) as outbox:
        pending = outbox.enqueue("fleet-imported", {"opaque": True})
        with pytest.raises(MemoryOutboxError):
            outbox.acknowledge(pending)
        with pytest.raises(MemoryOutboxError):
            outbox.acknowledge("unknown")
        assert outbox.counts() == counts(1, 0)


def test_has_pending_and_definite_rejection_unblocks_only_that_bank(tmp_path):
    with MemoryOutbox(outbox_path(tmp_path)) as outbox:
        first = outbox.enqueue("fleet-imported", {"opaque": 1})
        second = outbox.enqueue("fleet-imported", {"opaque": 2})
        third = outbox.enqueue("dot", {"opaque": 3})
        assert outbox.has_pending("fleet-imported")
        assert not outbox.has_pending("muse")
        assert outbox.claim_next().entry_id == first
        # The later fleet row remains blocked, while another bank can proceed.
        assert outbox.claim_next().entry_id == third
        outbox.reject_before_send(first)
        assert outbox.counts() == counts(1, 1, 1)
        assert outbox.has_pending("fleet-imported")
        assert outbox.claim_next().entry_id == second
        with pytest.raises(MemoryOutboxError):
            outbox.reject_before_send(first)


def test_sqlite_failure_rolls_back_without_accepting_the_entry(tmp_path, monkeypatch):
    class FailingDatabase:
        def __init__(self, database):
            self.database = database

        def execute(self, sql, *args):
            if sql.startswith("INSERT INTO deferred_retains"):
                raise sqlite3.OperationalError("synthetic failure")
            return self.database.execute(sql, *args)

        def close(self):
            return self.database.close()

    with MemoryOutbox(outbox_path(tmp_path)) as outbox:
        monkeypatch.setattr(outbox, "_db", FailingDatabase(outbox._db))
        with pytest.raises(MemoryOutboxError, match="persistence"):
            outbox.enqueue("fleet-imported", {"opaque": True})
        assert outbox.counts() == counts(0, 0)


def test_secure_delete_and_malformed_row_fail_closed(tmp_path):
    with MemoryOutbox(outbox_path(tmp_path)) as outbox:
        assert outbox._db.execute("PRAGMA secure_delete").fetchone() == (1,)
        entry_id = outbox.enqueue("fleet-imported", {"opaque": True})
        outbox._db.execute("UPDATE deferred_retains SET body='{' WHERE entry_id=?", (entry_id,))
        with pytest.raises(MemoryOutboxError, match="claim failed"):
            outbox.claim_next()
        assert outbox.counts() == counts(0, 1)


def test_predispatch_delay_respects_fifo_and_rejection_releases_capacity(tmp_path):
    with MemoryOutbox(outbox_path(tmp_path), max_entries=3) as outbox:
        first = outbox.enqueue("alpha", {"n": 1})
        outbox.enqueue("alpha", {"n": 2})
        other = outbox.enqueue("beta", {"content": "unique rejected payload"})
        assert outbox.claim_next().entry_id == first
        outbox.retry_before_send(first)
        assert outbox.claim_next().entry_id == other
        outbox.reject_before_send(other)
        assert b"unique rejected payload" not in outbox.path.read_bytes()
        assert outbox.claim_next() is None
        fresh = outbox.enqueue("beta", {"n": 3})
        assert outbox.counts() == counts(3, 0)
        assert outbox.claim_next().entry_id == fresh

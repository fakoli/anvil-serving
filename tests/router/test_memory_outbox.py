"""Offline contracts for the private deferred memory outbox."""

import os
import sqlite3

import pytest

from anvil_serving.router.memory_outbox import MemoryOutbox, MemoryOutboxError


pytestmark = pytest.mark.skipif(os.name != "posix", reason="private outbox requires POSIX storage")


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


def test_commit_returns_receipt_even_if_storage_becomes_unavailable(tmp_path, monkeypatch):
    path = outbox_path(tmp_path)
    with MemoryOutbox(path) as outbox:
        database = outbox._db

        class ChangeModeAfterCommit:
            def execute(self, sql, *args):
                result = database.execute(sql, *args)
                if sql == "COMMIT":
                    path.chmod(0o400)
                return result

        with monkeypatch.context() as patch:
            patch.setattr(outbox, "_db", ChangeModeAfterCommit())
            receipt = outbox.enqueue("first", {"n": 1})
        with pytest.raises(MemoryOutboxError):
            outbox.claim_next()
        path.chmod(0o600)
        assert outbox.claim_next().entry_id == receipt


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


@pytest.mark.parametrize("outcome", ["saved", "no_effect"])
def test_owner_settles_stranded_receipt_only_with_bound_evidence(tmp_path, outcome, monkeypatch):
    import hashlib
    import json
    from anvil_serving.memory.cli import dispatch

    path = tmp_path / "state.retains" / "outbox.sqlite3"
    show = ["outbox", "show", "--queue", str(path)]
    assert dispatch(show).error and not path.exists()
    with MemoryOutbox(path) as outbox:
        with monkeypatch.context() as patch:
            patch.setattr("secrets.token_urlsafe", lambda size: "-" + "x" * 31)
            first = outbox.enqueue("alpha", {"content": "sensitive"})
        assert not first.startswith("-")
        second = outbox.enqueue("alpha", {"content": "next"})
        with outbox.delivery_lock():
            assert outbox.claim_next().entry_id == first
            assert dispatch(show).error
    row, = dispatch(show).data["unconfirmed"]
    assert row["receipt"] == first and "sensitive" not in str(row)
    native = tmp_path / "native"
    native.write_bytes(b"independent operator evidence")
    native.chmod(0o600)
    proof = tmp_path / "receipt"
    proof.write_text(json.dumps({**row, "schema": "memory-outbox-outcome/v1", "outcome": outcome,
                                 "native_evidence": str(native),
                                 "native_evidence_sha256": hashlib.sha256(native.read_bytes()).hexdigest()}))
    proof.chmod(0o600)
    preview = ["outbox", "settle", "--queue", str(path), "--receipt", first, "--proof", str(proof)]
    result = dispatch(preview).data
    assert not result["applied"]
    confirm = [*preview, "--proof-sha256", result["proof_sha256"], "--confirm"]
    assert dispatch([*preview, "--confirm"]).error
    assert dispatch([*preview, "--confirm", "--proof-sha256", "0" * 64]).error
    native.write_bytes(b"changed")
    assert dispatch(confirm).error
    native.write_bytes(b"independent operator evidence")
    with MemoryOutbox(path) as outbox:
        assert outbox.claim_next() is None
        with outbox.delivery_lock():
            assert dispatch(confirm).error
        assert dispatch(confirm).data["applied"]
        assert dispatch(confirm).error
        assert outbox.claim_next().entry_id == second


def test_reserved_directory_never_overlaps_state(tmp_path):
    from anvil_serving.router.memory_outbox import private_outbox_path
    from anvil_serving.router.config import ConfigError, ServerConfig

    state = str(tmp_path / "state")
    for other in (state + ".retains", state + ".retains/outbox.sqlite3"):
        config = ServerConfig(admission_state_path=state, api_keys_path=other)
        with pytest.raises(ConfigError, match="overlaps"):
            private_outbox_path(config, tmp_path / "router.toml")
    assert not (tmp_path / "state.retains").exists()


def test_creation_syncs_directory_and_database_before_receipts(tmp_path, monkeypatch):
    from anvil_serving.router import memory_outbox

    path = outbox_path(tmp_path)
    synced = []
    monkeypatch.setattr(memory_outbox, "_sync_directory", synced.append)
    with MemoryOutbox(path):
        assert synced == [path.parent.parent, path.parent]

@pytest.mark.parametrize("replace_directory", [False, True])
def test_same_mode_replacement_cannot_detach_receipts(tmp_path, replace_directory):
    path = outbox_path(tmp_path)
    with MemoryOutbox(path) as outbox:
        if replace_directory:
            path.parent.rename(tmp_path / "old")
            with pytest.raises(MemoryOutboxError):
                outbox.counts()
            assert not path.parent.exists()
        else:
            path.rename(path.with_suffix(".old"))
        with MemoryOutbox(path) as replacement:
            with pytest.raises(MemoryOutboxError, match="replaced"):
                outbox.enqueue("first", {"n": 1})
            assert replacement.counts() == counts(0, 0)


def test_symlink_ancestor_refused_before_creating_directory(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(MemoryOutboxError, match="canonical"):
        MemoryOutbox(outbox_path(link))
    assert not (target / "private").exists()


@pytest.mark.parametrize("replacement", ["symlink", "fifo", "regular"])
def test_review_reads_only_the_checked_file(tmp_path, monkeypatch, replacement):
    from anvil_serving.memory.outbox import _read_private

    path = tmp_path / "proof"
    path.write_bytes(b"reviewed")
    path.chmod(0o600)
    original = os.open

    def replace_before_open(name, flags, **kwargs):
        if name == path.name:
            saved = path.rename(tmp_path / "prior")
            if replacement == "symlink":
                path.symlink_to(saved)
            elif replacement == "fifo":
                assert flags & os.O_NONBLOCK
                os.mkfifo(path, 0o600)
            else:
                path.write_bytes(b"other")
                path.chmod(0o600)
        return original(name, flags, **kwargs)

    monkeypatch.setattr(os, "open", replace_before_open)
    with pytest.raises((ValueError, OSError, MemoryOutboxError)):
        _read_private(path, 4096)

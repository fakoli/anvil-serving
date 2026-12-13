from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
import sqlite3
import threading

import pytest

from anvil_serving.memory.receipts import ReceiptError, ReceiptStore, Scope

pytestmark = pytest.mark.skipif(os.name != "posix", reason="owner-only storage requires POSIX")


@pytest.fixture
def scope():
    return Scope("owner-1", "grant", "bank-1", "policy-2", "target-4", "a" * 64)


def test_scope_expiry_and_single_use(tmp_path, scope):
    now = [100]
    store = ReceiptStore(tmp_path, initialize=True, clock=lambda: now[0])
    receipt = store.create(scope, expires_at=110)
    for field, value in (("actor", "other"), ("action", "revoke"), ("target", "bank-2"),
                         ("policy_revision", "policy-3"), ("target_revision", "target-5"),
                         ("selection_digest", "b" * 64)):
        with pytest.raises(ReceiptError):
            store.begin(receipt, replace(scope, **{field: value}))
    with pytest.raises(ReceiptError):
        store.show(receipt, actor="other")
    now[0] = 110
    with pytest.raises(ReceiptError):
        store.begin(receipt, scope)
    with pytest.raises(ReceiptError):
        store.create(scope, expires_at=110)


def test_concurrent_confirmations_have_one_winner(tmp_path, scope):
    store = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    receipt = store.create(scope, expires_at=110)
    barrier = threading.Barrier(2)

    def confirm():
        barrier.wait()
        try:
            ReceiptStore(tmp_path, clock=lambda: 100).begin(receipt, scope)
            return "started"
        except ReceiptError:
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: confirm(), range(2))) == ["stale", "started"]
    assert store.show(receipt, actor=scope.actor)["status"] == "unknown"


def test_distinct_previews_cannot_dispatch_to_same_target_concurrently(tmp_path, scope):
    store = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    first = store.create(scope, expires_at=110)
    second = store.create(scope, expires_at=110)
    store.begin(first, scope)
    with pytest.raises(ReceiptError, match="unresolved"):
        store.begin(second, scope)
    assert store.show(second, actor=scope.actor)["status"] == "preview"
    store.reconcile(first, scope, outcome="not_applied")
    store.begin(second, scope)


def test_applied_reconciliation_invalidates_other_previews_for_same_revision(tmp_path, scope):
    store = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    first = store.create(scope, expires_at=110)
    competing = store.create(scope, expires_at=110)
    other_revision = replace(scope, target_revision="target-5")
    newer = store.create(other_revision, expires_at=110)
    store.begin(first, scope)
    store.reconcile(first, scope, outcome="applied")
    assert store.show(competing, actor=scope.actor)["status"] == "stale"
    with pytest.raises(ReceiptError):
        store.begin(competing, scope)
    store.begin(newer, other_revision)


def test_confirmation_samples_clock_under_write_lock(tmp_path, scope):
    def clock():
        # A second writer must already be excluded when confirmation checks
        # its deadline. This also fails if the check moves ahead of BEGIN.
        rival = sqlite3.connect(store.path, isolation_level=None, timeout=0)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                rival.execute("BEGIN IMMEDIATE")
        finally:
            rival.close()
        return 110

    store = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    receipt = store.create(scope, expires_at=110)
    store.clock = clock
    with pytest.raises(ReceiptError, match="expired"):
        store.begin(receipt, scope)
    assert store.show(receipt, actor=scope.actor)["status"] == "preview"


@pytest.mark.parametrize("outcome", ["applied", "not_applied"])
def test_unknown_survives_restart_and_only_reconciles_once(tmp_path, scope, outcome):
    store = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    receipt = store.create(scope, expires_at=110)
    store.begin(receipt, scope)
    restarted = ReceiptStore(tmp_path, clock=lambda: 120)
    assert restarted.show(receipt, actor=scope.actor)["status"] == "unknown"
    with pytest.raises(ReceiptError):
        restarted.begin(receipt, scope)
    with pytest.raises(ReceiptError):
        restarted.reconcile(receipt, replace(scope, target="other"), outcome=outcome)
    restarted.reconcile(receipt, scope, outcome=outcome)
    assert restarted.show(receipt, actor=scope.actor)["status"] == outcome
    with pytest.raises(ReceiptError):
        restarted.reconcile(receipt, scope, outcome=outcome)
    with pytest.raises(ReceiptError):
        restarted.begin(receipt, scope)


def test_storage_and_scope_fail_closed(tmp_path, scope):
    with pytest.raises(ReceiptError):
        replace(scope, target="source text with spaces")
    with pytest.raises(ReceiptError):
        replace(scope, selection_digest="not-a-digest")
    os.chmod(tmp_path, 0o755)
    with pytest.raises(ReceiptError):
        ReceiptStore(tmp_path)
    os.chmod(tmp_path, 0o700)
    (tmp_path / "receipts.sqlite3").symlink_to(tmp_path / "other")
    with pytest.raises(ReceiptError):
        ReceiptStore(tmp_path, initialize=True)


def test_receipt_projection_excludes_scope_and_content(tmp_path, scope):
    store = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    receipt = store.create(scope, expires_at=110)
    assert store.show(receipt, actor=scope.actor) == {"id": receipt, "status": "preview", "expires_at": 110}
    assert (tmp_path / "receipts.sqlite3").stat().st_mode & 0o777 == 0o600


def test_delayed_preview_cannot_reuse_applied_revision(tmp_path, scope):
    store = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    receipt = store.create(scope, expires_at=110)
    store.begin(receipt, scope)
    store.reconcile(receipt, scope, outcome="applied")
    with pytest.raises(ReceiptError, match="stale"):
        ReceiptStore(tmp_path, clock=lambda: 100).create(replace(scope, action="revoke"), expires_at=110)


def test_storage_rejects_unsafe_ancestry_and_substitution(tmp_path, scope):
    parent = tmp_path / "parent"
    directory = parent / "private"
    parent.mkdir(mode=0o700)
    directory.mkdir(mode=0o700)
    parent.chmod(0o777)
    with pytest.raises(ReceiptError, match="ancestor"):
        ReceiptStore(directory)
    parent.chmod(0o700)
    store = ReceiptStore(directory, initialize=True, clock=lambda: 100)
    moved = tmp_path / "moved"
    parent.rename(moved)
    parent.symlink_to(moved, target_is_directory=True)
    with pytest.raises(ReceiptError, match="ancestor"):
        store.create(scope, expires_at=110)
    parent.unlink()
    moved.rename(parent)
    store.path.rename(directory / "original")
    with pytest.raises(ReceiptError):
        ReceiptStore(directory)
    store.path.touch(mode=0o600)
    with pytest.raises(ReceiptError, match="identity"):
        store.create(scope, expires_at=110)


def test_restart_refuses_missing_or_unrelated_database_after_interruption(tmp_path, scope):
    with pytest.raises(ReceiptError):
        ReceiptStore(tmp_path)
    store = ReceiptStore(tmp_path, clock=lambda: 100, initialize=True)
    receipt = store.create(scope, expires_at=110)
    store.begin(receipt, scope)
    original = tmp_path / "original"
    store.path.rename(original)
    with pytest.raises(ReceiptError):
        ReceiptStore(tmp_path)
    with pytest.raises(ReceiptError):
        ReceiptStore(tmp_path, initialize=True)
    assert not store.path.exists()
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    ReceiptStore(other, initialize=True).path.rename(store.path)
    with pytest.raises(ReceiptError, match="identity"):
        ReceiptStore(tmp_path)
    original.replace(store.path)
    assert ReceiptStore(tmp_path).show(receipt, actor=scope.actor)["status"] == "unknown"


def test_restoring_an_older_copy_of_same_database_cannot_replay_dispatch(tmp_path, scope):
    import shutil

    store = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    receipt = store.create(scope, expires_at=110)
    old_copy = tmp_path / "pre-dispatch"
    shutil.copy2(store.path, old_copy)
    store.begin(receipt, scope)
    assert ReceiptStore(tmp_path).show(receipt, actor=scope.actor)["status"] == "unknown"
    shutil.copyfile(old_copy, store.path)
    with pytest.raises(ReceiptError, match="identity"):
        ReceiptStore(tmp_path)
    with pytest.raises(ReceiptError, match="identity"):
        store.begin(receipt, scope)


def test_interrupted_dispatch_commit_requires_reconciliation(tmp_path, scope, monkeypatch):
    store = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    receipt = store.create(scope, expires_at=110)

    def interrupt():
        raise OSError("interrupted between witness replacement and database commit")

    monkeypatch.setattr(store, "_sync_directory", interrupt)
    with pytest.raises(ReceiptError, match="identity update failed"):
        store.begin(receipt, scope)
    with pytest.raises(ReceiptError, match="identity"):
        ReceiptStore(tmp_path)


def test_failed_first_initialization_cleans_its_files_and_can_retry(tmp_path, monkeypatch):
    original = ReceiptStore._connect

    def fail_connect(_self):
        raise sqlite3.OperationalError("injected initialization failure")

    monkeypatch.setattr(ReceiptStore, "_connect", fail_connect)
    with pytest.raises(ReceiptError):
        ReceiptStore(tmp_path, initialize=True)
    assert not (tmp_path / "receipts.identity").exists()
    assert not (tmp_path / "receipts.sqlite3").exists()
    monkeypatch.setattr(ReceiptStore, "_connect", original)
    ReceiptStore(tmp_path, initialize=True)


def test_first_initialization_keeps_preexisting_database(tmp_path):
    database = tmp_path / "receipts.sqlite3"
    database.write_bytes(b"existing")
    with pytest.raises(ReceiptError):
        ReceiptStore(tmp_path, initialize=True)
    assert database.read_bytes() == b"existing"
    assert not (tmp_path / "receipts.identity").exists()


def test_failed_witness_write_removes_only_new_file(tmp_path, monkeypatch):
    original = os.fsync

    def fail_fsync(_fd):
        raise OSError("injected witness failure")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with pytest.raises(ReceiptError):
        ReceiptStore(tmp_path, initialize=True)
    assert not (tmp_path / "receipts.identity").exists()
    monkeypatch.setattr(os, "fsync", original)
    ReceiptStore(tmp_path, initialize=True)


def test_failed_witness_replace_cleans_temporary_and_keeps_preview(tmp_path, scope, monkeypatch):
    store = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    receipt = store.create(scope, expires_at=110)

    def fail_replace(_source, _destination):
        raise OSError("injected replace failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(ReceiptError, match="identity update failed"):
        store.begin(receipt, scope)
    assert not list(tmp_path.glob(".witness-*"))
    assert ReceiptStore(tmp_path).show(receipt, actor=scope.actor)["status"] == "preview"


def test_failed_initialization_does_not_unlink_replaced_file(tmp_path, monkeypatch):
    def replace_then_fail(self):
        self.path.rename(tmp_path / "initial-file")
        self.path.write_bytes(b"replacement")
        raise sqlite3.OperationalError("injected concurrent replacement")

    monkeypatch.setattr(ReceiptStore, "_connect", replace_then_fail)
    with pytest.raises(ReceiptError):
        ReceiptStore(tmp_path, initialize=True)
    assert (tmp_path / "receipts.sqlite3").read_bytes() == b"replacement"


@pytest.mark.parametrize("filename", ["receipts.identity", "receipts.sqlite3"])
def test_fstat_failure_closes_descriptor_and_keeps_unverified_inode(tmp_path, monkeypatch, filename):
    real_open, real_fstat = os.open, os.fstat
    opened = []

    def capture(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path).endswith(filename):
            opened.append(fd)
        return fd

    def fail_target(fd):
        if fd in opened:
            raise OSError("injected fstat failure")
        return real_fstat(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", capture)
        patch.setattr(os, "fstat", fail_target)
        with pytest.raises(ReceiptError) as failure:
            ReceiptStore(tmp_path, initialize=True)
    assert str(failure.value.__cause__) == "injected fstat failure"
    assert len(opened) == 1
    with pytest.raises(OSError):
        real_fstat(opened[0])
    assert (tmp_path / filename).exists()


def test_witness_fdopen_failure_closes_descriptor_and_removes_verified_inode(tmp_path, monkeypatch):
    real_open = os.open
    opened = []

    def capture(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path).endswith("receipts.identity"):
            opened.append(fd)
        return fd

    def fail_fdopen(_fd, *_args, **_kwargs):
        raise OSError("injected fdopen failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", capture)
        patch.setattr(os, "fdopen", fail_fdopen)
        with pytest.raises(ReceiptError) as failure:
            ReceiptStore(tmp_path, initialize=True)
    assert str(failure.value.__cause__) == "injected fdopen failure"
    with pytest.raises(OSError):
        os.fstat(opened[0])
    assert not (tmp_path / "receipts.identity").exists()


def test_cleanup_failure_does_not_mask_initialization_error(tmp_path, monkeypatch):
    from pathlib import Path

    real_unlink = Path.unlink

    def fail_cleanup(path, *args, **kwargs):
        if path.name == "receipts.identity":
            raise OSError("injected cleanup failure")
        return real_unlink(path, *args, **kwargs)

    def fail_connect(_self):
        raise sqlite3.OperationalError("injected primary failure")

    monkeypatch.setattr(Path, "unlink", fail_cleanup)
    monkeypatch.setattr(ReceiptStore, "_connect", fail_connect)
    with pytest.raises(ReceiptError) as failure:
        ReceiptStore(tmp_path, initialize=True)
    assert str(failure.value.__cause__) == "injected primary failure"
    assert (tmp_path / "receipts.identity").exists()
    assert not (tmp_path / "receipts.sqlite3").exists()


def test_reconciliation_precommit_runs_under_lock_and_preserves_unknown_on_refusal(tmp_path, scope):
    store = ReceiptStore(tmp_path, initialize=True, clock=lambda:100)
    receipt = store.create(scope, expires_at=110)
    store.begin(receipt, scope)
    def guard():
        rival = sqlite3.connect(store.path, isolation_level=None, timeout=0)
        try:
            with pytest.raises(sqlite3.OperationalError, match='locked'):
                rival.execute('BEGIN IMMEDIATE')
        finally:
            rival.close()
        return False
    with pytest.raises(ReceiptError, match='authorization changed'):
        store.reconcile(receipt, scope, outcome='applied', precommit=guard)
    assert store.show(receipt, actor=scope.actor)['status'] == 'unknown'
    store.reconcile(receipt, scope, outcome='applied', precommit=lambda: True)
    assert store.show(receipt, actor=scope.actor)['status'] == 'applied'


def test_target_clear_only_fails_for_unresolved_work(tmp_path, scope):
    store = ReceiptStore(tmp_path, initialize=True, clock=lambda:100)
    receipt = store.create(scope, expires_at=110)
    store.require_target_clear(scope.target)
    store.begin(receipt, scope)
    with pytest.raises(ReceiptError, match='unresolved'):
        store.require_target_clear(scope.target)
    store.reconcile(receipt, scope, outcome='not_applied')
    store.require_target_clear(scope.target)

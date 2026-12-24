"""Tests for UsageStore.managed_owner_scope O(1) fast path, tamper detection, and single-flight."""
from __future__ import annotations

import concurrent.futures
import json
import os
import sqlite3
import threading
import uuid
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace

import pytest

from anvil_serving.router import container_owner, usage_store as ledger
from anvil_serving.router.admission import RouterAdmission
from anvil_serving.router.keys import KeyStore
from anvil_serving.router.usage_store import RunOwner, UsageError, UsageStore


def _make_owner(host_domain_id: str, pid: int, ns_inode: int, start_ticks: int = 100) -> RunOwner:
    return RunOwner(
        host_domain_id=host_domain_id,
        boot_id="11111111-1111-4111-8111-111111111111",
        pid_namespace_device=5,
        pid_namespace_inode=ns_inode,
        procfs_pid_namespace_device=5,
        procfs_pid_namespace_inode=ns_inode,
        uid=os.geteuid() if hasattr(os, "geteuid") else 1000,
        user_namespace_device=5,
        user_namespace_inode=4026531837,
        pid=pid,
        start_ticks=start_ticks,
    )


def _init_store_with_dead_runs(tmp_path: Path, monkeypatch, num_dead: int = 20):
    store_dir = tmp_path / "keys"
    store_dir.mkdir(mode=0o700)
    ks_path = store_dir / "keys.sqlite3"
    ks = KeyStore.initialize(str(ks_path))
    usage = UsageStore(ks)
    usage.migrate()
    current_owner = _make_owner("owner_fixture", pid=os.getpid(), ns_inode=900001)

    monkeypatch.setattr(ledger, "_linux_owner", lambda h, target_pid=None, _managed=False: (current_owner, ("/proc",)))
    monkeypatch.setattr(ledger, "_linux_managed_owner", lambda h, target_pid=None: (current_owner, ("/proc",)))
    monkeypatch.setattr(ledger, "observe_run", lambda o, managed=False: "live" if o == current_owner else "dead")

    with ks._write() as db:
        db.execute(
            "INSERT INTO usage_domains(domain_id, coverage_epoch, configuration_revision) VALUES(?,?,?)",
            ("domain_fixture", str(uuid.uuid4()), "config_fixture"),
        )
        dead_ids = []
        for idx in range(num_dead):
            rid = str(uuid.uuid4())
            dead_ids.append(rid)
            dead_owner = _make_owner("owner_fixture", pid=100 + idx, ns_inode=800000 + idx)
            db.execute(
                "INSERT INTO usage_runs VALUES(" + ",".join("?" for _ in range(16)) + ")",
                (
                    rid, "domain_fixture", f"2026-10-01T00:00:{idx % 60:02d}.000000Z",
                    f"2026-10-01T01:00:{idx % 60:02d}.000000Z", "dead",
                    *(getattr(dead_owner, f.name) for f in fields(RunOwner)),
                ),
            )
            db.execute(
                "INSERT INTO usage_coverage_segments VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    str(uuid.uuid4()), "domain_fixture", rid, "config_fixture", 1,
                    f"2026-10-01T00:00:{idx % 60:02d}.000000Z",
                    f"2026-10-01T01:00:{idx % 60:02d}.000000Z", "shutdown", 0,
                ),
            )
        current_run = str(uuid.uuid4())
        db.execute(
            "INSERT INTO usage_runs VALUES(" + ",".join("?" for _ in range(16)) + ")",
            (
                current_run, "domain_fixture", "2026-12-23T00:00:00.000000Z", None, "live",
                *(getattr(current_owner, f.name) for f in fields(RunOwner)),
            ),
        )
        db.execute(
            "INSERT INTO usage_coverage_segments VALUES(?,?,?,?,?,?,?,?,?)",
            (
                str(uuid.uuid4()), "domain_fixture", current_run, "config_fixture", 1,
                "2026-12-23T00:00:00.000000Z", None, None, 0,
            ),
        )
    return ks, usage, current_owner, current_run, dead_ids


def test_managed_owner_scope_single_flight_coalesces_concurrent_burst(tmp_path, monkeypatch):
    _ks, usage, current_owner, current_run, _dead_ids = _init_store_with_dead_runs(tmp_path, monkeypatch, num_dead=10)
    calls = 0
    call_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()
    orig_compute = usage._compute_managed_owner_scope

    # Track waiters deterministically via Condition.wait wrapper instead of sleep.
    waiters_ready = threading.Event()
    waiter_count = 0
    orig_wait = usage._scope_cond.wait

    def counting_wait(*args, **kwargs):
        nonlocal waiter_count
        waiter_count += 1
        if waiter_count >= 15:
            waiters_ready.set()
        return orig_wait(*args, **kwargs)

    monkeypatch.setattr(usage._scope_cond, "wait", counting_wait)

    def slow_compute(*args, **kwargs):
        nonlocal calls
        with call_lock:
            calls += 1
            n = calls
        if n == 1:
            entered.set()
            release.wait(timeout=5.0)
        return orig_compute(*args, **kwargs)

    monkeypatch.setattr(usage, "_compute_managed_owner_scope", slow_compute)

    def invoke(_):
        return usage.managed_owner_scope(
            current_run, current_owner, domain_id="domain_fixture", configuration_revision="config_fixture",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        first = pool.submit(invoke, 0)
        assert entered.wait(timeout=5.0)
        rest = [pool.submit(invoke, i) for i in range(1, 16)]
        assert waiters_ready.wait(timeout=5.0)
        release.set()
        scopes = [first.result(timeout=5.0)] + [f.result(timeout=5.0) for f in rest]

    assert len(scopes) == 16
    assert all(s.run_ids == (current_run,) for s in scopes)
    # Flight 1 serves the first caller; Flight 2 coalesces all 15 waiting callers.
    assert calls == 2


def test_managed_owner_scope_single_flight_raises_distinct_errors_per_waiter(tmp_path, monkeypatch):
    _ks, usage, current_owner, current_run, _dead_ids = _init_store_with_dead_runs(tmp_path, monkeypatch, num_dead=2)
    entered = threading.Event()
    release = threading.Event()
    waiters_ready = threading.Event()
    waiter_count = 0
    orig_wait = usage._scope_cond.wait
    calls = 0

    def counting_wait(*args, **kwargs):
        nonlocal waiter_count
        waiter_count += 1
        if waiter_count >= 4:
            waiters_ready.set()
        return orig_wait(*args, **kwargs)

    monkeypatch.setattr(usage._scope_cond, "wait", counting_wait)

    orig_compute = usage._compute_managed_owner_scope

    def controlled_compute(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            release.wait(timeout=5.0)
            return orig_compute(*args, **kwargs)
        raise UsageError("accounting_unavailable")

    monkeypatch.setattr(usage, "_compute_managed_owner_scope", controlled_compute)

    def invoke(_):
        try:
            return ("ok", usage.managed_owner_scope(
                current_run, current_owner, domain_id="domain_fixture", configuration_revision="config_fixture",
            ))
        except UsageError as exc:
            return ("err", exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        first = pool.submit(invoke, 0)
        assert entered.wait(timeout=5.0)
        rest = [pool.submit(invoke, i) for i in range(1, 5)]
        assert waiters_ready.wait(timeout=5.0)
        release.set()
        assert first.result(timeout=5.0)[0] == "ok"
        outcomes = [f.result(timeout=5.0) for f in rest]

    assert all(kind == "err" and exc.code == "accounting_unavailable" for kind, exc in outcomes)
    # Waiters must not share the exact same exception object across threads.
    assert len({id(exc) for _, exc in outcomes}) == len(outcomes)


def test_managed_owner_scope_dead_run_cache_detects_sidecar_and_dir_tamper_immediately(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("POSIX managed-container custody test")
    ks, usage, current_owner, current_run, dead_ids = _init_store_with_dead_runs(tmp_path, monkeypatch, num_dead=5)
    usage.owner_config = SimpleNamespace(router_owner_backend="managed-container", router_owner_id="owner_fixture")

    gate = Path(str(ks.path) + ".router-writers.lock")
    gate.write_bytes(b"router-managed-store/v1\n")
    os.chmod(gate, 0o600)
    st_store = os.lstat(ks.path)
    st_gate = os.lstat(gate)
    binding = {
        "schema": "router-store-owner/v1",
        "owner_id": "owner_fixture",
        "state_path": str(tmp_path / "admission.router"),
        "store_identity": [st_store.st_dev, st_store.st_ino],
        "gate_identity": [st_gate.st_dev, st_gate.st_ino],
    }
    owner_file = Path(str(ks.path) + ".router-owner")
    owner_file.write_text(json.dumps(binding, sort_keys=True))
    os.chmod(owner_file, 0o600)

    inc_dir = Path(str(ks.path) + ".router-incarnations")
    inc_dir.mkdir(mode=0o700)
    read_calls = 0

    def fake_read(store, row, rev):
        nonlocal read_calls
        read_calls += 1
        p = container_owner.location(store, row["run_id"])
        return json.loads(p.read_text())

    monkeypatch.setattr(container_owner, "read", fake_read)

    (inc_dir / f"{current_run}.json").write_text(
        json.dumps({"phase": "live", "anchor": {"owner_id": "owner_fixture"}})
    )
    os.chmod(inc_dir / f"{current_run}.json", 0o600)
    for rid in dead_ids:
        p = inc_dir / f"{rid}.json"
        p.write_text(json.dumps({"phase": "ready", "anchor": {"owner_id": "owner_fixture"}}))
        os.chmod(p, 0o600)

    # First call populates dead-run cache (1 current + 5 dead = 6 reads)
    scope1 = usage.managed_owner_scope(
        current_run, current_owner, domain_id="domain_fixture", configuration_revision="config_fixture",
    )
    assert scope1.run_ids == (current_run,)
    assert read_calls == 6

    # Second call reuses verified dead-run cache (only current is re-read -> +1 read)
    scope2 = usage.managed_owner_scope(
        current_run, current_owner, domain_id="domain_fixture", configuration_revision="config_fixture",
    )
    assert scope2.run_ids == (current_run,)
    assert read_calls == 7

    # Tamper with .router-incarnations directory permissions -> must fail closed IMMEDIATELY!
    os.chmod(inc_dir, 0o777)
    try:
        with pytest.raises(UsageError):
            usage.managed_owner_scope(
                current_run, current_owner, domain_id="domain_fixture", configuration_revision="config_fixture",
            )
    finally:
        os.chmod(inc_dir, 0o700)

    # Tamper with one dead incarnation sidecar (change phase -> pending): must fail closed IMMEDIATELY!
    tampered = inc_dir / f"{dead_ids[2]}.json"
    tampered.write_text(json.dumps({"phase": "pending", "anchor": {"owner_id": "owner_fixture"}}))
    with pytest.raises(UsageError):
        usage.managed_owner_scope(
            current_run, current_owner, domain_id="domain_fixture", configuration_revision="config_fixture",
        )

    # Restore valid phase -> succeeds again
    tampered.write_text(json.dumps({"phase": "ready", "anchor": {"owner_id": "owner_fixture"}}))
    scope3 = usage.managed_owner_scope(
        current_run, current_owner, domain_id="domain_fixture", configuration_revision="config_fixture",
    )
    assert scope3.run_ids == (current_run,)

    # Unlink a dead incarnation sidecar -> must fail closed IMMEDIATELY!
    tampered.unlink()
    with pytest.raises(UsageError):
        usage.managed_owner_scope(
            current_run, current_owner, domain_id="domain_fixture", configuration_revision="config_fixture",
        )


def test_managed_owner_scope_respects_instance_level_observer_override(tmp_path, monkeypatch):
    _ks, usage, current_owner, current_run, _dead_ids = _init_store_with_dead_runs(tmp_path, monkeypatch, num_dead=2)
    monkeypatch.setattr(usage, "_physical_owner", lambda o: "live" if o == current_owner else "unknown")
    assert usage._uses_default_observer() is False
    with pytest.raises(UsageError):
        usage.managed_owner_scope(
            current_run, current_owner, domain_id="domain_fixture", configuration_revision="config_fixture",
        )


def test_managed_owner_scope_sequential_foreign_run_fails_closed_immediately(tmp_path, monkeypatch):
    ks, usage, current_owner, current_run, _dead_ids = _init_store_with_dead_runs(tmp_path, monkeypatch, num_dead=4)
    assert usage.managed_owner_scope(
        current_run, current_owner, domain_id="domain_fixture", configuration_revision="config_fixture",
    )
    foreign_owner = _make_owner("owner_fixture", pid=9999, ns_inode=900002)
    with ks._write() as db:
        db.execute(
            "INSERT INTO usage_runs VALUES(" + ",".join("?" for _ in range(16)) + ")",
            (
                str(uuid.uuid4()), "domain_fixture", "2026-12-23T00:05:00.000000Z", None, "live",
                *(getattr(foreign_owner, f.name) for f in fields(RunOwner)),
            ),
        )
    with pytest.raises(UsageError):
        usage.managed_owner_scope(
            current_run, current_owner, domain_id="domain_fixture", configuration_revision="config_fixture",
        )


_native_wal = pytest.mark.skipif(
    os.name != "posix"
    or not hasattr(sqlite3.Connection, "setconfig")
    or not hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE")
    or (
        sqlite3.sqlite_version_info < (3, 51, 3)
        and sqlite3.sqlite_version_info not in {(3, 44, 6), (3, 50, 7)}
    ),
    reason="native offline WAL requires POSIX custody, fixed SQLite and setconfig",
)


@_native_wal
def test_run_read_tx_reuses_pooled_wal_reader_and_cleans_up_on_error(tmp_path):
    store_dir = tmp_path / "keys"
    store_dir.mkdir(mode=0o700)
    ks_path = store_dir / "keys.sqlite3"
    ks = KeyStore.initialize(str(ks_path))
    with sqlite3.connect(str(ks_path)) as raw:
        raw.execute("PRAGMA journal_mode=WAL")
    st = os.lstat(ks_path)
    policy_path = Path(str(ks_path) + ".sqlite-policy")
    policy_path.write_text(json.dumps({
        "schema": "router-sqlite-policy/v1",
        "store_identity": [st.st_dev, st.st_ino],
        "journal_mode": "wal",
    }, sort_keys=True, separators=(",", ":")))
    os.chmod(policy_path, 0o600)
    gate_path = Path(str(ks_path) + ".router-writers.lock")
    gate_path.write_bytes(b"")
    os.chmod(gate_path, 0o600)

    owner = RouterAdmission("rev_fixture")
    ks._router_admission = owner
    ks._pool_enabled = True
    try:
        seen_ids = []

        def read_once(db):
            db.row_factory = sqlite3.Row
            seen_ids.append(id(db))
            return db.execute("SELECT 42 AS v").fetchone()["v"]

        assert ks.run_read_tx(read_once) == 42
        assert ks._pooled_reader is not None
        assert ks._pooled_reader.row_factory is None
        assert not ks._pooled_reader.in_transaction

        assert ks.run_read_tx(read_once) == 42
        assert seen_ids[0] == seen_ids[1]

        def failing_read(db):
            db.execute("SELECT * FROM nonexistent_table_xyz")

        with pytest.raises(sqlite3.OperationalError):
            ks.run_read_tx(failing_read)
        assert ks._pooled_reader is None
    finally:
        ks.close_pool()

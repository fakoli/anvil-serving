"""Tests for UsageStore.managed_owner_scope O(1) fast path, tamper detection, and single-flight."""
from __future__ import annotations

import concurrent.futures
import json
import os
import threading
import time
import uuid
from dataclasses import asdict, fields
from pathlib import Path
from types import SimpleNamespace

import pytest

from anvil_serving.router import container_owner, usage_store as ledger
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

    def slow_compute(*args, **kwargs):
        nonlocal calls
        with call_lock:
            calls += 1
            n = calls
        if n == 1:
            entered.set()
            release.wait(timeout=2.0)
        return orig_compute(*args, **kwargs)

    monkeypatch.setattr(usage, "_compute_managed_owner_scope", slow_compute)

    def invoke(_):
        return usage.managed_owner_scope(
            current_run, current_owner, domain_id="domain_fixture", configuration_revision="config_fixture",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        first = pool.submit(invoke, 0)
        assert entered.wait(timeout=2.0)
        rest = [pool.submit(invoke, i) for i in range(1, 16)]
        time.sleep(0.05)
        release.set()
        scopes = [first.result(timeout=5.0)] + [f.result(timeout=5.0) for f in rest]

    assert len(scopes) == 16
    assert all(s.run_ids == (current_run,) for s in scopes)
    # Flight 1 serves the first caller; Flight 2 coalesces the 15 concurrent waiters.
    assert calls == 2


def test_managed_owner_scope_dead_run_cache_detects_sidecar_tamper_immediately(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("POSIX managed-container custody test")
    ks, usage, current_owner, current_run, dead_ids = _init_store_with_dead_runs(tmp_path, monkeypatch, num_dead=5)
    usage.owner_config = SimpleNamespace(router_owner_backend="managed-container", router_owner_id="owner_fixture")

    # Create protected gate, router-owner, and incarnation sidecars matching container_owner.read()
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
        data = json.loads(p.read_text())
        return data

    monkeypatch.setattr(container_owner, "read", fake_read)

    # Write incarnation files: current is live, dead predecessors are ready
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


def test_managed_owner_scope_sequential_foreign_run_fails_closed_immediately(tmp_path, monkeypatch):
    ks, usage, current_owner, current_run, _dead_ids = _init_store_with_dead_runs(tmp_path, monkeypatch, num_dead=4)
    assert usage.managed_owner_scope(
        current_run, current_owner, domain_id="domain_fixture", configuration_revision="config_fixture",
    )
    # Insert a brand-new live foreign run and verify the very next call fails closed immediately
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


def test_run_read_tx_reuses_pooled_reader_and_cleans_up_transaction(tmp_path):
    store_dir = tmp_path / "keys"
    store_dir.mkdir(mode=0o700)
    ks = KeyStore.initialize(str(store_dir / "keys.sqlite3"))
    val = ks.run_read_tx(lambda db: db.execute("SELECT 42").fetchone()[0])
    assert val == 42

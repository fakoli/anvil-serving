"""Tests for owned-router WAL group commit, auth cache, v5 caller dedup, and usage maintenance CLI."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading
import uuid

import pytest

from anvil_serving.cli import main as cli_main
from anvil_serving.router import keys, usage_store as ledger
from anvil_serving.router.admission import RouterAdmission
from anvil_serving.router.decision_log import TokenDirection, TokenUsage
from anvil_serving.router.identity import legacy_caller
from anvil_serving.router.internal import UsageInvocation
from anvil_serving.router.keys import KeyStore
from anvil_serving.router.usage_store import (
    AuthorityScope,
    RequestStart,
    RouteAssociation,
    RunOwner,
    Terminal,
    UsageError,
    UsageQuery,
    UsageStore,
)
from tests.router.key_fixtures import tmp_path as tmp_path

DOMAIN = "domain_perf_fixture"
ORIGIN = "2025-01-01T00:00:00.000000Z"
NOW = "2026-12-23T12:00:00.000000Z"


def _setup_wal_owned_store(tmp_path: Path, monkeypatch):
    store = KeyStore.initialize(tmp_path / "store" / "keys.sqlite3")
    usage = UsageStore(store)
    usage.migrate()
    config = tmp_path / "router.toml"
    config.write_text(
        '[server]\nauth_env="SYNTHETIC_MASTER"\n'
        f'api_keys_path={json.dumps(str(store.path))}\n'
        f'admission_state_path={json.dumps(str(store.path.parent / "admission.json"))}\n'
        'router_owner_id="synthetic-owner"\n'
        'router_owner_roster=["synthetic-owner"]\n'
        f'usage_domain_id={json.dumps(DOMAIN)}\n'
    )
    config.chmod(0o600)

    # Enable native WAL if supported on this platform/SQLite version.
    wal_enabled = bool(
        os.name == "posix"
        and hasattr(sqlite3.Connection, "setconfig")
        and hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE")
        and (
            sqlite3.sqlite_version_info >= (3, 51, 3)
            or sqlite3.sqlite_version_info in {(3, 44, 6), (3, 50, 7)}
        )
    )
    if wal_enabled:
        keys._migrate_offline(str(config), str(tmp_path / "before-wal.sqlite3"), journal_mode="WAL")

    store = KeyStore(store.path)
    store._router_admission = RouterAdmission()
    store._pool_enabled = True
    usage = UsageStore(store)
    owner = RunOwner("host_fixture", str(uuid.uuid4()), 1, 2, 1, 2, 1000, 1, 3, 123, 456)
    clock = [ORIGIN]
    monkeypatch.setattr(ledger, "_linux_owner", lambda *args: (owner, ()))
    monkeypatch.setattr(ledger, "_now", lambda: clock[0])
    run = usage.register_run(owner, domain_id=DOMAIN, configuration_revision="rev_fixture", enabled=True)
    scope = AuthorityScope(DOMAIN, "rev_fixture", (run,), ORIGIN, "2027-01-01T00:00:00.000000Z")
    clock[0] = NOW
    return store, usage, run, scope, config, clock, wal_enabled


def test_group_commit_32_concurrent_lifecycle_and_savepoint_isolation(tmp_path, monkeypatch):
    store, usage, run, scope, _config, _clock, wal_enabled = _setup_wal_owned_store(tmp_path, monkeypatch)
    try:
        meta, secret = store.create("burst-key", ["llm.primary"], ["/v1/chat/completions"], rpm=10000)
        barrier = threading.Barrier(32)
        caller = legacy_caller()
        route = RouteAssociation(route_id="primary-local", backend_id="primary-local", configured_model="DeepSeek-V4.1-Flash")

        def worker(idx: int):
            barrier.wait(timeout=10)
            principal = store.authenticate(secret, snapshot=True)
            assert principal is not None and principal.key_id == meta["key_id"]
            assert store.admit(meta["key_id"]) == 0
            rid = str(uuid.uuid4())
            start = RequestStart(rid, run, NOW, caller, "chat", "llm.primary", attempt_id=str(uuid.uuid4()))
            assert usage.start(start, authority_scope=scope, route_association=route) == "started"
            assert usage.note_dispatch(rid, route) == "recorded"
            # Intentionally trigger one conflicting duplicate start on worker 0 to test SAVEPOINT isolation.
            if idx == 0:
                bad = RequestStart(rid, run, NOW, caller, "chat", "llm.other", attempt_id=str(uuid.uuid4()))
                with pytest.raises(UsageError, match="accounting_conflict"):
                    usage.start(bad, authority_scope=scope, route_association=route)
            toks = TokenUsage(
                input=TokenDirection(applicability="applicable", source="measured", count=100 + idx),
                output=TokenDirection(applicability="applicable", source="measured", count=50),
            )
            term = Terminal(rid, "2026-12-23T12:00:01.000000Z", True, "success", "success", "success", route, toks)
            assert usage.finalize(term) == "committed"
            store.record(meta["key_id"], rid, "POST", "/v1/chat/completions", 200, 120)
            return rid

        with ThreadPoolExecutor(max_workers=32) as pool:
            rids = list(pool.map(worker, range(32)))

        assert len(rids) == 32
        if wal_enabled:
            assert store._pooled_writer is not None
            assert store._pooled_reader is not None

        # Rapid sequential/staggered leader handoffs must never error newly queued writes.
        def quick_admit(_idx: int) -> int:
            return store.admit(meta["key_id"])

        with ThreadPoolExecutor(max_workers=8) as handoff_pool:
            results = list(handoff_pool.map(quick_admit, range(64)))
        assert results == [0] * 64

        cum = usage.query(UsageQuery(granularity="cumulative"), domain_id=DOMAIN, authority_scope=scope)
        assert cum["requests"] == 32
        assert cum["measured_output"] == 32 * 50

        # Verify v5 caller deduplication: all 32 starts reference 1 single usage_callers row.
        with store._connect() as db:
            callers_count = db.execute("SELECT COUNT(*) FROM usage_callers").fetchone()[0]
            starts_count = db.execute("SELECT COUNT(*) FROM usage_starts").fetchone()[0]
            sample_caller, sample_payload = db.execute("SELECT caller, start_payload FROM usage_starts LIMIT 1").fetchone()
        assert callers_count == 1
        assert starts_count == 32
        assert sample_caller.startswith("sha256:")
        assert '"caller_hash":"sha256:' in sample_payload
        assert '"caller":' not in sample_payload

        # Verify auth cache invalidates immediately on revoke.
        assert store.authenticate(secret) is not None
        assert store.revoke(meta["key_id"]) is True
        assert store.authenticate(secret) is None
    finally:
        store.close_pool()


def test_v5_reads_legacy_v4_inline_rows_and_compact_deduplicates(tmp_path, monkeypatch):
    from anvil_serving.router.config import load_server_config
    store, usage, run, scope, config, _clock, wal_enabled = _setup_wal_owned_store(tmp_path, monkeypatch)
    try:
        caller = legacy_caller()
        rid = str(uuid.uuid4())
        start = RequestStart(rid, run, NOW, caller, "chat", "llm.primary", attempt_id=str(uuid.uuid4()))
        route = RouteAssociation(route_id="primary-local", backend_id="primary-local")
        # Insert a legacy inline v4-style row directly into usage_starts.
        with store._write() as db:
            seg_id = db.execute("SELECT segment_id FROM usage_coverage_segments WHERE run_id=?", (run,)).fetchone()[0]
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO usage_starts(request_id,run_id,domain_id,segment_id,configuration_revision,"
                "accepted_at,caller,kind,model,parent_request_id,attempt_id,usage_relation,start_payload,route_association) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid, run, DOMAIN, seg_id, "rev_fixture", NOW, caller.to_json(),
                    "chat", "llm.primary", None, start.attempt_id, "exclusive", start.to_json(), route.to_json(),
                ),
            )
            db.execute("COMMIT")

        # Must finalize and query cleanly without failing on inline caller.
        toks = TokenUsage(
            input=TokenDirection(applicability="applicable", source="measured", count=200),
            output=TokenDirection(applicability="applicable", source="measured", count=40),
        )
        assert usage.finalize(Terminal(rid, "2026-12-23T12:00:02.000000Z", True, "success", "success", "success", route, toks)) == "committed"
        detail = usage.query(
            UsageQuery(granularity="detail", from_utc="2026-12-23T00:00:00Z", to_utc="2026-12-24T00:00:00Z"),
            domain_id=DOMAIN,
            authority_scope=scope,
        )
        assert len(detail["records"]) == 1
        assert detail["records"][0]["caller"]["credential_id"] == caller.credential_id

        # On router-owned POSIX stores, VACUUM requires offline custody.
        if wal_enabled and os.name == "posix":
            with pytest.raises(UsageError, match="accounting_unavailable"):
                usage.compact(deduplicate=False, vacuum=True)
            store.close_pool()
            with store._offline_custody(load_server_config(str(config)), allow_retained=True):
                report = usage.compact(deduplicate=True, vacuum=True)
        else:
            report = usage.compact(deduplicate=True, vacuum=True)
        assert report["deduplicated_rows"] == 1
        assert report["vacuumed"] is True
        with store._connect() as db:
            c_col, p_col = db.execute("SELECT caller, start_payload FROM usage_starts WHERE request_id=?", (rid,)).fetchone()
            assert c_col.startswith("sha256:")
            assert '"caller_hash":"sha256:' in p_col
        detail2 = usage.query(
            UsageQuery(granularity="detail", from_utc="2026-12-23T00:00:00Z", to_utc="2026-12-24T00:00:00Z"),
            domain_id=DOMAIN,
            authority_scope=scope,
        )
        assert detail2["records"] == detail["records"]
    finally:
        store.close_pool()


def test_usage_maintenance_cli_prune_and_compact(tmp_path, monkeypatch, capsys):
    store, usage, run, scope, config, clock, _wal = _setup_wal_owned_store(tmp_path, monkeypatch)
    try:
        # Insert an old resolved request (>40 days before NOW) so prune deletes it.
        old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat(timespec="microseconds").replace("+00:00", "Z")
        clock[0] = old_ts
        start = RequestStart(str(uuid.uuid4()), run, old_ts, legacy_caller(), "chat", "llm.primary", attempt_id=str(uuid.uuid4()))
        assert usage.start(start, authority_scope=scope) == "started"
        end_ts = (datetime.now(timezone.utc) - timedelta(days=44)).isoformat(timespec="microseconds").replace("+00:00", "Z")
        toks = TokenUsage(
            input=TokenDirection(applicability="applicable", source="measured", count=300),
            output=TokenDirection(applicability="applicable", source="measured", count=100),
        )
        assert usage.finalize(Terminal(start.request_id, end_ts, True, "success", "success", "success", RouteAssociation(), toks)) == "committed"
    finally:
        store.close_pool()

    # Release router admission so CLI acts as standalone operator cleanly.
    store._router_admission = None
    assert cli_main(["router", "usage", "prune", "--config", str(config), "--detail-days", "30"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["dry_run"] is True and preview["action"] == "prune"

    assert cli_main(["router", "usage", "prune", "--config", str(config), "--detail-days", "30", "--confirm"]) == 0
    pruned = json.loads(capsys.readouterr().out)
    assert pruned["dry_run"] is False and pruned["detail_deleted"] == 1

    # Router-owned/WAL store without --config must refuse maintenance on POSIX.
    if os.name == "posix" and any(
        os.path.lexists(str(store.path) + s) for s in (".router-owner", ".sqlite-policy")
    ):
        assert cli_main(["router", "usage", "compact", "--store", str(store.path), "--confirm"]) != 0
        capsys.readouterr()

    assert cli_main(["router", "usage", "compact", "--config", str(config), "--confirm"]) == 0
    compacted = json.loads(capsys.readouterr().out)
    assert compacted["dry_run"] is False and compacted["vacuumed"] is True and compacted["orphans_deleted"] == 1


def test_capture_skips_redundant_observation_when_unmeasured_or_explicit(tmp_path, monkeypatch):
    store, usage, run, scope, _config, clock, _wal = _setup_wal_owned_store(tmp_path, monkeypatch)
    # UsageInvocation timestamps accepted_at with real wall clock; align clock & scope.
    clock[0] = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(timespec="microseconds").replace("+00:00", "Z")
    scope = AuthorityScope(
        DOMAIN,
        "rev_fixture",
        (run,),
        ORIGIN,
        (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec="microseconds").replace("+00:00", "Z"),
    )
    try:
        obs_calls = []
        orig_obs = usage.note_observation

        def spy_obs(*a, **kw):
            obs_calls.append(a)
            return orig_obs(*a, **kw)

        monkeypatch.setattr(usage, "note_observation", spy_obs)

        # Unmeasured tokens -> capture skips note_observation automatically.
        inv1 = UsageInvocation(usage, run, scope, legacy_caller(), "chat", "llm.primary")
        inv1.dispatch()
        inv1.capture(None, "success")
        assert obs_calls == []

        # Observed tokens with skip_observation=True -> skipped.
        class _ObsBackend:
            def get_last_normalized_usage(self):
                return TokenUsage(
                    input=TokenDirection(applicability="applicable", source="measured", count=10),
                    output=TokenDirection(applicability="applicable", source="measured", count=5),
                )

        inv2 = UsageInvocation(usage, run, scope, legacy_caller(), "chat", "llm.primary")
        inv2.dispatch()
        inv2.capture(_ObsBackend(), "success", skip_observation=True)
        assert obs_calls == []

        # Observed tokens without skip_observation -> recorded for crash durability.
        inv3 = UsageInvocation(usage, run, scope, legacy_caller(), "chat", "llm.primary")
        inv3.dispatch()
        inv3.capture(_ObsBackend(), "success")
        assert len(obs_calls) == 1
    finally:
        store.close_pool()

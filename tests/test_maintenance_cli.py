"""Tests for stdlib anvil_serving.maintenance orchestration core."""

from __future__ import annotations

import ast
import datetime as dt
import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

from anvil_serving import maintenance
from anvil_serving.router import usage_store as ledger
from anvil_serving.router.identity import legacy_caller
from anvil_serving.router.keys import KeyStore
from anvil_serving.router.usage_store import AuthorityScope, RequestStart, RunOwner, UsageStore
from tests.router.test_usage_lifecycle import ident, terminal, tokens

ORIGIN = "2024-01-01T00:00:00.000000Z"
NOW_ISO = "2026-10-07T12:00:00.000000Z"
NOW_DT = dt.datetime.fromisoformat(NOW_ISO.replace("Z", "+00:00"))
DOMAIN = "domain_fixture"


def _make_state_root(tmp_path: Path) -> Path:
    root = tmp_path / "state"
    root.mkdir(parents=True, mode=0o700)
    return root


def _seed_keys_db(state_root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, UsageStore]:
    keys_path = state_root / "keys.sqlite3"
    key_store = KeyStore.initialize(keys_path)
    usage = UsageStore(key_store)
    usage.migrate()

    owner = RunOwner("host_fixture", ident(), 1, 2, 1, 2, os.geteuid(), 1, 3, 123, 456)
    clock = [ORIGIN]
    monkeypatch.setattr(ledger, "_linux_owner", lambda *args, **kwargs: (owner, ()))
    monkeypatch.setattr(ledger, "_now", lambda: clock[0])
    run = usage.register_run(
        owner,
        domain_id=DOMAIN,
        configuration_revision="config_fixture",
        enabled=True,
    )
    scope = AuthorityScope(DOMAIN, "config_fixture", (run,), ORIGIN, "2027-01-01T00:00:00.000000Z")

    def _add(at: str, *, unresolved: bool = False) -> None:
        clock[0] = at
        start = RequestStart(ident(), run, at, legacy_caller(), "chat", "llm.primary", attempt_id=ident())
        usage.start(start, authority_scope=scope)
        ended = (
            dt.datetime.fromisoformat(at[:-1]) + dt.timedelta(seconds=1)
        ).isoformat(timespec="microseconds") + "Z"
        if not unresolved:
            usage.finalize(terminal(start, ended_at=ended, tokens=tokens()))

    # 2 rows older than 365 days (detail + daily eligible)
    _add("2025-05-01T10:00:00.000000Z")
    _add("2025-05-02T10:00:00.000000Z")
    # 1 row between 90 and 365 days old (detail eligible only)
    _add("2026-05-01T10:00:00.000000Z")
    # 1 unresolved old row (must NOT be pruned)
    _add("2025-04-01T10:00:00.000000Z", unresolved=True)
    # 1 recent row within 90 days (must NOT be pruned)
    _add("2026-09-20T10:00:00.000000Z")

    # Insert an orphan caller row to verify compact cleans it up.
    with key_store._write() as conn:
        conn.execute(
            "INSERT INTO usage_callers(caller_hash, caller_json) VALUES (?, ?)",
            ("sha256:" + "0" * 64, "{}"),
        )

    clock[0] = NOW_ISO
    return keys_path, usage


def _seed_benchmark_jobs_db(state_root: Path, rows: list[tuple[str, str, str]]) -> Path:
    db_path = state_root / "benchmark-jobs.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE benchmark_jobs (
                run_id TEXT PRIMARY KEY,
                spec_sha256 TEXT NOT NULL,
                state TEXT NOT NULL,
                revision INTEGER NOT NULL,
                record TEXT NOT NULL
            )
            """
        )
        for run_id, state, record_json in rows:
            conn.execute(
                "INSERT INTO benchmark_jobs(run_id, spec_sha256, state, revision, record) VALUES (?, ?, ?, 1, ?)",
                (run_id, hashlib.sha256(run_id.encode("utf-8")).hexdigest(), state, record_json),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _bench_record(*, finished_at: str | None = None, updated_at: str = NOW_ISO) -> str:
    payload: dict[str, object] = {"updated_at": updated_at}
    if finished_at is not None:
        payload["finished_at"] = finished_at
    return json.dumps(payload)


def _seed_media_jobs_db(
    state_root: Path,
    jobs: list[tuple[str, str, str]],
    *,
    quarantined_ids: set[str] | None = None,
) -> Path:
    db_path = state_root / "media-jobs.sqlite3"
    quarantined_ids = quarantined_ids or set()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(
            """
            CREATE TABLE media_schema (version INTEGER NOT NULL);
            INSERT INTO media_schema(version) VALUES (2);
            CREATE TABLE media_jobs (
                id TEXT PRIMARY KEY,
                principal TEXT NOT NULL,
                workflow_id TEXT NOT NULL,
                workflow_version TEXT NOT NULL,
                state TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                input_digest TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                quality_profile TEXT NOT NULL DEFAULT '',
                backend_prompt_id TEXT NOT NULL DEFAULT '',
                approval_json TEXT,
                UNIQUE(principal, workflow_id, workflow_version, idempotency_key)
            );
            CREATE TABLE media_job_events (
                job_id TEXT NOT NULL REFERENCES media_jobs(id) ON DELETE CASCADE,
                sequence INTEGER NOT NULL,
                state TEXT NOT NULL,
                at TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                PRIMARY KEY(job_id, sequence)
            );
            CREATE TABLE media_job_artifacts (
                job_id TEXT NOT NULL REFERENCES media_jobs(id) ON DELETE CASCADE,
                artifact_json TEXT NOT NULL,
                PRIMARY KEY(job_id, artifact_json)
            );
            CREATE TABLE media_job_backends (
                job_id TEXT PRIMARY KEY REFERENCES media_jobs(id) ON DELETE CASCADE,
                identity_digest TEXT NOT NULL
            );
            CREATE TABLE media_job_queue (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL UNIQUE REFERENCES media_jobs(id) ON DELETE CASCADE,
                request_json TEXT,
                claimed INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        for job_id, state, updated_at in jobs:
            digest = hashlib.sha256(job_id.encode("utf-8")).hexdigest()
            conn.execute(
                "INSERT INTO media_jobs(id, principal, workflow_id, workflow_version, state, created_at, updated_at, input_digest, idempotency_key) "
                "VALUES (?, 'svc_test', 'wf_test', 'v1', ?, ?, ?, ?, ?)",
                (job_id, state, updated_at, updated_at, digest, job_id),
            )
            conn.execute(
                "INSERT INTO media_job_events(job_id, sequence, state, at, reason) VALUES (?, 1, ?, ?, '')",
                (job_id, state, updated_at),
            )
            conn.execute(
                "INSERT INTO media_job_artifacts(job_id, artifact_json) VALUES (?, '{}')",
                (job_id,),
            )
            conn.execute(
                "INSERT INTO media_job_backends(job_id, identity_digest) VALUES (?, ?)",
                (job_id, digest),
            )
            claimed = 1 if job_id in quarantined_ids else 0
            conn.execute(
                "INSERT INTO media_job_queue(job_id, request_json, claimed) VALUES (?, NULL, ?)",
                (job_id, claimed),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _inflate_freelist(db_path: Path, *, payload_bytes: int) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS _pad (id INTEGER PRIMARY KEY, blob BLOB)")
        chunk = b"x" * 65_536
        count = max(1, (payload_bytes + len(chunk) - 1) // len(chunk))
        for i in range(count):
            conn.execute("INSERT INTO _pad(id, blob) VALUES (?, ?)", (i + 1, chunk))
        conn.commit()
        conn.execute("DELETE FROM _pad")
        conn.execute("DROP TABLE _pad")
        conn.commit()
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        freelist_count = conn.execute("PRAGMA freelist_count").fetchone()[0]
        return int(page_size) * int(freelist_count)
    finally:
        conn.close()


def test_defaults_match_d007() -> None:
    assert maintenance.DEFAULT_DETAIL_DAYS == 90
    assert maintenance.DEFAULT_DAILY_DAYS == 365
    assert maintenance.DEFAULT_JOB_DAYS == 180
    assert maintenance.DEFAULT_VACUUM_FREELIST_BYTES == 10 * 1024 * 1024


def test_preview_is_strictly_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_root = _make_state_root(tmp_path)
    keys_path, _ = _seed_keys_db(state_root, monkeypatch)
    bench_path = _seed_benchmark_jobs_db(
        state_root,
        [
            ("b-old-done", "completed", _bench_record(finished_at="2026-01-01T00:00:00Z")),
            ("b-recent-done", "completed", _bench_record(finished_at="2026-09-01T00:00:00Z")),
            ("b-old-cancel", "cancelled", _bench_record(finished_at="2025-01-01T00:00:00Z")),
        ],
    )
    media_path = _seed_media_jobs_db(
        state_root,
        [
            ("job_old_done", "completed", "2026-01-01T00:00:00+00:00"),
            ("job_recent_fail", "failed", "2026-09-15T00:00:00+00:00"),
        ],
    )
    _inflate_freelist(bench_path, payload_bytes=128 * 1024)

    before_hashes = {
        p.name: (p.stat().st_size, p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        for p in (keys_path, bench_path, media_path)
    }

    report = maintenance.run_maintenance(
        state_root=state_root,
        confirm=False,
        force_vacuum=True,
        vacuum_threshold_bytes=0,
        now=NOW_DT,
    )
    assert report["ok"] is True
    assert report["mode"] == "preview"
    assert report["confirm"] is False
    assert report["dry_run"] is True

    keys_db = report["databases"]["keys"]
    assert keys_db["status"] == "ok"
    assert keys_db["eligible_rows"] == {"detail": 3, "daily": 2}
    assert keys_db["pruned_rows"] == {"detail": 0, "daily": 0}
    assert keys_db["vacuumed"] is False
    assert keys_db["vacuum_reason"] == "preview"
    assert keys_db["size_bytes"] == before_hashes["keys.sqlite3"][0]

    bench_db = report["databases"]["benchmark_jobs"]
    assert bench_db["eligible_rows"] == {"jobs": 1}
    assert bench_db["pruned_rows"] == {"jobs": 0}
    assert bench_db["freelist_bytes"] > 0
    assert bench_db["vacuumed"] is False
    assert bench_db["vacuum_reason"] == "preview"
    assert bench_db["size_bytes"] == before_hashes["benchmark-jobs.sqlite3"][0]

    media_db = report["databases"]["media_jobs"]
    assert media_db["eligible_rows"] == {"jobs": 1}
    assert media_db["pruned_rows"] == {"jobs": 0}
    assert media_db["vacuumed"] is False

    # Alias maintenance_status() is also strictly read-only.
    status_report = maintenance.maintenance_status(state_root=state_root, now=NOW_DT)
    assert status_report["dry_run"] is True
    assert status_report["databases"]["keys"]["eligible_rows"] == {"detail": 3, "daily": 2}

    after_hashes = {
        p.name: (p.stat().st_size, p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        for p in (keys_path, bench_path, media_path)
    }
    assert after_hashes == before_hashes


def test_confirmed_prune_all_databases_and_cascade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_root = _make_state_root(tmp_path)
    keys_path, _ = _seed_keys_db(state_root, monkeypatch)
    bench_path = _seed_benchmark_jobs_db(
        state_root,
        [
            ("b-old-done", "completed", _bench_record(finished_at="2026-01-01T00:00:00Z")),
            ("b-old-fail", "failed", _bench_record(finished_at="2026-02-01T00:00:00+00:00")),
            ("b-recent-done", "completed", _bench_record(finished_at="2026-09-01T00:00:00Z")),
            # Cutoff is 2026-04-10T12:00:00Z: +04:00 => 10:00Z (expired), -04:00 => 14:00Z (recent).
            ("b-tz-expired", "completed", _bench_record(finished_at="2026-04-10T14:00:00+04:00")),
            ("b-tz-recent", "completed", _bench_record(finished_at="2026-04-10T10:00:00-04:00")),
            ("b-old-cancel", "cancelled", _bench_record(finished_at="2025-01-01T00:00:00Z")),
            ("b-old-running", "running", _bench_record(updated_at="2025-01-01T00:00:00Z")),
            ("b-old-queued", "queued", _bench_record(updated_at="2025-01-01T00:00:00Z")),
            ("b-corrupt", "completed", "{not-json"),
        ],
    )
    media_path = _seed_media_jobs_db(
        state_root,
        [
            ("job_old_done", "completed", "2026-01-01T00:00:00+00:00"),
            ("job_old_fail", "failed", "2026-02-01T00:00:00+00:00"),
            ("job_old_quarantined", "failed", "2026-01-01T00:00:00+00:00"),
            ("job_old_canceled", "canceled", "2025-01-01T00:00:00+00:00"),
            ("job_old_running", "running", "2025-01-01T00:00:00+00:00"),
            ("job_recent_done", "completed", "2026-09-01T00:00:00+00:00"),
            ("job_bad_ts", "completed", "not-a-timestamp"),
        ],
        quarantined_ids={"job_old_quarantined"},
    )

    report = maintenance.run_maintenance(
        state_root=state_root,
        confirm=True,
        now=NOW_DT,
    )
    assert report["ok"] is True
    assert report["mode"] == "run"
    assert report["confirm"] is True
    assert report["dry_run"] is False

    # keys.sqlite3 assertions
    keys_db = report["databases"]["keys"]
    assert keys_db["status"] == "ok"
    assert keys_db["pruned_rows"] == {"detail": 3, "daily": 2}
    assert keys_db["details"]["orphans_deleted"] == 1
    assert keys_db["vacuumed"] is False
    assert keys_db["vacuum_reason"] == "below_threshold"
    conn = sqlite3.connect(str(keys_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM usage_details").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM usage_starts").fetchone()[0] == 2  # 1 recent + 1 unresolved
        assert conn.execute("SELECT COUNT(*) FROM usage_daily").fetchone()[0] == 2  # 2026-05-01 + 2026-09-20
        assert conn.execute("SELECT COUNT(*) FROM usage_cumulative").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM usage_callers WHERE caller_hash = ?", ("sha256:" + "0" * 64,)).fetchone()[0] == 0
    finally:
        conn.close()

    # benchmark-jobs.sqlite3 assertions
    bench_db = report["databases"]["benchmark_jobs"]
    assert bench_db["pruned_rows"] == {"jobs": 3}
    assert bench_db["details"]["skipped_corrupt_rows"] == 1
    assert bench_db["vacuumed"] is False
    conn = sqlite3.connect(str(bench_path))
    try:
        remaining = {r[0] for r in conn.execute("SELECT run_id FROM benchmark_jobs")}
    finally:
        conn.close()
    assert remaining == {
        "b-recent-done",
        "b-tz-recent",
        "b-old-cancel",
        "b-old-running",
        "b-old-queued",
        "b-corrupt",
    }

    # media-jobs.sqlite3 assertions (including ON DELETE CASCADE and quarantine guard)
    media_db = report["databases"]["media_jobs"]
    assert media_db["pruned_rows"] == {"jobs": 2}
    assert media_db["details"]["skipped_corrupt_rows"] == 1
    assert media_db["details"]["skipped_quarantined_rows"] == 1
    assert media_db["vacuumed"] is False
    conn = sqlite3.connect(str(media_path))
    try:
        remaining = {r[0] for r in conn.execute("SELECT id FROM media_jobs")}
        for child in ("media_job_events", "media_job_artifacts", "media_job_backends", "media_job_queue"):
            child_ids = {r[0] for r in conn.execute(f"SELECT job_id FROM {child}")}
            assert child_ids == remaining
    finally:
        conn.close()
    assert remaining == {
        "job_old_quarantined",
        "job_old_canceled",
        "job_old_running",
        "job_recent_done",
        "job_bad_ts",
    }


def test_bounded_batches_report_more(tmp_path: Path) -> None:
    state_root = _make_state_root(tmp_path)
    rows = [
        (f"b-{i:03d}", "completed", _bench_record(finished_at="2025-12-01T00:00:00Z"))
        for i in range(5)
    ]
    _seed_benchmark_jobs_db(state_root, rows)

    first = maintenance.run_maintenance(
        state_root=state_root,
        confirm=True,
        max_batches=2,
        batch_size=2,
        now=NOW_DT,
    )
    bench1 = first["databases"]["benchmark_jobs"]
    assert bench1["pruned_rows"] == {"jobs": 4}
    assert bench1["batches"] == 2
    assert bench1["more"] is True

    second = maintenance.run_maintenance(
        state_root=state_root,
        confirm=True,
        max_batches=2,
        batch_size=2,
        now=NOW_DT,
    )
    bench2 = second["databases"]["benchmark_jobs"]
    assert bench2["pruned_rows"] == {"jobs": 1}
    assert bench2["batches"] == 1
    assert bench2["more"] is False


def test_chunked_in_deletes_and_streaming_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Part 1: large batch_size (> 999 legacy SQLite variable limit) succeeds on both job DBs.
    state_large = _make_state_root(tmp_path / "large")
    bench_rows = [
        (f"b-{i:04d}", "completed", _bench_record(finished_at="2025-12-01T00:00:00Z"))
        for i in range(1050)
    ]
    media_rows = [
        (f"job_{i:04d}", "completed", "2025-12-01T00:00:00+00:00")
        for i in range(1050)
    ]
    _seed_benchmark_jobs_db(state_large, bench_rows)
    _seed_media_jobs_db(state_large, media_rows)

    res_large = maintenance.run_maintenance(
        state_root=state_large,
        confirm=True,
        max_batches=1,
        batch_size=1200,
        now=NOW_DT,
    )
    assert res_large["ok"] is True
    assert res_large["databases"]["benchmark_jobs"]["pruned_rows"] == {"jobs": 1050}
    assert res_large["databases"]["benchmark_jobs"]["batches"] == 1
    assert res_large["databases"]["benchmark_jobs"]["more"] is False
    assert res_large["databases"]["media_jobs"]["pruned_rows"] == {"jobs": 1050}
    assert res_large["databases"]["media_jobs"]["batches"] == 1
    assert res_large["databases"]["media_jobs"]["more"] is False

    # Part 2: monkeypatched small chunk size + interleaved ineligible rows verify cursor & probe.
    monkeypatch.setattr(maintenance, "_SQLITE_IN_CHUNK_SIZE", 3)
    state_stream = _make_state_root(tmp_path / "stream")
    _seed_benchmark_jobs_db(
        state_stream,
        [
            ("b-01", "completed", _bench_record(finished_at="2025-12-01T00:00:00Z")),
            ("b-keep-recent", "completed", _bench_record(finished_at="2026-09-01T00:00:00Z")),
            ("b-02", "failed", _bench_record(finished_at="2025-12-01T00:00:00Z")),
            ("b-corrupt", "completed", "{"),
            ("b-03", "completed", _bench_record(finished_at="2025-12-01T00:00:00Z")),
            ("b-04", "completed", _bench_record(finished_at="2025-12-01T00:00:00Z")),
            ("b-05", "completed", _bench_record(finished_at="2025-12-01T00:00:00Z")),
            ("b-keep-tail", "completed", _bench_record(finished_at="2026-09-01T00:00:00Z")),
        ],
    )
    _seed_media_jobs_db(
        state_stream,
        [
            ("job_01", "completed", "2025-12-01T00:00:00+00:00"),
            ("job_q", "failed", "2025-12-01T00:00:00+00:00"),
            ("job_02", "failed", "2025-12-01T00:00:00+00:00"),
            ("job_03", "completed", "2025-12-01T00:00:00+00:00"),
            ("job_04", "completed", "2025-12-01T00:00:00+00:00"),
            ("job_tail_recent", "completed", "2026-09-01T00:00:00+00:00"),
        ],
        quarantined_ids={"job_q"},
    )

    first = maintenance.run_maintenance(
        state_root=state_stream,
        confirm=True,
        max_batches=1,
        batch_size=4,
        now=NOW_DT,
    )
    assert first["databases"]["benchmark_jobs"]["pruned_rows"] == {"jobs": 4}
    assert first["databases"]["benchmark_jobs"]["batches"] == 1
    assert first["databases"]["benchmark_jobs"]["more"] is True
    # Only tail recent row remains after 4 eligible media rows -> probe must return more=False!
    assert first["databases"]["media_jobs"]["pruned_rows"] == {"jobs": 4}
    assert first["databases"]["media_jobs"]["batches"] == 1
    assert first["databases"]["media_jobs"]["more"] is False

    second = maintenance.run_maintenance(
        state_root=state_stream,
        confirm=True,
        max_batches=1,
        batch_size=4,
        now=NOW_DT,
    )
    assert second["databases"]["benchmark_jobs"]["pruned_rows"] == {"jobs": 1}
    assert second["databases"]["benchmark_jobs"]["batches"] == 1
    assert second["databases"]["benchmark_jobs"]["more"] is False
    assert second["databases"]["media_jobs"]["pruned_rows"] == {"jobs": 0}
    assert second["databases"]["media_jobs"]["batches"] == 0
    assert second["databases"]["media_jobs"]["more"] is False


def test_conditional_vs_forced_vacuum_with_10mib_default(tmp_path: Path) -> None:
    state_root = _make_state_root(tmp_path)
    bench_path = _seed_benchmark_jobs_db(state_root, [])
    media_path = _seed_media_jobs_db(state_root, [])

    # Small freelist below 10 MiB default -> no VACUUM.
    small_free = _inflate_freelist(media_path, payload_bytes=256 * 1024)
    assert small_free < maintenance.DEFAULT_VACUUM_FREELIST_BYTES

    # Large freelist strictly above 10 MiB default -> conditional VACUUM runs.
    large_free = _inflate_freelist(bench_path, payload_bytes=11 * 1024 * 1024)
    assert large_free > maintenance.DEFAULT_VACUUM_FREELIST_BYTES

    report = maintenance.run_maintenance(
        state_root=state_root,
        confirm=True,
        force_vacuum=False,
        now=NOW_DT,
    )
    bench_db = report["databases"]["benchmark_jobs"]
    assert bench_db["vacuumed"] is True
    assert bench_db["vacuum_reason"] == "threshold_exceeded"
    assert bench_db["freelist_bytes_after"] == 0
    assert bench_db["bytes_reclaimed"] > 0

    media_db = report["databases"]["media_jobs"]
    assert media_db["vacuumed"] is False
    assert media_db["vacuum_reason"] == "below_threshold"
    assert media_db["freelist_bytes_after"] == small_free

    # Explicit force_vacuum=True compacts even below threshold.
    forced = maintenance.run_maintenance(
        state_root=state_root,
        confirm=True,
        force_vacuum=True,
        now=NOW_DT,
    )
    media_forced = forced["databases"]["media_jobs"]
    assert media_forced["vacuumed"] is True
    assert media_forced["vacuum_reason"] == "forced"
    assert media_forced["freelist_bytes_after"] == 0
    assert media_forced["bytes_reclaimed"] > 0


def test_fail_closed_symlinks_non_regular_and_outside_root(tmp_path: Path) -> None:
    state_root = _make_state_root(tmp_path)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(mode=0o700)
    outside_db = _seed_benchmark_jobs_db(
        outside_dir,
        [("b-outside", "completed", _bench_record(finished_at="2025-01-01T00:00:00Z"))],
    )
    before_bytes = outside_db.read_bytes()

    # Leaf symlink inside state_root -> rejected.
    symlink_keys = state_root / "keys.sqlite3"
    os.symlink(outside_db, symlink_keys)

    # Non-regular directory for benchmark-jobs.sqlite3 -> rejected.
    bench_dir = state_root / "benchmark-jobs.sqlite3"
    bench_dir.mkdir()

    # FIFO for media-jobs.sqlite3 -> rejected without hanging.
    media_fifo = state_root / "media-jobs.sqlite3"
    if hasattr(os, "mkfifo"):
        os.mkfifo(media_fifo)

    report = maintenance.run_maintenance(state_root=state_root, confirm=True, now=NOW_DT)
    assert report["ok"] is False
    assert report["databases"]["keys"]["status"] == "rejected"
    assert report["databases"]["keys"]["reason"] == "symlink"
    assert report["databases"]["benchmark_jobs"]["status"] == "rejected"
    assert report["databases"]["benchmark_jobs"]["reason"] == "non_regular_file"
    if hasattr(os, "mkfifo"):
        assert report["databases"]["media_jobs"]["status"] == "rejected"
        assert report["databases"]["media_jobs"]["reason"] == "non_regular_file"
    assert outside_db.read_bytes() == before_bytes

    # Explicit path outside state_root -> rejected.
    outside_report = maintenance.run_maintenance(
        state_root=state_root,
        benchmark_jobs_path=outside_db,
        confirm=True,
        now=NOW_DT,
    )
    assert outside_report["databases"]["benchmark_jobs"]["status"] == "rejected"
    assert outside_report["databases"]["benchmark_jobs"]["reason"] == "outside_state_root"
    assert outside_db.read_bytes() == before_bytes

    # Intermediate symlink directory inside state_root -> rejected.
    sub_link = state_root / "sub"
    os.symlink(outside_dir, sub_link)
    nested_report = maintenance.run_maintenance(
        state_root=state_root,
        benchmark_jobs_path=sub_link / "benchmark-jobs.sqlite3",
        confirm=True,
        now=NOW_DT,
    )
    assert nested_report["databases"]["benchmark_jobs"]["status"] == "rejected"
    assert nested_report["databases"]["benchmark_jobs"]["reason"] == "symlink"

    # Symlinked -wal sidecar -> rejected.
    clean_root = tmp_path / "clean_state"
    clean_root.mkdir(mode=0o700)
    real_media = _seed_media_jobs_db(clean_root, [])
    os.symlink(outside_db, Path(str(real_media) + "-wal"))
    sidecar_report = maintenance.run_maintenance(
        state_root=clean_root,
        confirm=True,
        now=NOW_DT,
    )
    assert sidecar_report["databases"]["media_jobs"]["status"] == "rejected"
    assert sidecar_report["databases"]["media_jobs"]["reason"] == "sidecar_symlink"


def test_absent_optional_dbs_do_not_fail_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_root = _make_state_root(tmp_path)
    _seed_keys_db(state_root, monkeypatch)

    report = maintenance.run_maintenance(state_root=state_root, confirm=False, now=NOW_DT)
    assert report["ok"] is True
    assert report["databases"]["keys"]["status"] == "ok"
    assert report["databases"]["benchmark_jobs"]["status"] == "absent"
    assert report["databases"]["benchmark_jobs"]["optional"] is True
    assert report["databases"]["media_jobs"]["status"] == "absent"
    assert report["databases"]["media_jobs"]["optional"] is True


def test_locked_db_handled_cleanly_without_crashing_others(tmp_path: Path) -> None:
    state_root = _make_state_root(tmp_path)
    _seed_benchmark_jobs_db(
        state_root,
        [("b-old", "completed", _bench_record(finished_at="2025-01-01T00:00:00Z"))],
    )
    media_path = _seed_media_jobs_db(
        state_root,
        [("job_old", "completed", "2025-01-01T00:00:00+00:00")],
    )

    locker = sqlite3.connect(str(media_path), isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        report = maintenance.run_maintenance(
            state_root=state_root,
            confirm=True,
            busy_timeout_seconds=0.1,
            now=NOW_DT,
        )
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    assert report["ok"] is False
    assert report["databases"]["benchmark_jobs"]["status"] == "ok"
    assert report["databases"]["benchmark_jobs"]["pruned_rows"] == {"jobs": 1}
    assert report["databases"]["media_jobs"]["status"] == "locked"
    assert report["databases"]["media_jobs"]["reason"] == "database_locked"

    # Keys DB with .router-owner custody marker refuses confirm cleanly.
    keys_path = state_root / "keys.sqlite3"
    KeyStore.initialize(keys_path)
    usage = UsageStore(KeyStore(keys_path))
    usage.migrate()
    owner_marker = Path(str(keys_path) + ".router-owner")
    owner_marker.write_text("{}", encoding="utf-8")
    owner_report = maintenance.run_maintenance(
        state_root=state_root,
        confirm=True,
        now=NOW_DT,
    )
    assert owner_report["databases"]["keys"]["status"] == "locked"
    assert owner_report["databases"]["keys"]["reason"] == "owner_custody_required"


def test_keys_force_vacuum_and_wal_reporting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_root = _make_state_root(tmp_path)
    _seed_keys_db(state_root, monkeypatch)

    report = maintenance.run_maintenance(
        state_root=state_root,
        confirm=True,
        force_vacuum=True,
        now=NOW_DT,
    )
    assert report["ok"] is True
    keys_db = report["databases"]["keys"]
    assert keys_db["vacuumed"] is True
    assert keys_db["vacuum_reason"] == "forced"
    assert keys_db["freelist_bytes_after"] == 0
    assert keys_db["wal_bytes"] == 0


def test_unmigrated_keys_db_honors_owner_custody_guard(tmp_path: Path) -> None:
    state_root = _make_state_root(tmp_path)
    keys_path = state_root / "keys.sqlite3"
    KeyStore.initialize(keys_path)
    freelist_before = _inflate_freelist(keys_path, payload_bytes=128 * 1024)
    assert freelist_before > 0

    for suffix in (".router-owner", ".sqlite-policy"):
        marker = Path(str(keys_path) + suffix)
        marker.write_text("{}", encoding="utf-8")
        try:
            report = maintenance.run_maintenance(
                state_root=state_root,
                confirm=True,
                force_vacuum=True,
                now=NOW_DT,
            )
            assert report["ok"] is False
            keys_db = report["databases"]["keys"]
            assert keys_db["status"] == "locked"
            assert keys_db["reason"] == "owner_custody_required"
            assert keys_db["vacuumed"] is False
            assert keys_db["freelist_bytes_before"] == freelist_before
        finally:
            marker.unlink()


def test_keys_multi_domain_prune_sets_more_and_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = _make_state_root(tmp_path)
    keys_path = state_root / "keys.sqlite3"
    key_store = KeyStore.initialize(keys_path)
    usage = UsageStore(key_store)
    usage.migrate()

    owner = RunOwner("host_fixture", ident(), 1, 2, 1, 2, os.geteuid(), 1, 3, 123, 456)
    clock = [ORIGIN]
    monkeypatch.setattr(ledger, "_linux_owner", lambda *args, **kwargs: (owner, ()))
    monkeypatch.setattr(ledger, "_now", lambda: clock[0])

    for dom in ("domain_a", "domain_b"):
        run = usage.register_run(
            owner,
            domain_id=dom,
            configuration_revision="config_fixture",
            enabled=True,
        )
        scope = AuthorityScope(dom, "config_fixture", (run,), ORIGIN, "2027-01-01T00:00:00.000000Z")
        at = "2025-05-01T10:00:00.000000Z"
        clock[0] = at
        start = RequestStart(ident(), run, at, legacy_caller(), "chat", "llm.primary", attempt_id=ident())
        usage.start(start, authority_scope=scope)
        ended = (
            dt.datetime.fromisoformat(at[:-1]) + dt.timedelta(seconds=1)
        ).isoformat(timespec="microseconds") + "Z"
        usage.finalize(terminal(start, ended_at=ended, tokens=tokens()))

    clock[0] = NOW_ISO
    first = maintenance.run_maintenance(
        state_root=state_root,
        confirm=True,
        max_batches=1,
        now=NOW_DT,
    )
    keys1 = first["databases"]["keys"]
    assert keys1["status"] == "ok"
    assert keys1["batches"] == 1
    assert keys1["pruned_rows"] == {"detail": 1, "daily": 1}
    assert keys1["more"] is True

    second = maintenance.run_maintenance(
        state_root=state_root,
        confirm=True,
        max_batches=1,
        now=NOW_DT,
    )
    keys2 = second["databases"]["keys"]
    assert keys2["status"] == "ok"
    assert keys2["batches"] == 1
    assert keys2["pruned_rows"] == {"detail": 1, "daily": 1}
    assert keys2["more"] is False


def test_stale_temp_inventory_is_read_only(tmp_path: Path) -> None:
    state_root = _make_state_root(tmp_path)
    temp_root = state_root / "tmp"
    temp_root.mkdir()

    stale_dir = temp_root / "old-run"
    stale_dir.mkdir()
    stale_file = stale_dir / "payload.bin"
    stale_file.write_bytes(b"a" * 1024)

    fresh_dir = temp_root / "fresh-run"
    fresh_dir.mkdir()
    (fresh_dir / "payload.bin").write_bytes(b"b" * 512)

    external = tmp_path / "external_target"
    external.mkdir()
    (external / "secret.bin").write_bytes(b"c" * 2048)
    os.symlink(external, temp_root / "link-dir")

    old_mtime = (NOW_DT - dt.timedelta(days=10)).timestamp()
    fresh_mtime = (NOW_DT - dt.timedelta(days=1)).timestamp()
    os.utime(stale_dir, (old_mtime, old_mtime))
    os.utime(stale_file, (old_mtime, old_mtime))
    os.utime(fresh_dir, (fresh_mtime, fresh_mtime))

    inv = maintenance.inventory_stale_temp_dirs([temp_root], now=NOW_DT, stale_days=7)
    assert inv["read_only"] is True
    assert inv["stale_count"] == 1
    assert inv["stale_bytes"] == 1024
    assert inv["skipped_symlinks"] == 1
    assert inv["truncated"] is False
    assert inv["entries"][0]["name"] == "old-run"
    assert inv["entries"][0]["kind"] == "directory"
    assert inv["entries"][0]["age_days"] >= 9.9
    # Nothing was deleted.
    assert stale_dir.exists()
    assert stale_file.exists()
    assert fresh_dir.exists()


def test_stale_temp_inventory_propagates_entry_truncation(tmp_path: Path) -> None:
    state_root = _make_state_root(tmp_path)
    temp_root = state_root / "tmp"
    temp_root.mkdir()

    stale_dir = temp_root / "many-files"
    stale_dir.mkdir()
    for idx in range(3):
        f = stale_dir / f"file-{idx}.bin"
        f.write_bytes(b"x" * 100)
    old_mtime = (NOW_DT - dt.timedelta(days=10)).timestamp()
    os.utime(stale_dir, (old_mtime, old_mtime))

    inv = maintenance.inventory_stale_temp_dirs(
        [temp_root],
        now=NOW_DT,
        stale_days=7,
        max_walk_entries=1,
    )
    assert inv["stale_count"] == 1
    assert inv["entries"][0]["truncated"] is True
    assert inv["truncated"] is True
    assert inv["stale_bytes"] < 300


def test_prometheus_rendering_and_no_path_leaks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_root = _make_state_root(tmp_path)
    _seed_keys_db(state_root, monkeypatch)
    temp_root = state_root / "tmp"
    temp_root.mkdir()
    stale_dir = temp_root / "old-tmp"
    stale_dir.mkdir()
    (stale_dir / "data.bin").write_bytes(b"z" * 128)
    old_mtime = (NOW_DT - dt.timedelta(days=12)).timestamp()
    os.utime(stale_dir, (old_mtime, old_mtime))

    report = maintenance.run_maintenance(state_root=state_root, confirm=True, now=NOW_DT)
    text = maintenance.render_maintenance_prometheus(report)

    assert text.endswith("\n")
    assert "# TYPE anvil_maintenance_ok gauge" in text
    assert "anvil_maintenance_ok 1" in text
    assert "anvil_maintenance_confirmed 1" in text
    assert f"anvil_maintenance_last_run_timestamp_seconds {NOW_DT.timestamp():.6f}" in text
    assert 'anvil_maintenance_db_present{db="keys"} 1' in text
    assert 'anvil_maintenance_db_present{db="benchmark_jobs"} 0' in text
    assert 'anvil_maintenance_db_present{db="media_jobs"} 0' in text
    assert 'anvil_maintenance_db_status{db="keys",status="ok"} 1' in text
    assert 'anvil_maintenance_db_status{db="benchmark_jobs",status="absent"} 1' in text
    assert 'anvil_maintenance_db_size_bytes{db="keys"} ' in text
    assert 'anvil_maintenance_db_freelist_bytes{db="keys"} ' in text
    assert 'anvil_maintenance_db_eligible_rows{db="keys",kind="detail"} 3' in text
    assert 'anvil_maintenance_db_eligible_rows{db="keys",kind="daily"} 2' in text
    assert 'anvil_maintenance_db_pruned_rows{db="keys",kind="detail"} 3' in text
    assert 'anvil_maintenance_db_pruned_rows{db="keys",kind="daily"} 2' in text
    assert 'anvil_maintenance_db_vacuumed{db="keys"} 0' in text
    assert "anvil_maintenance_stale_temp_dirs 1" in text
    assert "anvil_maintenance_stale_temp_bytes 128" in text

    # Absent DBs must NOT emit fabricated zero size/freelist/eligible gauges.
    assert 'anvil_maintenance_db_size_bytes{db="benchmark_jobs"}' not in text
    assert 'anvil_maintenance_db_freelist_bytes{db="media_jobs"}' not in text
    assert 'anvil_maintenance_db_eligible_rows{db="benchmark_jobs"' not in text

    # No filesystem paths or localhost leaks.
    assert str(state_root) not in text
    assert "localhost" not in text.lower()


def test_library_hygiene_no_prints_or_forbidden_tokens() -> None:
    module_path = Path(maintenance.__file__)
    source = module_path.read_text(encoding="utf-8")
    assert "localhost" not in source.lower()
    assert "ai-infra" not in source.lower()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "print"


def test_maintenance_cli_registered_and_manifest_includes_commands(capsys: pytest.CaptureFixture[str]) -> None:
    from anvil_serving import cli
    from anvil_serving.commands import COMMAND_TREE

    root = next(node for node in COMMAND_TREE.nodes if node.name == "maintenance")
    child_names = {child.name for child in root.children}
    assert child_names == {"status", "run"}
    run_node = next(child for child in root.children if child.name == "run")
    assert run_node.mutation_class == "mutate"
    confirm_opt = next(opt for opt in run_node.options if "--confirm" in opt.flags)
    assert confirm_opt.requires_confirmation is True

    assert cli.main(["--command-manifest"]) == 0
    manifest = json.loads(capsys.readouterr().out)
    paths = {row["path"] for row in manifest["commands"]}
    assert "maintenance status" in paths
    assert "maintenance run" in paths
    expected_anchors = {
        "maintenance": "docs/cli/maintenance.md",
        "maintenance status": "docs/cli/maintenance.md#status",
        "maintenance run": "docs/cli/maintenance.md#run",
    }
    for row in manifest["commands"]:
        if row["path"] in expected_anchors:
            assert row["docs_anchor"] == expected_anchors[row["path"]]


def test_maintenance_cli_status_prometheus_and_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from anvil_serving import cli

    state_root = _make_state_root(tmp_path)
    _seed_keys_db(state_root, monkeypatch)

    assert cli.main(["maintenance", "status", "--state-dir", str(state_root), "--format", "prometheus"]) == 0
    prom_out = capsys.readouterr().out
    assert "# TYPE anvil_maintenance_ok gauge" in prom_out
    assert "anvil_maintenance_ok 1" in prom_out
    assert "anvil_maintenance_confirmed 0" in prom_out
    assert 'anvil_maintenance_db_status{db="keys",status="ok"} 1' in prom_out
    assert 'anvil_maintenance_db_status{db="benchmark_jobs",status="absent"} 1' in prom_out
    assert str(state_root) not in prom_out

    assert cli.main(["maintenance", "status", "--state-dir", str(state_root), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["data"]["schema"] == maintenance.SCHEMA_VERSION
    assert payload["data"]["dry_run"] is True
    assert payload["data"]["retention"]["detail_days"] == 90
    assert payload["data"]["retention"]["daily_days"] == 365
    assert payload["data"]["retention"]["job_days"] == 180


def test_maintenance_cli_run_preview_default_and_confirm_mutate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from anvil_serving import cli

    state_root = _make_state_root(tmp_path)
    bench_path = _seed_benchmark_jobs_db(
        state_root,
        [("b-old", "completed", _bench_record(finished_at="2020-01-01T00:00:00Z"))],
    )
    before_bytes = bench_path.read_bytes()

    # Running without --confirm previews read-only and mutates nothing.
    assert cli.main(["maintenance", "run", "--state-dir", str(state_root), "--format", "json"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["mode"] == "preview"
    assert preview["confirm"] is False
    assert preview["dry_run"] is True
    assert preview["databases"]["benchmark_jobs"]["eligible_rows"] == {"jobs": 1}
    assert preview["databases"]["benchmark_jobs"]["pruned_rows"] == {"jobs": 0}
    assert bench_path.read_bytes() == before_bytes

    # Confirmed run deletes eligible expired row and compacts when forced.
    assert cli.main([
        "maintenance", "run", "--state-dir", str(state_root),
        "--confirm", "--force-vacuum", "--format", "json",
    ]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["mode"] == "run"
    assert applied["confirm"] is True
    assert applied["databases"]["benchmark_jobs"]["pruned_rows"] == {"jobs": 1}
    assert applied["databases"]["benchmark_jobs"]["vacuumed"] is True
    assert applied["databases"]["benchmark_jobs"]["vacuum_reason"] == "forced"


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--detail-days", "0"],
        ["--detail-days", "-5"],
        ["--detail-days", "nope"],
        ["--daily-days", "30", "--detail-days", "90"],
        ["--job-days", "0"],
        ["--max-batches", "0"],
        ["--batch-size", "-1"],
        ["--vacuum-threshold-bytes", "-1"],
        ["--stale-temp-days", "-1"],
        ["--busy-timeout", "0"],
        ["--dry-run"],
    ],
)
def test_maintenance_cli_run_rejects_invalid_args_without_mutation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_args: list[str],
) -> None:
    from anvil_serving import cli

    state_root = _make_state_root(tmp_path)
    bench_path = _seed_benchmark_jobs_db(
        state_root,
        [("b-old", "completed", _bench_record(finished_at="2020-01-01T00:00:00Z"))],
    )
    before_bytes = bench_path.read_bytes()

    code = cli.main(["maintenance", "run", "--state-dir", str(state_root), "--confirm", *bad_args])
    captured = capsys.readouterr()
    assert code == 2
    assert captured.err.strip()
    assert bench_path.read_bytes() == before_bytes


def test_maintenance_cli_run_confirm_returns_nonzero_on_rejected_target(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from anvil_serving import cli

    state_root = _make_state_root(tmp_path)
    outside = tmp_path / "outside.sqlite3"
    outside.write_bytes(b"")
    os.symlink(outside, state_root / "benchmark-jobs.sqlite3")

    code = cli.main(["maintenance", "run", "--state-dir", str(state_root), "--confirm", "--format", "text"])
    captured = capsys.readouterr()
    assert code != 0
    assert "rejected (symlink)" in captured.out
    assert "failed" in captured.err.lower()


def _find_doc_hygiene_violations(text: str) -> list[tuple[int, str]]:
    import re

    loopback_host = "local" + "host"
    rules = (
        ("loopback_hostname_url", re.compile(rf"https?://{loopback_host}(?::\d+)?(?:/|\b)", re.IGNORECASE)),
        ("personal_path", re.compile(r"(?:/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+|/data/[A-Za-z0-9._-]+)")),
        ("literal_credential", re.compile(r"\b(?:sk-[A-Za-z0-9]{12,}|ghp_[A-Za-z0-9]{12,}|AKIA[0-9A-Z]{16})\b")),
        ("private_repo_ref", re.compile(r"\bai-" + r"infra\b", re.IGNORECASE)),
        # Allow reserved synthetic fixtures (100.64.0.0/24 and example.ts.net) per AGENTS.md.
        ("private_host_or_tailnet", re.compile(r"(?:\b100\.(?:64\.(?!0\.)\d+|(?:6[5-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+)\.\d+\b|\b(?!example\.ts\.net\b)[A-Za-z0-9-]+\.ts\.net\b)", re.IGNORECASE)),
    )
    violations: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for label, pattern in rules:
            if pattern.search(line):
                violations.append((lineno, label))
    return violations


def test_maintenance_docs_parity_and_hygiene() -> None:
    import re
    from anvil_serving.commands import COMMAND_TREE

    repo_root = Path(__file__).resolve().parents[1]
    doc_path = repo_root / "docs" / "cli" / "maintenance.md"
    doc_text = doc_path.read_text(encoding="utf-8")

    # Every CLI flag on maintenance status|run must appear in docs/cli/maintenance.md.
    maint_root = next(node for node in COMMAND_TREE.nodes if node.name == "maintenance")
    declared_flags: set[str] = set()
    for child in maint_root.children:
        for opt in child.options:
            for flag in opt.flags:
                if flag.startswith("--"):
                    declared_flags.add(flag)
    missing_flags = sorted(flag for flag in declared_flags if flag not in doc_text)
    assert missing_flags == []

    # Every anvil_maintenance_* gauge emitted by render_maintenance_prometheus must be documented.
    maint_src = Path(maintenance.__file__).read_text(encoding="utf-8")
    emitted_metrics = set(re.findall(r"anvil_maintenance_[a-z0-9_]+", maint_src))
    missing_metrics = sorted(metric for metric in emitted_metrics if metric not in doc_text)
    assert missing_metrics == []

    # Defaults must match D007 constants.
    assert str(maintenance.DEFAULT_DETAIL_DAYS) in doc_text
    assert str(maintenance.DEFAULT_DAILY_DAYS) in doc_text
    assert str(maintenance.DEFAULT_JOB_DAYS) in doc_text
    assert str(maintenance.DEFAULT_VACUUM_FREELIST_BYTES) in doc_text

    # Negative check: forbidden patterns are caught with offending line numbers.
    synthetic_bad = "\n".join([
        "clean line",
        "http://" + "local" + "host:8000/metrics",
        "/ho" + "me/example/state",
        "sk-" + "A" * 20,
        "ai-" + "infra",
        ".".join(("100", "64", "9", "9")),
        ".".join(("private-node", "ts", "net")),
    ])
    bad_hits = _find_doc_hygiene_violations(synthetic_bad)
    assert {lineno for lineno, _ in bad_hits} == {2, 3, 4, 5, 6, 7}

    # Real docs must pass with zero violations.
    assert _find_doc_hygiene_violations(doc_text) == []
    assert _find_doc_hygiene_violations((repo_root / "docs" / "CONFIGURATION.md").read_text(encoding="utf-8")) == []


def test_preview_quiescent_and_active_wal_database(tmp_path: Path) -> None:
    import sqlite3
    from anvil_serving import maintenance

    now = "2026-10-07T12:00:00Z"
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    db_path = state_root / "benchmark-jobs.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            "CREATE TABLE benchmark_jobs ("
            "run_id TEXT PRIMARY KEY, spec_sha256 TEXT NOT NULL, "
            "state TEXT NOT NULL, revision INTEGER NOT NULL, record TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO benchmark_jobs VALUES ('b-1', 'd', 'completed', 1, ?)",
            ('{"finished_at":"2020-01-01T00:00:00Z"}',),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            sidecar.unlink()

    report_q = maintenance.run_maintenance(state_root=state_root, confirm=False, now=now)
    assert report_q["databases"]["benchmark_jobs"]["status"] == "ok"
    assert report_q["databases"]["benchmark_jobs"]["eligible_rows"]["jobs"] == 1
    assert sorted(p.name for p in state_root.iterdir()) == ["benchmark-jobs.sqlite3"]

    # Active WAL writer with uncheckpointed row must still be visible in preview.
    writer = sqlite3.connect(str(db_path))
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute(
            "INSERT INTO benchmark_jobs VALUES ('b-2', 'd', 'completed', 1, ?)",
            ('{"finished_at":"2020-01-01T00:00:00Z"}',),
        )
        writer.commit()
        report_a = maintenance.run_maintenance(state_root=state_root, confirm=False, now=now)
        assert report_a["databases"]["benchmark_jobs"]["status"] == "ok"
        assert report_a["databases"]["benchmark_jobs"]["eligible_rows"]["jobs"] == 2
    finally:
        writer.close()

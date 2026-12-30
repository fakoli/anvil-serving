"""Closing-review reproducer: preview maintenance must not mutate state files."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from anvil_serving import maintenance

NOW = "2026-10-07T12:00:00Z"


def test_preview_does_not_create_wal_sidecars_for_wal_mode_database(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    db_path = state_root / "benchmark-jobs.sqlite3"

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode = WAL")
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
        conn.execute(
            "INSERT INTO benchmark_jobs(run_id, spec_sha256, state, revision, record) "
            "VALUES ('b-old', 'digest', 'completed', 1, ?)",
            ('{"finished_at":"2020-01-01T00:00:00Z"}',),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    # A quiescent WAL-mode database normally has no sidecar files present.
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            sidecar.unlink()

    before = sorted(path.name for path in state_root.iterdir())
    assert before == ["benchmark-jobs.sqlite3"]

    report = maintenance.run_maintenance(state_root=state_root, confirm=False, now=NOW)
    assert report["mode"] == "preview"
    assert report["dry_run"] is True
    assert report["databases"]["benchmark_jobs"]["status"] == "ok"

    after = sorted(path.name for path in state_root.iterdir())
    assert after == before

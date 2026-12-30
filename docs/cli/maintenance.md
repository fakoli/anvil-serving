# Maintenance

Inspect and run bounded local SQLite maintenance and read-only temporary
directory inventory without touching live services unless explicitly confirmed.

## Commands

### `status`

Read-only inspection of SQLite database sizes, sidecar sizes, reclaimable
freelist bytes, retention-eligible row counts, and stale temp directories:

```sh
anvil-serving maintenance status
anvil-serving maintenance status --json
anvil-serving maintenance status --format prometheus
```

`status` never mutates databases, checkpoints WAL files, runs `VACUUM`, or
deletes temporary files.

### `run`

Preview-by-default maintenance orchestration across `keys.sqlite3` (via
`UsageStore.prune` and `UsageStore.compact`), `benchmark-jobs.sqlite3`, and
`media-jobs.sqlite3`:

```sh
# Preview only (default; zero mutations)
anvil-serving maintenance run

# Execute bounded pruning and conditional VACUUM (freelist > 10 MiB)
anvil-serving maintenance run --confirm

# Force VACUUM even when reclaimable freelist bytes are at or below 10 MiB
anvil-serving maintenance run --confirm --force-vacuum

# Emit Prometheus text gauges after a confirmed run
anvil-serving maintenance run --confirm --format prometheus
```

Omitting `--confirm` always runs in preview mode (`mode: "preview"`,
`confirm: false`, `dry_run: true`) and performs zero row deletes or
compactions. Passing both `--dry-run` and `--confirm` fails with exit code `2`
without mutating state.

## Retention defaults

Default retention matches the operational bounded-storage policy:

| Target database | Optional | Default retention | Scope |
| --- | --- | --- | --- |
| `keys.sqlite3` | No | `--detail-days 90`, `--daily-days 365` | Resolved detail rows and daily rollups (`usage_cumulative` is never pruned; orphan `usage_callers` cleaned on confirm) |
| `benchmark-jobs.sqlite3` | Yes | `--job-days 180` | Terminal `completed` and `failed` rows only (UTC-normalized `finished_at` / `updated_at`; corrupt JSON skipped) |
| `media-jobs.sqlite3` | Yes | `--job-days 180` | Terminal `completed` and `failed` rows only (`PRAGMA foreign_keys = ON` cascades child tables; rows with `media_job_queue.claimed = 1` are skipped) |

Conditional `VACUUM` runs only when post-prune reclaimable freelist bytes
(`page_size * freelist_count`) exceed `--vacuum-threshold-bytes` (default
`10485760`, 10 MiB), unless `--force-vacuum` is set.

## CLI options

Common options accepted by both `status` and `run`:

| Flag | Default | Bounds / behavior |
| --- | --- | --- |
| `--state-dir PATH` | `~/.anvil-serving` | Root directory containing SQLite targets and default `tmp/` |
| `--keys-db PATH` | `<state-dir>/keys.sqlite3` | Must stay inside `--state-dir` |
| `--benchmark-db PATH` | `<state-dir>/benchmark-jobs.sqlite3` | Must stay inside `--state-dir` |
| `--media-db PATH` | `<state-dir>/media-jobs.sqlite3` | Must stay inside `--state-dir` |
| `--temp-root PATH` | `<state-dir>/tmp` | Repeatable directory root for read-only stale inventory |
| `--domain-id ID` | All domains | Restrict `keys.sqlite3` inspection/pruning to one usage domain |
| `--detail-days DAYS` | `90` | Integer in `1..3660` |
| `--daily-days DAYS` | `365` | Integer in `--detail-days..3660` |
| `--job-days DAYS` | `180` | Integer in `1..3660` |
| `--vacuum-threshold-bytes BYTES` | `10485760` | Integer `>= 0` (10 MiB default) |
| `--stale-temp-days DAYS` | `7` | Integer in `0..3660` |
| `--busy-timeout SECONDS` | `5.0` | Finite number in `(0, 60]` |
| `--format FORMAT` | `text` | One of `text`, `json`, `prometheus` |

Additional options for `run`:

| Flag | Default | Bounds / behavior |
| --- | --- | --- |
| `--dry-run` | `false` | Explicit preview; conflicts with `--confirm` |
| `--confirm` | `false` | Required to execute deletes or compaction |
| `--max-batches N` | `100` | Integer in `1..10000` per database |
| `--batch-size N` | `200` | Integer in `1..50000` rows per batch for job DBs (SQL `IN` clauses chunked to `<= 900` IDs); for `keys.sqlite3`, controls caller-deduplication batch size only (`UsageStore.prune()` always removes up to 200 detail and 200 daily rows per call) |
| `--force-vacuum` | `false` | Run `VACUUM` even when freelist bytes are below threshold |

Invalid flag values (zero/negative days, `--daily-days < --detail-days`,
non-integer counts, or `--dry-run` combined with `--confirm`) fail with exit
code `2` and make zero mutations.

## Safety guards

- **Symlink and non-regular rejection:** Every SQLite target and its `-wal`,
  `-shm`, and `-journal` sidecars are validated with `lstat`, `O_NOFOLLOW`,
  `O_NONBLOCK`, and device/inode matching. Leaf symlinks, intermediate symlink
  directories inside `--state-dir`, FIFOs, directories, and paths outside
  `--state-dir` (including `..` traversal) are rejected fail closed with
  `status: "rejected"`.
- **Owner-custody guard:** On POSIX, if `.router-owner` or `.sqlite-policy`
  markers exist beside `keys.sqlite3`, confirmed maintenance refuses mutation
  with `status: "locked"` and `reason: "owner_custody_required"` (for both
  migrated and unmigrated stores).
- **Absent optional databases:** Missing `benchmark-jobs.sqlite3` or
  `media-jobs.sqlite3` files are reported as `status: "absent"` without failing
  other checks or setting overall `ok` to `false`.
- **Locked and busy databases:** SQLite connections enforce bounded
  `busy_timeout` and progress-handler deadlines. Locked databases report
  `status: "locked"` and `reason: "database_locked"` while remaining checks
  continue.
- **WAL-safe compaction:** Before running `VACUUM` on a WAL-mode database,
  maintenance runs `PRAGMA wal_checkpoint(TRUNCATE)` and skips compaction if
  another connection blocks truncation.
- **Bounded streaming:** Job database pruning streams eligible rows with a
  `rowid > ?` cursor one batch at a time and chunks `IN (...)` delete lists to
  at most `900` bind parameters. Multi-domain `keys.sqlite3` pruning
  prioritizes domains with eligible rows and probes remaining domains so `more`
  accurately reflects unfinished work.
- **Read-only temp inventory:** `inventory_stale_temp_dirs()` never deletes or
  modifies files, skips symlinks without following them, and propagates
  per-entry walk truncation to the top-level `truncated` flag.

## Exit codes

- `0`: Read-only `status` inspection, preview `run`, or confirmed `run` where no
  target failed. (`status --format prometheus` still exits `0` when reporting
  `anvil_maintenance_ok 0` so scrapers ingest failure status.)
- `1`: Confirmed `run --confirm` where one or more targets reported
  `rejected`, `locked`, `unsupported_schema`, or `error`.
- `2`: Invalid CLI arguments or conflicting flags (zero mutations).

## Prometheus output

`--format prometheus` emits low-cardinality gauges with no filesystem paths,
hostnames, or secrets. Absent or rejected databases never emit fabricated zero
size, freelist, or eligible-row series.

| Metric | Type | Labels | Description |
| --- | --- | --- | --- |
| `anvil_maintenance_ok` | `gauge` | none | `1` if no target failed, else `0` |
| `anvil_maintenance_confirmed` | `gauge` | none | `1` for confirmed run, `0` for preview |
| `anvil_maintenance_last_run_timestamp_seconds` | `gauge` | none | Unix timestamp of the inspection or run |
| `anvil_maintenance_db_present` | `gauge` | `db` | `1` if validated DB file exists, `0` if absent or rejected |
| `anvil_maintenance_db_status` | `gauge` | `db`, `status` | `1` for active status (`ok`, `absent`, `rejected`, `locked`, `unsupported_schema`, `error`) |
| `anvil_maintenance_db_size_bytes` | `gauge` | `db` | Main SQLite file size in bytes |
| `anvil_maintenance_db_wal_bytes` | `gauge` | `db` | SQLite WAL sidecar size in bytes |
| `anvil_maintenance_db_freelist_bytes` | `gauge` | `db` | Reclaimable freelist bytes |
| `anvil_maintenance_db_bytes_reclaimed` | `gauge` | `db` | Main-file bytes reclaimed during the run |
| `anvil_maintenance_db_vacuumed` | `gauge` | `db` | `1` if `VACUUM` ran, else `0` |
| `anvil_maintenance_db_eligible_rows` | `gauge` | `db`, `kind` | Rows eligible for pruning (`detail`, `daily`, `jobs`) |
| `anvil_maintenance_db_pruned_rows` | `gauge` | `db`, `kind` | Rows deleted during the run (`detail`, `daily`, `jobs`) |
| `anvil_maintenance_stale_temp_dirs` | `gauge` | none | Count of stale temp entries found read-only |
| `anvil_maintenance_stale_temp_bytes` | `gauge` | none | Total bytes measured inside stale temp entries |

## Scheduled runs

For automated weekly execution on Primary Node, run the confirmed command with
default retention flags under a bounded systemd oneshot service and timer:

```sh
anvil-serving maintenance run --confirm --detail-days 90 --daily-days 365 --job-days 180
```

Keep service sandboxing tight (`UMask=0077`, `NoNewPrivileges=true`, bounded
`MemoryMax` and `TimeoutStartSec`) and ensure the configured state directory
remains writable if `ProtectHome=read-only` is enabled.

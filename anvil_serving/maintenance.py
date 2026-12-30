"""Stdlib-only SQLite and local-state maintenance orchestration core.

Inspects and optionally prunes/compacts ``keys.sqlite3`` (via ``UsageStore``),
``benchmark-jobs.sqlite3``, and ``media-jobs.sqlite3`` with preview-by-default
semantics, fail-closed path validation, conditional ``VACUUM``, read-only stale
temp directory inventory, and Prometheus text-format rendering.

Library functions return structured dicts and never print to stdout or stderr.
"""

from __future__ import annotations

import datetime as dt
import errno
import json
import math
import os
import re
import sqlite3
import stat
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .router.keys import KeyStore, KeyStoreError
from .router.usage_store import UsageError, UsageStore, _VERSION as _USAGE_SCHEMA_VERSION

SCHEMA_VERSION = "anvil-serving.maintenance-report/v1"

# Default retention policy (D007).
DEFAULT_DETAIL_DAYS = 90
DEFAULT_DAILY_DAYS = 365
DEFAULT_JOB_DAYS = 180
DEFAULT_VACUUM_FREELIST_BYTES = 10 * 1024 * 1024  # 10 MiB
DEFAULT_MAX_BATCHES = 100
DEFAULT_BATCH_SIZE = 200
DEFAULT_BUSY_TIMEOUT_SECONDS = 5.0
DEFAULT_STALE_TEMP_DAYS = 7

_TERMINAL_PRUNE_STATES = ("completed", "failed")
_SQLITE_IN_CHUNK_SIZE = 900
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
_FAILURE_STATUSES = frozenset({"rejected", "locked", "error", "unsupported_schema"})
_DB_SPECS = (
    ("keys", "keys.sqlite3", False),
    ("benchmark_jobs", "benchmark-jobs.sqlite3", True),
    ("media_jobs", "media-jobs.sqlite3", True),
)
_DOMAIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_:.-]{0,127}$")
_UTC_MICRO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")


def default_state_root() -> Path:
    """Return the default per-user Anvil Serving state directory."""
    return Path.home() / ".anvil-serving"


def _normalize_now(now: dt.datetime | str | None) -> dt.datetime:
    if now is None:
        return dt.datetime.now(dt.timezone.utc)
    if isinstance(now, dt.datetime):
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be a timezone-aware datetime")
        return now.astimezone(dt.timezone.utc)
    if isinstance(now, str):
        text = now.strip()
        if not text:
            raise ValueError("now timestamp must be non-empty")
        parsed = dt.datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("now timestamp must include a timezone offset")
        return parsed.astimezone(dt.timezone.utc)
    raise ValueError("now must be a datetime, RFC3339 string, or None")


def _format_utc(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_rfc3339_utc(value: object) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = dt.datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(dt.timezone.utc)


def _require_int_range(name: str, value: object, *, minimum: int, maximum: int | None = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return value


def _require_bool(name: str, value: object) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{name} must be a boolean")
    return value


def _require_timeout(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("busy_timeout_seconds must be a positive number")
    timeout = float(value)
    if not math.isfinite(timeout) or not (0.0 < timeout <= 60.0):
        raise ValueError("busy_timeout_seconds must be finite and in (0, 60]")
    return timeout


def _is_locked_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    return "locked" in message or "busy" in message or isinstance(exc, TimeoutError)


def _sqlite_ro_uri(path: Path) -> str:
    uri = path.absolute().as_uri() + "?mode=ro"
    # Use immutable=1 on quiescent databases (no WAL/SHM sidecars present) so
    # preview/status reads never create -wal/-shm files on disk.
    has_wal_sidecar = any(
        Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm")
    )
    return uri if has_wal_sidecar else uri + "&immutable=1"


def _connect_ro(path: Path, *, timeout_s: float) -> sqlite3.Connection:
    conn = sqlite3.connect(
        _sqlite_ro_uri(path),
        uri=True,
        timeout=timeout_s,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute(f"PRAGMA busy_timeout = {int(max(1.0, timeout_s * 1000.0))}")
    deadline = time.monotonic() + max(timeout_s, 0.5) + 2.0
    conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    return conn


def _connect_rw(path: Path, *, timeout_s: float, foreign_keys: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(path),
        timeout=timeout_s,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(max(1.0, timeout_s * 1000.0))}")
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys = ON")
    deadline = time.monotonic() + max(timeout_s, 1.0) + 10.0
    conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    return conn


def _read_db_layout(conn: sqlite3.Connection) -> dict[str, int]:
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
    freelist_count = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    return {
        "page_size": page_size,
        "page_count": page_count,
        "freelist_count": freelist_count,
        "freelist_bytes": page_size * freelist_count,
    }


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _sidecar_sizes(path: Path) -> tuple[dict[str, int] | None, str | None]:
    sizes: dict[str, int] = {"wal": 0, "shm": 0, "journal": 0}
    for suffix in _SIDECAR_SUFFIXES:
        key = suffix.lstrip("-")
        sidecar = Path(str(path) + suffix)
        try:
            st = os.lstat(sidecar)
        except FileNotFoundError:
            continue
        except OSError:
            return None, "sidecar_unavailable"
        if stat.S_ISLNK(st.st_mode):
            return None, "sidecar_symlink"
        if not stat.S_ISREG(st.st_mode):
            return None, "sidecar_non_regular"
        sizes[key] = int(st.st_size)
    return sizes, None


def _validate_sqlite_target(
    target: Path,
    state_root: Path,
) -> tuple[str, str | None, Path | None, int | None, dict[str, int] | None]:
    """Fail-closed validation for a SQLite file inside ``state_root``.

    Returns ``(status, reason, validated_path, size_bytes, sidecar_bytes)``.
    ``status`` is one of ``"ok"``, ``"absent"``, ``"rejected"``, or ``"error"``.
    """
    raw_target = Path(os.path.expanduser(os.fspath(target)))
    if ".." in raw_target.parts:
        return "rejected", "outside_state_root", None, None, None

    root_abs = Path(os.path.abspath(os.path.expanduser(os.fspath(state_root))))
    root_real = Path(os.path.realpath(root_abs))

    if raw_target.is_absolute():
        candidate = Path(os.path.abspath(raw_target))
    else:
        candidate = Path(os.path.abspath(root_abs / raw_target))

    base: Path | None = None
    rel: Path | None = None
    for root_candidate in (root_abs, root_real):
        try:
            rel = candidate.relative_to(root_candidate)
            base = root_candidate
            break
        except ValueError:
            continue
    if base is None or rel is None or not rel.parts:
        return "rejected", "outside_state_root", None, None, None

    # Walk every component below state_root with lstat so neither intermediate
    # directories nor the leaf file can traverse a symlink or non-regular node.
    current = base
    leaf_stat: os.stat_result | None = None
    for index, part in enumerate(rel.parts):
        current = current / part
        is_last = index == len(rel.parts) - 1
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return "absent", None, candidate, None, None
        except OSError:
            return "error", "path_unavailable", candidate, None, None

        if stat.S_ISLNK(st.st_mode):
            return "rejected", "symlink", candidate, None, None
        if is_last:
            if not stat.S_ISREG(st.st_mode):
                return "rejected", "non_regular_file", candidate, None, None
            leaf_stat = st
        else:
            if not stat.S_ISDIR(st.st_mode):
                return "rejected", "non_regular_file", candidate, None, None

    assert leaf_stat is not None
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(candidate, open_flags)
    except FileNotFoundError:
        return "absent", None, candidate, None, None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return "rejected", "symlink", candidate, None, None
        if exc.errno in (errno.EACCES, errno.EPERM):
            return "error", "permission_denied", candidate, None, None
        return "error", "path_unavailable", candidate, None, None

    try:
        fstat_info = os.fstat(fd)
        if not stat.S_ISREG(fstat_info.st_mode):
            return "rejected", "non_regular_file", candidate, None, None
        if not os.path.samestat(leaf_stat, fstat_info):
            return "rejected", "path_changed", candidate, None, None
        size_bytes = int(fstat_info.st_size)
    finally:
        os.close(fd)

    sidecars, sidecar_reason = _sidecar_sizes(candidate)
    if sidecar_reason is not None:
        return "rejected", sidecar_reason, candidate, None, None

    return "ok", None, candidate, size_bytes, sidecars


def _base_db_report(
    name: str,
    filename: str,
    *,
    optional: bool,
    path: str,
    status: str,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "filename": filename,
        "optional": optional,
        "path": path,
        "status": status,
        "reason": reason,
        "size_bytes": None,
        "size_bytes_before": None,
        "size_bytes_after": None,
        "wal_bytes": None,
        "shm_bytes": None,
        "journal_bytes": None,
        "page_size": None,
        "page_count": None,
        "freelist_count": None,
        "freelist_bytes": None,
        "freelist_bytes_before": None,
        "freelist_bytes_after": None,
        "eligible_rows": None,
        "pruned_rows": {},
        "batches": 0,
        "more": False,
        "vacuumed": False,
        "vacuum_reason": "not_applicable",
        "bytes_reclaimed": 0,
        "details": {},
    }


def _apply_size_snapshot(
    report: dict[str, Any],
    size_bytes: int,
    sidecars: Mapping[str, int],
    *,
    is_before: bool,
) -> None:
    report["size_bytes"] = size_bytes
    if is_before:
        report["size_bytes_before"] = size_bytes
    else:
        report["size_bytes_after"] = size_bytes
    report["wal_bytes"] = int(sidecars.get("wal", 0))
    report["shm_bytes"] = int(sidecars.get("shm", 0))
    report["journal_bytes"] = int(sidecars.get("journal", 0))


def _apply_layout(report: dict[str, Any], layout: Mapping[str, int], *, is_before: bool) -> None:
    report["page_size"] = int(layout["page_size"])
    report["page_count"] = int(layout["page_count"])
    report["freelist_count"] = int(layout["freelist_count"])
    freelist_bytes = int(layout["freelist_bytes"])
    report["freelist_bytes"] = freelist_bytes
    if is_before:
        report["freelist_bytes_before"] = freelist_bytes
    else:
        report["freelist_bytes_after"] = freelist_bytes


def _refresh_post_sizes(path: Path, report: dict[str, Any]) -> None:
    try:
        size_after = int(os.lstat(path).st_size)
    except OSError:
        return
    sidecars, sidecar_reason = _sidecar_sizes(path)
    if sidecar_reason is not None or sidecars is None:
        return
    _apply_size_snapshot(report, size_after, sidecars, is_before=False)
    if report["size_bytes_before"] is not None:
        report["bytes_reclaimed"] = max(0, int(report["size_bytes_before"]) - size_after)


def _decide_vacuum(
    freelist_bytes: int,
    *,
    vacuum_threshold_bytes: int,
    force_vacuum: bool,
) -> tuple[bool, str]:
    if force_vacuum:
        return True, "forced"
    if freelist_bytes > vacuum_threshold_bytes:
        return True, "threshold_exceeded"
    return False, "below_threshold"


def _vacuum_connection(conn: sqlite3.Connection) -> tuple[bool, str]:
    """Run SQLite ``VACUUM`` safely outside a transaction with WAL guard."""
    journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    is_wal = journal_mode == "wal"
    if is_wal:
        ckpt = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if ckpt is None or int(ckpt[0]) != 0:
            return False, "skipped_wal_busy"
    conn.execute("VACUUM")
    if is_wal:
        ckpt = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if ckpt is None or int(ckpt[0]) != 0:
            return True, "vacuumed_wal_busy_after"
    return True, "vacuumed"


def _keys_cutoffs(now_dt: dt.datetime, detail_days: int, daily_days: int) -> tuple[str, str]:
    detail_cutoff = _format_utc(now_dt - dt.timedelta(days=detail_days))
    daily_dt = (now_dt - dt.timedelta(days=daily_days)).replace(hour=0, minute=0, second=0, microsecond=0)
    daily_cutoff = _format_utc(daily_dt)
    return detail_cutoff, daily_cutoff


def _count_keys_eligible(
    conn: sqlite3.Connection,
    *,
    now_dt: dt.datetime,
    detail_days: int,
    daily_days: int,
    domain_id: str | None,
) -> tuple[int, int, list[str]]:
    detail_cutoff, daily_cutoff = _keys_cutoffs(now_dt, detail_days, daily_days)
    if domain_id is not None:
        rows = conn.execute(
            "SELECT domain_id, detail_floor_utc, daily_floor_utc FROM usage_domains WHERE domain_id = ?",
            (domain_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT domain_id, detail_floor_utc, daily_floor_utc FROM usage_domains ORDER BY domain_id"
        ).fetchall()

    detail_total = 0
    daily_total = 0
    domains: list[str] = []
    for row in rows:
        dom = str(row["domain_id"])
        domains.append(dom)
        old_detail = row["detail_floor_utc"]
        old_daily = row["daily_floor_utc"]
        eff_detail = detail_cutoff
        if isinstance(old_detail, str) and _UTC_MICRO_RE.fullmatch(old_detail):
            eff_detail = max(detail_cutoff, old_detail)
        eff_daily = daily_cutoff
        if isinstance(old_daily, str) and _UTC_MICRO_RE.fullmatch(old_daily):
            eff_daily = max(daily_cutoff, old_daily)
        detail_total += int(
            conn.execute(
                "SELECT COUNT(*) FROM usage_starts s JOIN usage_details d USING(request_id) "
                "WHERE s.domain_id = ? AND s.accepted_at < ?",
                (dom, eff_detail),
            ).fetchone()[0]
        )
        daily_total += int(
            conn.execute(
                "SELECT COUNT(*) FROM usage_daily WHERE domain_id = ? AND accepted_day < ?",
                (dom, eff_daily[:10]),
            ).fetchone()[0]
        )
    return detail_total, daily_total, domains


def _process_keys_db(
    *,
    state_root: Path,
    target_path: Path,
    now_dt: dt.datetime,
    confirm: bool,
    domain_id: str | None,
    detail_days: int,
    daily_days: int,
    max_batches: int,
    batch_size: int,
    vacuum_threshold_bytes: int,
    force_vacuum: bool,
    busy_timeout_seconds: float,
) -> dict[str, Any]:
    name, filename, optional = _DB_SPECS[0]
    status, reason, validated_path, size_bytes, sidecars = _validate_sqlite_target(target_path, state_root)
    display_path = str(validated_path or target_path)
    if status != "ok" or validated_path is None or size_bytes is None or sidecars is None:
        return _base_db_report(name, filename, optional=optional, path=display_path, status=status, reason=reason)

    report = _base_db_report(name, filename, optional=optional, path=display_path, status="ok")
    _apply_size_snapshot(report, size_bytes, sidecars, is_before=True)
    report["size_bytes_after"] = size_bytes
    report["pruned_rows"] = {"detail": 0, "daily": 0}

    try:
        conn = _connect_ro(validated_path, timeout_s=busy_timeout_seconds)
        try:
            schema_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            layout = _read_db_layout(conn)
            _apply_layout(report, layout, is_before=True)
            report["freelist_bytes_after"] = layout["freelist_bytes"]
            report["details"]["schema_version"] = schema_version

            has_usage = _table_exists(conn, "usage_domains") and _table_exists(conn, "usage_starts")
            has_details = has_usage and _table_exists(conn, "usage_details") and _table_exists(conn, "usage_daily")
            report["details"]["accounting_migrated"] = has_details
            if has_details:
                detail_eligible, daily_eligible, domains = _count_keys_eligible(
                    conn,
                    now_dt=now_dt,
                    detail_days=detail_days,
                    daily_days=daily_days,
                    domain_id=domain_id,
                )
                report["eligible_rows"] = {"detail": detail_eligible, "daily": daily_eligible}
                report["details"]["domains"] = domains
            else:
                domains = []
                report["eligible_rows"] = {"detail": 0, "daily": 0}
                report["details"]["domains"] = []
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        report["status"] = "locked" if _is_locked_error(exc) else "error"
        report["reason"] = "database_locked" if _is_locked_error(exc) else "database_error"
        return report
    except sqlite3.Error:
        report["status"] = "error"
        report["reason"] = "database_error"
        return report

    if not confirm:
        report["vacuum_reason"] = "preview"
        return report

    if os.name == "posix" and any(
        os.path.lexists(str(validated_path) + suffix) for suffix in (".router-owner", ".sqlite-policy")
    ):
        report["status"] = "locked"
        report["reason"] = "owner_custody_required"
        return report

    if not has_details:
        should_vacuum, vac_reason = _decide_vacuum(
            int(report["freelist_bytes_before"] or 0),
            vacuum_threshold_bytes=vacuum_threshold_bytes,
            force_vacuum=force_vacuum,
        )
        report["vacuum_reason"] = vac_reason
        if should_vacuum:
            try:
                rw_conn = _connect_rw(validated_path, timeout_s=busy_timeout_seconds)
                try:
                    vacuumed, outcome_reason = _vacuum_connection(rw_conn)
                    report["vacuumed"] = vacuumed
                    if not vacuumed:
                        report["vacuum_reason"] = outcome_reason
                    _apply_layout(report, _read_db_layout(rw_conn), is_before=False)
                finally:
                    rw_conn.close()
                _refresh_post_sizes(validated_path, report)
            except sqlite3.OperationalError as exc:
                report["status"] = "locked" if _is_locked_error(exc) else "error"
                report["reason"] = "database_locked" if _is_locked_error(exc) else "database_error"
            except sqlite3.Error:
                report["status"] = "error"
                report["reason"] = "database_error"
        return report

    if schema_version != _USAGE_SCHEMA_VERSION:
        report["status"] = "unsupported_schema"
        report["reason"] = "unsupported_schema_version"
        return report

    now_utc = _format_utc(now_dt)
    detail_deleted = 0
    daily_deleted = 0
    batches_used = 0
    more = False

    try:
        key_store = KeyStore(validated_path)
        usage_store = UsageStore(key_store)

        target_domains = [domain_id] if domain_id is not None else domains
        if domain_id is not None and domain_id not in domains:
            report["status"] = "error"
            report["reason"] = "domain_not_found"
            return report

        # Prioritize domains with eligible rows so low max_batches cannot starve later domains.
        if len(target_domains) > 1:
            check_conn = _connect_ro(validated_path, timeout_s=busy_timeout_seconds)
            try:
                domain_has_work: dict[str, bool] = {}
                for dom in target_domains:
                    d_elig, day_elig, _ = _count_keys_eligible(
                        check_conn,
                        now_dt=now_dt,
                        detail_days=detail_days,
                        daily_days=daily_days,
                        domain_id=dom,
                    )
                    domain_has_work[dom] = (d_elig + day_elig) > 0
            finally:
                check_conn.close()
            target_domains = [d for d in target_domains if domain_has_work[d]] + [
                d for d in target_domains if not domain_has_work[d]
            ]

        for dom_index, dom in enumerate(target_domains):
            while batches_used < max_batches:
                res = usage_store.prune(
                    now_utc,
                    domain_id=dom,
                    detail_days=detail_days,
                    daily_days=daily_days,
                )
                batches_used += 1
                detail_deleted += int(res["detail_deleted"])
                daily_deleted += int(res["daily_deleted"])
                if not res.get("more"):
                    break
                if batches_used >= max_batches:
                    more = True
                    break
            if batches_used >= max_batches:
                if not more and dom_index + 1 < len(target_domains):
                    rem_conn = _connect_ro(validated_path, timeout_s=busy_timeout_seconds)
                    try:
                        for rem_dom in target_domains[dom_index + 1 :]:
                            d_elig, day_elig, _ = _count_keys_eligible(
                                rem_conn,
                                now_dt=now_dt,
                                detail_days=detail_days,
                                daily_days=daily_days,
                                domain_id=rem_dom,
                            )
                            if d_elig > 0 or day_elig > 0:
                                more = True
                                break
                    finally:
                        rem_conn.close()
                break

        report["pruned_rows"] = {"detail": detail_deleted, "daily": daily_deleted}
        report["batches"] = batches_used
        report["more"] = more

        # Re-read freelist size after pruning before deciding whether to VACUUM.
        post_conn = _connect_ro(validated_path, timeout_s=busy_timeout_seconds)
        try:
            post_prune_layout = _read_db_layout(post_conn)
        finally:
            post_conn.close()

        should_vacuum, vac_reason = _decide_vacuum(
            post_prune_layout["freelist_bytes"],
            vacuum_threshold_bytes=vacuum_threshold_bytes,
            force_vacuum=force_vacuum,
        )
        report["vacuum_reason"] = vac_reason

        compact_res = usage_store.compact(
            deduplicate=True,
            vacuum=should_vacuum,
            batch_size=max(1, min(batch_size, 50_000)),
        )
        report["vacuumed"] = bool(compact_res.get("vacuumed", False))
        report["details"]["deduplicated_rows"] = int(compact_res.get("deduplicated_rows", 0))
        report["details"]["orphans_deleted"] = int(compact_res.get("orphans_deleted", 0))

        final_conn = _connect_ro(validated_path, timeout_s=busy_timeout_seconds)
        try:
            _apply_layout(report, _read_db_layout(final_conn), is_before=False)
        finally:
            final_conn.close()
        _refresh_post_sizes(validated_path, report)
        return report
    except UsageError as exc:
        report["status"] = "locked" if exc.code == "accounting_unavailable" else "error"
        report["reason"] = exc.code
        return report
    except KeyStoreError:
        report["status"] = "error"
        report["reason"] = "keystore_unavailable"
        return report
    except sqlite3.OperationalError as exc:
        report["status"] = "locked" if _is_locked_error(exc) else "error"
        report["reason"] = "database_locked" if _is_locked_error(exc) else "database_error"
        return report
    except sqlite3.Error:
        report["status"] = "error"
        report["reason"] = "database_error"
        return report


def _delete_batched_ids(
    conn: sqlite3.Connection,
    *,
    table: str,
    id_column: str,
    ids: Sequence[str],
    extra_where: str = "",
) -> int:
    step = max(1, min(_SQLITE_IN_CHUNK_SIZE, 900))
    deleted = 0
    for offset in range(0, len(ids), step):
        chunk = ids[offset : offset + step]
        placeholders = ",".join("?" for _ in chunk)
        cur = conn.execute(
            f"DELETE FROM {table} WHERE state IN (?, ?) AND {id_column} IN ({placeholders}){extra_where}",
            (*_TERMINAL_PRUNE_STATES, *chunk),
        )
        deleted += max(0, int(cur.rowcount))
    return deleted


def _benchmark_row_timestamp(raw_record: object) -> dt.datetime | None:
    if not isinstance(raw_record, str):
        return None
    try:
        record = json.loads(raw_record)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    ts = _parse_rfc3339_utc(record.get("finished_at"))
    if ts is None:
        ts = _parse_rfc3339_utc(record.get("updated_at"))
    return ts


def _process_benchmark_jobs_db(
    *,
    state_root: Path,
    target_path: Path,
    now_dt: dt.datetime,
    confirm: bool,
    job_days: int,
    max_batches: int,
    batch_size: int,
    vacuum_threshold_bytes: int,
    force_vacuum: bool,
    busy_timeout_seconds: float,
) -> dict[str, Any]:
    name, filename, optional = _DB_SPECS[1]
    status, reason, validated_path, size_bytes, sidecars = _validate_sqlite_target(target_path, state_root)
    display_path = str(validated_path or target_path)
    if status != "ok" or validated_path is None or size_bytes is None or sidecars is None:
        return _base_db_report(name, filename, optional=optional, path=display_path, status=status, reason=reason)

    report = _base_db_report(name, filename, optional=optional, path=display_path, status="ok")
    _apply_size_snapshot(report, size_bytes, sidecars, is_before=True)
    report["size_bytes_after"] = size_bytes
    report["pruned_rows"] = {"jobs": 0}
    cutoff = now_dt - dt.timedelta(days=job_days)

    try:
        conn = _connect_ro(validated_path, timeout_s=busy_timeout_seconds)
        try:
            layout = _read_db_layout(conn)
            _apply_layout(report, layout, is_before=True)
            report["freelist_bytes_after"] = layout["freelist_bytes"]
            if not _table_exists(conn, "benchmark_jobs"):
                report["status"] = "unsupported_schema"
                report["reason"] = "missing_table_benchmark_jobs"
                return report

            eligible_count = 0
            skipped_corrupt = 0
            cursor = conn.execute(
                "SELECT run_id, record FROM benchmark_jobs WHERE state IN (?, ?) ORDER BY rowid",
                _TERMINAL_PRUNE_STATES,
            )
            for row in cursor:
                ts = _benchmark_row_timestamp(row["record"])
                if ts is None:
                    skipped_corrupt += 1
                    continue
                if ts < cutoff:
                    eligible_count += 1
            report["eligible_rows"] = {"jobs": eligible_count}
            report["details"]["skipped_corrupt_rows"] = skipped_corrupt
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        report["status"] = "locked" if _is_locked_error(exc) else "error"
        report["reason"] = "database_locked" if _is_locked_error(exc) else "database_error"
        return report
    except sqlite3.Error:
        report["status"] = "error"
        report["reason"] = "database_error"
        return report

    if not confirm:
        report["vacuum_reason"] = "preview"
        return report

    deleted = 0
    batches_used = 0
    more = False
    try:
        rw_conn = _connect_rw(validated_path, timeout_s=busy_timeout_seconds)
        try:
            last_rowid = 0
            exhausted = False
            while batches_used < max_batches:
                batch_ids: list[str] = []
                cursor = rw_conn.execute(
                    "SELECT rowid, run_id, record FROM benchmark_jobs "
                    "WHERE state IN (?, ?) AND rowid > ? ORDER BY rowid",
                    (*_TERMINAL_PRUNE_STATES, last_rowid),
                )
                try:
                    for row in cursor:
                        last_rowid = int(row["rowid"])
                        ts = _benchmark_row_timestamp(row["record"])
                        if ts is None or ts >= cutoff:
                            continue
                        batch_ids.append(str(row["run_id"]))
                        if len(batch_ids) >= batch_size:
                            break
                    else:
                        exhausted = True
                finally:
                    cursor.close()

                if not batch_ids:
                    exhausted = True
                    break

                rw_conn.execute("BEGIN IMMEDIATE")
                try:
                    deleted += _delete_batched_ids(
                        rw_conn,
                        table="benchmark_jobs",
                        id_column="run_id",
                        ids=batch_ids,
                    )
                    rw_conn.execute("COMMIT")
                except BaseException:
                    if rw_conn.in_transaction:
                        rw_conn.execute("ROLLBACK")
                    raise
                batches_used += 1
                if exhausted:
                    break

            if not exhausted:
                probe = rw_conn.execute(
                    "SELECT rowid, record FROM benchmark_jobs "
                    "WHERE state IN (?, ?) AND rowid > ? ORDER BY rowid",
                    (*_TERMINAL_PRUNE_STATES, last_rowid),
                )
                try:
                    for row in probe:
                        ts = _benchmark_row_timestamp(row["record"])
                        if ts is not None and ts < cutoff:
                            more = True
                            break
                finally:
                    probe.close()

            post_prune_layout = _read_db_layout(rw_conn)
            should_vacuum, vac_reason = _decide_vacuum(
                post_prune_layout["freelist_bytes"],
                vacuum_threshold_bytes=vacuum_threshold_bytes,
                force_vacuum=force_vacuum,
            )
            report["vacuum_reason"] = vac_reason
            if should_vacuum:
                vacuumed, outcome_reason = _vacuum_connection(rw_conn)
                report["vacuumed"] = vacuumed
                if not vacuumed:
                    report["vacuum_reason"] = outcome_reason
            _apply_layout(report, _read_db_layout(rw_conn), is_before=False)
        finally:
            rw_conn.close()
        report["pruned_rows"] = {"jobs": deleted}
        report["batches"] = batches_used
        report["more"] = more
        _refresh_post_sizes(validated_path, report)
        return report
    except sqlite3.OperationalError as exc:
        report["status"] = "locked" if _is_locked_error(exc) else "error"
        report["reason"] = "database_locked" if _is_locked_error(exc) else "database_error"
        return report
    except sqlite3.Error:
        report["status"] = "error"
        report["reason"] = "database_error"
        return report


def _process_media_jobs_db(
    *,
    state_root: Path,
    target_path: Path,
    now_dt: dt.datetime,
    confirm: bool,
    job_days: int,
    max_batches: int,
    batch_size: int,
    vacuum_threshold_bytes: int,
    force_vacuum: bool,
    busy_timeout_seconds: float,
) -> dict[str, Any]:
    name, filename, optional = _DB_SPECS[2]
    status, reason, validated_path, size_bytes, sidecars = _validate_sqlite_target(target_path, state_root)
    display_path = str(validated_path or target_path)
    if status != "ok" or validated_path is None or size_bytes is None or sidecars is None:
        return _base_db_report(name, filename, optional=optional, path=display_path, status=status, reason=reason)

    report = _base_db_report(name, filename, optional=optional, path=display_path, status="ok")
    _apply_size_snapshot(report, size_bytes, sidecars, is_before=True)
    report["size_bytes_after"] = size_bytes
    report["pruned_rows"] = {"jobs": 0}
    cutoff = now_dt - dt.timedelta(days=job_days)

    def _scan_batch(
        conn: sqlite3.Connection,
        *,
        has_queue: bool,
        after_rowid: int,
        limit: int | None,
    ) -> tuple[list[str], int, int, int, int, bool]:
        if has_queue:
            sql = (
                "SELECT j.rowid AS _rowid, j.id, j.updated_at, q.claimed "
                "FROM media_jobs j LEFT JOIN media_job_queue q ON q.job_id = j.id "
                "WHERE j.state IN (?, ?) AND j.rowid > ? ORDER BY j.rowid"
            )
        else:
            sql = (
                "SELECT j.rowid AS _rowid, j.id, j.updated_at, 0 AS claimed "
                "FROM media_jobs j WHERE j.state IN (?, ?) AND j.rowid > ? ORDER BY j.rowid"
            )

        ids: list[str] = []
        eligible = 0
        skipped_corrupt = 0
        skipped_quarantined = 0
        last_rowid = after_rowid
        exhausted = False
        cursor = conn.execute(sql, (*_TERMINAL_PRUNE_STATES, after_rowid))
        try:
            for row in cursor:
                last_rowid = int(row["_rowid"])
                ts = _parse_rfc3339_utc(row["updated_at"])
                if ts is None:
                    skipped_corrupt += 1
                    continue
                if ts >= cutoff:
                    continue
                # Never prune failed jobs still holding an uncertain submission quarantine claim.
                if row["claimed"] == 1:
                    skipped_quarantined += 1
                    continue
                eligible += 1
                if limit is not None:
                    ids.append(str(row["id"]))
                    if len(ids) >= limit:
                        break
            else:
                exhausted = True
        finally:
            cursor.close()
        return ids, eligible, skipped_corrupt, skipped_quarantined, last_rowid, exhausted

    try:
        conn = _connect_ro(validated_path, timeout_s=busy_timeout_seconds)
        try:
            layout = _read_db_layout(conn)
            _apply_layout(report, layout, is_before=True)
            report["freelist_bytes_after"] = layout["freelist_bytes"]
            if not _table_exists(conn, "media_jobs"):
                report["status"] = "unsupported_schema"
                report["reason"] = "missing_table_media_jobs"
                return report
            has_queue = _table_exists(conn, "media_job_queue")
            _, eligible, skipped_corrupt, skipped_quarantined, _, _ = _scan_batch(
                conn,
                has_queue=has_queue,
                after_rowid=0,
                limit=None,
            )
            report["eligible_rows"] = {"jobs": eligible}
            report["details"]["skipped_corrupt_rows"] = skipped_corrupt
            report["details"]["skipped_quarantined_rows"] = skipped_quarantined
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        report["status"] = "locked" if _is_locked_error(exc) else "error"
        report["reason"] = "database_locked" if _is_locked_error(exc) else "database_error"
        return report
    except sqlite3.Error:
        report["status"] = "error"
        report["reason"] = "database_error"
        return report

    if not confirm:
        report["vacuum_reason"] = "preview"
        return report

    deleted = 0
    batches_used = 0
    more = False
    extra_where = (
        " AND NOT EXISTS (SELECT 1 FROM media_job_queue q WHERE q.job_id = media_jobs.id AND q.claimed = 1)"
        if has_queue
        else ""
    )
    try:
        rw_conn = _connect_rw(validated_path, timeout_s=busy_timeout_seconds, foreign_keys=True)
        try:
            last_rowid = 0
            exhausted = False
            while batches_used < max_batches:
                batch_ids, _, _, _, last_rowid, exhausted = _scan_batch(
                    rw_conn,
                    has_queue=has_queue,
                    after_rowid=last_rowid,
                    limit=batch_size,
                )
                if not batch_ids:
                    exhausted = True
                    break

                rw_conn.execute("BEGIN IMMEDIATE")
                try:
                    deleted += _delete_batched_ids(
                        rw_conn,
                        table="media_jobs",
                        id_column="id",
                        ids=batch_ids,
                        extra_where=extra_where,
                    )
                    rw_conn.execute("COMMIT")
                except BaseException:
                    if rw_conn.in_transaction:
                        rw_conn.execute("ROLLBACK")
                    raise
                batches_used += 1
                if exhausted:
                    break

            if not exhausted:
                probe_ids, _, _, _, _, _ = _scan_batch(
                    rw_conn,
                    has_queue=has_queue,
                    after_rowid=last_rowid,
                    limit=1,
                )
                more = bool(probe_ids)

            post_prune_layout = _read_db_layout(rw_conn)
            should_vacuum, vac_reason = _decide_vacuum(
                post_prune_layout["freelist_bytes"],
                vacuum_threshold_bytes=vacuum_threshold_bytes,
                force_vacuum=force_vacuum,
            )
            report["vacuum_reason"] = vac_reason
            if should_vacuum:
                vacuumed, outcome_reason = _vacuum_connection(rw_conn)
                report["vacuumed"] = vacuumed
                if not vacuumed:
                    report["vacuum_reason"] = outcome_reason
            _apply_layout(report, _read_db_layout(rw_conn), is_before=False)
        finally:
            rw_conn.close()
        report["pruned_rows"] = {"jobs": deleted}
        report["batches"] = batches_used
        report["more"] = more
        _refresh_post_sizes(validated_path, report)
        return report
    except sqlite3.OperationalError as exc:
        report["status"] = "locked" if _is_locked_error(exc) else "error"
        report["reason"] = "database_locked" if _is_locked_error(exc) else "database_error"
        return report
    except sqlite3.Error:
        report["status"] = "error"
        report["reason"] = "database_error"
        return report


def _measure_entry_bytes(path: Path, *, max_walk_entries: int) -> tuple[int, bool]:
    total = 0
    seen = 0
    truncated = False
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    seen += 1
                    if seen > max_walk_entries:
                        return total, True
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(st.st_mode):
                        total += int(st.st_size)
        except OSError:
            continue
    return total, truncated


def inventory_stale_temp_dirs(
    temp_roots: Sequence[str | os.PathLike[str]],
    *,
    now: dt.datetime | str | None = None,
    stale_days: int = DEFAULT_STALE_TEMP_DAYS,
    max_entries: int = 1000,
    max_walk_entries: int = 10_000,
) -> dict[str, Any]:
    """Read-only inventory of stale directories under ``temp_roots``.

    Never modifies or deletes files, and never follows symlinks.
    """
    now_dt = _normalize_now(now)
    stale_days = _require_int_range("stale_days", stale_days, minimum=0, maximum=3660)
    max_entries = _require_int_range("max_entries", max_entries, minimum=1, maximum=100_000)
    max_walk_entries = _require_int_range("max_walk_entries", max_walk_entries, minimum=1, maximum=1_000_000)
    now_epoch = now_dt.timestamp()
    stale_cutoff_s = float(stale_days * 86_400)

    roots_report: list[dict[str, Any]] = []
    stale_entries: list[dict[str, Any]] = []
    total_stale_bytes = 0
    total_skipped_symlinks = 0
    total_scanned = 0
    truncated = False

    for raw_root in temp_roots:
        root = Path(os.path.abspath(os.path.expanduser(os.fspath(raw_root))))
        try:
            root_stat = os.lstat(root)
        except FileNotFoundError:
            roots_report.append({"path": str(root), "status": "absent", "reason": None})
            continue
        except OSError:
            roots_report.append({"path": str(root), "status": "error", "reason": "path_unavailable"})
            continue

        if stat.S_ISLNK(root_stat.st_mode):
            roots_report.append({"path": str(root), "status": "rejected", "reason": "symlink"})
            continue
        if not stat.S_ISDIR(root_stat.st_mode):
            roots_report.append({"path": str(root), "status": "rejected", "reason": "non_directory"})
            continue

        root_stale_count = 0
        root_stale_bytes = 0
        root_skipped_symlinks = 0
        try:
            with os.scandir(root) as it:
                for entry in it:
                    if total_scanned >= max_entries:
                        truncated = True
                        break
                    total_scanned += 1
                    try:
                        if entry.is_symlink():
                            root_skipped_symlinks += 1
                            total_skipped_symlinks += 1
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    age_s = max(0.0, now_epoch - float(st.st_mtime))
                    if age_s < stale_cutoff_s:
                        continue
                    entry_path = Path(entry.path)
                    if stat.S_ISDIR(st.st_mode):
                        size_bytes, entry_truncated = _measure_entry_bytes(
                            entry_path,
                            max_walk_entries=max_walk_entries,
                        )
                        kind = "directory"
                    elif stat.S_ISREG(st.st_mode):
                        size_bytes, entry_truncated = int(st.st_size), False
                        kind = "file"
                    else:
                        continue
                    root_stale_count += 1
                    root_stale_bytes += size_bytes
                    total_stale_bytes += size_bytes
                    if entry_truncated:
                        truncated = True
                    stale_entries.append({
                        "name": entry.name,
                        "path": str(entry_path),
                        "kind": kind,
                        "age_days": round(age_s / 86_400.0, 2),
                        "size_bytes": size_bytes,
                        "truncated": entry_truncated,
                        "stale": True,
                    })
        except OSError:
            roots_report.append({"path": str(root), "status": "error", "reason": "scan_failed"})
            continue

        roots_report.append({
            "path": str(root),
            "status": "ok",
            "reason": None,
            "stale_count": root_stale_count,
            "stale_bytes": root_stale_bytes,
            "skipped_symlinks": root_skipped_symlinks,
        })

    stale_entries.sort(key=lambda item: (-item["age_days"], item["name"]))
    return {
        "read_only": True,
        "stale_days": stale_days,
        "roots": roots_report,
        "entries": stale_entries,
        "stale_count": len(stale_entries),
        "stale_bytes": total_stale_bytes,
        "skipped_symlinks": total_skipped_symlinks,
        "scanned_entries": total_scanned,
        "truncated": truncated,
    }


def run_maintenance(
    *,
    state_root: str | os.PathLike[str] | None = None,
    keys_path: str | os.PathLike[str] | None = None,
    benchmark_jobs_path: str | os.PathLike[str] | None = None,
    media_jobs_path: str | os.PathLike[str] | None = None,
    temp_roots: Sequence[str | os.PathLike[str]] | None = None,
    domain_id: str | None = None,
    confirm: bool = False,
    detail_days: int = DEFAULT_DETAIL_DAYS,
    daily_days: int = DEFAULT_DAILY_DAYS,
    job_days: int = DEFAULT_JOB_DAYS,
    max_batches: int = DEFAULT_MAX_BATCHES,
    batch_size: int = DEFAULT_BATCH_SIZE,
    vacuum_threshold_bytes: int = DEFAULT_VACUUM_FREELIST_BYTES,
    force_vacuum: bool = False,
    stale_temp_days: int = DEFAULT_STALE_TEMP_DAYS,
    busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
    now: dt.datetime | str | None = None,
) -> dict[str, Any]:
    """Inspect or execute bounded local SQLite maintenance.

    Defaults to preview mode (``confirm=False``), performing zero mutations.
    Returns a structured dict and never prints.
    """
    confirm = _require_bool("confirm", confirm)
    force_vacuum = _require_bool("force_vacuum", force_vacuum)
    detail_days = _require_int_range("detail_days", detail_days, minimum=1, maximum=3660)
    daily_days = _require_int_range("daily_days", daily_days, minimum=detail_days, maximum=3660)
    job_days = _require_int_range("job_days", job_days, minimum=1, maximum=3660)
    max_batches = _require_int_range("max_batches", max_batches, minimum=1, maximum=10_000)
    batch_size = _require_int_range("batch_size", batch_size, minimum=1, maximum=50_000)
    vacuum_threshold_bytes = _require_int_range(
        "vacuum_threshold_bytes", vacuum_threshold_bytes, minimum=0
    )
    stale_temp_days = _require_int_range("stale_temp_days", stale_temp_days, minimum=0, maximum=3660)
    busy_timeout_seconds = _require_timeout(busy_timeout_seconds)
    now_dt = _normalize_now(now)

    if domain_id is not None:
        if not isinstance(domain_id, str) or not _DOMAIN_ID_RE.fullmatch(domain_id):
            raise ValueError("domain_id must be a bounded identifier")

    resolved_root = (
        default_state_root()
        if state_root is None
        else Path(os.path.expanduser(os.fspath(state_root)))
    )
    resolved_keys = (
        resolved_root / _DB_SPECS[0][1]
        if keys_path is None
        else Path(os.path.expanduser(os.fspath(keys_path)))
    )
    resolved_benchmark = (
        resolved_root / _DB_SPECS[1][1]
        if benchmark_jobs_path is None
        else Path(os.path.expanduser(os.fspath(benchmark_jobs_path)))
    )
    resolved_media = (
        resolved_root / _DB_SPECS[2][1]
        if media_jobs_path is None
        else Path(os.path.expanduser(os.fspath(media_jobs_path)))
    )
    resolved_temp_roots = (resolved_root / "tmp",) if temp_roots is None else tuple(temp_roots)

    keys_report = _process_keys_db(
        state_root=resolved_root,
        target_path=resolved_keys,
        now_dt=now_dt,
        confirm=confirm,
        domain_id=domain_id,
        detail_days=detail_days,
        daily_days=daily_days,
        max_batches=max_batches,
        batch_size=batch_size,
        vacuum_threshold_bytes=vacuum_threshold_bytes,
        force_vacuum=force_vacuum,
        busy_timeout_seconds=busy_timeout_seconds,
    )
    benchmark_report = _process_benchmark_jobs_db(
        state_root=resolved_root,
        target_path=resolved_benchmark,
        now_dt=now_dt,
        confirm=confirm,
        job_days=job_days,
        max_batches=max_batches,
        batch_size=batch_size,
        vacuum_threshold_bytes=vacuum_threshold_bytes,
        force_vacuum=force_vacuum,
        busy_timeout_seconds=busy_timeout_seconds,
    )
    media_report = _process_media_jobs_db(
        state_root=resolved_root,
        target_path=resolved_media,
        now_dt=now_dt,
        confirm=confirm,
        job_days=job_days,
        max_batches=max_batches,
        batch_size=batch_size,
        vacuum_threshold_bytes=vacuum_threshold_bytes,
        force_vacuum=force_vacuum,
        busy_timeout_seconds=busy_timeout_seconds,
    )

    databases = {
        "keys": keys_report,
        "benchmark_jobs": benchmark_report,
        "media_jobs": media_report,
    }
    temp_inventory = inventory_stale_temp_dirs(
        resolved_temp_roots,
        now=now_dt,
        stale_days=stale_temp_days,
    )
    overall_ok = all(item["status"] not in _FAILURE_STATUSES for item in databases.values())

    return {
        "schema": SCHEMA_VERSION,
        "mode": "run" if confirm else "preview",
        "confirm": confirm,
        "dry_run": not confirm,
        "ok": overall_ok,
        "generated_at": _format_utc(now_dt),
        "last_run_timestamp_seconds": now_dt.timestamp(),
        "retention": {
            "detail_days": detail_days,
            "daily_days": daily_days,
            "job_days": job_days,
            "max_batches": max_batches,
            "batch_size": batch_size,
            "vacuum_threshold_bytes": vacuum_threshold_bytes,
            "force_vacuum": force_vacuum,
            "stale_temp_days": stale_temp_days,
        },
        "databases": databases,
        "temp_inventory": temp_inventory,
    }


def maintenance_status(
    *,
    state_root: str | os.PathLike[str] | None = None,
    keys_path: str | os.PathLike[str] | None = None,
    benchmark_jobs_path: str | os.PathLike[str] | None = None,
    media_jobs_path: str | os.PathLike[str] | None = None,
    temp_roots: Sequence[str | os.PathLike[str]] | None = None,
    domain_id: str | None = None,
    detail_days: int = DEFAULT_DETAIL_DAYS,
    daily_days: int = DEFAULT_DAILY_DAYS,
    job_days: int = DEFAULT_JOB_DAYS,
    vacuum_threshold_bytes: int = DEFAULT_VACUUM_FREELIST_BYTES,
    stale_temp_days: int = DEFAULT_STALE_TEMP_DAYS,
    busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
    now: dt.datetime | str | None = None,
) -> dict[str, Any]:
    """Read-only maintenance status snapshot (alias for preview mode)."""
    return run_maintenance(
        state_root=state_root,
        keys_path=keys_path,
        benchmark_jobs_path=benchmark_jobs_path,
        media_jobs_path=media_jobs_path,
        temp_roots=temp_roots,
        domain_id=domain_id,
        confirm=False,
        detail_days=detail_days,
        daily_days=daily_days,
        job_days=job_days,
        vacuum_threshold_bytes=vacuum_threshold_bytes,
        force_vacuum=False,
        stale_temp_days=stale_temp_days,
        busy_timeout_seconds=busy_timeout_seconds,
        now=now,
    )


def _escape_prom_label(value: object) -> str:
    text = str(value)
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _prom_labels(labels: Mapping[str, object]) -> str:
    parts = [f'{key}="{_escape_prom_label(val)}"' for key, val in sorted(labels.items())]
    return "{" + ",".join(parts) + "}" if parts else ""


def render_maintenance_prometheus(report: Mapping[str, Any]) -> str:
    """Render a maintenance report dictionary in Prometheus text exposition format.

    Emits only low-cardinality labels (database logical name, bounded status,
    row kind) and never emits filesystem paths, hostnames, or secrets.
    """
    if not isinstance(report, Mapping):
        raise ValueError("report must be a mapping")

    lines: list[str] = []

    def _header(metric: str, mtype: str, help_text: str) -> None:
        lines.append(f"# HELP {metric} {help_text}")
        lines.append(f"# TYPE {metric} {mtype}")

    _header("anvil_maintenance_ok", "gauge", "Whether the last maintenance inspection or run completed without errors (1=ok, 0=error).")
    lines.append(f"anvil_maintenance_ok {1 if report.get('ok') else 0}")

    _header("anvil_maintenance_confirmed", "gauge", "Whether the maintenance run mutated databases (1=confirmed, 0=preview).")
    lines.append(f"anvil_maintenance_confirmed {1 if report.get('confirm') else 0}")

    ts = report.get("last_run_timestamp_seconds")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(float(ts)):
        _header("anvil_maintenance_last_run_timestamp_seconds", "gauge", "Unix timestamp of the latest maintenance inspection or run.")
        lines.append(f"anvil_maintenance_last_run_timestamp_seconds {float(ts):.6f}")

    databases = report.get("databases")
    db_items: list[tuple[str, Mapping[str, Any]]] = []
    if isinstance(databases, Mapping):
        for db_name in sorted(databases):
            entry = databases[db_name]
            if isinstance(entry, Mapping):
                db_items.append((str(db_name), entry))

    _header("anvil_maintenance_db_present", "gauge", "Whether the SQLite database file is present and validated (1=present, 0=absent).")
    for db_name, entry in db_items:
        present = 0 if entry.get("status") == "absent" else 1 if entry.get("status") != "rejected" else 0
        lines.append(f"anvil_maintenance_db_present{_prom_labels({'db': db_name})} {present}")

    _header("anvil_maintenance_db_status", "gauge", "Current status of each SQLite maintenance target (1 for active status).")
    for db_name, entry in db_items:
        status = str(entry.get("status") or "unknown")
        lines.append(f"anvil_maintenance_db_status{_prom_labels({'db': db_name, 'status': status})} 1")

    size_lines = []
    wal_lines = []
    freelist_lines = []
    reclaimed_lines = []
    vacuumed_lines = []
    eligible_lines = []
    pruned_lines = []

    for db_name, entry in db_items:
        size_val = entry.get("size_bytes")
        if type(size_val) is int:
            size_lines.append(f"anvil_maintenance_db_size_bytes{_prom_labels({'db': db_name})} {size_val}")
        wal_val = entry.get("wal_bytes")
        if type(wal_val) is int:
            wal_lines.append(f"anvil_maintenance_db_wal_bytes{_prom_labels({'db': db_name})} {wal_val}")
        freelist_val = entry.get("freelist_bytes")
        if type(freelist_val) is int:
            freelist_lines.append(f"anvil_maintenance_db_freelist_bytes{_prom_labels({'db': db_name})} {freelist_val}")
        reclaimed_val = entry.get("bytes_reclaimed")
        if type(reclaimed_val) is int and entry.get("status") == "ok":
            reclaimed_lines.append(f"anvil_maintenance_db_bytes_reclaimed{_prom_labels({'db': db_name})} {reclaimed_val}")
        if entry.get("status") == "ok":
            vacuumed_lines.append(
                f"anvil_maintenance_db_vacuumed{_prom_labels({'db': db_name})} {1 if entry.get('vacuumed') else 0}"
            )
        eligible = entry.get("eligible_rows")
        if isinstance(eligible, Mapping):
            for kind in sorted(eligible):
                count = eligible[kind]
                if type(count) is int:
                    eligible_lines.append(
                        f"anvil_maintenance_db_eligible_rows{_prom_labels({'db': db_name, 'kind': str(kind)})} {count}"
                    )
        pruned = entry.get("pruned_rows")
        if isinstance(pruned, Mapping):
            for kind in sorted(pruned):
                count = pruned[kind]
                if type(count) is int:
                    pruned_lines.append(
                        f"anvil_maintenance_db_pruned_rows{_prom_labels({'db': db_name, 'kind': str(kind)})} {count}"
                    )

    if size_lines:
        _header("anvil_maintenance_db_size_bytes", "gauge", "SQLite main database file size in bytes.")
        lines.extend(size_lines)
    if wal_lines:
        _header("anvil_maintenance_db_wal_bytes", "gauge", "SQLite WAL sidecar file size in bytes.")
        lines.extend(wal_lines)
    if freelist_lines:
        _header("anvil_maintenance_db_freelist_bytes", "gauge", "Reclaimable SQLite freelist bytes.")
        lines.extend(freelist_lines)
    if reclaimed_lines:
        _header("anvil_maintenance_db_bytes_reclaimed", "gauge", "Bytes reclaimed from SQLite main database during the run.")
        lines.extend(reclaimed_lines)
    if vacuumed_lines:
        _header("anvil_maintenance_db_vacuumed", "gauge", "Whether SQLite VACUUM ran for the database (1=yes, 0=no).")
        lines.extend(vacuumed_lines)
    if eligible_lines:
        _header("anvil_maintenance_db_eligible_rows", "gauge", "Rows eligible for pruning under the active retention policy.")
        lines.extend(eligible_lines)
    if pruned_lines:
        _header("anvil_maintenance_db_pruned_rows", "gauge", "Rows deleted during the maintenance run.")
        lines.extend(pruned_lines)

    temp_inv = report.get("temp_inventory")
    if isinstance(temp_inv, Mapping):
        stale_count = temp_inv.get("stale_count")
        stale_bytes = temp_inv.get("stale_bytes")
        if type(stale_count) is int:
            _header("anvil_maintenance_stale_temp_dirs", "gauge", "Count of stale temp entries identified read-only.")
            lines.append(f"anvil_maintenance_stale_temp_dirs {stale_count}")
        if type(stale_bytes) is int:
            _header("anvil_maintenance_stale_temp_bytes", "gauge", "Total bytes inside stale temp entries identified read-only.")
            lines.append(f"anvil_maintenance_stale_temp_bytes {stale_bytes}")

    return "\n".join(lines) + "\n"


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_BUSY_TIMEOUT_SECONDS",
    "DEFAULT_DAILY_DAYS",
    "DEFAULT_DETAIL_DAYS",
    "DEFAULT_JOB_DAYS",
    "DEFAULT_MAX_BATCHES",
    "DEFAULT_STALE_TEMP_DAYS",
    "DEFAULT_VACUUM_FREELIST_BYTES",
    "SCHEMA_VERSION",
    "default_state_root",
    "inventory_stale_temp_dirs",
    "maintenance_status",
    "render_maintenance_prometheus",
    "run_maintenance",
]

"""Command declarations and thin CLI wrapper for ``anvil-serving maintenance``."""

from __future__ import annotations

import argparse
import json
import math
from typing import Any, Mapping, Sequence

from .family import command_family
from .spec import CommandNode, _handler, _node, _option


_COMMON_OPTIONS = (
    _option("--state-dir", value_name="PATH", summary="Override Anvil Serving state directory (default: ~/.anvil-serving)."),
    _option("--keys-db", value_name="PATH", summary="Override keys.sqlite3 path inside --state-dir."),
    _option("--benchmark-db", value_name="PATH", summary="Override benchmark-jobs.sqlite3 path inside --state-dir."),
    _option("--media-db", value_name="PATH", summary="Override media-jobs.sqlite3 path inside --state-dir."),
    _option("--temp-root", value_name="PATH", summary="Repeatable temp directory root for read-only stale inventory."),
    _option("--domain-id", value_name="ID", summary="Limit keys.sqlite3 inspection/pruning to one usage domain id."),
    _option("--detail-days", value_name="DAYS", summary="keys.sqlite3 detail row retention in days (default: 90)."),
    _option("--daily-days", value_name="DAYS", summary="keys.sqlite3 daily rollup retention in days (default: 365)."),
    _option("--job-days", value_name="DAYS", summary="Terminal completed/failed job retention in days (default: 180)."),
    _option("--vacuum-threshold-bytes", value_name="BYTES", summary="Reclaimable freelist byte threshold for conditional VACUUM (default: 10 MiB)."),
    _option("--stale-temp-days", value_name="DAYS", summary="Age threshold for read-only stale temp directory inventory (default: 7)."),
    _option("--busy-timeout", value_name="SECONDS", summary="Bounded SQLite busy timeout in seconds (default: 5.0)."),
    _option("--format", value_name="FORMAT", summary="Output format: text, json, or prometheus (default: text)."),
)

_RUN_OPTIONS = (
    _option("--dry-run", summary="Preview without mutating databases (default when --confirm is omitted)."),
    _option(
        "--confirm",
        summary="Execute bounded pruning and conditional compaction instead of previewing.",
        requires_confirmation=True,
    ),
    _option("--max-batches", value_name="N", summary="Maximum prune batches per database (default: 100)."),
    _option("--batch-size", value_name="N", summary="Maximum rows deleted per batch (default: 200)."),
    _option("--force-vacuum", summary="Force SQLite VACUUM even when freelist bytes are below threshold."),
)


@command_family(category="Control Plane & Fleet")
def commands() -> CommandNode:
    return _node(
        "maintenance",
        "Inspect and run bounded SQLite and local-state maintenance.",
        children=(
            _node(
                "status",
                "Inspect SQLite sizes, freelist bytes, prune eligibility, and stale temp directories read-only.",
                options=_COMMON_OPTIONS,
                handler=_handler(
                    "anvil_serving.commands.maintenance",
                    attribute="dispatch",
                    argv_prefix=("status",),
                ),
                docs_anchor="docs/cli/maintenance.md#status",
            ),
            _node(
                "run",
                "Preview or execute bounded SQLite pruning and conditional VACUUM.",
                options=_RUN_OPTIONS + _COMMON_OPTIONS,
                handler=_handler(
                    "anvil_serving.commands.maintenance",
                    attribute="dispatch",
                    argv_prefix=("run",),
                    forward_confirm_flag=True,
                ),
                mutation_class="mutate",
                docs_anchor="docs/cli/maintenance.md#run",
            ),
        ),
        docs_anchor="docs/cli/maintenance.md",
    )


class _SilentArgumentParser(argparse.ArgumentParser):
    """Raise ValueError instead of printing/exiting directly from library dispatch."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise ValueError(message)


def _format_human_summary(report: Mapping[str, Any]) -> str:
    mode = str(report.get("mode", "preview"))
    status = "ok" if report.get("ok") else "error"
    lines = [f"maintenance {mode}: {status} ({report.get('generated_at', '')})"]
    databases = report.get("databases")
    if isinstance(databases, Mapping):
        for db_name in ("keys", "benchmark_jobs", "media_jobs"):
            entry = databases.get(db_name)
            if not isinstance(entry, Mapping):
                continue
            db_status = str(entry.get("status", "unknown"))
            reason = entry.get("reason")
            reason_suffix = f" ({reason})" if reason else ""
            size_bytes = entry.get("size_bytes")
            freelist_bytes = entry.get("freelist_bytes")
            eligible = entry.get("eligible_rows") or {}
            pruned = entry.get("pruned_rows") or {}
            vac = "yes" if entry.get("vacuumed") else "no"
            parts = [f"  {db_name}: {db_status}{reason_suffix}"]
            if type(size_bytes) is int:
                parts.append(f"size={size_bytes}B")
            if type(freelist_bytes) is int:
                parts.append(f"freelist={freelist_bytes}B")
            if isinstance(eligible, Mapping) and eligible:
                elig_str = ",".join(f"{k}={v}" for k, v in sorted(eligible.items()))
                parts.append(f"eligible={elig_str}")
            if isinstance(pruned, Mapping) and any(v for v in pruned.values() if type(v) is int):
                pruned_str = ",".join(f"{k}={v}" for k, v in sorted(pruned.items()))
                parts.append(f"pruned={pruned_str}")
            if db_status == "ok":
                parts.append(f"vacuumed={vac}")
            lines.append(" ".join(parts))
    temp_inv = report.get("temp_inventory")
    if isinstance(temp_inv, Mapping):
        lines.append(
            f"  temp_inventory: stale={temp_inv.get('stale_count', 0)} "
            f"bytes={temp_inv.get('stale_bytes', 0)}B "
            f"truncated={bool(temp_inv.get('truncated', False))}"
        )
    return "\n".join(lines) + "\n"


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state-dir", metavar="PATH")
    parser.add_argument("--keys-db", metavar="PATH")
    parser.add_argument("--benchmark-db", metavar="PATH")
    parser.add_argument("--media-db", metavar="PATH")
    parser.add_argument("--temp-root", action="append", metavar="PATH")
    parser.add_argument("--domain-id", metavar="ID")
    parser.add_argument("--detail-days", type=int, default=90, metavar="DAYS")
    parser.add_argument("--daily-days", type=int, default=365, metavar="DAYS")
    parser.add_argument("--job-days", type=int, default=180, metavar="DAYS")
    parser.add_argument("--vacuum-threshold-bytes", type=int, default=10 * 1024 * 1024, metavar="BYTES")
    parser.add_argument("--stale-temp-days", type=int, default=7, metavar="DAYS")
    parser.add_argument("--busy-timeout", type=float, default=5.0, metavar="SECONDS")
    parser.add_argument("--format", dest="output_format", choices=("text", "json", "prometheus"), default="text")


def _validate_args(args: argparse.Namespace, *, is_run: bool) -> None:
    if args.detail_days < 1 or args.detail_days > 3660:
        raise ValueError("--detail-days must be an integer between 1 and 3660")
    if args.daily_days < args.detail_days or args.daily_days > 3660:
        raise ValueError("--daily-days must be an integer between --detail-days and 3660")
    if args.job_days < 1 or args.job_days > 3660:
        raise ValueError("--job-days must be an integer between 1 and 3660")
    if args.vacuum_threshold_bytes < 0:
        raise ValueError("--vacuum-threshold-bytes must be >= 0")
    if args.stale_temp_days < 0 or args.stale_temp_days > 3660:
        raise ValueError("--stale-temp-days must be an integer between 0 and 3660")
    if not math.isfinite(args.busy_timeout) or not (0.0 < args.busy_timeout <= 60.0):
        raise ValueError("--busy-timeout must be finite and in (0, 60]")
    if is_run:
        if args.dry_run and args.confirm:
            raise ValueError("--dry-run and --confirm cannot be used together")
        if args.max_batches < 1 or args.max_batches > 10_000:
            raise ValueError("--max-batches must be an integer between 1 and 10000")
        if args.batch_size < 1 or args.batch_size > 50_000:
            raise ValueError("--batch-size must be an integer between 1 and 50000")


def dispatch(argv: Sequence[str]) -> Any:
    """Execute ``anvil-serving maintenance status|run`` and return a ``CommandResult``."""
    from .. import maintenance
    from ..operator_output import CommandResult, OperatorError, UsageError

    parser = _SilentArgumentParser(prog="anvil-serving maintenance", add_help=True)
    sub = parser.add_subparsers(dest="action")

    status_p = sub.add_parser("status", add_help=True)
    _add_common_args(status_p)

    run_p = sub.add_parser("run", add_help=True)
    _add_common_args(run_p)
    run_p.add_argument("--dry-run", action="store_true")
    run_p.add_argument("--confirm", action="store_true")
    run_p.add_argument("--max-batches", type=int, default=maintenance.DEFAULT_MAX_BATCHES, metavar="N")
    run_p.add_argument("--batch-size", type=int, default=maintenance.DEFAULT_BATCH_SIZE, metavar="N")
    run_p.add_argument("--force-vacuum", action="store_true")

    try:
        args = parser.parse_args(list(argv))
        if args.action not in ("status", "run"):
            raise ValueError("choose an action: status or run")
        is_run = args.action == "run"
        _validate_args(args, is_run=is_run)
    except ValueError as exc:
        err = UsageError(str(exc), code="invalid_maintenance_args")
        return CommandResult(error=err, human_stderr=f"anvil-serving maintenance: {err.message}\n")

    try:
        if args.action == "status":
            report = maintenance.maintenance_status(
                state_root=args.state_dir,
                keys_path=args.keys_db,
                benchmark_jobs_path=args.benchmark_db,
                media_jobs_path=args.media_db,
                temp_roots=args.temp_root,
                domain_id=args.domain_id,
                detail_days=args.detail_days,
                daily_days=args.daily_days,
                job_days=args.job_days,
                vacuum_threshold_bytes=args.vacuum_threshold_bytes,
                stale_temp_days=args.stale_temp_days,
                busy_timeout_seconds=args.busy_timeout,
            )
        else:
            confirm = bool(args.confirm) and not bool(args.dry_run)
            report = maintenance.run_maintenance(
                state_root=args.state_dir,
                keys_path=args.keys_db,
                benchmark_jobs_path=args.benchmark_db,
                media_jobs_path=args.media_db,
                temp_roots=args.temp_root,
                domain_id=args.domain_id,
                confirm=confirm,
                detail_days=args.detail_days,
                daily_days=args.daily_days,
                job_days=args.job_days,
                max_batches=args.max_batches,
                batch_size=args.batch_size,
                vacuum_threshold_bytes=args.vacuum_threshold_bytes,
                force_vacuum=bool(args.force_vacuum),
                stale_temp_days=args.stale_temp_days,
                busy_timeout_seconds=args.busy_timeout,
            )
    except ValueError as exc:
        err = UsageError(str(exc), code="invalid_maintenance_args")
        return CommandResult(error=err, human_stderr=f"anvil-serving maintenance: {err.message}\n")

    if args.output_format == "prometheus":
        rendered = maintenance.render_maintenance_prometheus(report)
    elif args.output_format == "json":
        rendered = json.dumps(report, indent=2) + "\n"
    else:
        rendered = _format_human_summary(report)

    if args.action == "run" and bool(args.confirm) and not report.get("ok"):
        err = OperatorError(
            "One or more maintenance targets failed validation or execution.",
            code="maintenance_incomplete",
        )
        return CommandResult(
            data=report,
            error=err,
            human_stdout=rendered,
            human_stderr=f"anvil-serving maintenance: {err.message}\n",
        )

    return CommandResult(data=report, human_stdout=rendered)

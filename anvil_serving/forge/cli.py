"""``anvil-serving forge``: maintenance-window and training orchestration CLI."""

from __future__ import annotations

import argparse
from typing import Any

from .. import guard
from ..operator_output import (
    CommandResult,
    OperatorError,
    PartialResultError,
    SafetyError,
    UsageError,
)
from .maintenance import (
    ManagedRecipeTarget,
    MaintenanceConfigError,
    MaintenanceError,
    capture_host_snapshot,
    load_maintenance_config,
    run_maintenance_window,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="anvil-serving forge",
        description="Manage GPU maintenance windows and LoRA fine-tuning workflows.",
    )
    sub_domain = parser.add_subparsers(dest="domain", required=True, metavar="{maintenance}")
    p_maint = sub_domain.add_parser(
        "maintenance",
        help="Capture host snapshots, unload promoted serves cleanly, run bounded work, and guarantee restoration.",
    )
    sub_act = p_maint.add_subparsers(dest="action", required=True, metavar="{snapshot,validate,run}")

    p_snap = sub_act.add_parser("snapshot", help="Capture GPU VRAM, host RAM, and running recipe state.")
    p_snap.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    for act, parser_help in (
        ("validate", "Validate a maintenance-window TOML configuration offline."),
        (
            "run",
            "Execute a bounded workload inside a managed GPU maintenance window with guaranteed restoration.",
        ),
    ):
        subp = sub_act.add_parser(act, help=parser_help)
        subp.add_argument("--config", metavar="PATH", help="Optional maintenance-window TOML config.")
        subp.add_argument(
            "--recipe",
            action="append",
            default=None,
            metavar="MODEL",
            help="Repeatable promoted recipe selector to unload before work and reload in reverse order.",
        )
        subp.add_argument(
            "--container",
            action="append",
            default=None,
            metavar="NAME",
            help="Optional container name paired positionally with --recipe.",
        )
        subp.add_argument("--registry", metavar="PATH", help="Optional serve-recipe registry TOML.")
        subp.add_argument(
            "--workload-cmd",
            metavar="CMD",
            help="Bounded workload command string to execute during the maintenance window.",
        )
        subp.add_argument("--workload-cwd", metavar="PATH", help="Working directory for the workload.")
        subp.add_argument(
            "--workload-timeout",
            type=int,
            metavar="SECONDS",
            help="Workload execution timeout in seconds (1-86400).",
        )
        subp.add_argument(
            "--health-timeout",
            type=int,
            metavar="SECONDS",
            help="Post-reload health polling timeout per target in seconds (1-3600).",
        )
        subp.add_argument(
            "--preflight-timeout",
            type=int,
            metavar="SECONDS",
            help="Eval preflight timeout per target in seconds (1-3600).",
        )
        subp.add_argument(
            "--preflight-base-url",
            metavar="URL",
            help="Optional OpenAI-compatible 127.0.0.1 base URL for preflight checks.",
        )
        subp.add_argument(
            "--preflight-model",
            metavar="MODEL",
            help="Model id paired with --preflight-base-url.",
        )
        subp.add_argument(
            "--preflight-checks",
            default=None,
            metavar="LIST",
            help="Comma-separated eval preflight checks (default: smoke).",
        )
        subp.add_argument(
            "--no-preflight",
            action="store_true",
            help="Skip eval preflight after health verification.",
        )
        subp.add_argument("--receipt", metavar="PATH", help="Atomic JSON receipt output path.")
        if act == "run":
            subp.add_argument(
                "--dry-run",
                action="store_true",
                help="Validate and emit pre-flight plan without unloading serves or writing receipts.",
            )
            subp.add_argument("--confirm", action="store_true", help=argparse.SUPPRESS)
        subp.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    return parser


def _targets_from_args(args: argparse.Namespace) -> list[ManagedRecipeTarget] | None:
    if args.recipe is None:
        orphaned = [
            flag
            for flag, active in (
                ("--container", args.container is not None),
                ("--registry", args.registry is not None),
                ("--no-preflight", bool(args.no_preflight)),
                ("--preflight-base-url", args.preflight_base_url is not None),
                ("--preflight-model", args.preflight_model is not None),
                ("--preflight-checks", args.preflight_checks is not None),
            )
            if active
        ]
        if orphaned:
            raise MaintenanceConfigError(
                f"{', '.join(orphaned)} requires at least one --recipe selector"
            )
        return None
    containers = args.container or []
    if len(containers) > len(args.recipe):
        raise MaintenanceConfigError(
            "more --container flags supplied than --recipe selectors"
        )
    if (args.preflight_base_url or args.preflight_model) and len(args.recipe) > 1:
        raise MaintenanceConfigError(
            "--preflight-base-url / --preflight-model apply only to a single --recipe; "
            "use --config TOML for multi-target preflight overrides"
        )
    targets: list[ManagedRecipeTarget] = []
    checks = args.preflight_checks if args.preflight_checks is not None else "smoke"
    for idx, model in enumerate(args.recipe):
        container = containers[idx] if idx < len(containers) else None
        targets.append(
            ManagedRecipeTarget(
                model=model,
                container=container,
                registry=args.registry,
                preflight_base_url=args.preflight_base_url,
                preflight_model=args.preflight_model,
                preflight_checks=checks,
                verify_preflight=not args.no_preflight,
            )
        )
    return targets


def _load_spec_from_args(args: argparse.Namespace) -> Any:
    targets = _targets_from_args(args)
    return load_maintenance_config(
        args.config,
        targets_override=targets,
        workload_override=args.workload_cmd,
        workload_cwd=args.workload_cwd,
        workload_timeout_seconds=args.workload_timeout,
        health_timeout_seconds=args.health_timeout,
        preflight_timeout_seconds=args.preflight_timeout,
        receipt_path=args.receipt,
    )


def run_cli(argv: list[str] | None = None) -> CommandResult:
    """Execute one ``forge`` subcommand and return a structured ``CommandResult``."""
    args = _build_parser().parse_args(argv)

    if args.domain != "maintenance":
        err = UsageError(f"unsupported forge domain: {args.domain}", code="invalid_forge_domain")
        return CommandResult(error=err, human_stderr=f"{err.message}\n")

    if args.action == "snapshot":
        snap = capture_host_snapshot()
        gpus = snap["gpus"]
        ram = snap["host_ram"]
        ram_str = (
            f"{ram['mem_available_mib']}MiB/{ram['mem_total_mib']}MiB"
            if isinstance(ram, dict)
            else "unavailable"
        )
        summary = (
            f"forge maintenance snapshot: gpus={len(gpus)}, "
            f"host_ram_avail={ram_str}, running_recipes={len(snap['running_recipes'])}\n"
        )
        return CommandResult(data=snap, human_stdout=summary)

    if args.action == "validate":
        try:
            spec = _load_spec_from_args(args)
        except MaintenanceConfigError as exc:
            err = UsageError(f"forge maintenance validate: {exc}", code="invalid_maintenance_config")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        payload = {
            "ok": True,
            "targets": [t.identity_dict() for t in spec.targets],
            "workload_args": list(spec.workload_args),
            "workload_timeout_seconds": spec.workload_timeout_seconds,
            "health_timeout_seconds": spec.health_timeout_seconds,
            "preflight_timeout_seconds": spec.preflight_timeout_seconds,
            "receipt_path": spec.receipt_path,
        }
        summary = (
            f"forge maintenance validate: ok (targets={len(spec.targets)}, "
            f"workload={'configured' if spec.workload_args else 'none'})\n"
        )
        return CommandResult(data=payload, human_stdout=summary)

    if args.action == "run":
        if not args.dry_run and not args.confirm and not guard.confirmation_authorized():
            err = SafetyError(
                "confirmation required for forge maintenance run (pass --confirm or --dry-run)",
                code="confirmation_required",
            )
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        try:
            spec = _load_spec_from_args(args)
            receipt = run_maintenance_window(spec, dry_run=args.dry_run)
        except MaintenanceConfigError as exc:
            err = UsageError(f"forge maintenance run: {exc}", code="invalid_maintenance_config")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        except (MaintenanceError, OSError, ValueError) as exc:
            err = OperatorError(f"forge maintenance run: {exc}", code="maintenance_window_failed")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")

        summary = (
            f"forge maintenance run ({receipt['status']}): "
            f"targets={len(spec.targets)} restoration_ok={receipt.get('restoration_ok', True)} "
            f"elapsed_ms={receipt['elapsed_ms']}\n"
        )
        if receipt["ok"]:
            return CommandResult(data=receipt, human_stdout=summary)
        if not receipt.get("restoration_ok", True):
            err = PartialResultError(
                f"forge maintenance run failed to restore all serves (status={receipt['status']})",
                code="maintenance_restoration_failed",
                details={"status": receipt["status"], "receipt_path": receipt.get("receipt_path")},
            )
            return CommandResult(data=receipt, error=err, human_stderr=f"{err.message}\n")
        err_code = (
            "maintenance_unload_failed"
            if receipt["status"] == "unload_failed_restored"
            else "maintenance_workload_failed"
        )
        err = OperatorError(
            f"forge maintenance run failed (status={receipt['status']}; serves restored)",
            code=err_code,
            details={"status": receipt["status"], "receipt_path": receipt.get("receipt_path")},
        )
        return CommandResult(data=receipt, error=err, human_stderr=f"{err.message}\n")

    err = UsageError(f"unsupported forge maintenance action: {args.action}", code="invalid_action")
    return CommandResult(error=err, human_stderr=f"{err.message}\n")

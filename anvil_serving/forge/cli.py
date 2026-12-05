"""``anvil-serving forge``: maintenance-window and training orchestration CLI."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .. import guard
from ..operator_output import (
    CommandResult,
    OperatorError,
    PartialResultError,
    SafetyError,
    UsageError,
)
from .ab_eval import (
    VALID_THINKING,
    EvalConfigError,
    EvalExecutionError,
    load_eval_config,
    load_task_pack,
    render_comparison_report,
    run_ab_eval,
)
from .config import TrainerConfigError, load_training_config
from .maintenance import (
    ManagedRecipeTarget,
    MaintenanceConfigError,
    MaintenanceError,
    capture_host_snapshot,
    load_maintenance_config,
    run_maintenance_window,
)
from .package import (
    VALID_EXPORT_FORMATS,
    PackageConfigError,
    PackageExecutionError,
    load_package_config,
    run_packaging,
)
from .registry import (
    ADAPTER_LIFECYCLE_STATES,
    INITIAL_REGISTER_STATES,
    AdapterRegistryError,
    AdapterRegistryIOError,
    compute_adapter_digests,
    inspect_adapter,
    list_adapters,
    register_adapter,
    retire_adapter,
)
from .trainer import TrainerError, run_training, verify_dataset_manifest


def _add_train_common_args(subp: argparse.ArgumentParser) -> None:
    subp.add_argument("--config", required=True, metavar="PATH", help="Declarative LoRA training TOML config.")
    subp.add_argument("--dataset-manifest", metavar="PATH", help="Override dataset manifest.json path.")
    subp.add_argument(
        "--expected-manifest-sha256",
        metavar="HEX",
        help="Pin exact SHA-256 digest of dataset manifest.json.",
    )
    subp.add_argument("--base-model", metavar="PATH", help="Override base model directory path.")
    subp.add_argument("--output-dir", metavar="PATH", help="Override adapter/evidence output directory.")
    subp.add_argument("--trainer-python", metavar="PATH", help="Override external trainer Python executable.")
    subp.add_argument("--maintenance-config", metavar="PATH", help="Override maintenance window TOML config.")
    subp.add_argument("--max-seq-len", type=int, metavar="TOKENS", help="Override max sequence length (256-32768).")
    subp.add_argument("--epochs", type=int, metavar="N", help="Override training epochs (1-50).")
    subp.add_argument(
        "--dry-run-tokenize",
        action="store_true",
        default=None,
        help="Validate worker tokenization only without loading model weights.",
    )


def _add_eval_common_args(subp: argparse.ArgumentParser) -> None:
    subp.add_argument("--config", required=True, metavar="PATH", help="Declarative A/B evaluation TOML config.")
    subp.add_argument("--arms", metavar="LIST", help="Comma-separated arms (live_serve,base_bf16,adapter_bf16).")
    subp.add_argument("--task-pack", metavar="PATH", help="Override task pack JSON path.")
    subp.add_argument("--output-dir", metavar="PATH", help="Override evaluation output directory.")
    subp.add_argument("--adapter-id", metavar="ID", help="Override registered adapter id.")
    subp.add_argument("--registry", metavar="PATH", help="Override adapter registry JSON path.")
    subp.add_argument("--maintenance-config", metavar="PATH", help="Override maintenance window TOML config.")
    subp.add_argument("--live-base-url", metavar="URL", help="Override 127.0.0.1 live serve OpenAI base URL.")
    subp.add_argument("--live-model", metavar="MODEL", help="Override live serve model id.")
    subp.add_argument(
        "--reasoning-effort",
        choices=VALID_THINKING,
        metavar="EFFORT",
        help="Override default reasoning effort.",
    )


def _add_package_common_args(subp: argparse.ArgumentParser) -> None:
    subp.add_argument("--config", required=True, metavar="PATH", help="Declarative FLARE packaging TOML config.")
    subp.add_argument("--output-dir", metavar="PATH", help="Override packaging output directory.")
    subp.add_argument("--adapter-id", metavar="ID", help="Override registered adapter id.")
    subp.add_argument("--registry", metavar="PATH", help="Override adapter registry JSON path.")
    subp.add_argument("--candidate-recipe", metavar="PATH", help="Override candidate recipe TOML output path.")
    subp.add_argument(
        "--export-format",
        choices=VALID_EXPORT_FORMATS,
        metavar="FMT",
        help="Override export format (flare_nvfp4_csf, merged_bf16).",
    )
    subp.add_argument("--maintenance-config", metavar="PATH", help="Override maintenance window TOML config.")
    subp.add_argument(
        "--run-preflight",
        action="store_true",
        default=None,
        help="Run eval preflight against configured candidate endpoint without auto-promoting.",
    )
    subp.add_argument(
        "--overwrite-candidate",
        action="store_true",
        default=None,
        help="Overwrite an existing unpromoted candidate recipe TOML.",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="anvil-serving forge",
        description="Manage GPU maintenance windows and LoRA fine-tuning workflows.",
    )
    sub_domain = parser.add_subparsers(
        dest="domain", required=True, metavar="{maintenance,train,adapters,eval,package}"
    )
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

    p_train = sub_domain.add_parser(
        "train",
        help="Validate declarative LoRA configs, verify dataset digests, and run isolated training.",
    )
    sub_train = p_train.add_subparsers(dest="action", required=True, metavar="{validate,run}")
    p_tval = sub_train.add_parser("validate", help="Validate LoRA training config and dataset manifest digests.")
    _add_train_common_args(p_tval)
    p_tval.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_trun = sub_train.add_parser("run", help="Run declarative LoRA training in an isolated trainer environment.")
    _add_train_common_args(p_trun)
    p_trun.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify config, dataset digests, and trainer plan without GPU mutations or writes.",
    )
    p_trun.add_argument("--confirm", action="store_true", help=argparse.SUPPRESS)
    p_trun.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_adapters = sub_domain.add_parser(
        "adapters",
        help="Track, verify, and retire LoRA adapters and their dataset/training lineage.",
    )
    sub_adap = p_adapters.add_subparsers(
        dest="action", required=True, metavar="{list,inspect,register,retire}"
    )

    p_alist = sub_adap.add_parser("list", help="List registered LoRA adapters.")
    p_alist.add_argument("--registry", metavar="PATH", help="Override adapter registry JSON path.")
    p_alist.add_argument(
        "--state",
        choices=ADAPTER_LIFECYCLE_STATES,
        metavar="STATE",
        help="Filter by lifecycle state (candidate, qualified, promoted, retired).",
    )
    p_alist.add_argument("--base-model", metavar="MODEL", help="Filter by base model identifier or path.")
    p_alist.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_ainsp = sub_adap.add_parser("inspect", help="Inspect one registered adapter and verify SHA-256 digests.")
    p_ainsp.add_argument("adapter_id", metavar="ADAPTER_ID", help="Adapter id in the registry.")
    p_ainsp.add_argument("--registry", metavar="PATH", help="Override adapter registry JSON path.")
    p_ainsp.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip recomputing SHA-256 checksums across adapter files.",
    )
    p_ainsp.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_areg = sub_adap.add_parser("register", help="Register a LoRA adapter and record its lineage.")
    p_areg.add_argument("--id", required=True, dest="adapter_id", metavar="ID", help="Unique adapter id slug.")
    p_areg.add_argument(
        "--adapter-dir",
        metavar="PATH",
        help="Adapter directory path (optional when --training-receipt provides it).",
    )
    p_areg.add_argument("--base-model", metavar="MODEL", help="Base model path or identifier.")
    p_areg.add_argument("--base-model-revision", metavar="REV", help="Expected base model revision.")
    p_areg.add_argument("--family-preset", metavar="PRESET", help="Model family LoRA target preset.")
    p_areg.add_argument("--dataset-manifest", metavar="PATH", help="Dataset manifest.json path.")
    p_areg.add_argument(
        "--dataset-manifest-sha256",
        metavar="HEX",
        help="Expected 64-char SHA-256 digest of dataset manifest.json.",
    )
    p_areg.add_argument(
        "--training-receipt",
        metavar="PATH",
        help="Optional training-receipt.json to verify and populate lineage from.",
    )
    p_areg.add_argument(
        "--state",
        default="candidate",
        choices=INITIAL_REGISTER_STATES,
        metavar="STATE",
        help="Initial lifecycle state (candidate, qualified, retired; default: candidate).",
    )
    p_areg.add_argument("--notes", metavar="TEXT", help="Optional registration notes.")
    p_areg.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace an existing entry with the same --id.",
    )
    p_areg.add_argument("--registry", metavar="PATH", help="Override adapter registry JSON path.")
    p_areg.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify digests and lineage without modifying the registry file.",
    )
    p_areg.add_argument("--confirm", action="store_true", help=argparse.SUPPRESS)
    p_areg.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_aret = sub_adap.add_parser("retire", help="Mark a registered adapter as retired.")
    p_aret.add_argument("adapter_id", metavar="ADAPTER_ID", help="Adapter id in the registry.")
    p_aret.add_argument("--reason", required=True, metavar="TEXT", help="Reason for retiring this adapter.")
    p_aret.add_argument("--registry", metavar="PATH", help="Override adapter registry JSON path.")
    p_aret.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview retirement without modifying the registry file.",
    )
    p_aret.add_argument("--confirm", action="store_true", help=argparse.SUPPRESS)
    p_aret.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_eval = sub_domain.add_parser(
        "eval",
        help="Validate and run 3-arm A/B evaluations with tamper-resistant grading.",
    )
    sub_eval = p_eval.add_subparsers(
        dest="action", required=True, metavar="{validate,run,report}"
    )
    p_eval_val = sub_eval.add_parser(
        "validate",
        help="Validate an A/B eval TOML config, task pack, and optional adapter lineage.",
    )
    _add_eval_common_args(p_eval_val)
    p_eval_val.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_eval_run = sub_eval.add_parser(
        "run",
        help="Execute a 3-arm A/B evaluation across live_serve, base_bf16, and adapter_bf16.",
    )
    _add_eval_common_args(p_eval_run)
    p_eval_run.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate config, task pack, and server plan without running tasks or mutating GPUs.",
    )
    p_eval_run.add_argument("--confirm", action="store_true", help=argparse.SUPPRESS)
    p_eval_run.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_eval_rep = sub_eval.add_parser(
        "report",
        help="Render a Markdown A/B comparison scorecard from comparison-summary.json.",
    )
    p_eval_rep.add_argument(
        "--summary", required=True, metavar="PATH", help="Path to comparison-summary.json."
    )
    p_eval_rep.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_pkg = sub_domain.add_parser(
        "package",
        help="Merge LoRA weights, export candidate FLARE packages, and emit candidate serve recipes.",
    )
    sub_pkg = p_pkg.add_subparsers(
        dest="action", required=True, metavar="{validate,run}"
    )
    p_pkg_val = sub_pkg.add_parser(
        "validate",
        help="Validate a FLARE packaging TOML config, adapter digests, and promotion guards.",
    )
    _add_package_common_args(p_pkg_val)
    p_pkg_val.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_pkg_run = sub_pkg.add_parser(
        "run",
        help="Run offline merge, optional ignition export, candidate recipe generation, and preflight.",
    )
    _add_package_common_args(p_pkg_run)
    p_pkg_run.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate config, adapter digests, and packaging plan without writing or touching GPUs.",
    )
    p_pkg_run.add_argument("--confirm", action="store_true", help=argparse.SUPPRESS)
    p_pkg_run.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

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


def _load_train_from_args(args: argparse.Namespace) -> Any:
    return load_training_config(
        args.config,
        dataset_manifest_override=args.dataset_manifest,
        expected_manifest_sha256_override=args.expected_manifest_sha256,
        base_model_override=args.base_model,
        output_dir_override=args.output_dir,
        trainer_python_override=args.trainer_python,
        maintenance_config_override=args.maintenance_config,
        max_seq_len_override=args.max_seq_len,
        epochs_override=args.epochs,
        dry_run_tokenize_override=args.dry_run_tokenize,
    )


def _handle_train(args: argparse.Namespace) -> CommandResult:
    if args.action == "validate":
        try:
            cfg = _load_train_from_args(args)
            if not Path(cfg.base_model_path).is_dir():
                raise TrainerConfigError(f"base_model_path directory not found: {cfg.base_model_path}")
            if cfg.maintenance_config_path:
                load_maintenance_config(cfg.maintenance_config_path)
            ver = verify_dataset_manifest(
                cfg.dataset_manifest_path,
                expected_manifest_sha256=cfg.expected_manifest_sha256,
            )
        except (TrainerConfigError, MaintenanceConfigError) as exc:
            err = UsageError(f"forge train validate: {exc}", code="invalid_training_config")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        payload = {
            "ok": True,
            "config": cfg.as_dict(),
            "manifest_verification": ver,
        }
        summary = (
            f"forge train validate: ok (preset={cfg.family_preset}, max_seq_len={cfg.max_seq_len}, "
            f"train={ver['train_records']}, val={ver['val_records']}, "
            f"manifest_sha256={ver['manifest_sha256'][:12]})\n"
        )
        return CommandResult(data=payload, human_stdout=summary)

    if args.action == "run":
        if not args.dry_run and not args.confirm and not guard.confirmation_authorized():
            err = SafetyError(
                "confirmation required for forge train run (pass --confirm or --dry-run)",
                code="confirmation_required",
            )
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        try:
            cfg = _load_train_from_args(args)
            receipt = run_training(cfg, dry_run=args.dry_run)
        except (TrainerConfigError, MaintenanceConfigError) as exc:
            err = UsageError(f"forge train run: {exc}", code="invalid_training_config")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        except (TrainerError, MaintenanceError, OSError, ValueError) as exc:
            err = OperatorError(f"forge train run: {exc}", code="training_failed")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")

        ver = receipt["manifest_verification"]
        summary = (
            f"forge train run ({receipt['status']}): preset={cfg.family_preset} "
            f"max_seq_len={cfg.max_seq_len} train={ver['train_records']} val={ver['val_records']} "
            f"elapsed_ms={receipt.get('elapsed_ms', 0)}\n"
        )
        if receipt["ok"]:
            return CommandResult(data=receipt, human_stdout=summary)
        maint = receipt.get("maintenance_result") or {}
        if maint and not maint.get("restoration_ok", True):
            err = PartialResultError(
                "forge train run failed and could not restore all promoted serves",
                code="maintenance_restoration_failed",
                details={"status": receipt["status"], "receipt_path": receipt.get("receipt_path")},
            )
            return CommandResult(data=receipt, error=err, human_stderr=f"{err.message}\n")
        err = OperatorError(
            f"forge train run failed (status={receipt['status']})",
            code="training_failed",
            details={"status": receipt["status"], "receipt_path": receipt.get("receipt_path")},
        )
        return CommandResult(data=receipt, error=err, human_stderr=f"{err.message}\n")

    err = UsageError(f"unsupported forge train action: {args.action}", code="invalid_action")
    return CommandResult(error=err, human_stderr=f"{err.message}\n")


def _handle_adapters(args: argparse.Namespace) -> CommandResult:
    if args.action == "list":
        try:
            report = list_adapters(
                registry_path=args.registry,
                lifecycle_state=args.state,
                base_model=args.base_model,
            )
        except (AdapterRegistryIOError, OSError) as exc:
            err = OperatorError(f"forge adapters list: {exc}", code="adapter_registry_io_error")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        except AdapterRegistryError as exc:
            err = UsageError(f"forge adapters list: {exc}", code="invalid_adapter_registry")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        adapters = report["adapters"]
        lines = [f"forge adapters list: count={report['count']} registry={report['registry_path']}"]
        for entry in adapters:
            lines.append(
                f"  - {entry['adapter_id']} state={entry['lifecycle_state']} "
                f"sha256={str(entry.get('adapter_sha256', ''))[:12]} base={entry.get('base_model')}"
            )
        return CommandResult(data=report, human_stdout="\n".join(lines) + "\n")

    if args.action == "inspect":
        verify = not bool(args.no_verify)
        try:
            report = inspect_adapter(
                args.adapter_id,
                registry_path=args.registry,
                verify_integrity=verify,
            )
        except (AdapterRegistryIOError, OSError) as exc:
            err = OperatorError(f"forge adapters inspect: {exc}", code="adapter_registry_io_error")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        except AdapterRegistryError as exc:
            err = UsageError(f"forge adapters inspect: {exc}", code="adapter_inspect_failed")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        entry = report["adapter"]
        integrity = report["integrity"]
        summary = (
            f"forge adapters inspect {entry['adapter_id']}: state={entry['lifecycle_state']} "
            f"verified={integrity['verified']} integrity_ok={report['integrity_ok']} "
            f"files={entry['artifact_count']} sha256={str(entry.get('adapter_sha256', ''))[:12]}\n"
        )
        if verify and not report["integrity_ok"]:
            detail_msg = integrity.get("error") or "artifact or lineage verification failed"
            err = OperatorError(
                f"forge adapters inspect: integrity check failed for {entry['adapter_id']}: {detail_msg}",
                code="adapter_integrity_failed",
                details={
                    "error": integrity.get("error"),
                    "missing_files": integrity.get("missing_files", []),
                    "mismatched_files": integrity.get("mismatched_files", []),
                    "unexpected_files": integrity.get("unexpected_files", []),
                    "dataset_manifest_sha256_match": integrity.get("dataset_manifest_sha256_match"),
                    "training_receipt_sha256_match": integrity.get("training_receipt_sha256_match"),
                    "scorecard_checks": integrity.get("scorecard_checks", []),
                },
            )
            return CommandResult(data=report, error=err, human_stderr=f"{err.message}\n")
        return CommandResult(data=report, human_stdout=summary)

    if args.action == "register":
        if not args.dry_run and not args.confirm and not guard.confirmation_authorized():
            err = SafetyError(
                "confirmation required for forge adapters register (pass --confirm or --dry-run)",
                code="confirmation_required",
            )
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        try:
            receipt = register_adapter(
                adapter_id=args.adapter_id,
                adapter_dir=args.adapter_dir,
                base_model=args.base_model,
                base_model_revision=args.base_model_revision,
                family_preset=args.family_preset,
                dataset_manifest_path=args.dataset_manifest,
                dataset_manifest_sha256=args.dataset_manifest_sha256,
                training_receipt_path=args.training_receipt,
                lifecycle_state=args.state,
                notes=args.notes,
                registry_path=args.registry,
                overwrite=bool(args.overwrite),
                dry_run=bool(args.dry_run),
            )
        except (AdapterRegistryIOError, OSError) as exc:
            err = OperatorError(f"forge adapters register: {exc}", code="adapter_registry_io_error")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        except AdapterRegistryError as exc:
            err = UsageError(f"forge adapters register: {exc}", code="adapter_register_failed")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        entry = receipt["adapter"]
        mode = "dry-run" if receipt.get("dry_run") else "registered"
        summary = (
            f"forge adapters register ({mode}): id={entry['adapter_id']} state={entry['lifecycle_state']} "
            f"files={entry['artifact_count']} sha256={entry['adapter_sha256'][:12]}\n"
        )
        return CommandResult(data=receipt, human_stdout=summary)

    if args.action == "retire":
        if not args.dry_run and not args.confirm and not guard.confirmation_authorized():
            err = SafetyError(
                "confirmation required for forge adapters retire (pass --confirm or --dry-run)",
                code="confirmation_required",
            )
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        try:
            receipt = retire_adapter(
                args.adapter_id,
                reason=args.reason,
                registry_path=args.registry,
                dry_run=bool(args.dry_run),
            )
        except (AdapterRegistryIOError, OSError) as exc:
            err = OperatorError(f"forge adapters retire: {exc}", code="adapter_registry_io_error")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        except AdapterRegistryError as exc:
            err = UsageError(f"forge adapters retire: {exc}", code="adapter_retire_failed")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        entry = receipt["adapter"]
        mode = "dry-run" if receipt.get("dry_run") else "retired"
        summary = f"forge adapters retire ({mode}): id={entry['adapter_id']} reason={entry.get('retired_reason')}\n"
        return CommandResult(data=receipt, human_stdout=summary)

    err = UsageError(f"unsupported forge adapters action: {args.action}", code="invalid_action")
    return CommandResult(error=err, human_stderr=f"{err.message}\n")


def _load_eval_from_args(args: argparse.Namespace) -> Any:
    arms_override = None
    if args.arms is not None:
        arms_override = [part.strip() for part in str(args.arms).split(",") if part.strip()]
        if not arms_override:
            raise EvalConfigError("--arms must specify at least one arm")
    return load_eval_config(
        args.config,
        arms_override=arms_override,
        task_pack_override=args.task_pack,
        output_dir_override=args.output_dir,
        adapter_id_override=args.adapter_id,
        registry_path_override=args.registry,
        maintenance_config_override=args.maintenance_config,
        live_base_url_override=args.live_base_url,
        live_model_override=args.live_model,
        reasoning_effort_override=args.reasoning_effort,
    )


def _handle_eval(args: argparse.Namespace) -> CommandResult:
    if args.action == "validate":
        try:
            cfg = _load_eval_from_args(args)
            pack = load_task_pack(cfg.task_pack_path)
            if cfg.maintenance_config_path:
                load_maintenance_config(cfg.maintenance_config_path)
        except (EvalConfigError, MaintenanceConfigError, AdapterRegistryError) as exc:
            err = UsageError(f"forge eval validate: {exc}", code="invalid_eval_config")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        payload = {
            "ok": True,
            "config": cfg.as_dict(),
            "task_pack": {
                "pack_id": pack["pack_id"],
                "task_pack_path": pack["task_pack_path"],
                "task_pack_sha256": pack["task_pack_sha256"],
                "task_count": pack["task_count"],
            },
        }
        summary = (
            f"forge eval validate: ok (eval_id={cfg.eval_id}, arms={','.join(cfg.arms)}, "
            f"tasks={pack['task_count']}, runner={cfg.runner})\n"
        )
        return CommandResult(data=payload, human_stdout=summary)

    if args.action == "run":
        if not args.dry_run and not args.confirm and not guard.confirmation_authorized():
            err = SafetyError(
                "confirmation required for forge eval run (pass --confirm or --dry-run)",
                code="confirmation_required",
            )
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        try:
            cfg = _load_eval_from_args(args)
            receipt = run_ab_eval(cfg, dry_run=bool(args.dry_run))
        except (EvalConfigError, MaintenanceConfigError, AdapterRegistryError) as exc:
            err = UsageError(f"forge eval run: {exc}", code="invalid_eval_config")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        except (EvalExecutionError, MaintenanceError, OSError, ValueError) as exc:
            err = OperatorError(f"forge eval run: {exc}", code="eval_failed")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")

        summary = (
            f"forge eval run ({receipt['status']}): eval_id={cfg.eval_id} "
            f"arms={','.join(cfg.arms)} elapsed_ms={receipt.get('elapsed_ms', 0)}\n"
        )
        if receipt["ok"]:
            return CommandResult(data=receipt, human_stdout=summary)
        maint = receipt.get("maintenance_result") or {}
        if maint and not maint.get("restoration_ok", True):
            err = PartialResultError(
                "forge eval run failed and could not restore all promoted serves",
                code="maintenance_restoration_failed",
                details={"status": receipt["status"], "summary_path": receipt.get("summary_path")},
            )
            return CommandResult(data=receipt, error=err, human_stderr=f"{err.message}\n")
        err = OperatorError(
            f"forge eval run failed (status={receipt['status']}): {receipt.get('error') or 'arm failure'}",
            code="eval_failed",
            details={"status": receipt["status"], "summary_path": receipt.get("summary_path")},
        )
        return CommandResult(data=receipt, error=err, human_stderr=f"{err.message}\n")

    if args.action == "report":
        import json as _json
        import os as _os
        from .config import _reject_localhost_or_url as _reject_url

        try:
            _reject_url(str(args.summary), name="summary")
            sum_path = Path(_os.path.abspath(_os.path.expanduser(str(args.summary))))
            if not sum_path.is_file():
                raise EvalConfigError(f"comparison summary not found: {sum_path}")
            loaded = _json.loads(
                sum_path.read_text(encoding="utf-8"),
                parse_constant=lambda tok: (_ for _ in ()).throw(
                    ValueError(f"non-finite JSON constant: {tok}")
                ),
            )
            md = render_comparison_report(loaded)
        except (EvalConfigError, OSError, ValueError) as exc:
            err = UsageError(f"forge eval report: {exc}", code="invalid_eval_summary")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        return CommandResult(
            data={"ok": True, "summary_path": str(sum_path), "report_markdown": md},
            human_stdout=md,
        )

    err = UsageError(f"unsupported forge eval action: {args.action}", code="invalid_action")
    return CommandResult(error=err, human_stderr=f"{err.message}\n")


def _load_package_from_args(args: argparse.Namespace) -> Any:
    return load_package_config(
        args.config,
        output_dir_override=args.output_dir,
        adapter_id_override=args.adapter_id,
        registry_path_override=args.registry,
        candidate_recipe_override=args.candidate_recipe,
        export_format_override=args.export_format,
        maintenance_config_override=args.maintenance_config,
        run_preflight_override=args.run_preflight,
        overwrite_candidate_override=args.overwrite_candidate,
    )


def _handle_package(args: argparse.Namespace) -> CommandResult:
    if args.action == "validate":
        try:
            cfg = _load_package_from_args(args)
            if not Path(cfg.base_model_path).is_dir():
                raise PackageConfigError(f"base_model_path directory not found: {cfg.base_model_path}")
            digests, agg_sha = compute_adapter_digests(cfg.adapter_dir)
            if cfg.maintenance_config_path:
                load_maintenance_config(cfg.maintenance_config_path)
        except (AdapterRegistryIOError, OSError) as exc:
            err = OperatorError(f"forge package validate: {exc}", code="adapter_registry_io_error")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        except (PackageConfigError, MaintenanceConfigError, AdapterRegistryError) as exc:
            err = UsageError(f"forge package validate: {exc}", code="invalid_package_config")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        payload = {
            "ok": True,
            "config": cfg.as_dict(),
            "adapter_sha256": agg_sha,
            "adapter_artifact_count": len(digests),
            "promotion_applied": False,
        }
        summary = (
            f"forge package validate: ok (package_id={cfg.package_id}, format={cfg.export_format}, "
            f"adapter_sha256={agg_sha[:12]}, candidate_recipe={cfg.candidate_recipe_path})\n"
        )
        return CommandResult(data=payload, human_stdout=summary)

    if args.action == "run":
        if not args.dry_run and not args.confirm and not guard.confirmation_authorized():
            err = SafetyError(
                "confirmation required for forge package run (pass --confirm or --dry-run)",
                code="confirmation_required",
            )
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        try:
            cfg = _load_package_from_args(args)
            receipt = run_packaging(cfg, dry_run=bool(args.dry_run))
        except (PackageConfigError, MaintenanceConfigError, AdapterRegistryError) as exc:
            if isinstance(exc, AdapterRegistryIOError):
                err = OperatorError(f"forge package run: {exc}", code="adapter_registry_io_error")
                return CommandResult(error=err, human_stderr=f"{err.message}\n")
            err = UsageError(f"forge package run: {exc}", code="invalid_package_config")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        except (PackageExecutionError, MaintenanceError, OSError, ValueError) as exc:
            err = OperatorError(f"forge package run: {exc}", code="packaging_failed")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")

        summary = (
            f"forge package run ({receipt['status']}): package_id={cfg.package_id} "
            f"format={cfg.export_format} promotion_applied=False elapsed_ms={receipt.get('elapsed_ms', 0)}\n"
        )
        if receipt["ok"]:
            return CommandResult(data=receipt, human_stdout=summary)
        maint = receipt.get("maintenance_result") or {}
        if maint and not maint.get("restoration_ok", True):
            err = PartialResultError(
                "forge package run failed and could not restore all promoted serves",
                code="maintenance_restoration_failed",
                details={"status": receipt["status"], "receipt_path": receipt.get("receipt_path")},
            )
            return CommandResult(data=receipt, error=err, human_stderr=f"{err.message}\n")
        err = OperatorError(
            f"forge package run failed (status={receipt['status']}): {receipt.get('error') or 'packaging failure'}",
            code="packaging_failed",
            details={"status": receipt["status"], "receipt_path": receipt.get("receipt_path")},
        )
        return CommandResult(data=receipt, error=err, human_stderr=f"{err.message}\n")

    err = UsageError(f"unsupported forge package action: {args.action}", code="invalid_action")
    return CommandResult(error=err, human_stderr=f"{err.message}\n")


def run_cli(argv: list[str] | None = None) -> CommandResult:
    """Execute one ``forge`` subcommand and return a structured ``CommandResult``."""
    args = _build_parser().parse_args(argv)

    if args.domain == "train":
        return _handle_train(args)
    if args.domain == "adapters":
        return _handle_adapters(args)
    if args.domain == "eval":
        return _handle_eval(args)
    if args.domain == "package":
        return _handle_package(args)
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

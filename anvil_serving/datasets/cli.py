"""``anvil-serving datasets``: pluggable deterministic dataset pipeline CLI."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .. import guard
from ..operator_output import CommandResult, OperatorError, SafetyError, UsageError
from .config import DatasetConfigError, load_config
from .plugins import list_plugins
from .runner import DatasetExecutionError, find_rust_engine_binary, inspect_manifest, run_pipeline


def _add_source_override_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--sources",
        metavar="LIST",
        help="Comma-separated sources (pi,hermes,claude,codex,jsonl,anvil_docs,anvil_state).",
    )
    subparser.add_argument("--pi-dir", metavar="PATH", help="Override Pi sessions directory.")
    subparser.add_argument("--hermes-db", metavar="PATH", help="Override Hermes state.db path.")
    subparser.add_argument("--claude-dir", metavar="PATH", help="Override Claude Code sessions path.")
    subparser.add_argument("--codex-dir", metavar="PATH", help="Override Codex sessions path.")
    subparser.add_argument("--jsonl-path", metavar="PATH", help="Override generic JSONL input path.")
    subparser.add_argument(
        "--anvil-docs-dir",
        metavar="PATH",
        help="Override Anvil documentation directory/file path.",
    )
    subparser.add_argument(
        "--anvil-state-path",
        metavar="PATH",
        help="Override Anvil State workspaces directory or state.db path.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="anvil-serving datasets",
        description="Extract, filter, and export local agent session logs for Qwen4 FLARE fine-tuning.",
    )
    sub = parser.add_subparsers(dest="action", required=True, metavar="{plugins,validate,run,inspect}")

    p_plugins = sub.add_parser("plugins", help="List built-in and configured dataset plugins.")
    p_plugins.add_argument("--config", metavar="PATH", help="Optional datasets TOML config.")
    p_plugins.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_val = sub.add_parser("validate", help="Validate dataset pipeline config offline.")
    p_val.add_argument("--config", metavar="PATH", help="Optional datasets TOML config.")
    _add_source_override_args(p_val)
    p_val.add_argument("--out-dir", metavar="PATH", help="Override output directory.")
    p_val.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_run = sub.add_parser("run", help="Run deterministic extraction, filtering, and FLARE export.")
    p_run.add_argument("--config", metavar="PATH", help="Optional datasets TOML config.")
    _add_source_override_args(p_run)
    p_run.add_argument("--out-dir", metavar="PATH", help="Output directory for JSONL and manifest.")
    p_run.add_argument("--limit", type=int, metavar="N", help="Max sessions per source.")
    p_run.add_argument("--val-percent", type=int, metavar="N", help="Validation split percent (0-100).")
    p_run.add_argument(
        "--engine",
        choices=("auto", "rust", "python"),
        default="auto",
        help="Batch execution engine (default: auto).",
    )
    p_run.add_argument(
        "--exec-plugin",
        action="append",
        default=[],
        metavar="PATH",
        help="Attach an external anvil.dataset.plugin/v1 executable.",
    )
    p_run.add_argument("--dry-run", action="store_true", help="Evaluate filters without writing files.")
    p_run.add_argument("--confirm", action="store_true", help=argparse.SUPPRESS)
    p_run.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_insp = sub.add_parser("inspect", help="Inspect a dataset manifest.json artifact.")
    p_insp.add_argument("--manifest", required=True, metavar="PATH", help="Path to manifest.json.")
    p_insp.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    return parser


def _parse_sources(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


def run_cli(argv: list[str] | None = None) -> CommandResult:
    """Execute a ``datasets`` subcommand and return a structured ``CommandResult``."""
    args = build_parser().parse_args(argv)

    if args.action == "plugins":
        try:
            cfg = load_config(args.config) if args.config else None
        except DatasetConfigError as exc:
            err = UsageError(f"datasets plugins: {exc}", code="invalid_dataset_config")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        payload = list_plugins(cfg)
        if cfg is not None:
            payload["configured_plugins"] = [p.as_display_dict() for p in cfg.plugins]
        payload["rust_engine_available"] = find_rust_engine_binary() is not None
        lines = [
            f"Protocol: {payload['protocol']} (rust_engine={payload['rust_engine_available']})",
            "Built-in plugins: " + ", ".join(p["id"] for p in payload["builtin_plugins"]),
            "Built-in exporters: " + ", ".join(e["id"] for e in payload["builtin_exporters"]),
        ]
        return CommandResult(data=payload, human_stdout="\n".join(lines) + "\n")

    if args.action == "validate":
        try:
            cfg = load_config(
                args.config,
                sources=_parse_sources(args.sources),
                pi_dir=args.pi_dir,
                hermes_db=args.hermes_db,
                claude_dir=args.claude_dir,
                codex_dir=args.codex_dir,
                jsonl_path=args.jsonl_path,
                anvil_docs_dir=args.anvil_docs_dir,
                anvil_state_path=args.anvil_state_path,
                out_dir=args.out_dir,
            )
        except DatasetConfigError as exc:
            err = UsageError(f"datasets validate: {exc}", code="invalid_dataset_config")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        payload: dict[str, Any] = {
            "ok": True,
            "config_sha256": cfg.config_sha256(),
            "sources": [s.as_dict() for s in cfg.sources],
            "plugins": [p.as_display_dict() for p in cfg.plugins],
            "target": cfg.target.as_dict(),
            "out_dir": cfg.out_dir,
            "rust_engine_available": find_rust_engine_binary() is not None,
        }
        summary = (
            f"datasets validate: ok (sources={len(cfg.sources)}, "
            f"plugins={len(cfg.plugins)}, target={cfg.target.exporter}, "
            f"config_sha256={cfg.config_sha256()[:12]})\n"
        )
        return CommandResult(data=payload, human_stdout=summary)

    if args.action == "run":
        if not args.dry_run and not args.confirm and not guard.confirmation_authorized():
            err = SafetyError(
                "confirmation required for datasets run (pass --confirm or --dry-run)",
                code="confirmation_required",
            )
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        try:
            cfg = load_config(
                args.config,
                sources=_parse_sources(args.sources),
                pi_dir=args.pi_dir,
                hermes_db=args.hermes_db,
                claude_dir=args.claude_dir,
                codex_dir=args.codex_dir,
                jsonl_path=args.jsonl_path,
                anvil_docs_dir=args.anvil_docs_dir,
                anvil_state_path=args.anvil_state_path,
                out_dir=args.out_dir,
                limit=args.limit,
                val_percent=args.val_percent,
                extra_exec_plugins=args.exec_plugin,
            )
            payload = run_pipeline(cfg, engine=args.engine, dry_run=args.dry_run)
        except DatasetConfigError as exc:
            err = UsageError(f"datasets run: {exc}", code="invalid_dataset_config")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        except DatasetExecutionError as exc:
            err = OperatorError(f"datasets run: {exc}", code="dataset_engine_failed")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")

        counts = payload["manifest"]["counts"]
        summary = (
            f"datasets run ({payload['manifest']['engine']}, dry_run={payload['dry_run']}): "
            f"ingested={counts['sessions_ingested']} kept={counts['sessions_kept']} "
            f"dropped={counts['sessions_dropped']} train={counts['train_records']} "
            f"val={counts['val_records']} elapsed_ms={payload['manifest']['elapsed_ms']}\n"
        )
        return CommandResult(data=payload, human_stdout=summary)

    if args.action == "inspect":
        try:
            payload = inspect_manifest(args.manifest)
        except DatasetConfigError as exc:
            err = UsageError(f"datasets inspect: {exc}", code="invalid_dataset_manifest")
            return CommandResult(error=err, human_stderr=f"{err.message}\n")
        m = payload["manifest"]
        c = m["counts"]
        summary = (
            f"manifest {m['schema_version']}: engine={m['engine']} kept={c['sessions_kept']} "
            f"dropped={c['sessions_dropped']} train={c['train_records']} val={c['val_records']} "
            f"train_sha256={m['artifacts']['train_sha256'][:12]}\n"
        )
        return CommandResult(data=payload, human_stdout=summary)

    err = UsageError("unknown datasets action", code="unknown_action")
    return CommandResult(error=err, human_stderr=f"{err.message}\n")


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in raw
    result = run_cli(raw)
    if as_json:
        if result.error is not None:
            err_payload = {
                "ok": False,
                "error": {"code": result.error.code, "message": result.error.message},
                "data": result.data,
            }
            print(json.dumps(err_payload, indent=2, sort_keys=True))
        elif result.data is not None:
            print(json.dumps(result.data, indent=2, sort_keys=True))
    else:
        if result.human_stdout:
            sys.stdout.write(result.human_stdout)
        if result.human_stderr:
            sys.stderr.write(result.human_stderr)
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())

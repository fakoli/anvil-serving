"""Declarative LoRA trainer orchestration (`anvil-serving forge train`)."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

from .config import TrainerConfigError, TrainingConfig, validate_training_config
from .maintenance import load_maintenance_config, run_maintenance_window

TRAINING_RECEIPT_SCHEMA = "anvil.forge.training-receipt/v1"
_WORKER_SCRIPT = Path(__file__).resolve().with_name("_train_worker.py")
_SFT_EXPORTERS = frozenset({"flare_qwen4_sft", "openai_sft"})


class TrainerError(RuntimeError):
    """Raised when declarative LoRA training execution fails."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _tail(text: str | None, limit: int = 1200) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return "...(truncated)\n" + cleaned[-limit:]


def _resolve_artifact_path(raw_path: str, manifest_dir: Path) -> Path:
    p = Path(os.path.expanduser(raw_path))
    if p.is_absolute():
        return Path(os.path.abspath(p))
    return Path(os.path.abspath(manifest_dir / p))


def _strict_count_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TrainerConfigError(f"dataset manifest {name} must be a non-negative integer, got {value!r}")
    return value


def verify_dataset_manifest(
    manifest_path: str | Path,
    *,
    expected_manifest_sha256: str | None = None,
) -> dict[str, Any]:
    """Verify ``manifest.json``, optional pinned manifest SHA-256, SFT contract, and JSONL digests."""
    resolved = Path(os.path.abspath(os.path.expanduser(str(manifest_path))))
    if not resolved.is_file():
        raise TrainerConfigError(f"dataset manifest not found: {resolved}")

    actual_manifest_sha = _sha256_file(resolved)
    if expected_manifest_sha256 is not None:
        if actual_manifest_sha != expected_manifest_sha256.strip().lower():
            raise TrainerConfigError(
                f"dataset manifest SHA-256 mismatch: expected {expected_manifest_sha256}, "
                f"got {actual_manifest_sha}"
            )

    try:
        raw = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TrainerConfigError(f"failed reading dataset manifest {resolved}: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise TrainerConfigError("dataset manifest must decode to a JSON object")
    if raw.get("schema_version") != "anvil.dataset.manifest/v1":
        raise TrainerConfigError(
            f"unsupported dataset manifest schema_version: {raw.get('schema_version')!r}"
        )

    target = raw.get("target")
    if isinstance(target, Mapping):
        exporter = target.get("exporter")
        contract = target.get("chat_template_contract")
        if contract == "preference-dpo-v1" or (
            isinstance(exporter, str) and exporter not in _SFT_EXPORTERS
        ):
            raise TrainerConfigError(
                f"SFT training requires an SFT dataset exporter ({', '.join(sorted(_SFT_EXPORTERS))}), "
                f"got exporter={exporter!r} contract={contract!r}"
            )

    artifacts = raw.get("artifacts")
    counts = raw.get("counts")
    if not isinstance(artifacts, Mapping) or not isinstance(counts, Mapping):
        raise TrainerConfigError("dataset manifest missing required 'artifacts' or 'counts' block")

    train_records = _strict_count_int(counts.get("train_records", 0), name="counts.train_records")
    val_records = _strict_count_int(counts.get("val_records", 0), name="counts.val_records")

    verified_files: dict[str, dict[str, str]] = {}
    for file_key, sha_key in (("train_jsonl", "train_sha256"), ("val_jsonl", "val_sha256")):
        raw_artifact = artifacts.get(file_key)
        expected_art_sha = artifacts.get(sha_key)
        if not isinstance(raw_artifact, str) or not raw_artifact.strip():
            raise TrainerConfigError(f"dataset manifest missing artifacts.{file_key}")
        if not isinstance(expected_art_sha, str) or not expected_art_sha.strip():
            raise TrainerConfigError(f"dataset manifest missing artifacts.{sha_key}")
        artifact_path = _resolve_artifact_path(raw_artifact, resolved.parent)
        if not artifact_path.is_file():
            raise TrainerConfigError(f"dataset artifact missing on disk: {artifact_path}")
        actual_art_sha = _sha256_file(artifact_path)
        if actual_art_sha != expected_art_sha.strip().lower():
            raise TrainerConfigError(
                f"dataset artifact checksum mismatch for {artifact_path.name}: "
                f"manifest expects {expected_art_sha}, computed {actual_art_sha}"
            )
        verified_files[file_key] = {"path": str(artifact_path), "sha256": actual_art_sha}

    return {
        "verified": True,
        "manifest_path": str(resolved),
        "manifest_sha256": actual_manifest_sha,
        "config_sha256": raw.get("config_sha256"),
        "train_jsonl": verified_files["train_jsonl"]["path"],
        "train_sha256": verified_files["train_jsonl"]["sha256"],
        "val_jsonl": verified_files["val_jsonl"]["path"],
        "val_sha256": verified_files["val_jsonl"]["sha256"],
        "train_records": train_records,
        "val_records": val_records,
    }


def _collect_adapter_digests(adapter_dir: Path) -> dict[str, str]:
    if not adapter_dir.is_dir():
        return {}
    digests: dict[str, str] = {}
    for entry in sorted(adapter_dir.rglob("*")):
        if entry.is_file():
            rel = entry.relative_to(adapter_dir).as_posix()
            digests[rel] = _sha256_file(entry)
    return digests


def _default_run_cmd(
    args: Sequence[str],
    *,
    timeout: int | float | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def run_training(
    config: TrainingConfig,
    *,
    dry_run: bool = False,
    _run_cmd: Callable[..., Any] | None = None,
    _maintenance_runner: Callable[..., dict[str, Any]] | None = None,
    _monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Validate manifest/paths, compose optional maintenance window, and execute LoRA training."""
    t0 = _monotonic()
    started_at_utc = _utc_now_iso()
    validate_training_config(config)
    verification = verify_dataset_manifest(
        config.dataset_manifest_path,
        expected_manifest_sha256=config.expected_manifest_sha256,
    )
    base_model_dir = Path(config.base_model_path)
    if not base_model_dir.is_dir():
        raise TrainerConfigError(f"base_model_path directory not found: {base_model_dir}")

    maint_spec = None
    if config.maintenance_config_path:
        maint_spec = load_maintenance_config(config.maintenance_config_path)

    out_dir = Path(config.output_dir)
    adapter_dir = out_dir / "adapter"
    evidence_dir = out_dir / "evidence"
    worker_spec_path = out_dir / "worker-spec.json"
    receipt_path = out_dir / "training-receipt.json"
    worker_args_preview = [
        config.trainer_python,
        str(_WORKER_SCRIPT),
        "--spec-json",
        str(worker_spec_path),
    ]

    if dry_run:
        return {
            "schema_version": TRAINING_RECEIPT_SCHEMA,
            "ok": True,
            "status": "dry_run",
            "dry_run": True,
            "started_at_utc": started_at_utc,
            "completed_at_utc": _utc_now_iso(),
            "elapsed_ms": int((_monotonic() - t0) * 1000),
            "config": config.as_dict(),
            "manifest_verification": verification,
            "worker_args": worker_args_preview,
            "maintenance_enabled": maint_spec is not None,
            "output_dir": str(out_dir),
            "receipt_path": str(receipt_path),
            "receipt_written": False,
        }

    run_cmd = _run_cmd or _default_run_cmd
    run_id = uuid.uuid4().hex
    metrics_path = evidence_dir / "training-metrics.json"

    out_dir.mkdir(parents=True, exist_ok=True)
    # Prevent stale outputs from prior failed/previous runs from masquerading as fresh proof.
    if metrics_path.is_file():
        metrics_path.unlink()
    if not config.dry_run_tokenize and adapter_dir.exists():
        shutil.rmtree(adapter_dir)

    worker_spec = {
        "run_id": run_id,
        "base_model_path": config.base_model_path,
        "base_model_revision": config.base_model_revision,
        "dataset_manifest_sha256": verification["manifest_sha256"],
        "train_jsonl": verification["train_jsonl"],
        "val_jsonl": verification["val_jsonl"],
        "adapter_dir": str(adapter_dir),
        "evidence_dir": str(evidence_dir),
        "family_preset": config.family_preset,
        "target_modules": (
            list(config.target_modules)
            if isinstance(config.target_modules, tuple)
            else config.target_modules
        ),
        "max_seq_len": config.max_seq_len,
        "lora_r": config.lora_r,
        "lora_alpha": config.lora_alpha,
        "lora_dropout": config.lora_dropout,
        "epochs": config.epochs,
        "grad_accum": config.grad_accum,
        "learning_rate": config.learning_rate,
        "weight_decay": config.weight_decay,
        "seed": config.seed,
        "max_memory_gib": config.max_memory_gib,
        "max_new_tokens": config.max_new_tokens,
        "dry_run_tokenize": config.dry_run_tokenize,
    }
    _atomic_write_json(worker_spec_path, worker_spec)

    def _exec_worker() -> dict[str, Any]:
        try:
            completed = run_cmd(worker_args_preview, timeout=config.timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "returncode": None,
                "timed_out": True,
                "error": f"training worker timed out after {config.timeout_seconds}s: {exc}",
            }
        except OSError as exc:
            return {
                "ok": False,
                "returncode": None,
                "timed_out": False,
                "error": f"failed launching training worker {config.trainer_python!r}: {exc}",
            }
        rc = getattr(completed, "returncode", 1)
        return {
            "ok": rc == 0,
            "returncode": rc,
            "stdout_tail": _tail(getattr(completed, "stdout", "")),
            "stderr_tail": _tail(getattr(completed, "stderr", "")),
        }

    maint_result: dict[str, Any] | None = None
    worker_result: dict[str, Any]
    if maint_spec is not None:
        m_runner = _maintenance_runner or run_maintenance_window
        maint_result = m_runner(maint_spec, dry_run=False, workload_fn=_exec_worker)
        w_res = maint_result.get("workload_result") or {}
        if isinstance(w_res.get("details"), Mapping):
            worker_result = dict(w_res["details"])
        else:
            worker_result = {
                "ok": bool(w_res.get("ok", False)),
                "returncode": w_res.get("returncode"),
                "timed_out": bool(w_res.get("timed_out", False)),
                "error": w_res.get("error"),
            }
        overall_ok = bool(maint_result.get("ok")) and bool(worker_result.get("ok"))
    else:
        worker_result = _exec_worker()
        overall_ok = bool(worker_result.get("ok"))

    metrics_data: dict[str, Any] | None = None
    if metrics_path.is_file():
        try:
            loaded_metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
            if isinstance(loaded_metrics, dict):
                recorded_run_id = loaded_metrics.get("run_id")
                if recorded_run_id is None or recorded_run_id == run_id:
                    metrics_data = loaded_metrics
                else:
                    overall_ok = False
                    worker_result["error"] = (
                        f"stale training-metrics.json run_id={recorded_run_id!r} != {run_id!r}"
                    )
        except ValueError:
            metrics_data = None

    if overall_ok and not config.dry_run_tokenize and metrics_data is None:
        overall_ok = False
        worker_result.setdefault(
            "error", "worker exited 0 without producing valid training-metrics.json"
        )

    adapter_digests = _collect_adapter_digests(adapter_dir) if not config.dry_run_tokenize else {}
    if overall_ok and not config.dry_run_tokenize and not adapter_digests:
        overall_ok = False
        worker_result["error"] = "worker exited 0 without writing any adapter artifacts"

    receipt: dict[str, Any] = {
        "schema_version": TRAINING_RECEIPT_SCHEMA,
        "run_id": run_id,
        "ok": overall_ok,
        "status": "completed" if overall_ok else "failed",
        "dry_run": False,
        "started_at_utc": started_at_utc,
        "completed_at_utc": _utc_now_iso(),
        "elapsed_ms": int((_monotonic() - t0) * 1000),
        "config": config.as_dict(),
        "manifest_verification": verification,
        "worker_args": worker_args_preview,
        "worker_result": worker_result,
        "maintenance_result": maint_result,
        "metrics_path": str(metrics_path) if metrics_data is not None else None,
        "metrics": metrics_data,
        "adapter_dir": str(adapter_dir),
        "adapter_digests": adapter_digests,
        "receipt_path": str(receipt_path),
        "receipt_written": True,
    }
    _atomic_write_json(receipt_path, receipt)
    return receipt

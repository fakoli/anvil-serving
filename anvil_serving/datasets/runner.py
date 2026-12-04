"""Engine resolution and library entry points for ``anvil-serving datasets``."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

from .config import DatasetConfigError, DatasetPipelineConfig
from .python_engine import run_python_engine

_BINARY_NAME = "anvil-dataset-engine"


class DatasetExecutionError(RuntimeError):
    """Raised when the Rust or Python dataset engine fails."""


def find_rust_engine_binary() -> Path | None:
    """Locate the compiled Rust batch engine if present."""
    env_bin = os.environ.get("ANVIL_DATASET_ENGINE_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        return None

    repo_root = Path(__file__).resolve().parents[2]
    for rel in (
        repo_root / "dataset_engine" / "target" / "release" / _BINARY_NAME,
        repo_root / "dataset_engine" / "target" / "debug" / _BINARY_NAME,
    ):
        if rel.is_file() and os.access(rel, os.X_OK):
            return rel

    which = shutil.which(_BINARY_NAME)
    return Path(which) if which else None


def run_pipeline(
    config: DatasetPipelineConfig,
    *,
    engine: str = "auto",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute the configured dataset pipeline and return structured dict results."""
    selected = engine.strip().lower()
    if selected not in {"auto", "rust", "python"}:
        raise DatasetConfigError(f"unsupported engine {engine!r}; choose auto, rust, or python")

    rust_bin = find_rust_engine_binary()
    if selected == "rust" and rust_bin is None:
        raise DatasetExecutionError(
            "Rust engine requested (--engine rust) but anvil-dataset-engine binary was not found; "
            "build dataset_engine with `cargo build --release` or use --engine python"
        )

    use_rust = selected == "rust" or (selected == "auto" and rust_bin is not None)
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    spec = config.to_run_spec(dry_run=dry_run, created_at_utc=created_at)

    if not use_rust:
        try:
            return run_python_engine(spec)
        except Exception as exc:
            raise DatasetExecutionError(str(exc)) from exc

    assert rust_bin is not None
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", prefix="anvil-dataset-spec-", encoding="utf-8", delete=False
    ) as tf:
        spec_path = Path(tf.name)
        json.dump(spec, tf)

    try:
        proc = subprocess.run(
            [str(rust_bin), "run", "--spec", str(spec_path)],
            text=True,
            capture_output=True,
            check=False,
        )
    finally:
        try:
            spec_path.unlink(missing_ok=True)
        except OSError:
            pass

    if proc.returncode != 0:
        msg = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise DatasetExecutionError(msg)

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise DatasetExecutionError(f"invalid JSON from Rust engine: {exc}") from exc
    if not isinstance(payload, dict) or not payload.get("ok"):
        raise DatasetExecutionError("unexpected output from Rust engine")
    return payload


def inspect_manifest(manifest_path: str | Path) -> dict[str, Any]:
    """Read and validate a ``manifest.json`` produced by ``datasets run``."""
    p = Path(manifest_path).expanduser()
    if not p.is_file():
        raise DatasetConfigError(f"manifest file does not exist: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DatasetConfigError(f"failed reading manifest {p}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != "anvil.dataset.manifest/v1":
        raise DatasetConfigError(f"unexpected manifest schema in {p}")
    counts = data.get("counts")
    artifacts = data.get("artifacts")
    if (
        not isinstance(data.get("engine"), str)
        or not isinstance(counts, dict)
        or not isinstance(artifacts, dict)
        or not all(
            k in counts
            for k in ("sessions_kept", "sessions_dropped", "train_records", "val_records")
        )
        or "train_sha256" not in artifacts
    ):
        raise DatasetConfigError(f"incomplete or malformed manifest in {p}")
    return {
        "ok": True,
        "manifest_path": str(p),
        "manifest": data,
    }

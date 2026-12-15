"""Operator-home LoRA adapter registry and lineage tracker (``anvil-serving forge adapters``)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Iterator, Mapping

from .config import _reject_localhost_or_url

try:  # POSIX advisory file lock for concurrent registry updates
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback uses atomic replace
    fcntl = None  # type: ignore[assignment]

ADAPTER_REGISTRY_SCHEMA = "anvil.forge.adapter-registry/v1"
TRAINING_RECEIPT_SCHEMA = "anvil.forge.training-receipt/v1"
DATASET_MANIFEST_SCHEMA = "anvil.dataset.manifest/v1"
ADAPTER_LIFECYCLE_STATES = ("candidate", "qualified", "promoted", "retired")
INITIAL_REGISTER_STATES = ("candidate", "qualified", "retired")

_ADAPTER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_VALID_SCALARS = (str, int, float, bool)


class AdapterRegistryError(ValueError):
    """Raised when adapter registry inputs, digests, or state fail validation."""


class AdapterRegistryIOError(AdapterRegistryError):
    """Raised when on-disk registry storage is corrupt or unreadable."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant is not allowed: {token}")


def _loads_json_strict(text: str, *, context: str, io_error: bool = False) -> Any:
    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except ValueError as exc:
        err_cls = AdapterRegistryIOError if io_error else AdapterRegistryError
        raise err_cls(f"invalid JSON in {context}: {exc}") from exc


def _clean_text(value: Any, *, name: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise AdapterRegistryError(f"{name} must be a string")
    if _CONTROL_CHARS_RE.search(value):
        raise AdapterRegistryError(f"{name} contains control characters")
    trimmed = value.strip()
    if not allow_empty and not trimmed:
        raise AdapterRegistryError(f"{name} must be a non-empty string")
    return trimmed


def _validate_slug(value: Any, *, name: str) -> str:
    cleaned = _clean_text(value, name=name)
    if ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise AdapterRegistryError(
            f"invalid {name} {value!r}: path separators and '..' are forbidden"
        )
    if not _ADAPTER_ID_RE.fullmatch(cleaned):
        raise AdapterRegistryError(
            f"invalid {name} {value!r}: must match {_ADAPTER_ID_RE.pattern}"
        )
    return cleaned


def _validate_lifecycle_state(state: Any) -> str:
    cleaned = _clean_text(state, name="lifecycle_state")
    if cleaned not in ADAPTER_LIFECYCLE_STATES:
        choices = ", ".join(ADAPTER_LIFECYCLE_STATES)
        raise AdapterRegistryError(f"invalid lifecycle_state {state!r}; expected one of: {choices}")
    return cleaned


def _validate_sha256(value: Any, *, name: str) -> str:
    cleaned = _clean_text(value, name=name)
    if not _SHA256_RE.fullmatch(cleaned):
        raise AdapterRegistryError(f"{name} must be a 64-character hex SHA-256 digest, got {value!r}")
    return cleaned.lower()


def _coerce_path_str(raw_path: Any, *, name: str) -> str:
    if isinstance(raw_path, str):
        return raw_path
    try:
        fspath = os.fspath(raw_path)
    except (TypeError, ValueError) as exc:
        raise AdapterRegistryError(f"{name} must be a path string, got {type(raw_path).__name__}") from exc
    if not isinstance(fspath, str):
        raise AdapterRegistryError(f"{name} must decode to a string path")
    return fspath


def _resolve_local_path(raw_path: Any, *, name: str) -> Path:
    text = _coerce_path_str(raw_path, name=name)
    cleaned = _clean_text(text, name=name)
    try:
        _reject_localhost_or_url(cleaned, name=name)
    except ValueError as exc:
        raise AdapterRegistryError(str(exc)) from exc
    return Path(os.path.abspath(os.path.expanduser(cleaned)))


def default_registry_path() -> Path:
    """Return ``<ANVIL_SERVING_HOME>/forge/adapters.json``."""
    raw_home = (os.environ.get("ANVIL_SERVING_HOME") or "").strip() or "~/.anvil-serving"
    return _resolve_local_path(raw_home, name="ANVIL_SERVING_HOME") / "forge" / "adapters.json"


def resolve_registry_path(registry_path: str | Path | None = None) -> Path:
    """Resolve an explicit registry path or fall back to ``default_registry_path()``."""
    if registry_path is None:
        return default_registry_path()
    return _resolve_local_path(registry_path, name="registry_path")


def _sha256_file(path: Path, *, name: str | None = None) -> str:
    hasher = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
    except OSError as exc:
        label = name or str(path)
        raise AdapterRegistryIOError(f"cannot read {label}: {exc}") from exc
    return hasher.hexdigest()


def _canonical_aggregate_digest(digests: Mapping[str, str]) -> str:
    hasher = hashlib.sha256()
    for rel in sorted(digests):
        hasher.update(f"{rel}:{digests[rel]}\n".encode("utf-8"))
    return hasher.hexdigest()


def compute_adapter_digests(adapter_dir: str | Path) -> tuple[dict[str, str], str]:
    """Compute sorted relative SHA-256 digests and canonical aggregate digest for ``adapter_dir``.

    Fails closed if ``adapter_dir`` is missing, unreadable, empty, or contains
    broken, escaping, directory, or non-regular-file symlinks.
    """
    resolved = _resolve_local_path(adapter_dir, name="adapter_dir")
    if not resolved.exists():
        raise AdapterRegistryError(f"adapter directory not found: {resolved}")
    if not resolved.is_dir():
        raise AdapterRegistryError(f"adapter_dir is not a directory: {resolved}")

    root_real = os.path.realpath(resolved)
    digests: dict[str, str] = {}

    def _walk_err(exc: OSError) -> None:
        raise AdapterRegistryIOError(f"cannot scan adapter_dir {resolved}: {exc}") from exc

    for dirpath, dirnames, filenames in os.walk(resolved, followlinks=False, onerror=_walk_err):
        dirnames.sort()
        filenames.sort()
        cur_dir = Path(dirpath)
        for dname in dirnames:
            cand = cur_dir / dname
            if cand.is_symlink():
                raise AdapterRegistryError(f"adapter directory contains symlinked subdirectory: {cand}")
        for fname in filenames:
            fpath = cur_dir / fname
            if fpath.is_symlink():
                target_real = os.path.realpath(fpath)
                if not os.path.exists(target_real):
                    raise AdapterRegistryError(f"adapter directory contains broken symlink: {fpath}")
                try:
                    common = os.path.commonpath([root_real, target_real])
                except ValueError as exc:
                    raise AdapterRegistryError(f"adapter directory symlink escapes root: {fpath}") from exc
                if common != root_real:
                    raise AdapterRegistryError(f"adapter directory symlink escapes root: {fpath}")
            if not fpath.is_file():
                raise AdapterRegistryError(f"adapter directory contains non-regular file: {fpath}")
            rel = fpath.relative_to(resolved).as_posix()
            digests[rel] = _sha256_file(fpath, name=f"adapter file {rel}")

    if not digests:
        raise AdapterRegistryError(f"adapter directory contains no files: {resolved}")

    return digests, _canonical_aggregate_digest(digests)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = (json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    except OSError as exc:
        raise AdapterRegistryIOError(f"cannot prepare write to {path}: {exc}") from exc
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except OSError as exc:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise AdapterRegistryIOError(f"failed writing {path}: {exc}") from exc
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def _registry_lock(reg_path: Path) -> Iterator[None]:
    if fcntl is None:
        yield
        return
    try:
        reg_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = reg_path.with_name(reg_path.name + ".lock")
        lock_handle = lock_path.open("a+", encoding="utf-8")
    except OSError as exc:
        raise AdapterRegistryIOError(f"cannot lock adapter registry {reg_path}: {exc}") from exc
    with lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def _validate_registry_entry(adapter_id: Any, entry: Any) -> None:
    if not isinstance(adapter_id, str) or not adapter_id:
        raise AdapterRegistryIOError(f"invalid registry key: {adapter_id!r}")
    if not isinstance(entry, dict):
        raise AdapterRegistryIOError(f"malformed entry for adapter {adapter_id!r}: expected object")
    if entry.get("adapter_id") != adapter_id:
        raise AdapterRegistryIOError(
            f"corrupt registry entry {adapter_id!r}: mismatched adapter_id={entry.get('adapter_id')!r}"
        )
    if not isinstance(entry.get("adapter_dir"), str) or not entry["adapter_dir"].strip():
        raise AdapterRegistryIOError(f"corrupt registry entry {adapter_id!r}: missing adapter_dir")
    if not isinstance(entry.get("base_model"), str) or not entry["base_model"].strip():
        raise AdapterRegistryIOError(f"corrupt registry entry {adapter_id!r}: missing base_model")
    if entry.get("lifecycle_state") not in ADAPTER_LIFECYCLE_STATES:
        raise AdapterRegistryIOError(
            f"corrupt registry entry {adapter_id!r}: invalid lifecycle_state={entry.get('lifecycle_state')!r}"
        )
    digests = entry.get("artifact_digests")
    if not isinstance(digests, dict) or not digests:
        raise AdapterRegistryIOError(f"corrupt registry entry {adapter_id!r}: missing artifact_digests")
    for rel, hex_val in digests.items():
        if not isinstance(rel, str) or not isinstance(hex_val, str) or not _SHA256_RE.fullmatch(hex_val):
            raise AdapterRegistryIOError(
                f"corrupt registry entry {adapter_id!r}: invalid digest entry {rel!r}"
            )
    agg = entry.get("adapter_sha256")
    if not isinstance(agg, str) or not _SHA256_RE.fullmatch(agg):
        raise AdapterRegistryIOError(f"corrupt registry entry {adapter_id!r}: invalid adapter_sha256")
    cards = entry.get("eval_scorecards")
    if not isinstance(cards, list):
        raise AdapterRegistryIOError(f"corrupt registry entry {adapter_id!r}: eval_scorecards must be a list")


def _load_registry(reg_path: Path, *, allow_missing: bool = True) -> dict[str, Any]:
    if not reg_path.exists():
        if not allow_missing:
            raise AdapterRegistryError(f"adapter registry not found: {reg_path}")
        return {
            "schema_version": ADAPTER_REGISTRY_SCHEMA,
            "updated_at": None,
            "adapters": {},
        }
    if not reg_path.is_file():
        raise AdapterRegistryIOError(f"adapter registry path is not a file: {reg_path}")
    try:
        text = reg_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AdapterRegistryIOError(f"failed reading adapter registry {reg_path}: {exc}") from exc
    data = _loads_json_strict(text, context=f"adapter registry {reg_path}", io_error=True)
    if not isinstance(data, dict):
        raise AdapterRegistryIOError(f"adapter registry must decode to a JSON object: {reg_path}")
    if data.get("schema_version") != ADAPTER_REGISTRY_SCHEMA:
        raise AdapterRegistryIOError(
            f"unsupported adapter registry schema_version: {data.get('schema_version')!r}"
        )
    adapters = data.get("adapters")
    if not isinstance(adapters, dict):
        raise AdapterRegistryIOError("adapter registry missing 'adapters' object")
    for key, val in adapters.items():
        _validate_registry_entry(key, val)
    return data


def _same_path_or_string(a: str, b: str) -> bool:
    if a == b:
        return True
    try:
        return os.path.abspath(os.path.expanduser(a)) == os.path.abspath(os.path.expanduser(b))
    except OSError:
        return False


def _sanitize_json_value(value: Any, *, context: str) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise AdapterRegistryError(f"{context} contains non-finite float {value!r}")
        return value
    if isinstance(value, str):
        if _CONTROL_CHARS_RE.search(value):
            raise AdapterRegistryError(f"{context} contains control characters")
        return value
    if isinstance(value, Mapping):
        return _sanitize_metrics_mapping(value, context=context)
    if isinstance(value, list):
        return [
            _sanitize_json_value(item, context=f"{context}[{idx}]")
            for idx, item in enumerate(value)
        ]
    raise AdapterRegistryError(f"{context} has unsupported value type {type(value).__name__}")


def _sanitize_metrics_mapping(raw: Mapping[str, Any], *, context: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            raise AdapterRegistryError(f"{context} key must be a string, got {type(k).__name__}")
        key = _clean_text(k, name=f"{context}.key")
        if key in out:
            raise AdapterRegistryError(f"{context} contains duplicate normalized key {key!r}")
        out[key] = _sanitize_json_value(v, context=f"{context}.{key}")
    return out


def _finite_number(value: Any, *, context: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AdapterRegistryError(f"{context} must be numeric, got {type(value).__name__}")
    if isinstance(value, float) and not math.isfinite(value):
        raise AdapterRegistryError(f"{context} must be finite, got {value!r}")
    return value


def _extract_training_metrics_summary(metrics_raw: Mapping[str, Any]) -> dict[str, Any]:
    """Extract normalized bounded metrics from T005 ``_train_worker.py`` or flat test metrics.

    Note: avoid keys containing ``token`` so ``operator_output.redact`` preserves values.
    """
    summary: dict[str, Any] = {}

    def _put(target_key: str, val: Any, *, source: str) -> None:
        if val is None:
            return
        summary[target_key] = _finite_number(val, context=source)

    # Support T005 _train_worker.py schema as well as explicit flat fields
    if "initial_step_loss" in metrics_raw:
        _put("initial_step_loss", metrics_raw["initial_step_loss"], source="metrics.initial_step_loss")
    if "final_20step_avg_loss" in metrics_raw:
        _put("train_loss", metrics_raw["final_20step_avg_loss"], source="metrics.final_20step_avg_loss")
    elif "train_loss" in metrics_raw:
        _put("train_loss", metrics_raw["train_loss"], source="metrics.train_loss")
    elif "initial_step_loss" in summary:
        summary["train_loss"] = summary["initial_step_loss"]

    baseline_val = metrics_raw.get("baseline_val")
    if baseline_val is not None:
        if not isinstance(baseline_val, Mapping):
            raise AdapterRegistryError("receipt metrics.baseline_val must be a JSON object")
        if "mean_token_loss" in baseline_val:
            _put("eval_loss_before", baseline_val["mean_token_loss"], source="metrics.baseline_val.mean_token_loss")
        if "perplexity" in baseline_val:
            _put("eval_perplexity_before", baseline_val["perplexity"], source="metrics.baseline_val.perplexity")
        if "val_examples_scored" in baseline_val:
            _put("baseline_val_examples_scored", baseline_val["val_examples_scored"], source="metrics.baseline_val.val_examples_scored")
    if "eval_loss_before" not in summary and "eval_loss_before" in metrics_raw:
        _put("eval_loss_before", metrics_raw["eval_loss_before"], source="metrics.eval_loss_before")
    if "eval_perplexity_before" not in summary and "eval_perplexity_before" in metrics_raw:
        _put("eval_perplexity_before", metrics_raw["eval_perplexity_before"], source="metrics.eval_perplexity_before")

    post_val = metrics_raw.get("post_val")
    if post_val is not None:
        if not isinstance(post_val, Mapping):
            raise AdapterRegistryError("receipt metrics.post_val must be a JSON object")
        if "mean_token_loss" in post_val:
            _put("eval_loss", post_val["mean_token_loss"], source="metrics.post_val.mean_token_loss")
        if "perplexity" in post_val:
            _put("eval_perplexity", post_val["perplexity"], source="metrics.post_val.perplexity")
        if "val_examples_scored" in post_val:
            _put("post_val_examples_scored", post_val["val_examples_scored"], source="metrics.post_val.val_examples_scored")
    if "eval_loss" not in summary and "eval_loss" in metrics_raw:
        _put("eval_loss", metrics_raw["eval_loss"], source="metrics.eval_loss")
    if "eval_perplexity" not in summary and "eval_perplexity" in metrics_raw:
        _put("eval_perplexity", metrics_raw["eval_perplexity"], source="metrics.eval_perplexity")

    for src_key, dst_key in (
        ("optimizer_steps", "train_steps"),
        ("train_steps", "train_steps"),
        ("elapsed_s", "elapsed_seconds"),
        ("elapsed_seconds", "elapsed_seconds"),
        ("max_seq_len", "effective_max_seq_len"),
        ("effective_max_seq_len", "effective_max_seq_len"),
        ("trainable_params", "trainable_params"),
        ("total_params", "total_params"),
        ("trainable_pct", "trainable_pct"),
        ("train_examples", "train_examples"),
        ("val_examples", "val_examples"),
        ("train_truncated", "train_truncated"),
        ("val_truncated", "val_truncated"),
        ("lora_r", "lora_r"),
        ("lora_alpha", "lora_alpha"),
        ("epochs", "epochs"),
        ("grad_accum", "grad_accum"),
        ("learning_rate", "learning_rate"),
    ):
        if src_key in metrics_raw and dst_key not in summary:
            _put(dst_key, metrics_raw[src_key], source=f"metrics.{src_key}")

    return summary


def _read_and_validate_receipt(receipt_path: Path) -> dict[str, Any]:
    if not receipt_path.is_file():
        raise AdapterRegistryError(f"training receipt not found: {receipt_path}")
    try:
        text = receipt_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AdapterRegistryIOError(f"failed reading training receipt {receipt_path}: {exc}") from exc
    receipt = _loads_json_strict(text, context=f"training receipt {receipt_path}")
    if not isinstance(receipt, Mapping):
        raise AdapterRegistryError("training receipt must decode to a JSON object")
    if receipt.get("schema_version") != TRAINING_RECEIPT_SCHEMA:
        raise AdapterRegistryError(
            f"unsupported training receipt schema_version: {receipt.get('schema_version')!r}"
        )
    if receipt.get("dry_run"):
        raise AdapterRegistryError("cannot register an adapter from a dry-run training receipt")
    if receipt.get("ok") is not True or receipt.get("status") != "completed":
        raise AdapterRegistryError(
            f"training receipt is not completed (ok={receipt.get('ok')!r}, status={receipt.get('status')!r})"
        )

    run_id = _clean_text(receipt.get("run_id"), name="receipt.run_id")

    receipt_digests = receipt.get("adapter_digests")
    if not isinstance(receipt_digests, Mapping) or not receipt_digests:
        raise AdapterRegistryError(
            "training receipt does not record any saved adapter artifacts (adapter_digests is empty)"
        )
    normalized_receipt_digests = {
        _clean_text(k, name="receipt.adapter_digests.key"): _validate_sha256(
            v, name=f"receipt.adapter_digests[{k!r}]"
        )
        for k, v in receipt_digests.items()
    }

    cfg = receipt.get("config")
    if not isinstance(cfg, Mapping):
        raise AdapterRegistryError("training receipt missing required 'config' object")
    ver = receipt.get("manifest_verification")
    if not isinstance(ver, Mapping):
        raise AdapterRegistryError("training receipt missing required 'manifest_verification' object")
    if ver.get("verified") is not True:
        raise AdapterRegistryError("training receipt manifest_verification.verified must be true")

    metrics_raw = receipt.get("metrics")
    if metrics_raw is not None and not isinstance(metrics_raw, Mapping):
        raise AdapterRegistryError("training receipt 'metrics' must be a JSON object when present")
    metrics_summary = _extract_training_metrics_summary(metrics_raw or {})

    raw_base = _clean_text(cfg.get("base_model_path"), name="receipt.config.base_model_path")
    _reject_localhost_or_url(raw_base, name="receipt.config.base_model_path")

    r_rev_raw = cfg.get("base_model_revision")
    r_rev = (
        _clean_text(r_rev_raw, name="receipt.config.base_model_revision")
        if r_rev_raw is not None
        else None
    )
    r_preset_raw = cfg.get("family_preset")
    r_preset = (
        _clean_text(r_preset_raw, name="receipt.config.family_preset")
        if r_preset_raw is not None
        else None
    )

    cfg_manifest_raw = cfg.get("dataset_manifest_path")
    ver_manifest_raw = ver.get("manifest_path")
    cfg_manifest = (
        _resolve_local_path(cfg_manifest_raw, name="receipt.config.dataset_manifest_path")
        if cfg_manifest_raw is not None
        else None
    )
    ver_manifest = (
        _resolve_local_path(ver_manifest_raw, name="receipt.manifest_verification.manifest_path")
        if ver_manifest_raw is not None
        else None
    )
    if cfg_manifest is not None and ver_manifest is not None and cfg_manifest != ver_manifest:
        raise AdapterRegistryError(
            "training receipt config.dataset_manifest_path disagrees with manifest_verification.manifest_path"
        )
    resolved_manifest = ver_manifest or cfg_manifest

    cfg_sha_raw = cfg.get("expected_manifest_sha256")
    ver_sha_raw = ver.get("manifest_sha256")
    cfg_sha = (
        _validate_sha256(cfg_sha_raw, name="receipt.config.expected_manifest_sha256")
        if cfg_sha_raw is not None
        else None
    )
    ver_sha = (
        _validate_sha256(ver_sha_raw, name="receipt.manifest_verification.manifest_sha256")
        if ver_sha_raw is not None
        else None
    )
    if cfg_sha is not None and ver_sha is not None and cfg_sha != ver_sha:
        raise AdapterRegistryError(
            "training receipt config.expected_manifest_sha256 disagrees with manifest_verification.manifest_sha256"
        )
    resolved_sha = ver_sha or cfg_sha

    r_adapter_dir_raw = receipt.get("adapter_dir")
    r_adapter_dir = (
        str(_resolve_local_path(r_adapter_dir_raw, name="receipt.adapter_dir"))
        if r_adapter_dir_raw is not None
        else None
    )

    return {
        "receipt_path": str(receipt_path),
        "receipt_sha256": _sha256_file(receipt_path, name="training_receipt"),
        "run_id": run_id,
        "adapter_dir": r_adapter_dir,
        "expected_digests": normalized_receipt_digests,
        "base_model": raw_base,
        "base_model_revision": r_rev,
        "family_preset": r_preset,
        "dataset_manifest_path": str(resolved_manifest) if resolved_manifest is not None else None,
        "dataset_manifest_sha256": resolved_sha,
        "training_metrics_summary": metrics_summary,
    }


def register_adapter(
    *,
    adapter_id: str,
    adapter_dir: str | Path | None = None,
    base_model: str | None = None,
    base_model_revision: str | None = None,
    family_preset: str | None = None,
    dataset_manifest_path: str | Path | None = None,
    dataset_manifest_sha256: str | None = None,
    training_receipt_path: str | Path | None = None,
    lifecycle_state: str = "candidate",
    notes: str | None = None,
    registry_path: str | Path | None = None,
    overwrite: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Register or update a LoRA adapter with verified artifact digests and lineage."""
    clean_id = _validate_slug(adapter_id, name="adapter_id")
    clean_state = _validate_lifecycle_state(lifecycle_state)
    if clean_state == "promoted":
        raise AdapterRegistryError(
            "cannot register an adapter directly as 'promoted'; register as 'candidate' or 'qualified' and promote via human gate"
        )
    clean_notes = _clean_text(notes, name="notes") if notes is not None else None
    if clean_state == "retired" and not clean_notes:
        raise AdapterRegistryError("registering directly as 'retired' requires non-empty notes as the retirement reason")

    reg_path = resolve_registry_path(registry_path)

    receipt_info: dict[str, Any] | None = None
    if training_receipt_path is not None:
        resolved_receipt = _resolve_local_path(
            training_receipt_path, name="training_receipt_path"
        )
        receipt_info = _read_and_validate_receipt(resolved_receipt)
        if adapter_dir is None:
            r_dir = receipt_info.get("adapter_dir")
            if not isinstance(r_dir, str) or not r_dir.strip():
                raise AdapterRegistryError(
                    "adapter_dir is required when training receipt omits adapter_dir"
                )
            adapter_dir = r_dir

    if adapter_dir is None:
        raise AdapterRegistryError(
            "adapter_dir is required (pass --adapter-dir or --training-receipt)"
        )
    resolved_dir = _resolve_local_path(adapter_dir, name="adapter_dir")
    artifact_digests, adapter_sha256 = compute_adapter_digests(resolved_dir)
    if receipt_info is not None and dict(artifact_digests) != receipt_info["expected_digests"]:
        raise AdapterRegistryError(
            "adapter directory files do not match training receipt adapter_digests"
        )

    clean_base = _clean_text(base_model, name="base_model") if base_model is not None else None
    if clean_base is not None:
        try:
            _reject_localhost_or_url(clean_base, name="base_model")
        except ValueError as exc:
            raise AdapterRegistryError(str(exc)) from exc
    clean_rev = (
        _clean_text(base_model_revision, name="base_model_revision")
        if base_model_revision is not None
        else None
    )
    clean_preset = (
        _clean_text(family_preset, name="family_preset") if family_preset is not None else None
    )
    resolved_manifest: Path | None = (
        _resolve_local_path(dataset_manifest_path, name="dataset_manifest_path")
        if dataset_manifest_path is not None
        else None
    )
    clean_manifest_sha = (
        _validate_sha256(dataset_manifest_sha256, name="dataset_manifest_sha256")
        if dataset_manifest_sha256 is not None
        else None
    )

    if receipt_info is not None:
        r_base = receipt_info["base_model"]
        if clean_base is not None:
            if not _same_path_or_string(clean_base, r_base):
                raise AdapterRegistryError(
                    f"base_model mismatch against training receipt: {clean_base!r} != {r_base!r}"
                )
        clean_base = r_base

        r_rev = receipt_info.get("base_model_revision")
        if r_rev is not None:
            if clean_rev is not None and clean_rev != r_rev:
                raise AdapterRegistryError(
                    f"base_model_revision mismatch against receipt: {clean_rev!r} != {r_rev!r}"
                )
            clean_rev = r_rev

        r_preset = receipt_info.get("family_preset")
        if r_preset is not None:
            if clean_preset is not None and clean_preset != r_preset:
                raise AdapterRegistryError(
                    f"family_preset mismatch against receipt: {clean_preset!r} != {r_preset!r}"
                )
            clean_preset = r_preset

        r_manifest = receipt_info.get("dataset_manifest_path")
        if r_manifest is not None:
            r_manifest_path = Path(r_manifest)
            if resolved_manifest is not None and resolved_manifest != r_manifest_path:
                raise AdapterRegistryError(
                    "dataset_manifest_path mismatch against training receipt: "
                    f"{resolved_manifest} != {r_manifest_path}"
                )
            resolved_manifest = r_manifest_path

        r_manifest_sha = receipt_info.get("dataset_manifest_sha256")
        if r_manifest_sha is not None:
            if clean_manifest_sha is not None and clean_manifest_sha != r_manifest_sha:
                raise AdapterRegistryError(
                    "dataset_manifest_sha256 mismatch against training receipt: "
                    f"{clean_manifest_sha} != {r_manifest_sha}"
                )
            clean_manifest_sha = r_manifest_sha

    if not clean_base:
        raise AdapterRegistryError(
            "base_model is required (pass --base-model or --training-receipt)"
        )

    if clean_manifest_sha is not None and resolved_manifest is None:
        raise AdapterRegistryError(
            "dataset_manifest_sha256 cannot be recorded without a verifiable dataset_manifest_path"
        )

    if resolved_manifest is not None:
        if not resolved_manifest.is_file():
            raise AdapterRegistryError(f"dataset manifest not found: {resolved_manifest}")
        try:
            manifest_text = resolved_manifest.read_text(encoding="utf-8")
        except OSError as exc:
            raise AdapterRegistryIOError(
                f"failed reading dataset manifest {resolved_manifest}: {exc}"
            ) from exc
        manifest_obj = _loads_json_strict(
            manifest_text, context=f"dataset manifest {resolved_manifest}"
        )
        if not isinstance(manifest_obj, Mapping) or manifest_obj.get("schema_version") != DATASET_MANIFEST_SCHEMA:
            raise AdapterRegistryError(
                f"unsupported dataset manifest schema at {resolved_manifest}: "
                f"{manifest_obj.get('schema_version') if isinstance(manifest_obj, Mapping) else None!r}"
            )
        actual_manifest_sha = _sha256_file(resolved_manifest, name="dataset_manifest")
        if clean_manifest_sha is not None and clean_manifest_sha != actual_manifest_sha:
            raise AdapterRegistryError(
                f"dataset_manifest_sha256 mismatch: expected {clean_manifest_sha}, got {actual_manifest_sha}"
            )
        clean_manifest_sha = clean_manifest_sha or actual_manifest_sha

    now = _utc_now_iso()

    def _build_entry(existing: Mapping[str, Any] | None) -> dict[str, Any]:
        if isinstance(existing, Mapping) and existing.get("lifecycle_state") == "retired":
            raise AdapterRegistryError(
                f"cannot overwrite retired adapter {clean_id!r}; register under a new adapter_id"
            )
        registered_at = (
            str(existing["registered_at"])
            if isinstance(existing, Mapping) and isinstance(existing.get("registered_at"), str)
            else now
        )
        same_lineage = (
            isinstance(existing, Mapping)
            and existing.get("adapter_sha256") == adapter_sha256
            and _same_path_or_string(str(existing.get("base_model") or ""), clean_base)
            and existing.get("dataset_manifest_sha256") == clean_manifest_sha
        )
        preserved_scorecards = (
            list(existing.get("eval_scorecards") or [])
            if same_lineage and isinstance(existing, Mapping) and clean_state != "retired"
            else []
        )
        effective_state = clean_state
        if same_lineage and isinstance(existing, Mapping):
            existing_state = existing.get("lifecycle_state")
            if existing_state == "promoted" and clean_state != "retired":
                effective_state = "promoted"
            elif existing_state == "qualified" and clean_state == "candidate":
                effective_state = "qualified"
        return {
            "adapter_id": clean_id,
            "adapter_dir": str(resolved_dir),
            "adapter_sha256": adapter_sha256,
            "artifact_count": len(artifact_digests),
            "artifact_digests": artifact_digests,
            "base_model": clean_base,
            "base_model_revision": clean_rev,
            "family_preset": clean_preset,
            "dataset_manifest_path": str(resolved_manifest) if resolved_manifest is not None else None,
            "dataset_manifest_sha256": clean_manifest_sha,
            "training_receipt_path": receipt_info["receipt_path"] if receipt_info else None,
            "training_receipt_sha256": receipt_info["receipt_sha256"] if receipt_info else None,
            "training_run_id": receipt_info["run_id"] if receipt_info else None,
            "training_metrics_summary": (
                receipt_info["training_metrics_summary"] if receipt_info else {}
            ),
            "eval_scorecards": preserved_scorecards,
            "lifecycle_state": effective_state,
            "notes": clean_notes,
            "registered_at": registered_at,
            "updated_at": now,
            "retired_at": now if effective_state == "retired" else None,
            "retired_reason": clean_notes if effective_state == "retired" else None,
        }

    if dry_run:
        data = _load_registry(reg_path, allow_missing=True)
        existing = data["adapters"].get(clean_id)
        if existing is not None and not overwrite:
            raise AdapterRegistryError(
                f"adapter {clean_id!r} already registered in {reg_path} (pass --overwrite to replace)"
            )
        entry = _build_entry(existing)
        return {
            "ok": True,
            "dry_run": True,
            "action": "register",
            "overwritten": existing is not None,
            "registry_path": str(reg_path),
            "adapter": entry,
        }

    with _registry_lock(reg_path):
        data = _load_registry(reg_path, allow_missing=True)
        existing = data["adapters"].get(clean_id)
        if existing is not None and not overwrite:
            raise AdapterRegistryError(
                f"adapter {clean_id!r} already registered in {reg_path} (pass --overwrite to replace)"
            )
        entry = _build_entry(existing)
        data["adapters"][clean_id] = entry
        data["updated_at"] = now
        _atomic_write_json(reg_path, data)

    return {
        "ok": True,
        "dry_run": False,
        "action": "register",
        "overwritten": existing is not None,
        "registry_path": str(reg_path),
        "adapter": entry,
    }


def list_adapters(
    *,
    registry_path: str | Path | None = None,
    lifecycle_state: str | None = None,
    base_model: str | None = None,
) -> dict[str, Any]:
    """List registered LoRA adapters sorted deterministically by ``adapter_id``."""
    reg_path = resolve_registry_path(registry_path)
    state_filter = _validate_lifecycle_state(lifecycle_state) if lifecycle_state is not None else None
    base_filter = _clean_text(base_model, name="base_model") if base_model is not None else None

    registry_exists = reg_path.exists()
    data = _load_registry(reg_path, allow_missing=True)
    items: list[dict[str, Any]] = []
    for adapter_id in sorted(data["adapters"]):
        entry = data["adapters"][adapter_id]
        if state_filter is not None and entry.get("lifecycle_state") != state_filter:
            continue
        if base_filter is not None and not _same_path_or_string(str(entry.get("base_model") or ""), base_filter):
            continue
        items.append(dict(entry))

    return {
        "ok": True,
        "schema_version": ADAPTER_REGISTRY_SCHEMA,
        "registry_path": str(reg_path),
        "registry_exists": registry_exists,
        "count": len(items),
        "adapters": items,
    }


def inspect_adapter(
    adapter_id: str,
    *,
    registry_path: str | Path | None = None,
    verify_integrity: bool = True,
) -> dict[str, Any]:
    """Inspect a registered adapter and optionally verify SHA-256 artifact integrity on disk."""
    clean_id = _validate_slug(adapter_id, name="adapter_id")
    reg_path = resolve_registry_path(registry_path)
    data = _load_registry(reg_path, allow_missing=False)
    entry = data["adapters"].get(clean_id)
    if entry is None:
        raise AdapterRegistryError(f"adapter {clean_id!r} not found in registry {reg_path}")

    integrity: dict[str, Any] = {
        "verified": bool(verify_integrity),
        "integrity_ok": None if not verify_integrity else True,
        "missing_files": [],
        "mismatched_files": [],
        "unexpected_files": [],
        "dataset_manifest_exists": None,
        "dataset_manifest_sha256_match": None,
        "training_receipt_exists": None,
        "training_receipt_sha256_match": None,
        "scorecard_checks": [],
    }

    if verify_integrity:
        failures: list[str] = []
        expected_digests = entry.get("artifact_digests")
        expected_agg = entry.get("adapter_sha256")
        if not isinstance(expected_digests, Mapping) or not isinstance(expected_agg, str):
            failures.append("registry entry is missing artifact_digests or adapter_sha256")
        else:
            try:
                actual_digests, actual_agg = compute_adapter_digests(str(entry.get("adapter_dir") or ""))
            except AdapterRegistryError as exc:
                failures.append(str(exc))
            else:
                missing = sorted(k for k in expected_digests if k not in actual_digests)
                unexpected = sorted(k for k in actual_digests if k not in expected_digests)
                mismatched = sorted(
                    k
                    for k in expected_digests
                    if k in actual_digests and actual_digests[k] != expected_digests[k]
                )
                integrity["missing_files"] = missing
                integrity["mismatched_files"] = mismatched
                integrity["unexpected_files"] = unexpected
                integrity["actual_adapter_sha256"] = actual_agg
                if missing or mismatched or unexpected or actual_agg != expected_agg:
                    failures.append(
                        f"adapter weights mismatch (missing={len(missing)}, "
                        f"mismatched={len(mismatched)}, unexpected={len(unexpected)})"
                    )

        manifest_path_raw = entry.get("dataset_manifest_path")
        manifest_sha_expected = entry.get("dataset_manifest_sha256")
        if isinstance(manifest_path_raw, str) and manifest_path_raw.strip():
            try:
                manifest_path = _resolve_local_path(manifest_path_raw, name="dataset_manifest_path")
                exists = manifest_path.is_file()
                integrity["dataset_manifest_exists"] = exists
                if isinstance(manifest_sha_expected, str) and manifest_sha_expected.strip():
                    if not exists:
                        integrity["dataset_manifest_sha256_match"] = False
                        failures.append(f"recorded dataset manifest missing: {manifest_path}")
                    else:
                        matched = (
                            _sha256_file(manifest_path, name="dataset_manifest")
                            == manifest_sha_expected.strip().lower()
                        )
                        integrity["dataset_manifest_sha256_match"] = matched
                        if not matched:
                            failures.append(f"dataset manifest SHA-256 mismatch: {manifest_path}")
            except AdapterRegistryError as exc:
                integrity["dataset_manifest_sha256_match"] = False
                failures.append(str(exc))

        receipt_path_raw = entry.get("training_receipt_path")
        receipt_sha_expected = entry.get("training_receipt_sha256")
        if isinstance(receipt_path_raw, str) and receipt_path_raw.strip():
            try:
                rec_path = _resolve_local_path(receipt_path_raw, name="training_receipt_path")
                rec_exists = rec_path.is_file()
                integrity["training_receipt_exists"] = rec_exists
                if isinstance(receipt_sha_expected, str) and receipt_sha_expected.strip():
                    if not rec_exists:
                        integrity["training_receipt_sha256_match"] = False
                        failures.append(f"recorded training receipt missing: {rec_path}")
                    else:
                        matched = (
                            _sha256_file(rec_path, name="training_receipt")
                            == receipt_sha_expected.strip().lower()
                        )
                        integrity["training_receipt_sha256_match"] = matched
                        if not matched:
                            failures.append(f"training receipt SHA-256 mismatch: {rec_path}")
            except AdapterRegistryError as exc:
                integrity["training_receipt_sha256_match"] = False
                failures.append(str(exc))

        scorecard_checks: list[dict[str, Any]] = []
        for idx, card in enumerate(entry.get("eval_scorecards") or []):
            if not isinstance(card, Mapping):
                failures.append(f"eval_scorecards[{idx}] is malformed")
                continue
            sp_raw = card.get("summary_path")
            sp_sha = card.get("summary_sha256")
            if isinstance(sp_raw, str) and isinstance(sp_sha, str):
                try:
                    sp = _resolve_local_path(sp_raw, name=f"eval_scorecards[{idx}].summary_path")
                    sp_exists = sp.is_file()
                    sp_match = (
                        _sha256_file(sp, name=f"scorecard[{idx}]") == sp_sha.strip().lower()
                        if sp_exists
                        else False
                    )
                    if not sp_exists:
                        failures.append(f"scorecard summary missing: {sp}")
                    elif not sp_match:
                        failures.append(f"scorecard summary SHA-256 mismatch: {sp}")
                    scorecard_checks.append(
                        {"eval_id": card.get("eval_id"), "exists": sp_exists, "sha256_match": sp_match}
                    )
                except AdapterRegistryError as exc:
                    failures.append(str(exc))
                    scorecard_checks.append(
                        {"eval_id": card.get("eval_id"), "exists": False, "sha256_match": False}
                    )
        integrity["scorecard_checks"] = scorecard_checks

        integrity["integrity_ok"] = len(failures) == 0
        if failures:
            integrity["error"] = "; ".join(failures)

    ok_result = True if not verify_integrity else bool(integrity["integrity_ok"])
    return {
        "ok": ok_result,
        "schema_version": ADAPTER_REGISTRY_SCHEMA,
        "registry_path": str(reg_path),
        "integrity_ok": integrity["integrity_ok"],
        "integrity": integrity,
        "adapter": dict(entry),
    }


def attach_eval_scorecard(
    adapter_id: str,
    scorecard: Mapping[str, Any],
    *,
    registry_path: str | Path | None = None,
    lifecycle_state: str | None = None,
) -> dict[str, Any]:
    """Attach a verified evaluation scorecard to a registered non-retired adapter.

    Never auto-promotes to ``promoted`` or retires without ``retire_adapter``.
    """
    clean_id = _validate_slug(adapter_id, name="adapter_id")
    if not isinstance(scorecard, Mapping):
        raise AdapterRegistryError("scorecard must be a mapping")
    eval_id = _validate_slug(scorecard.get("eval_id"), name="eval_id")
    summary_path = _resolve_local_path(scorecard.get("summary_path"), name="scorecard.summary_path")
    summary_sha256 = _validate_sha256(scorecard.get("summary_sha256"), name="scorecard.summary_sha256")
    if not summary_path.is_file():
        raise AdapterRegistryError(f"scorecard summary_path not found: {summary_path}")
    actual_summary_sha = _sha256_file(summary_path, name="scorecard.summary_path")
    if actual_summary_sha != summary_sha256:
        raise AdapterRegistryError(
            f"scorecard summary_sha256 mismatch: expected {summary_sha256}, got {actual_summary_sha}"
        )

    recorded_at = _clean_text(scorecard.get("recorded_at"), name="scorecard.recorded_at")
    metrics_raw = scorecard.get("metrics")
    if not isinstance(metrics_raw, Mapping):
        raise AdapterRegistryError("scorecard.metrics must be a mapping")
    cleaned_metrics = _sanitize_metrics_mapping(metrics_raw, context="scorecard.metrics")

    next_state: str | None = None
    if lifecycle_state is not None:
        next_state = _validate_lifecycle_state(lifecycle_state)
        if next_state == "promoted":
            raise AdapterRegistryError(
                "attach_eval_scorecard cannot auto-promote an adapter; promotion requires explicit human approval"
            )
        if next_state == "retired":
            raise AdapterRegistryError(
                "cannot retire an adapter via attach_eval_scorecard; use retire_adapter with an explicit reason"
            )

    reg_path = resolve_registry_path(registry_path)

    cleaned_card: dict[str, Any] = {
        "eval_id": eval_id,
        "summary_path": str(summary_path),
        "summary_sha256": summary_sha256,
        "recorded_at": recorded_at,
        "metrics": cleaned_metrics,
    }
    if scorecard.get("report_path") is not None:
        rpath = _resolve_local_path(scorecard.get("report_path"), name="scorecard.report_path")
        if not rpath.is_file():
            raise AdapterRegistryError(f"scorecard report_path not found: {rpath}")
        cleaned_card["report_path"] = str(rpath)
        if scorecard.get("report_sha256") is not None:
            rsha = _validate_sha256(scorecard.get("report_sha256"), name="scorecard.report_sha256")
            if _sha256_file(rpath, name="scorecard.report_path") != rsha:
                raise AdapterRegistryError(f"scorecard report_sha256 mismatch for {rpath}")
            cleaned_card["report_sha256"] = rsha
    for extra_str in ("task_pack",):
        if scorecard.get(extra_str) is not None:
            cleaned_card[extra_str] = _clean_text(scorecard.get(extra_str), name=f"scorecard.{extra_str}")
    if scorecard.get("arms") is not None:
        if not isinstance(scorecard.get("arms"), list):
            raise AdapterRegistryError("scorecard.arms must be a list")
        cleaned_card["arms"] = [
            _clean_text(a, name=f"scorecard.arms[{i}]")
            for i, a in enumerate(scorecard["arms"])
        ]
    if scorecard.get("passed") is not None:
        if not isinstance(scorecard["passed"], bool):
            raise AdapterRegistryError("scorecard.passed must be a boolean")
        cleaned_card["passed"] = scorecard["passed"]
    if scorecard.get("notes") is not None:
        cleaned_notes = _clean_text(scorecard.get("notes"), name="scorecard.notes", allow_empty=True)
        if cleaned_notes:
            cleaned_card["notes"] = cleaned_notes

    now = _utc_now_iso()
    with _registry_lock(reg_path):
        data = _load_registry(reg_path, allow_missing=False)
        entry = data["adapters"].get(clean_id)
        if entry is None:
            raise AdapterRegistryError(f"adapter {clean_id!r} not found in registry {reg_path}")
        if entry.get("lifecycle_state") == "retired":
            raise AdapterRegistryError(f"cannot attach scorecard to retired adapter {clean_id!r}")

        if next_state == "qualified":
            actual_digests, actual_agg = compute_adapter_digests(str(entry["adapter_dir"]))
            if actual_digests != entry["artifact_digests"] or actual_agg != entry["adapter_sha256"]:
                raise AdapterRegistryError(
                    f"cannot mark adapter {clean_id!r} as 'qualified': on-disk artifact integrity mismatch"
                )

        cards = list(entry["eval_scorecards"])
        cards = [c for c in cards if not (isinstance(c, Mapping) and c.get("eval_id") == eval_id)]
        cards.append(cleaned_card)
        entry["eval_scorecards"] = cards
        if next_state is not None:
            current_state = entry.get("lifecycle_state")
            if current_state == "promoted" and next_state != "promoted":
                pass  # preserve promoted status rather than silently downgrading
            else:
                entry["lifecycle_state"] = next_state
        entry["updated_at"] = now
        data["updated_at"] = now
        _atomic_write_json(reg_path, data)

    return {
        "ok": True,
        "registry_path": str(reg_path),
        "eval_id": eval_id,
        "adapter": dict(entry),
    }


def retire_adapter(
    adapter_id: str,
    *,
    reason: str,
    registry_path: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Transition a registered adapter to ``retired`` state with an audit reason."""
    clean_id = _validate_slug(adapter_id, name="adapter_id")
    clean_reason = _clean_text(reason, name="reason")
    reg_path = resolve_registry_path(registry_path)
    now = _utc_now_iso()

    if dry_run:
        data = _load_registry(reg_path, allow_missing=False)
        entry = data["adapters"].get(clean_id)
        if entry is None:
            raise AdapterRegistryError(f"adapter {clean_id!r} not found in registry {reg_path}")
        if entry.get("lifecycle_state") == "retired":
            raise AdapterRegistryError(f"adapter {clean_id!r} is already retired")
        preview = dict(entry)
        preview["lifecycle_state"] = "retired"
        preview["retired_at"] = now
        preview["retired_reason"] = clean_reason
        preview["updated_at"] = now
        return {
            "ok": True,
            "dry_run": True,
            "action": "retire",
            "registry_path": str(reg_path),
            "adapter": preview,
        }

    with _registry_lock(reg_path):
        data = _load_registry(reg_path, allow_missing=False)
        entry = data["adapters"].get(clean_id)
        if entry is None:
            raise AdapterRegistryError(f"adapter {clean_id!r} not found in registry {reg_path}")
        if entry.get("lifecycle_state") == "retired":
            raise AdapterRegistryError(f"adapter {clean_id!r} is already retired")
        entry["lifecycle_state"] = "retired"
        entry["retired_at"] = now
        entry["retired_reason"] = clean_reason
        entry["updated_at"] = now
        data["updated_at"] = now
        _atomic_write_json(reg_path, data)

    return {
        "ok": True,
        "dry_run": False,
        "action": "retire",
        "registry_path": str(reg_path),
        "adapter": dict(entry),
    }

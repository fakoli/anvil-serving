"""Declarative TOML configuration and preset validator for ``anvil-serving forge train``."""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import sys
import tomllib
from typing import Any, Mapping
from urllib.parse import urlparse

FAMILY_PRESETS: dict[str, str | None] = {
    "qwen4_moe": (
        r"^model\.language_model\.layers\.\d+\."
        r"(self_attn\.(q_proj|k_proj|v_proj|o_proj)"
        r"|linear_attn\.(in_proj_qkv|in_proj_z|out_proj)"
        r"|mlp\.shared_expert\.(gate_proj|up_proj|down_proj))$"
    ),
    "llama_dense": (
        r"^model\.layers\.\d+\."
        r"(self_attn\.(q_proj|k_proj|v_proj|o_proj)"
        r"|mlp\.(gate_proj|up_proj|down_proj))$"
    ),
    "qwen_dense": (
        r"^model\.layers\.\d+\."
        r"(self_attn\.(q_proj|k_proj|v_proj|o_proj)"
        r"|mlp\.(gate_proj|up_proj|down_proj))$"
    ),
    "custom": None,
}

_ALLOWED_TRAIN_KEYS = frozenset(
    {
        "base_model_path",
        "base_model_revision",
        "dataset_manifest_path",
        "expected_manifest_sha256",
        "output_dir",
        "family_preset",
        "target_modules",
        "max_seq_len",
        "lora_r",
        "lora_alpha",
        "lora_dropout",
        "epochs",
        "grad_accum",
        "learning_rate",
        "weight_decay",
        "seed",
        "trainer_python",
        "maintenance_config_path",
        "max_memory_gib",
        "max_new_tokens",
        "timeout_seconds",
        "dry_run_tokenize",
    }
)
_FORBIDDEN_SHORTCUT_KEYS = frozenset(
    {
        "raw_docker",
        "docker_command",
        "docker_stop",
        "docker_rm",
        "docker_run",
        "skip_managed_recipes",
        "skip_restore",
        "skip_manifest_verify",
    }
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class TrainerConfigError(ValueError):
    """Raised when a declarative LoRA training configuration is invalid."""


@dataclass(frozen=True)
class TrainingConfig:
    """Validated declarative LoRA training specification."""

    base_model_path: str
    dataset_manifest_path: str
    output_dir: str
    base_model_revision: str | None = None
    expected_manifest_sha256: str | None = None
    family_preset: str = "qwen4_moe"
    target_modules: str | tuple[str, ...] | None = None
    max_seq_len: int = 4096
    lora_r: int = 16
    lora_alpha: int = 32
    lora_dropout: float = 0.05
    epochs: int = 1
    grad_accum: int = 4
    learning_rate: float = 1e-4
    weight_decay: float = 0.01
    seed: int = 42
    trainer_python: str = sys.executable
    maintenance_config_path: str | None = None
    max_memory_gib: int | None = None
    max_new_tokens: int = 256
    timeout_seconds: int = 14400
    dry_run_tokenize: bool = False

    def __post_init__(self) -> None:
        if self.target_modules is None and self.family_preset in FAMILY_PRESETS:
            preset_regex = FAMILY_PRESETS[self.family_preset]
            if preset_regex is not None:
                object.__setattr__(self, "target_modules", preset_regex)

    def as_dict(self) -> dict[str, Any]:
        return {
            "base_model_path": self.base_model_path,
            "base_model_revision": self.base_model_revision,
            "dataset_manifest_path": self.dataset_manifest_path,
            "expected_manifest_sha256": self.expected_manifest_sha256,
            "output_dir": self.output_dir,
            "family_preset": self.family_preset,
            "target_modules": (
                list(self.target_modules)
                if isinstance(self.target_modules, tuple)
                else self.target_modules
            ),
            "max_seq_len": self.max_seq_len,
            "lora_r": self.lora_r,
            "lora_alpha": self.lora_alpha,
            "lora_dropout": self.lora_dropout,
            "epochs": self.epochs,
            "grad_accum": self.grad_accum,
            "learning_rate": self.learning_rate,
            "weight_decay": self.weight_decay,
            "seed": self.seed,
            "trainer_python": self.trainer_python,
            "maintenance_config_path": self.maintenance_config_path,
            "max_memory_gib": self.max_memory_gib,
            "max_new_tokens": self.max_new_tokens,
            "timeout_seconds": self.timeout_seconds,
            "dry_run_tokenize": self.dry_run_tokenize,
        }


def _strict_int(value: Any, *, name: str, min_val: int, max_val: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TrainerConfigError(f"{name} must be an integer, got {type(value).__name__}")
    if value < min_val:
        raise TrainerConfigError(f"{name} must be >= {min_val}, got {value}")
    if max_val is not None and value > max_val:
        raise TrainerConfigError(f"{name} must be <= {max_val}, got {value}")
    return value


def _strict_float(
    value: Any,
    *,
    name: str,
    min_val: float,
    max_val: float | None = None,
    allow_equal_min: bool = False,
    allow_equal_max: bool = True,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TrainerConfigError(f"{name} must be numeric, got {type(value).__name__}")
    out = float(value)
    if not math.isfinite(out):
        raise TrainerConfigError(f"{name} must be finite, got {value}")
    if (out < min_val) if allow_equal_min else (out <= min_val):
        op = ">=" if allow_equal_min else ">"
        raise TrainerConfigError(f"{name} must be {op} {min_val}, got {value}")
    if max_val is not None and ((out > max_val) if allow_equal_max else (out >= max_val)):
        op = "<=" if allow_equal_max else "<"
        raise TrainerConfigError(f"{name} must be {op} {max_val}, got {value}")
    return out


def _req_str(value: Any, *, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TrainerConfigError(f"{name} must be a non-empty string")
    return value.strip()


def _reject_localhost_or_url(text: str, *, name: str) -> None:
    if "://" in text:
        parsed = urlparse(text)
        host = (parsed.hostname or "").strip().lower()
        if host == "localhost":
            raise TrainerConfigError(f"{name} must use '127.0.0.1' rather than 'localhost' ({text!r})")
        raise TrainerConfigError(f"{name} must be a local filesystem path, got URL {text!r}")


def _resolve_path(raw_path: str, base_dir: Path | None, *, name: str) -> str:
    _reject_localhost_or_url(raw_path, name=name)
    expanded = os.path.expanduser(raw_path)
    p = Path(expanded)
    if p.is_absolute() or base_dir is None:
        return os.path.abspath(expanded)
    return os.path.abspath(base_dir / p)


def validate_training_config(cfg: TrainingConfig) -> None:
    """Validate presets, LoRA bounds, digest format, and safety invariants."""
    for field_name, val in (
        ("base_model_path", cfg.base_model_path),
        ("dataset_manifest_path", cfg.dataset_manifest_path),
        ("output_dir", cfg.output_dir),
        ("trainer_python", cfg.trainer_python),
    ):
        cleaned = _req_str(val, name=field_name)
        _reject_localhost_or_url(cleaned, name=field_name)

    if cfg.maintenance_config_path is not None:
        m_clean = _req_str(cfg.maintenance_config_path, name="maintenance_config_path")
        _reject_localhost_or_url(m_clean, name="maintenance_config_path")

    if cfg.base_model_revision is not None:
        _req_str(cfg.base_model_revision, name="base_model_revision")

    if cfg.expected_manifest_sha256 is not None:
        if not isinstance(cfg.expected_manifest_sha256, str):
            raise TrainerConfigError("expected_manifest_sha256 must be a string")
        digest = cfg.expected_manifest_sha256.strip().lower()
        if not _SHA256_RE.fullmatch(digest):
            raise TrainerConfigError(
                "expected_manifest_sha256 must be a 64-character lowercase hex SHA-256 digest"
            )

    if cfg.family_preset not in FAMILY_PRESETS:
        raise TrainerConfigError(
            f"unsupported family_preset {cfg.family_preset!r}; expected one of "
            f"{', '.join(sorted(FAMILY_PRESETS))}"
        )

    if cfg.target_modules is None:
        raise TrainerConfigError(f"family_preset={cfg.family_preset!r} requires explicit target_modules")
    if isinstance(cfg.target_modules, str):
        if not cfg.target_modules.strip():
            raise TrainerConfigError("target_modules regex cannot be empty")
        try:
            re.compile(cfg.target_modules)
        except re.error as exc:
            raise TrainerConfigError(f"target_modules invalid regex: {exc}") from exc
    elif isinstance(cfg.target_modules, tuple):
        if not cfg.target_modules or not all(
            isinstance(x, str) and x.strip() for x in cfg.target_modules
        ):
            raise TrainerConfigError("target_modules list must contain non-empty module strings")
    else:
        raise TrainerConfigError("target_modules must be a regex string or list of module names")

    _strict_int(cfg.max_seq_len, name="max_seq_len", min_val=256, max_val=32768)
    _strict_int(cfg.lora_r, name="lora_r", min_val=1, max_val=256)
    _strict_int(cfg.lora_alpha, name="lora_alpha", min_val=1, max_val=512)
    _strict_float(
        cfg.lora_dropout,
        name="lora_dropout",
        min_val=0.0,
        max_val=1.0,
        allow_equal_min=True,
        allow_equal_max=False,
    )
    _strict_int(cfg.epochs, name="epochs", min_val=1, max_val=50)
    _strict_int(cfg.grad_accum, name="grad_accum", min_val=1, max_val=256)
    _strict_float(
        cfg.learning_rate,
        name="learning_rate",
        min_val=0.0,
        max_val=1.0,
        allow_equal_min=False,
        allow_equal_max=True,
    )
    _strict_float(
        cfg.weight_decay,
        name="weight_decay",
        min_val=0.0,
        max_val=10.0,
        allow_equal_min=True,
        allow_equal_max=True,
    )
    _strict_int(cfg.seed, name="seed", min_val=0, max_val=2**31 - 1)
    if cfg.max_memory_gib is not None:
        _strict_int(cfg.max_memory_gib, name="max_memory_gib", min_val=4, max_val=1024)
    _strict_int(cfg.max_new_tokens, name="max_new_tokens", min_val=16, max_val=8192)
    _strict_int(cfg.timeout_seconds, name="timeout_seconds", min_val=60, max_val=86400)
    if not isinstance(cfg.dry_run_tokenize, bool):
        raise TrainerConfigError("dry_run_tokenize must be a boolean")


def _extract_raw_dict(parsed: Mapping[str, Any]) -> dict[str, Any]:
    bad_top = sorted(k for k in parsed if k in _FORBIDDEN_SHORTCUT_KEYS)
    if bad_top:
        raise TrainerConfigError(
            f"forbidden shortcut keys in training config: {', '.join(bad_top)}"
        )
    unknown = sorted(k for k in parsed if k not in _ALLOWED_TRAIN_KEYS)
    if unknown:
        raise TrainerConfigError(f"unsupported training config keys: {', '.join(unknown)}")
    return dict(parsed)


def load_training_config(
    config_path: str | Path,
    *,
    dataset_manifest_override: str | None = None,
    expected_manifest_sha256_override: str | None = None,
    base_model_override: str | None = None,
    output_dir_override: str | None = None,
    trainer_python_override: str | None = None,
    maintenance_config_override: str | None = None,
    max_seq_len_override: int | None = None,
    epochs_override: int | None = None,
    dry_run_tokenize_override: bool | None = None,
) -> TrainingConfig:
    """Load and validate a TOML LoRA training configuration with optional CLI overrides."""
    resolved_cfg = Path(os.path.abspath(os.path.expanduser(str(config_path))))
    if not resolved_cfg.is_file():
        raise TrainerConfigError(f"training config not found: {resolved_cfg}")
    try:
        parsed = tomllib.loads(resolved_cfg.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise TrainerConfigError(f"failed reading training config {resolved_cfg}: {exc}") from exc
    if not isinstance(parsed, Mapping):
        raise TrainerConfigError("training config must decode to a TOML table")

    raw = _extract_raw_dict(parsed)
    base_dir = resolved_cfg.parent

    base_model_raw = base_model_override if base_model_override is not None else raw.get("base_model_path")
    base_model_path = _resolve_path(
        _req_str(base_model_raw, name="base_model_path"),
        base_dir if base_model_override is None else None,
        name="base_model_path",
    )

    manifest_raw = (
        dataset_manifest_override
        if dataset_manifest_override is not None
        else raw.get("dataset_manifest_path")
    )
    dataset_manifest_path = _resolve_path(
        _req_str(manifest_raw, name="dataset_manifest_path"),
        base_dir if dataset_manifest_override is None else None,
        name="dataset_manifest_path",
    )

    out_raw = output_dir_override if output_dir_override is not None else raw.get("output_dir")
    output_dir = _resolve_path(
        _req_str(out_raw, name="output_dir"),
        base_dir if output_dir_override is None else None,
        name="output_dir",
    )

    raw_preset = raw.get("family_preset")
    family_preset = _req_str(raw_preset, name="family_preset") if raw_preset is not None else "qwen4_moe"
    if family_preset not in FAMILY_PRESETS:
        raise TrainerConfigError(
            f"unsupported family_preset {family_preset!r}; expected one of "
            f"{', '.join(sorted(FAMILY_PRESETS))}"
        )

    raw_target_modules = raw.get("target_modules")
    if raw_target_modules is None:
        preset_regex = FAMILY_PRESETS[family_preset]
        if preset_regex is None:
            raise TrainerConfigError("family_preset='custom' requires explicit target_modules")
        target_modules: str | tuple[str, ...] = preset_regex
    elif isinstance(raw_target_modules, str):
        target_modules = raw_target_modules.strip()
    elif isinstance(raw_target_modules, list):
        if not raw_target_modules or not all(isinstance(x, str) and x.strip() for x in raw_target_modules):
            raise TrainerConfigError("target_modules list must contain non-empty module strings")
        target_modules = tuple(x.strip() for x in raw_target_modules)
    else:
        raise TrainerConfigError("target_modules must be a regex string or list of module names")

    trainer_py_raw = (
        trainer_python_override
        if trainer_python_override is not None
        else raw.get("trainer_python")
    )
    if trainer_py_raw is None:
        trainer_python = sys.executable
    else:
        tp_clean = _req_str(trainer_py_raw, name="trainer_python")
        _reject_localhost_or_url(tp_clean, name="trainer_python")
        if os.sep in tp_clean or (os.altsep and os.altsep in tp_clean) or tp_clean.startswith("."):
            trainer_python = _resolve_path(
                tp_clean,
                base_dir if trainer_python_override is None else None,
                name="trainer_python",
            )
        else:
            trainer_python = tp_clean

    maint_raw = (
        maintenance_config_override
        if maintenance_config_override is not None
        else raw.get("maintenance_config_path")
    )
    if maint_raw is None:
        maintenance_config_path = None
    else:
        maint_clean = _req_str(maint_raw, name="maintenance_config_path")
        maintenance_config_path = _resolve_path(
            maint_clean,
            base_dir if maintenance_config_override is None else None,
            name="maintenance_config_path",
        )

    exp_sha_raw = (
        expected_manifest_sha256_override
        if expected_manifest_sha256_override is not None
        else raw.get("expected_manifest_sha256")
    )
    exp_sha = _req_str(exp_sha_raw, name="expected_manifest_sha256").lower() if exp_sha_raw is not None else None

    rev_raw = raw.get("base_model_revision")
    base_model_revision = _req_str(rev_raw, name="base_model_revision") if rev_raw is not None else None

    cfg = TrainingConfig(
        base_model_path=base_model_path,
        base_model_revision=base_model_revision,
        dataset_manifest_path=dataset_manifest_path,
        expected_manifest_sha256=exp_sha,
        output_dir=output_dir,
        family_preset=family_preset,
        target_modules=target_modules,
        max_seq_len=(
            _strict_int(max_seq_len_override, name="max_seq_len", min_val=256, max_val=32768)
            if max_seq_len_override is not None
            else raw.get("max_seq_len", 4096)
        ),
        lora_r=raw.get("lora_r", 16),
        lora_alpha=raw.get("lora_alpha", 32),
        lora_dropout=raw.get("lora_dropout", 0.05),
        epochs=(
            _strict_int(epochs_override, name="epochs", min_val=1, max_val=50)
            if epochs_override is not None
            else raw.get("epochs", 1)
        ),
        grad_accum=raw.get("grad_accum", 4),
        learning_rate=raw.get("learning_rate", 1e-4),
        weight_decay=raw.get("weight_decay", 0.01),
        seed=raw.get("seed", 42),
        trainer_python=trainer_python,
        maintenance_config_path=maintenance_config_path,
        max_memory_gib=raw.get("max_memory_gib"),
        max_new_tokens=raw.get("max_new_tokens", 256),
        timeout_seconds=raw.get("timeout_seconds", 14400),
        dry_run_tokenize=(
            dry_run_tokenize_override
            if dry_run_tokenize_override is not None
            else raw.get("dry_run_tokenize", False)
        ),
    )
    validate_training_config(cfg)
    return cfg

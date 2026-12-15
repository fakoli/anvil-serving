"""FLARE NVFP4/CSF packaging bridge (``anvil-serving forge package``).

Orchestrates offline ``merge_and_unload()`` in an external trainer runtime,
configurable ``ignition export`` execution, digest-anchored candidate serve
recipe generation, and optional ``eval preflight`` checks while preserving human
promotion gates.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse, urlunparse
import uuid

from .config import _reject_localhost_or_url
from .maintenance import (
    _VALID_PREFLIGHT_CHECKS,
    load_maintenance_config,
    run_maintenance_window,
)
from .registry import (
    AdapterRegistryError,
    AdapterRegistryIOError,
    compute_adapter_digests,
    inspect_adapter,
)

PACKAGE_RECEIPT_SCHEMA = "anvil.forge.package-receipt/v1"
VALID_EXPORT_FORMATS = ("flare_nvfp4_csf", "merged_bf16")
_MERGE_WORKER_SCRIPT = Path(__file__).resolve().with_name("_merge_worker.py")
_DISALLOWED_BINARIES = frozenset(
    {
        "bash",
        "cmd",
        "cmd.exe",
        "docker",
        "docker-compose",
        "docker.exe",
        "podman",
        "podman.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "sh",
        "zsh",
    }
)

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_FORBIDDEN_CONFIG_KEYS = frozenset(
    {
        "auto_promote",
        "docker_command",
        "eval",
        "promote_live",
        "raw_docker",
        "shell",
        "skip_restore",
        "use_shell",
    }
)
_KNOWN_CONFIG_KEYS = frozenset(
    {
        "adapter_dir",
        "adapter_id",
        "base_model_path",
        "base_model_revision",
        "candidate_recipe_name",
        "candidate_recipe_path",
        "context_tokens",
        "export_args",
        "export_format",
        "export_output_path",
        "export_timeout_seconds",
        "family",
        "gpu_arch",
        "gpu_name",
        "gpu_vram_gb",
        "ignition_binary",
        "maintenance_config_path",
        "merge_timeout_seconds",
        "output_dir",
        "overwrite_candidate_recipe",
        "package_id",
        "preflight_base_url",
        "preflight_checks",
        "preflight_model",
        "preflight_reasoning_headroom_tokens",
        "preflight_timeout_seconds",
        "registry_path",
        "run_preflight",
        "serve_engine",
        "serve_image",
        "serve_port",
        "served_model_name",
        "trainer_python",
    }
)


class PackageConfigError(ValueError):
    """Raised when FLARE packaging configuration or safety preconditions are invalid."""


class PackageExecutionError(RuntimeError):
    """Raised when packaging stages fail operationally."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant is not allowed: {token}")


def _loads_json_strict(text: str, *, context: str) -> Any:
    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except ValueError as exc:
        raise PackageConfigError(f"invalid JSON in {context}: {exc}") from exc


def _req_str(value: Any, *, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PackageConfigError(f"{name} must be a non-empty string")
    if _CONTROL_CHARS_RE.search(value):
        raise PackageConfigError(f"{name} contains control characters")
    return value.strip()


def _strict_int(value: Any, *, name: str, min_val: int, max_val: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PackageConfigError(f"{name} must be an integer, got {type(value).__name__}")
    if value < min_val or value > max_val:
        raise PackageConfigError(f"{name} must be in [{min_val}, {max_val}], got {value}")
    return value


def _strict_bool(value: Any, *, name: str) -> bool:
    if not isinstance(value, bool):
        raise PackageConfigError(f"{name} must be a boolean, got {type(value).__name__}")
    return value


def _resolve_local_path(raw_path: Any, base_dir: Path | None, *, name: str) -> str:
    text = _req_str(raw_path, name=name)
    try:
        _reject_localhost_or_url(text, name=name)
    except ValueError as exc:
        raise PackageConfigError(str(exc)) from exc
    expanded = os.path.expanduser(text)
    p = Path(expanded)
    if p.is_absolute() or base_dir is None:
        return os.path.abspath(expanded)
    return os.path.abspath(base_dir / p)


def _resolve_executable(raw_val: Any, base_dir: Path | None, *, name: str) -> str:
    cleaned = _req_str(raw_val, name=name)
    try:
        _reject_localhost_or_url(cleaned, name=name)
    except ValueError as exc:
        raise PackageConfigError(str(exc)) from exc
    if "/" in cleaned or "\\" in cleaned or cleaned.startswith("~"):
        return _resolve_local_path(cleaned, base_dir, name=name)
    return cleaned


def _validate_preflight_checks_csv(raw: Any) -> str:
    cleaned = _req_str(raw, name="preflight_checks")
    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    if not parts:
        raise PackageConfigError("preflight_checks must contain at least one check name")
    invalid = sorted(set(parts) - _VALID_PREFLIGHT_CHECKS)
    if invalid:
        allowed = ", ".join(sorted(_VALID_PREFLIGHT_CHECKS))
        raise PackageConfigError(
            f"unsupported preflight_checks {invalid!r}; allowed: {allowed}"
        )
    return ",".join(parts)


def _validate_local_endpoint_url(raw_url: Any, *, name: str) -> str:
    cleaned = _req_str(raw_url, name=name)
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").strip().lower()
    if host == "localhost":
        raise PackageConfigError(f"{name} must use '127.0.0.1' rather than 'localhost' ({cleaned!r})")
    if parsed.scheme not in ("http", "https") or not host:
        raise PackageConfigError(f"{name} must be an http(s) URL, got {cleaned!r}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise PackageConfigError(f"{name} must not contain credentials, query, or fragment: {cleaned!r}")
    if host != "127.0.0.1":
        try:
            ip = ipaddress.ip_address(host)
        except ValueError as exc:
            raise PackageConfigError(
                f"{name} must target 127.0.0.1 or synthetic 100.64.0.0/24 IP, got {host!r}"
            ) from exc
        if ip not in ipaddress.ip_network("100.64.0.0/24"):
            raise PackageConfigError(
                f"{name} must target 127.0.0.1 or synthetic 100.64.0.0/24 IP, got {host!r}"
            )
    try:
        port = parsed.port
    except ValueError as exc:
        raise PackageConfigError(f"{name} has invalid port: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise PackageConfigError(f"{name} port out of range: {port}")
    path = parsed.path.rstrip("/") or "/v1"
    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _canonical_dir_digests(root_dir: Path) -> tuple[dict[str, str], str]:
    if not root_dir.is_dir():
        return {}, ""
    digests: dict[str, str] = {}
    root_real = os.path.realpath(root_dir)
    for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
        dirnames.sort()
        filenames.sort()
        cur = Path(dirpath)
        for dname in dirnames:
            if (cur / dname).is_symlink():
                raise PackageExecutionError(f"artifact directory contains symlinked subdir: {cur / dname}")
        for fname in filenames:
            fpath = cur / fname
            if fpath.is_symlink():
                target = os.path.realpath(fpath)
                try:
                    common = os.path.commonpath([root_real, target])
                except ValueError as exc:
                    raise PackageExecutionError(f"artifact directory symlink escapes root: {fpath}") from exc
                if not os.path.exists(target) or common != root_real:
                    raise PackageExecutionError(f"artifact directory contains invalid symlink: {fpath}")
            if not fpath.is_file():
                raise PackageExecutionError(f"artifact directory contains non-regular file: {fpath}")
            rel = fpath.relative_to(root_dir).as_posix()
            digests[rel] = _sha256_file(fpath)
    if not digests:
        return {}, ""
    hasher = hashlib.sha256()
    for rel in sorted(digests):
        hasher.update(f"{rel}:{digests[rel]}\n".encode("utf-8"))
    return digests, hasher.hexdigest()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = text.encode("utf-8")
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


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n")


@dataclass(frozen=True)
class PackageConfig:
    """Validated declarative FLARE/BF16 LoRA packaging specification."""

    package_id: str
    output_dir: str
    trainer_python: str
    base_model_path: str
    adapter_dir: str
    candidate_recipe_name: str
    candidate_recipe_path: str
    export_format: str = "flare_nvfp4_csf"
    base_model_revision: str | None = None
    adapter_id: str | None = None
    registry_path: str | None = None
    ignition_binary: str = "ignition"
    export_args: tuple[str, ...] = ()
    export_output_path: str | None = None
    overwrite_candidate_recipe: bool = False
    serve_engine: str = "flare"
    serve_image: str = "local-inference-lab/flare-runtime:candidate"
    serve_port: int = 39365
    served_model_name: str | None = None
    family: str = "qwen4"
    context_tokens: int = 131072
    gpu_name: str = "NVIDIA RTX PRO 6000 Blackwell"
    gpu_arch: str = "sm_120"
    gpu_vram_gb: int = 96
    run_preflight: bool = False
    preflight_base_url: str | None = None
    preflight_model: str | None = None
    preflight_checks: str = "smoke"
    preflight_reasoning_headroom_tokens: int = 0
    merge_timeout_seconds: int = 3600
    export_timeout_seconds: int = 3600
    preflight_timeout_seconds: int = 120
    maintenance_config_path: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "package_id": self.package_id,
            "output_dir": self.output_dir,
            "trainer_python": self.trainer_python,
            "base_model_path": self.base_model_path,
            "adapter_dir": self.adapter_dir,
            "candidate_recipe_name": self.candidate_recipe_name,
            "candidate_recipe_path": self.candidate_recipe_path,
            "export_format": self.export_format,
            "base_model_revision": self.base_model_revision,
            "adapter_id": self.adapter_id,
            "registry_path": self.registry_path,
            "ignition_binary": self.ignition_binary,
            "export_args": list(self.export_args),
            "export_output_path": self.export_output_path,
            "overwrite_candidate_recipe": self.overwrite_candidate_recipe,
            "serve_engine": self.serve_engine,
            "serve_image": self.serve_image,
            "serve_port": self.serve_port,
            "served_model_name": self.served_model_name,
            "family": self.family,
            "context_tokens": self.context_tokens,
            "gpu_name": self.gpu_name,
            "gpu_arch": self.gpu_arch,
            "gpu_vram_gb": self.gpu_vram_gb,
            "run_preflight": self.run_preflight,
            "preflight_base_url": self.preflight_base_url,
            "preflight_model": self.preflight_model,
            "preflight_checks": self.preflight_checks,
            "preflight_reasoning_headroom_tokens": self.preflight_reasoning_headroom_tokens,
            "merge_timeout_seconds": self.merge_timeout_seconds,
            "export_timeout_seconds": self.export_timeout_seconds,
            "preflight_timeout_seconds": self.preflight_timeout_seconds,
            "maintenance_config_path": self.maintenance_config_path,
        }


def _check_candidate_recipe_target(recipe_path: Path, *, overwrite: bool) -> None:
    resolved_name = recipe_path.resolve().name
    if (
        recipe_path.name in ("serve-recipes.toml", "promoted-recipes.toml")
        or resolved_name in ("serve-recipes.toml", "promoted-recipes.toml")
    ):
        raise PackageConfigError(
            f"candidate_recipe_path cannot target shared promoted registry {recipe_path}; "
            "emit an isolated candidate TOML instead"
        )
    if not recipe_path.exists():
        return
    if not recipe_path.is_file():
        raise PackageConfigError(f"candidate_recipe_path is not a file: {recipe_path}")
    try:
        parsed = tomllib.loads(recipe_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise PackageConfigError(f"existing candidate_recipe_path is unreadable/corrupt: {exc}") from exc
    if isinstance(parsed, Mapping):
        raw_recipes = parsed.get("recipe")
        if raw_recipes is None:
            raw_recipes = []
        elif not isinstance(raw_recipes, list):
            raise PackageConfigError(f"existing candidate_recipe_path has non-list 'recipe': {recipe_path}")
        for rec in raw_recipes:
            if not isinstance(rec, Mapping):
                continue
            status = str(rec.get("status") or "").strip().lower()
            raw_roles = rec.get("activation_roles")
            roles = (
                [str(r).strip().lower() for r in raw_roles]
                if isinstance(raw_roles, (list, tuple, set))
                else []
            )
            role_single = str(rec.get("activation_role") or "").strip().lower()
            act_tbl = rec.get("activation")
            has_activation_binding = isinstance(act_tbl, Mapping) and len(act_tbl) > 0
            if (
                status in ("verified", "promoted", "active")
                or "promoted" in roles
                or role_single == "promoted"
                or has_activation_binding
            ):
                raise PackageConfigError(
                    f"refusing to overwrite verified/promoted recipe at {recipe_path}"
                )
    if not overwrite:
        raise PackageConfigError(
            f"candidate_recipe_path already exists: {recipe_path} (set overwrite_candidate_recipe=true or remove it)"
        )


def validate_package_config(cfg: PackageConfig) -> None:
    """Validate offline FLARE packaging invariants and promotion-safety boundaries."""
    pid = _req_str(cfg.package_id, name="package_id")
    if not _SLUG_RE.fullmatch(pid):
        raise PackageConfigError(f"package_id invalid slug: {pid!r}")
    rname = _req_str(cfg.candidate_recipe_name, name="candidate_recipe_name")
    if not _SLUG_RE.fullmatch(rname):
        raise PackageConfigError(f"candidate_recipe_name invalid slug: {rname!r}")
    if cfg.export_format not in VALID_EXPORT_FORMATS:
        raise PackageConfigError(
            f"unsupported export_format {cfg.export_format!r}; expected one of {VALID_EXPORT_FORMATS}"
        )

    for fname, val in (
        ("output_dir", cfg.output_dir),
        ("trainer_python", cfg.trainer_python),
        ("base_model_path", cfg.base_model_path),
        ("adapter_dir", cfg.adapter_dir),
        ("candidate_recipe_path", cfg.candidate_recipe_path),
        ("registry_path", cfg.registry_path),
        ("ignition_binary", cfg.ignition_binary),
        ("export_output_path", cfg.export_output_path),
        ("maintenance_config_path", cfg.maintenance_config_path),
    ):
        if val is not None:
            _req_str(val, name=fname)
            try:
                _reject_localhost_or_url(val, name=fname)
            except ValueError as exc:
                raise PackageConfigError(str(exc)) from exc

    ign_base = os.path.basename(cfg.ignition_binary).strip().lower()
    if ign_base in _DISALLOWED_BINARIES:
        raise PackageConfigError(f"disallowed ignition_binary executable: {cfg.ignition_binary!r}")

    serve_img = _req_str(cfg.serve_image, name="serve_image")
    if serve_img.startswith("-"):
        raise PackageConfigError(f"serve_image must be an image reference, got {serve_img!r}")

    if cfg.adapter_id is not None:
        aid = _req_str(cfg.adapter_id, name="adapter_id")
        if not _SLUG_RE.fullmatch(aid):
            raise PackageConfigError(f"invalid adapter_id: {aid!r}")

    for arg in cfg.export_args:
        arg_str = _req_str(arg, name="export_args[]")
        if "localhost" in arg_str.lower():
            raise PackageConfigError(f"export_args must use 127.0.0.1 instead of localhost ({arg_str!r})")
        if os.path.basename(arg_str).lower() in _DISALLOWED_BINARIES:
            raise PackageConfigError(f"export_args cannot invoke raw docker/shell binaries ({arg_str!r})")
        if arg_str == "--model" or arg_str.startswith("--model="):
            raise PackageConfigError(
                "export_args cannot pass '--model'; Ignition export takes the merged model directory as a positional argument"
            )
        if arg_str == "--output" or arg_str.startswith("--output="):
            raise PackageConfigError(
                "export_args cannot override '--output'; set export_output_path in the packaging config instead"
            )

    if cfg.export_format == "flare_nvfp4_csf":
        if not cfg.export_output_path or not cfg.export_output_path.endswith(".safetensors"):
            raise PackageConfigError(
                "export_output_path must end with '.safetensors' for flare_nvfp4_csf exports"
            )

    _strict_int(cfg.serve_port, name="serve_port", min_val=1024, max_val=65535)
    _strict_int(cfg.context_tokens, name="context_tokens", min_val=512, max_val=2097152)
    _strict_int(cfg.gpu_vram_gb, name="gpu_vram_gb", min_val=1, max_val=4096)
    _strict_int(cfg.merge_timeout_seconds, name="merge_timeout_seconds", min_val=1, max_val=86400)
    _strict_int(cfg.export_timeout_seconds, name="export_timeout_seconds", min_val=1, max_val=86400)
    _strict_int(cfg.preflight_timeout_seconds, name="preflight_timeout_seconds", min_val=1, max_val=3600)
    _strict_int(
        cfg.preflight_reasoning_headroom_tokens,
        name="preflight_reasoning_headroom_tokens",
        min_val=0,
        max_val=65280,
    )
    _strict_bool(cfg.overwrite_candidate_recipe, name="overwrite_candidate_recipe")
    _strict_bool(cfg.run_preflight, name="run_preflight")
    _validate_preflight_checks_csv(cfg.preflight_checks)

    if cfg.preflight_base_url is not None:
        _validate_local_endpoint_url(cfg.preflight_base_url, name="preflight_base_url")
    if cfg.run_preflight and not cfg.preflight_base_url:
        raise PackageConfigError("run_preflight=true requires preflight_base_url on 127.0.0.1")

    _check_candidate_recipe_target(
        Path(os.path.abspath(os.path.expanduser(cfg.candidate_recipe_path))),
        overwrite=cfg.overwrite_candidate_recipe,
    )


def _same_path_or_string(a: str, b: str) -> bool:
    if a == b:
        return True
    try:
        return os.path.abspath(os.path.expanduser(a)) == os.path.abspath(os.path.expanduser(b))
    except OSError:
        return False


def load_package_config(
    config_path: str | Path,
    *,
    output_dir_override: str | None = None,
    adapter_id_override: str | None = None,
    registry_path_override: str | None = None,
    candidate_recipe_override: str | None = None,
    export_format_override: str | None = None,
    maintenance_config_override: str | None = None,
    run_preflight_override: bool | None = None,
    overwrite_candidate_override: bool | None = None,
) -> PackageConfig:
    """Load, resolve, verify adapter lineage when configured, and validate a package TOML config."""
    try:
        raw_cfg = os.fspath(config_path)
        _reject_localhost_or_url(raw_cfg, name="config")
    except (TypeError, ValueError) as exc:
        raise PackageConfigError(str(exc)) from exc
    resolved_cfg = Path(os.path.abspath(os.path.expanduser(raw_cfg)))
    if not resolved_cfg.is_file():
        raise PackageConfigError(f"package config not found: {resolved_cfg}")
    try:
        raw = tomllib.loads(resolved_cfg.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise PackageConfigError(f"cannot parse package config {resolved_cfg}: {exc}") from exc
    if not isinstance(raw, dict):
        raise PackageConfigError("package config must decode to a TOML table")
    if "package" in raw:
        sibling = sorted(k for k in raw if k != "package")
        if sibling:
            raise PackageConfigError(
                f"package config with [package] cannot have extra top-level keys: {', '.join(sibling)}"
            )
        if not isinstance(raw["package"], Mapping):
            raise PackageConfigError("[package] must be a TOML table")
        raw = dict(raw["package"])

    forbidden = sorted(set(raw) & _FORBIDDEN_CONFIG_KEYS)
    if forbidden:
        raise PackageConfigError(f"forbidden package config key(s): {', '.join(forbidden)}")
    unknown = sorted(set(raw) - _KNOWN_CONFIG_KEYS)
    if unknown:
        raise PackageConfigError(f"unknown package config key(s): {', '.join(unknown)}")

    base_dir = resolved_cfg.parent
    package_id = _req_str(raw.get("package_id", resolved_cfg.stem), name="package_id")

    if output_dir_override is not None:
        output_dir = _resolve_local_path(output_dir_override, None, name="output_dir")
    else:
        output_dir = _resolve_local_path(raw.get("output_dir"), base_dir, name="output_dir")

    if registry_path_override is not None:
        registry_path: str | None = _resolve_local_path(registry_path_override, None, name="registry_path")
    elif raw.get("registry_path") is not None:
        registry_path = _resolve_local_path(raw["registry_path"], base_dir, name="registry_path")
    else:
        registry_path = None

    raw_aid = adapter_id_override if adapter_id_override is not None else raw.get("adapter_id")
    adapter_id = _req_str(raw_aid, name="adapter_id") if raw_aid is not None else None

    base_model_path = (
        _resolve_local_path(raw["base_model_path"], base_dir, name="base_model_path")
        if raw.get("base_model_path") is not None
        else None
    )
    adapter_dir = (
        _resolve_local_path(raw["adapter_dir"], base_dir, name="adapter_dir")
        if raw.get("adapter_dir") is not None
        else None
    )
    base_model_revision = (
        _req_str(raw["base_model_revision"], name="base_model_revision")
        if raw.get("base_model_revision") is not None
        else None
    )

    if adapter_id is not None:
        try:
            insp = inspect_adapter(adapter_id, registry_path=registry_path, verify_integrity=True)
        except AdapterRegistryIOError:
            raise
        except AdapterRegistryError as exc:
            raise PackageConfigError(f"adapter registry lookup failed for {adapter_id!r}: {exc}") from exc
        if not insp.get("integrity_ok"):
            raise PackageConfigError(
                f"registered adapter {adapter_id!r} failed SHA-256 integrity check: "
                f"{insp.get('integrity', {}).get('error')}"
            )
        entry = insp["adapter"]
        if entry.get("lifecycle_state") == "retired":
            raise PackageConfigError(f"cannot package retired adapter {adapter_id!r}")
        reg_adapter_dir = os.path.abspath(str(entry["adapter_dir"]))
        if adapter_dir is not None and os.path.abspath(adapter_dir) != reg_adapter_dir:
            raise PackageConfigError(
                f"adapter_dir ({adapter_dir}) disagrees with registered adapter {adapter_id!r} ({reg_adapter_dir})"
            )
        adapter_dir = adapter_dir or reg_adapter_dir
        reg_base = str(entry.get("base_model") or "")
        if reg_base:
            if base_model_path is not None and not _same_path_or_string(base_model_path, reg_base):
                raise PackageConfigError(
                    f"base_model_path ({base_model_path}) disagrees with registered adapter {adapter_id!r} ({reg_base})"
                )
            base_model_path = base_model_path or reg_base
        reg_rev = entry.get("base_model_revision")
        if isinstance(reg_rev, str) and reg_rev.strip():
            if base_model_revision is not None and base_model_revision != reg_rev.strip():
                raise PackageConfigError(
                    f"base_model_revision ({base_model_revision!r}) disagrees with registered adapter {adapter_id!r} ({reg_rev!r})"
                )
            base_model_revision = base_model_revision or reg_rev.strip()

    if not base_model_path or not adapter_dir:
        raise PackageConfigError(
            "base_model_path and adapter_dir are required (directly or via adapter_id registry lookup)"
        )

    trainer_python = _resolve_executable(raw.get("trainer_python"), base_dir, name="trainer_python")
    ignition_binary = _resolve_executable(
        raw.get("ignition_binary", "ignition"), base_dir, name="ignition_binary"
    )

    candidate_recipe_name = _req_str(
        raw.get("candidate_recipe_name", package_id), name="candidate_recipe_name"
    )
    if candidate_recipe_override is not None:
        candidate_recipe_path = _resolve_local_path(
            candidate_recipe_override, None, name="candidate_recipe_path"
        )
    elif raw.get("candidate_recipe_path") is not None:
        candidate_recipe_path = _resolve_local_path(
            raw["candidate_recipe_path"], base_dir, name="candidate_recipe_path"
        )
    else:
        candidate_recipe_path = str(Path(output_dir) / "candidate-recipe.toml")

    export_format = (
        _req_str(export_format_override, name="export_format")
        if export_format_override is not None
        else _req_str(raw.get("export_format", "flare_nvfp4_csf"), name="export_format")
    )

    raw_export_args = raw.get("export_args") or []
    if not isinstance(raw_export_args, list):
        raise PackageConfigError("export_args must be a list of strings")
    export_args = tuple(_req_str(a, name="export_args[]") for a in raw_export_args)

    if export_format == "flare_nvfp4_csf":
        if raw.get("export_output_path") is not None:
            resolved_exp = _resolve_local_path(raw["export_output_path"], base_dir, name="export_output_path")
        else:
            resolved_exp = str(Path(output_dir) / "export" / f"{candidate_recipe_name}.safetensors")
        if not resolved_exp.endswith(".safetensors"):
            resolved_exp = resolved_exp + ".safetensors"
        export_output_path: str | None = resolved_exp
    else:
        export_output_path = (
            _resolve_local_path(raw["export_output_path"], base_dir, name="export_output_path")
            if raw.get("export_output_path") is not None
            else None
        )

    if maintenance_config_override is not None:
        maintenance_config_path: str | None = _resolve_local_path(
            maintenance_config_override, None, name="maintenance_config_path"
        )
    elif raw.get("maintenance_config_path") is not None:
        maintenance_config_path = _resolve_local_path(
            raw["maintenance_config_path"], base_dir, name="maintenance_config_path"
        )
    else:
        maintenance_config_path = None

    preflight_base_url = (
        _validate_local_endpoint_url(raw["preflight_base_url"], name="preflight_base_url")
        if raw.get("preflight_base_url") is not None
        else None
    )
    preflight_model = (
        _req_str(raw["preflight_model"], name="preflight_model")
        if raw.get("preflight_model") is not None
        else None
    )
    served_model_name = (
        _req_str(raw["served_model_name"], name="served_model_name")
        if raw.get("served_model_name") is not None
        else candidate_recipe_name
    )

    overwrite_cand = (
        _strict_bool(overwrite_candidate_override, name="overwrite_candidate_recipe")
        if overwrite_candidate_override is not None
        else _strict_bool(raw.get("overwrite_candidate_recipe", False), name="overwrite_candidate_recipe")
    )
    run_pf = (
        _strict_bool(run_preflight_override, name="run_preflight")
        if run_preflight_override is not None
        else _strict_bool(raw.get("run_preflight", False), name="run_preflight")
    )

    cfg = PackageConfig(
        package_id=package_id,
        output_dir=output_dir,
        trainer_python=trainer_python,
        base_model_path=base_model_path,
        adapter_dir=adapter_dir,
        candidate_recipe_name=candidate_recipe_name,
        candidate_recipe_path=candidate_recipe_path,
        export_format=export_format,
        base_model_revision=base_model_revision,
        adapter_id=adapter_id,
        registry_path=registry_path,
        ignition_binary=ignition_binary,
        export_args=export_args,
        export_output_path=export_output_path,
        overwrite_candidate_recipe=overwrite_cand,
        serve_engine=_req_str(raw.get("serve_engine", "flare"), name="serve_engine"),
        serve_image=_req_str(
            raw.get("serve_image", "local-inference-lab/flare-runtime:candidate"),
            name="serve_image",
        ),
        serve_port=_strict_int(raw.get("serve_port", 39365), name="serve_port", min_val=1024, max_val=65535),
        served_model_name=served_model_name,
        family=_req_str(raw.get("family", "qwen4"), name="family"),
        context_tokens=_strict_int(
            raw.get("context_tokens", 131072), name="context_tokens", min_val=512, max_val=2097152
        ),
        gpu_name=_req_str(raw.get("gpu_name", "NVIDIA RTX PRO 6000 Blackwell"), name="gpu_name"),
        gpu_arch=_req_str(raw.get("gpu_arch", "sm_120"), name="gpu_arch"),
        gpu_vram_gb=_strict_int(raw.get("gpu_vram_gb", 96), name="gpu_vram_gb", min_val=1, max_val=4096),
        run_preflight=run_pf,
        preflight_base_url=preflight_base_url,
        preflight_model=preflight_model,
        preflight_checks=_validate_preflight_checks_csv(raw.get("preflight_checks", "smoke")),
        preflight_reasoning_headroom_tokens=_strict_int(
            raw.get("preflight_reasoning_headroom_tokens", 0),
            name="preflight_reasoning_headroom_tokens",
            min_val=0,
            max_val=65280,
        ),
        merge_timeout_seconds=_strict_int(
            raw.get("merge_timeout_seconds", 3600), name="merge_timeout_seconds", min_val=1, max_val=86400
        ),
        export_timeout_seconds=_strict_int(
            raw.get("export_timeout_seconds", 3600), name="export_timeout_seconds", min_val=1, max_val=86400
        ),
        preflight_timeout_seconds=_strict_int(
            raw.get("preflight_timeout_seconds", 120), name="preflight_timeout_seconds", min_val=1, max_val=3600
        ),
        maintenance_config_path=maintenance_config_path,
    )
    validate_package_config(cfg)
    return cfg


def _toml_quote(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _render_candidate_recipe_toml(
    *,
    config: PackageConfig,
    adapter_sha256: str,
    merged_dir: Path,
    merged_sha256: str,
    effective_dtype: str | None,
    exported_path: Path | None,
    exported_sha256: str | None,
) -> str:
    if config.export_format == "flare_nvfp4_csf":
        quant = "nvfp4"
    elif effective_dtype == "torch.float32":
        quant = "fp32"
    else:
        quant = "bf16"
    served_name = config.served_model_name or config.candidate_recipe_name
    artifact_ref = str(exported_path) if exported_path is not None else str(merged_dir)
    lines = [
        "# Generated by `anvil-serving forge package` — candidate artifact ONLY (not promoted).",
        'schema = "anvil-serving.serve-recipes/v1"',
        "",
        "[[recipe]]",
        f"model = {_toml_quote(config.candidate_recipe_name)}",
        'status = "candidate"',
        f"source = {_toml_quote(f'anvil-forge package ({config.package_id}); human gate required before promotion')}",
        f"family = {_toml_quote(config.family)}",
        "",
        "[recipe.hardware]",
        f"gpu = {_toml_quote(config.gpu_name)}",
        f"arch = {_toml_quote(config.gpu_arch)}",
        'gpu_uuid = "GPU-REPLACE-WITH-HOST-DISCOVERED-UUID"',
        f"vram_total_gb = {config.gpu_vram_gb}",
        "",
        "[recipe.serve]",
        f"engine = {_toml_quote(config.serve_engine)}",
        f"image = {_toml_quote(config.serve_image)}",
        f"quantization = {_toml_quote(quant)}",
        f"context_tokens = {config.context_tokens}",
        f"port = {config.serve_port}",
        f"managed_serve = {_toml_quote(f'candidate-{config.candidate_recipe_name}')}",
        f"served_model_name = {_toml_quote(served_name)}",
        "flags = [",
        '  "--host 127.0.0.1",',
        f"  {_toml_quote(f'--port {config.serve_port}')},",
        f"  {_toml_quote(f'--served-model-name {served_name}')},",
        "]",
        "",
        "[recipe.lineage]",
        f"package_id = {_toml_quote(config.package_id)}",
        f"artifact_path = {_toml_quote(artifact_ref)}",
        f"base_model_path = {_toml_quote(config.base_model_path)}",
        f"adapter_dir = {_toml_quote(config.adapter_dir)}",
        f"adapter_sha256 = {_toml_quote(adapter_sha256)}",
        f"merged_dir = {_toml_quote(str(merged_dir))}",
        f"merged_sha256 = {_toml_quote(merged_sha256)}",
    ]
    if config.adapter_id is not None:
        lines.append(f"adapter_id = {_toml_quote(config.adapter_id)}")
    if config.base_model_revision is not None:
        lines.append(f"base_model_revision = {_toml_quote(config.base_model_revision)}")
    if exported_path is not None and exported_sha256 is not None:
        lines.append(f"exported_path = {_toml_quote(str(exported_path))}")
        lines.append(f"exported_sha256 = {_toml_quote(exported_sha256)}")
    lines.append("")
    return "\n".join(lines)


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
        check=False,
    )


def _build_export_args(config: PackageConfig, *, merged_dir: Path, export_out: Path) -> list[str]:
    """Build real Ignition ``export`` positional + option CLI arguments."""
    return [
        config.ignition_binary,
        "export",
        str(merged_dir),
        "--output",
        str(export_out),
        *config.export_args,
    ]


def _remove_stale_path(target: Path) -> None:
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)


def _tail(text: str | None, limit: int = 800) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return "...(truncated)\n" + cleaned[-limit:]


def run_packaging(
    config: PackageConfig,
    *,
    dry_run: bool = False,
    _run_cmd: Callable[..., Any] | None = None,
    _maintenance_runner: Callable[..., dict[str, Any]] | None = None,
    _monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Execute offline LoRA merge, FLARE export, candidate recipe emission, and optional preflight."""
    t0 = _monotonic()
    started_at = _utc_now_iso()
    validate_package_config(config)

    try:
        adapter_digests, adapter_sha256 = compute_adapter_digests(config.adapter_dir)
    except AdapterRegistryIOError:
        raise
    except AdapterRegistryError as exc:
        raise PackageConfigError(f"adapter verification failed: {exc}") from exc

    maint_spec = (
        load_maintenance_config(config.maintenance_config_path)
        if config.maintenance_config_path is not None
        else None
    )

    out_dir = Path(config.output_dir)
    merged_dir = out_dir / "merged_bf16"
    metrics_path = out_dir / "merge-metrics.json"
    worker_spec_path = out_dir / "merge-worker-spec.json"
    receipt_path = out_dir / "package-receipt.json"
    candidate_recipe_path = Path(config.candidate_recipe_path)
    export_out_path = Path(config.export_output_path) if config.export_output_path else None
    run_id = uuid.uuid4().hex

    merge_args_preview = [config.trainer_python, str(_MERGE_WORKER_SCRIPT), "--spec", str(worker_spec_path)]
    export_args_preview = (
        _build_export_args(config, merged_dir=merged_dir, export_out=export_out_path)
        if config.export_format == "flare_nvfp4_csf" and export_out_path is not None
        else []
    )
    preflight_args_preview = (
        [
            sys.executable,
            "-m",
            "anvil_serving.cli",
            "eval",
            "preflight",
            "--base-url",
            str(config.preflight_base_url),
            "--model",
            str(config.preflight_model or config.served_model_name or config.candidate_recipe_name),
            "--checks",
            config.preflight_checks,
            "--timeout",
            str(config.preflight_timeout_seconds),
            *(
                [
                    "--reasoning-headroom-tokens",
                    str(config.preflight_reasoning_headroom_tokens),
                ]
                if config.preflight_reasoning_headroom_tokens > 0
                else []
            ),
            "--confirm",
            "--json",
        ]
        if config.run_preflight
        else []
    )

    if dry_run:
        return {
            "schema_version": PACKAGE_RECEIPT_SCHEMA,
            "run_id": run_id,
            "package_id": config.package_id,
            "ok": True,
            "status": "dry_run",
            "dry_run": True,
            "promotion_applied": False,
            "started_at_utc": started_at,
            "elapsed_ms": int((_monotonic() - t0) * 1000),
            "config": config.as_dict(),
            "adapter_sha256": adapter_sha256,
            "adapter_artifact_count": len(adapter_digests),
            "merge_args": merge_args_preview,
            "export_args": export_args_preview,
            "preflight_args": preflight_args_preview,
            "candidate_recipe_path": str(candidate_recipe_path),
            "receipt_path": str(receipt_path),
            "receipt_written": False,
        }

    out_dir.mkdir(parents=True, exist_ok=True)
    _remove_stale_path(metrics_path)
    _remove_stale_path(merged_dir)
    if export_out_path is not None:
        _remove_stale_path(export_out_path)

    _atomic_write_json(
        worker_spec_path,
        {
            "run_id": run_id,
            "base_model_path": config.base_model_path,
            "base_model_revision": config.base_model_revision,
            "adapter_dir": config.adapter_dir,
            "merged_output_dir": str(merged_dir),
            "metrics_path": str(metrics_path),
        },
    )

    run_fn = _run_cmd or _default_run_cmd
    stage_results: dict[str, Any] = {
        "merge": {"ok": False},
        "export": {"skipped": config.export_format != "flare_nvfp4_csf", "ok": config.export_format != "flare_nvfp4_csf"},
        "preflight": {"skipped": not config.run_preflight, "ok": not config.run_preflight},
        "candidate_recipe": {"ok": False},
    }
    merged_digests: dict[str, str] = {}
    merged_sha256 = ""
    merge_metrics: dict[str, Any] | None = None
    exported_sha256: str | None = None
    exec_error: str | None = None
    maint_result: dict[str, Any] | None = None

    def _run_subprocess_step(args: list[str], *, timeout_s: int, label: str) -> tuple[bool, dict[str, Any]]:
        try:
            proc = run_fn(args, timeout=timeout_s)
            rc = getattr(proc, "returncode", 1)
            return rc == 0, {
                "ok": rc == 0,
                "returncode": rc,
                "timed_out": False,
                "stdout_tail": _tail(getattr(proc, "stdout", "")),
                "stderr_tail": _tail(getattr(proc, "stderr", "")),
            }
        except subprocess.TimeoutExpired as exc:
            return False, {
                "ok": False,
                "returncode": None,
                "timed_out": True,
                "error": f"{label} timed out after {timeout_s}s",
                "stderr_tail": _tail(
                    exc.stderr.decode("utf-8", errors="replace")
                    if isinstance(exc.stderr, bytes)
                    else exc.stderr
                ),
            }
        except OSError as exc:
            return False, {
                "ok": False,
                "returncode": None,
                "timed_out": False,
                "error": f"{label} OS error: {exc}",
            }

    def _gpu_stages() -> dict[str, Any]:
        nonlocal merged_digests, merged_sha256, merge_metrics, exported_sha256, exec_error
        m_ok, m_det = _run_subprocess_step(
            merge_args_preview, timeout_s=config.merge_timeout_seconds, label="merge_worker"
        )
        stage_results["merge"] = m_det
        if not m_ok:
            exec_error = m_det.get("error") or f"merge_worker exited with code {m_det.get('returncode')}"
            return {"ok": False, "returncode": m_det.get("returncode"), "error": exec_error}

        if not metrics_path.is_file():
            exec_error = "merge_worker exited 0 without writing merge-metrics.json"
            stage_results["merge"]["ok"] = False
            stage_results["merge"]["error"] = exec_error
            return {"ok": False, "returncode": 1, "error": exec_error}
        try:
            loaded_metrics = _loads_json_strict(
                metrics_path.read_text(encoding="utf-8"), context=str(metrics_path)
            )
        except (OSError, PackageConfigError) as exc:
            exec_error = str(exc)
            stage_results["merge"]["ok"] = False
            stage_results["merge"]["error"] = exec_error
            return {"ok": False, "returncode": 1, "error": exec_error}
        if (
            not isinstance(loaded_metrics, dict)
            or loaded_metrics.get("run_id") != run_id
            or loaded_metrics.get("ok") is not True
        ):
            exec_error = "merge-metrics.json run_id mismatch, ok!=true, or invalid object"
            stage_results["merge"]["ok"] = False
            stage_results["merge"]["error"] = exec_error
            return {"ok": False, "returncode": 1, "error": exec_error}
        merge_metrics = loaded_metrics

        merged_digests, merged_sha256 = _canonical_dir_digests(merged_dir)
        if not merged_digests:
            exec_error = "merge_worker exited 0 without producing merged model files"
            stage_results["merge"]["ok"] = False
            stage_results["merge"]["error"] = exec_error
            return {"ok": False, "returncode": 1, "error": exec_error}

        if config.export_format == "flare_nvfp4_csf":
            assert export_out_path is not None
            export_out_path.parent.mkdir(parents=True, exist_ok=True)
            e_ok, e_det = _run_subprocess_step(
                export_args_preview, timeout_s=config.export_timeout_seconds, label="ignition_export"
            )
            stage_results["export"] = {"skipped": False, **e_det}
            if not e_ok:
                exec_error = e_det.get("error") or f"ignition export exited with code {e_det.get('returncode')}"
                return {"ok": False, "returncode": e_det.get("returncode"), "error": exec_error}
            if export_out_path.is_file():
                exported_sha256 = _sha256_file(export_out_path)
            elif export_out_path.is_dir():
                exp_digests, exported_sha256 = _canonical_dir_digests(export_out_path)
                if not exp_digests:
                    exported_sha256 = None
            if not exported_sha256:
                exec_error = f"ignition export completed without producing {export_out_path}"
                stage_results["export"]["ok"] = False
                stage_results["export"]["error"] = exec_error
                return {"ok": False, "returncode": 1, "error": exec_error}
            stage_results["export"]["exported_sha256"] = exported_sha256

        return {"ok": True, "returncode": 0}

    if maint_spec is not None:
        runner_fn = _maintenance_runner or run_maintenance_window
        maint_result = runner_fn(maint_spec, dry_run=False, workload_fn=_gpu_stages)
        if not maint_result.get("ok") and exec_error is None:
            w_res = maint_result.get("workload_result") or {}
            exec_error = w_res.get("error") or f"maintenance status={maint_result.get('status')}"
    else:
        _gpu_stages()

    if exec_error is None and config.run_preflight:
        p_ok, p_det = _run_subprocess_step(
            preflight_args_preview,
            timeout_s=config.preflight_timeout_seconds,
            label="eval_preflight",
        )
        stage_results["preflight"] = {"skipped": False, **p_det}
        if not p_ok:
            exec_error = p_det.get("error") or f"eval preflight exited with code {p_det.get('returncode')}"

    if exec_error is None:
        _check_candidate_recipe_target(
            candidate_recipe_path, overwrite=config.overwrite_candidate_recipe
        )
        recipe_text = _render_candidate_recipe_toml(
            config=config,
            adapter_sha256=adapter_sha256,
            merged_dir=merged_dir,
            merged_sha256=merged_sha256,
            effective_dtype=(
                str(merge_metrics.get("effective_dtype"))
                if isinstance(merge_metrics, Mapping) and merge_metrics.get("effective_dtype")
                else None
            ),
            exported_path=export_out_path if config.export_format == "flare_nvfp4_csf" else None,
            exported_sha256=exported_sha256,
        )
        _atomic_write_text(candidate_recipe_path, recipe_text)
        stage_results["candidate_recipe"] = {
            "ok": True,
            "path": str(candidate_recipe_path),
            "sha256": _sha256_file(candidate_recipe_path),
        }

    overall_ok = (
        exec_error is None
        and (maint_result is None or bool(maint_result.get("restoration_ok", True)))
    )
    receipt: dict[str, Any] = {
        "schema_version": PACKAGE_RECEIPT_SCHEMA,
        "run_id": run_id,
        "package_id": config.package_id,
        "ok": overall_ok,
        "status": "completed" if overall_ok else "failed",
        "dry_run": False,
        "promotion_applied": False,
        "error": exec_error,
        "started_at_utc": started_at,
        "completed_at_utc": _utc_now_iso(),
        "elapsed_ms": int((_monotonic() - t0) * 1000),
        "config": config.as_dict(),
        "adapter_sha256": adapter_sha256,
        "merged_dir": str(merged_dir),
        "merged_sha256": merged_sha256 or None,
        "merged_artifact_count": len(merged_digests),
        "merge_metrics": merge_metrics,
        "exported_path": str(export_out_path) if config.export_format == "flare_nvfp4_csf" and export_out_path else None,
        "exported_sha256": exported_sha256,
        "candidate_recipe_path": str(candidate_recipe_path) if stage_results["candidate_recipe"].get("ok") else None,
        "stages": stage_results,
        "maintenance_result": maint_result,
        "merge_args": merge_args_preview,
        "export_args": export_args_preview,
        "preflight_args": preflight_args_preview,
        "receipt_path": str(receipt_path),
        "receipt_written": True,
    }
    _atomic_write_json(receipt_path, receipt)
    return receipt

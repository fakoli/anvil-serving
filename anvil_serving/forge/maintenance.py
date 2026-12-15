"""Managed GPU maintenance-window wrapper for Anvil Forge training and A/B evals.

The wrapper enforces product lifecycle hygiene:
1. Captures pre/post VRAM (`nvidia-smi`), host RAM (`/proc/meminfo`), and
   running recipe containers (`models recipes running --json`).
2. Unloads declared promoted recipes via `anvil-serving models recipes unload`
   (never raw `docker stop/rm`).
3. Executes one bounded workload inside `try / finally`.
4. Guarantees reverse-order restoration via `anvil-serving models recipes load`
   plus `models recipes status` health verification and optional
   `anvil-serving eval preflight` gating before releasing the window.
5. Writes an atomic JSON receipt recording every step and snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse

MAINTENANCE_RECEIPT_SCHEMA = "anvil.forge.maintenance-receipt/v1"

_RAW_DOCKER_CONFIG_KEYS = frozenset(
    {
        "raw_docker",
        "docker_command",
        "docker_stop",
        "docker_rm",
        "docker_run",
        "skip_managed_recipes",
        "skip_restore",
        "unload_command",
        "load_command",
    }
)
_RAW_CONTAINER_BINS = frozenset({"docker", "docker.exe", "docker-compose", "podman"})
_RAW_CONTAINER_LIFECYCLE_VERBS = frozenset(
    {"stop", "rm", "kill", "restart", "start", "pause", "unpause", "down", "up", "run"}
)
_ALLOWED_TOP_KEYS = frozenset(
    {
        "targets",
        "workload",
        "workload_cwd",
        "workload_timeout_seconds",
        "health_timeout_seconds",
        "health_poll_seconds",
        "preflight_timeout_seconds",
        "operation_timeout_seconds",
        "receipt_path",
    }
)
_ALLOWED_TARGET_KEYS = frozenset(
    {
        "model",
        "container",
        "registry",
        "gpu_device",
        "preflight_base_url",
        "preflight_model",
        "preflight_checks",
        "preflight_reasoning_headroom_tokens",
        "verify_preflight",
    }
)
_VALID_PREFLIGHT_CHECKS = frozenset(
    {
        "smoke",
        "json",
        "needle",
        "tools",
        "long-tools",
        "streaming-tools",
        "tool-result",
        "responses",
        "image",
        "ocr",
        "video",
    }
)


class MaintenanceConfigError(ValueError):
    """Raised when a maintenance-window configuration or target spec is invalid."""


class MaintenanceError(RuntimeError):
    """Raised when an execution precondition or invocation fails unexpectedly."""


@dataclass(frozen=True)
class ManagedRecipeTarget:
    """One promoted serve recipe managed across the maintenance window."""

    model: str
    container: str | None = None
    registry: str | None = None
    gpu_device: str | None = None
    preflight_base_url: str | None = None
    preflight_model: str | None = None
    preflight_checks: str = "smoke"
    preflight_reasoning_headroom_tokens: int = 0
    verify_preflight: bool = True

    def identity_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "container": self.container,
            "registry": self.registry,
            "gpu_device": self.gpu_device,
            "preflight_base_url": self.preflight_base_url,
            "preflight_model": self.preflight_model,
            "preflight_checks": self.preflight_checks,
            "preflight_reasoning_headroom_tokens": self.preflight_reasoning_headroom_tokens,
            "verify_preflight": self.verify_preflight,
        }


@dataclass(frozen=True)
class MaintenanceSpec:
    """Complete declarative specification for a bounded maintenance window."""

    targets: tuple[ManagedRecipeTarget, ...] = ()
    workload_args: tuple[str, ...] = ()
    workload_cwd: str | None = None
    workload_timeout_seconds: int = 7200
    health_timeout_seconds: int = 300
    health_poll_seconds: float = 2.0
    preflight_timeout_seconds: int = 120
    operation_timeout_seconds: int | None = None
    receipt_path: str | None = None
    extra_notes: dict[str, Any] = field(default_factory=dict)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _strict_int(value: Any, *, name: str, min_val: int = 1, max_val: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MaintenanceConfigError(f"{name} must be an integer, got {type(value).__name__}")
    if value < min_val:
        raise MaintenanceConfigError(f"{name} must be >= {min_val}, got {value}")
    if max_val is not None and value > max_val:
        raise MaintenanceConfigError(f"{name} must be <= {max_val}, got {value}")
    return value


def _strict_positive_number(value: Any, *, name: str, min_val: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MaintenanceConfigError(f"{name} must be numeric, got {type(value).__name__}")
    out = float(value)
    if not math.isfinite(out) or out <= min_val:
        raise MaintenanceConfigError(f"{name} must be a finite number > {min_val}, got {value}")
    return out


def _optional_non_empty_str(value: Any, *, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise MaintenanceConfigError(f"{name} must be a string")
    cleaned = value.strip()
    return cleaned or None


def _reject_forbidden_keys(mapping: Mapping[str, Any], *, where: str) -> None:
    bad = sorted(k for k in mapping if k in _RAW_DOCKER_CONFIG_KEYS)
    if bad:
        raise MaintenanceConfigError(
            f"{where}: raw Docker or skip-restore shortcuts are prohibited ({', '.join(bad)}); "
            "use managed recipe targets instead"
        )


def _reject_localhost_url(url: str, *, name: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise MaintenanceConfigError(f"{name} must be an http(s) URL, got {url!r}")
    host = (parsed.hostname or "").strip().lower()
    if host == "localhost":
        raise MaintenanceConfigError(
            f"{name} must use '127.0.0.1' rather than 'localhost' ({url!r})"
        )


def _reject_raw_docker_workload(args: Sequence[str]) -> None:
    if not args:
        return
    exe = os.path.basename(args[0]).strip().lower()
    if exe in _RAW_CONTAINER_BINS:
        for token in args[1:]:
            cleaned = token.strip().lower()
            if not cleaned or cleaned.startswith("-"):
                continue
            if cleaned in _RAW_CONTAINER_LIFECYCLE_VERBS:
                raise MaintenanceConfigError(
                    f"workload cannot execute raw container lifecycle shortcut {exe!r} {cleaned!r}; "
                    "declare promoted recipes under targets instead"
                )


def _normalize_preflight_checks(raw: Any, *, name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise MaintenanceConfigError(f"{name} must be a non-empty comma-separated check list")
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise MaintenanceConfigError(f"{name} must include at least one preflight check")
    unknown = sorted(set(parts) - _VALID_PREFLIGHT_CHECKS)
    if unknown:
        raise MaintenanceConfigError(
            f"{name} contains unsupported preflight checks: {', '.join(unknown)}"
        )
    return ",".join(parts)


def validate_maintenance_spec(spec: MaintenanceSpec) -> None:
    """Validate target invariants, managed-recipe bounds, and numeric limits."""
    seen: set[tuple[str, str | None]] = set()
    for idx, target in enumerate(spec.targets):
        if not isinstance(target.model, str) or not target.model.strip():
            raise MaintenanceConfigError(f"targets[{idx}].model must be a non-empty string")
        key = (target.model.strip(), target.container.strip() if target.container else None)
        if key in seen:
            raise MaintenanceConfigError(
                f"duplicate target entry for model={key[0]!r}, container={key[1]!r}"
            )
        seen.add(key)

        if target.preflight_base_url is not None:
            _reject_localhost_url(
                target.preflight_base_url,
                name=f"targets[{idx}].preflight_base_url",
            )
        if (target.preflight_base_url is None) != (target.preflight_model is None):
            raise MaintenanceConfigError(
                f"targets[{idx}]: preflight_base_url and preflight_model must both be set together"
            )
        if target.verify_preflight:
            _normalize_preflight_checks(
                target.preflight_checks,
                name=f"targets[{idx}].preflight_checks",
            )
        _strict_int(
            target.preflight_reasoning_headroom_tokens,
            name=f"targets[{idx}].preflight_reasoning_headroom_tokens",
            min_val=0,
            max_val=65280,
        )

    _strict_int(spec.workload_timeout_seconds, name="workload_timeout_seconds", min_val=1, max_val=86400)
    _strict_int(spec.health_timeout_seconds, name="health_timeout_seconds", min_val=1, max_val=3600)
    _strict_positive_number(spec.health_poll_seconds, name="health_poll_seconds", min_val=0.0)
    if spec.health_poll_seconds > spec.health_timeout_seconds:
        raise MaintenanceConfigError("health_poll_seconds cannot exceed health_timeout_seconds")
    _strict_int(spec.preflight_timeout_seconds, name="preflight_timeout_seconds", min_val=1, max_val=3600)
    if spec.operation_timeout_seconds is not None:
        _strict_int(
            spec.operation_timeout_seconds,
            name="operation_timeout_seconds",
            min_val=1,
            max_val=3600,
        )
    if spec.workload_args:
        _reject_raw_docker_workload(spec.workload_args)
    if spec.receipt_path is not None and not str(spec.receipt_path).strip():
        raise MaintenanceConfigError("receipt_path cannot be empty when provided")


def _resolve_path(raw_path: str, base_dir: Path | None) -> str:
    expanded = os.path.expanduser(raw_path)
    p = Path(expanded)
    if p.is_absolute() or base_dir is None:
        return os.path.abspath(expanded)
    return os.path.abspath(base_dir / p)


def _parse_workload_args(raw: Any, *, name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        try:
            tokens = tuple(shlex.split(raw))
        except ValueError as exc:
            raise MaintenanceConfigError(f"{name} has invalid shell quoting: {exc}") from exc
        if not tokens:
            raise MaintenanceConfigError(f"{name} string cannot be empty")
        return tokens
    if isinstance(raw, (list, tuple)):
        if not raw or not all(isinstance(item, str) and item.strip() for item in raw):
            raise MaintenanceConfigError(f"{name} must be a non-empty list of non-empty strings")
        return tuple(raw)
    raise MaintenanceConfigError(f"{name} must be a command string or list of strings")


def load_maintenance_config(
    config_path: str | Path | None = None,
    *,
    targets_override: Sequence[ManagedRecipeTarget] | None = None,
    workload_override: Sequence[str] | str | None = None,
    workload_cwd: str | None = None,
    workload_timeout_seconds: int | None = None,
    health_timeout_seconds: int | None = None,
    preflight_timeout_seconds: int | None = None,
    receipt_path: str | None = None,
) -> MaintenanceSpec:
    """Load, validate, and merge an optional TOML maintenance spec with CLI overrides."""
    raw: dict[str, Any] = {}
    base_dir: Path | None = None

    if config_path is not None:
        resolved_cfg = Path(os.path.abspath(os.path.expanduser(str(config_path))))
        if not resolved_cfg.is_file():
            raise MaintenanceConfigError(f"maintenance config not found: {resolved_cfg}")
        try:
            parsed = tomllib.loads(resolved_cfg.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise MaintenanceConfigError(f"failed reading maintenance config {resolved_cfg}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise MaintenanceConfigError("maintenance config must decode to a TOML table")
        raw = parsed
        base_dir = resolved_cfg.parent

    _reject_forbidden_keys(raw, where="config")
    unknown_top = sorted(k for k in raw if k not in _ALLOWED_TOP_KEYS)
    if unknown_top:
        raise MaintenanceConfigError(f"unsupported maintenance config keys: {', '.join(unknown_top)}")

    targets: list[ManagedRecipeTarget] = []
    if targets_override is not None:
        targets.extend(targets_override)
    elif "targets" in raw:
        raw_targets = raw["targets"]
        if not isinstance(raw_targets, list):
            raise MaintenanceConfigError("config 'targets' must be an array of tables ([[targets]])")
        for idx, entry in enumerate(raw_targets):
            if not isinstance(entry, Mapping):
                raise MaintenanceConfigError(f"targets[{idx}] must be a TOML table")
            _reject_forbidden_keys(entry, where=f"targets[{idx}]")
            unknown_t = sorted(k for k in entry if k not in _ALLOWED_TARGET_KEYS)
            if unknown_t:
                raise MaintenanceConfigError(
                    f"targets[{idx}] has unsupported keys: {', '.join(unknown_t)}"
                )
            model = _optional_non_empty_str(entry.get("model"), name=f"targets[{idx}].model")
            if not model:
                raise MaintenanceConfigError(f"targets[{idx}].model is required")
            registry = _optional_non_empty_str(
                entry.get("registry"), name=f"targets[{idx}].registry"
            )
            if registry is not None:
                registry = _resolve_path(registry, base_dir)
            verify_pf = entry.get("verify_preflight", True)
            if not isinstance(verify_pf, bool):
                raise MaintenanceConfigError(f"targets[{idx}].verify_preflight must be a boolean")
            pf_checks = entry.get("preflight_checks", "smoke")
            targets.append(
                ManagedRecipeTarget(
                    model=model,
                    container=_optional_non_empty_str(
                        entry.get("container"), name=f"targets[{idx}].container"
                    ),
                    registry=registry,
                    gpu_device=_optional_non_empty_str(
                        entry.get("gpu_device"), name=f"targets[{idx}].gpu_device"
                    ),
                    preflight_base_url=_optional_non_empty_str(
                        entry.get("preflight_base_url"), name=f"targets[{idx}].preflight_base_url"
                    ),
                    preflight_model=_optional_non_empty_str(
                        entry.get("preflight_model"), name=f"targets[{idx}].preflight_model"
                    ),
                    preflight_checks=_normalize_preflight_checks(
                        pf_checks, name=f"targets[{idx}].preflight_checks"
                    )
                    if verify_pf
                    else str(pf_checks),
                    preflight_reasoning_headroom_tokens=_strict_int(
                        entry.get("preflight_reasoning_headroom_tokens", 0),
                        name=f"targets[{idx}].preflight_reasoning_headroom_tokens",
                        min_val=0,
                        max_val=65280,
                    ),
                    verify_preflight=verify_pf,
                )
            )

    if workload_override is not None:
        w_args = _parse_workload_args(workload_override, name="workload")
    elif "workload" in raw:
        w_args = _parse_workload_args(raw["workload"], name="config.workload")
    else:
        w_args = ()

    resolved_cwd = _optional_non_empty_str(
        workload_cwd if workload_cwd is not None else raw.get("workload_cwd"),
        name="workload_cwd",
    )
    if resolved_cwd is not None:
        resolved_cwd = _resolve_path(resolved_cwd, base_dir if workload_cwd is None else None)

    resolved_receipt = _optional_non_empty_str(
        receipt_path if receipt_path is not None else raw.get("receipt_path"),
        name="receipt_path",
    )
    if resolved_receipt is not None:
        resolved_receipt = _resolve_path(resolved_receipt, base_dir if receipt_path is None else None)

    op_timeout = raw.get("operation_timeout_seconds")
    spec = MaintenanceSpec(
        targets=tuple(targets),
        workload_args=w_args,
        workload_cwd=resolved_cwd,
        workload_timeout_seconds=_strict_int(
            workload_timeout_seconds
            if workload_timeout_seconds is not None
            else raw.get("workload_timeout_seconds", 7200),
            name="workload_timeout_seconds",
            min_val=1,
            max_val=86400,
        ),
        health_timeout_seconds=_strict_int(
            health_timeout_seconds
            if health_timeout_seconds is not None
            else raw.get("health_timeout_seconds", 300),
            name="health_timeout_seconds",
            min_val=1,
            max_val=3600,
        ),
        health_poll_seconds=_strict_positive_number(
            raw.get("health_poll_seconds", 2.0), name="health_poll_seconds", min_val=0.0
        ),
        preflight_timeout_seconds=_strict_int(
            preflight_timeout_seconds
            if preflight_timeout_seconds is not None
            else raw.get("preflight_timeout_seconds", 120),
            name="preflight_timeout_seconds",
            min_val=1,
            max_val=3600,
        ),
        operation_timeout_seconds=(
            _strict_int(op_timeout, name="operation_timeout_seconds", min_val=1, max_val=3600)
            if op_timeout is not None
            else None
        ),
        receipt_path=resolved_receipt,
    )
    validate_maintenance_spec(spec)
    return spec


def _managed_cli_prefix(python_executable: str | None = None) -> list[str]:
    return [python_executable or sys.executable, "-m", "anvil_serving.cli"]


def build_unload_args(
    target: ManagedRecipeTarget,
    *,
    dry_run: bool = False,
    operation_timeout_seconds: int | None = None,
    python_executable: str | None = None,
) -> list[str]:
    """Build managed ``anvil-serving models recipes unload`` CLI args."""
    args = [*_managed_cli_prefix(python_executable), "models", "recipes", "unload"]
    if target.container:
        args.extend(["--container", target.container])
    if target.registry:
        args.extend(["--registry", target.registry])
    if operation_timeout_seconds is not None:
        args.extend(["--operation-timeout", str(operation_timeout_seconds)])
    if dry_run:
        args.append("--dry-run")
    else:
        args.append("--confirm")
    args.append(target.model)
    return args


def build_load_args(
    target: ManagedRecipeTarget,
    *,
    dry_run: bool = False,
    operation_timeout_seconds: int | None = None,
    python_executable: str | None = None,
) -> list[str]:
    """Build managed ``anvil-serving models recipes load`` CLI args."""
    args = [*_managed_cli_prefix(python_executable), "models", "recipes", "load"]
    if target.container:
        args.extend(["--container", target.container])
    if target.registry:
        args.extend(["--registry", target.registry])
    if target.gpu_device:
        args.extend(["--gpu-device", target.gpu_device])
    if operation_timeout_seconds is not None:
        args.extend(["--operation-timeout", str(operation_timeout_seconds)])
    if dry_run:
        args.append("--dry-run")
    else:
        args.append("--confirm")
    args.append(target.model)
    return args


def build_status_args(
    target: ManagedRecipeTarget,
    *,
    operation_timeout_seconds: int | None = None,
    python_executable: str | None = None,
) -> list[str]:
    """Build managed ``anvil-serving models recipes status`` CLI args."""
    args = [*_managed_cli_prefix(python_executable), "models", "recipes", "status"]
    if target.container:
        args.extend(["--container", target.container])
    if target.registry:
        args.extend(["--registry", target.registry])
    if operation_timeout_seconds is not None:
        args.extend(["--operation-timeout", str(operation_timeout_seconds)])
    args.append(target.model)
    return args


def build_preflight_args(
    target: ManagedRecipeTarget,
    *,
    dry_run: bool = False,
    timeout_seconds: int = 120,
    python_executable: str | None = None,
) -> list[str]:
    """Build managed ``anvil-serving eval preflight`` CLI args."""
    args = [*_managed_cli_prefix(python_executable), "eval", "preflight"]
    if target.preflight_base_url and target.preflight_model:
        args.extend(["--base-url", target.preflight_base_url, "--model", target.preflight_model])
    else:
        args.extend(["--recipe", target.model])
        if target.registry:
            args.extend(["--registry", target.registry])
    args.extend(["--checks", target.preflight_checks, "--timeout", str(timeout_seconds)])
    if target.preflight_reasoning_headroom_tokens > 0:
        args.extend(
            ["--reasoning-headroom-tokens", str(target.preflight_reasoning_headroom_tokens)]
        )
    if dry_run:
        args.append("--dry-run")
    else:
        args.append("--confirm")
    return args


def _default_run_cmd(
    cmd: Sequence[str],
    *,
    cwd: str | None = None,
    timeout: int | float | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _read_linux_meminfo() -> dict[str, int] | None:
    path = Path("/proc/meminfo")
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    raw_kb: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, rest = line.split(":", 1)
        parts = rest.strip().split()
        if parts and parts[0].isdigit():
            raw_kb[k.strip()] = int(parts[0])
    total_kb = raw_kb.get("MemTotal")
    avail_kb = raw_kb.get("MemAvailable", raw_kb.get("MemFree"))
    if total_kb is None or avail_kb is None:
        return None
    return {
        "mem_total_mib": total_kb // 1024,
        "mem_available_mib": avail_kb // 1024,
        "mem_used_mib": max(0, total_kb - avail_kb) // 1024,
    }


def _query_gpu_vram(_run_smi: Callable[..., Any]) -> list[dict[str, Any]]:
    try:
        out = _run_smi(
            [
                "nvidia-smi",
                "--query-gpu=index,name,memory.used,memory.free,memory.total",
                "--format=csv,noheader,nounits",
            ],
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            timeout=10,
        )
    except Exception:
        return []
    rows: list[dict[str, Any]] = []
    for line in str(out).splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5 or not parts[0].isdigit():
            continue
        try:
            rows.append(
                {
                    "index": int(parts[0]),
                    "name": parts[1],
                    "memory_used_mib": int(float(parts[2])),
                    "memory_free_mib": int(float(parts[3])),
                    "memory_total_mib": int(float(parts[4])),
                }
            )
        except ValueError:
            continue
    return rows


def _query_running_recipes(_run_cmd: Callable[..., Any]) -> list[dict[str, Any]]:
    args = [*_managed_cli_prefix(), "models", "recipes", "running", "--json"]
    try:
        completed = _run_cmd(args, timeout=15)
    except Exception:
        return []
    if getattr(completed, "returncode", 1) != 0:
        return []
    try:
        parsed = json.loads(getattr(completed, "stdout", "") or "{}")
    except ValueError:
        return []
    containers: Any = None
    if isinstance(parsed, Mapping):
        if isinstance(parsed.get("data"), Mapping):
            containers = parsed["data"].get("containers")
        elif "containers" in parsed:
            containers = parsed.get("containers")
    if not isinstance(containers, list):
        return []
    out: list[dict[str, Any]] = []
    for item in containers:
        if not isinstance(item, Mapping):
            continue
        out.append(
            {
                "container": item.get("container"),
                "model": item.get("model"),
                "revision": item.get("revision"),
                "state": item.get("state"),
                "health": item.get("health"),
                "bound_port": item.get("bound_port"),
            }
        )
    return out


def capture_host_snapshot(
    *,
    _run_smi: Callable[..., Any] | None = None,
    _run_cmd: Callable[..., Any] | None = None,
    _read_meminfo: Callable[[], dict[str, int] | None] | None = None,
) -> dict[str, Any]:
    """Capture bounded GPU VRAM, host RAM, and running managed recipe state."""
    smi = _run_smi or subprocess.check_output
    cmd = _run_cmd or _default_run_cmd
    meminfo_fn = _read_meminfo or _read_linux_meminfo
    try:
        host_ram = meminfo_fn()
    except Exception:
        host_ram = None
    return {
        "observed_at_utc": _utc_now_iso(),
        "gpus": _query_gpu_vram(smi),
        "host_ram": host_ram,
        "running_recipes": _query_running_recipes(cmd),
    }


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


def _tail(text: str | None, limit: int = 800) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return "...(truncated)\n" + cleaned[-limit:]


def _interpret_status_output(completed: Any) -> tuple[bool, bool, dict[str, Any]]:
    """Return ``(ready, terminal_failure, parsed_detail)`` for one status probe."""
    rc = getattr(completed, "returncode", 1)
    stdout = getattr(completed, "stdout", "") or ""
    stderr = getattr(completed, "stderr", "") or ""
    try:
        parsed = json.loads(stdout) if stdout.strip() else None
    except ValueError:
        parsed = None

    if isinstance(parsed, Mapping) and isinstance(parsed.get("data"), Mapping):
        inner = parsed["data"]
    elif isinstance(parsed, Mapping):
        inner = parsed
    else:
        inner = None

    services = inner.get("services") if inner is not None else None
    if isinstance(services, list) and services:
        svc_states: list[dict[str, Any]] = []
        all_running = True
        saw_supervisor = False
        for item in services:
            if not isinstance(item, Mapping):
                continue
            sup = item.get("supervisor")
            if not isinstance(sup, Mapping):
                continue
            saw_supervisor = True
            svc_running = sup.get("running") is True
            svc_state = str(sup.get("state") or "").strip().lower()
            svc_states.append(
                {
                    "id": item.get("id"),
                    "running": sup.get("running"),
                    "state": sup.get("state"),
                }
            )
            if not svc_running or svc_state in {"exited", "dead", "failed", "inactive"}:
                all_running = False
        if saw_supervisor:
            return (rc == 0 and all_running), False, {"services": svc_states}

    if inner is not None and (
        "state" in inner or "running" in inner or "health" in inner
    ):
        state = str(inner.get("state") or "").strip().lower()
        health = str(inner.get("health") or "").strip().lower()
        running = inner.get("running")
        containment = inner.get("containment_error")
        detail = {
            "state": inner.get("state"),
            "running": running,
            "health": inner.get("health"),
            "containment_error": containment,
        }
        if containment:
            return False, True, detail
        if state in {"exited", "dead"} or health == "unhealthy":
            return False, True, detail
        is_running = (running is True) or (running is None and state == "running")
        if is_running and health in {"", "none", "healthy"}:
            return True, False, detail
        if rc != 0:
            return False, False, detail
        return False, False, detail

    if rc == 0:
        return True, False, {"stdout_tail": _tail(stdout)}
    return False, False, {"stderr_tail": _tail(stderr), "stdout_tail": _tail(stdout)}


def _await_target_healthy(
    target: ManagedRecipeTarget,
    *,
    health_timeout_seconds: int,
    health_poll_seconds: float,
    operation_timeout_seconds: int | None,
    run_cmd: Callable[..., Any],
    sleep_fn: Callable[[float], None],
    monotonic_fn: Callable[[], float],
) -> dict[str, Any]:
    args = build_status_args(target, operation_timeout_seconds=operation_timeout_seconds)
    deadline = monotonic_fn() + float(health_timeout_seconds)
    attempts = 0
    last_detail: dict[str, Any] = {}
    last_rc: int | None = None

    while True:
        attempts += 1
        try:
            completed = run_cmd(args, timeout=min(30, health_timeout_seconds))
            last_rc = getattr(completed, "returncode", 1)
            ready, terminal, detail = _interpret_status_output(completed)
        except Exception as exc:
            last_rc = None
            ready, terminal, detail = False, False, {"error": str(exc)}
        last_detail = detail
        if ready:
            return {
                "ok": True,
                "attempts": attempts,
                "returncode": last_rc,
                "detail": last_detail,
            }
        if terminal or monotonic_fn() >= deadline:
            return {
                "ok": False,
                "attempts": attempts,
                "returncode": last_rc,
                "detail": last_detail,
            }
        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            return {
                "ok": False,
                "attempts": attempts,
                "returncode": last_rc,
                "detail": last_detail,
            }
        sleep_fn(min(health_poll_seconds, remaining))


def _build_execution_plan(spec: MaintenanceSpec) -> dict[str, Any]:
    return {
        "targets": [t.identity_dict() for t in spec.targets],
        "unload_steps": [
            {
                "model": t.model,
                "container": t.container,
                "managed_args": build_unload_args(
                    t,
                    dry_run=False,
                    operation_timeout_seconds=spec.operation_timeout_seconds,
                ),
            }
            for t in spec.targets
        ],
        "workload_step": {
            "workload_args": list(spec.workload_args),
            "workload_cwd": spec.workload_cwd,
            "workload_timeout_seconds": spec.workload_timeout_seconds,
        },
        "reload_steps": [
            {
                "model": t.model,
                "container": t.container,
                "managed_args": build_load_args(
                    t,
                    dry_run=False,
                    operation_timeout_seconds=spec.operation_timeout_seconds,
                ),
            }
            for t in reversed(spec.targets)
        ],
        "status_steps": [
            {
                "model": t.model,
                "container": t.container,
                "managed_args": build_status_args(
                    t,
                    operation_timeout_seconds=spec.operation_timeout_seconds,
                ),
                "health_timeout_seconds": spec.health_timeout_seconds,
            }
            for t in reversed(spec.targets)
        ],
        "preflight_steps": [
            {
                "model": t.model,
                "container": t.container,
                "managed_args": build_preflight_args(
                    t,
                    dry_run=False,
                    timeout_seconds=spec.preflight_timeout_seconds,
                ),
                "preflight_checks": t.preflight_checks,
            }
            for t in reversed(spec.targets)
            if t.verify_preflight
        ],
        "receipt_path": spec.receipt_path,
    }


def _restore_targets(
    unloaded_targets: Sequence[ManagedRecipeTarget],
    *,
    spec: MaintenanceSpec,
    run_cmd: Callable[..., Any],
    sleep_fn: Callable[[float], None],
    monotonic_fn: Callable[[], float],
) -> tuple[bool, list[dict[str, Any]]]:
    events: list[dict[str, Any]] = []
    all_ok = True
    load_timeout = max(spec.health_timeout_seconds + 60, 120)

    for target in reversed(unloaded_targets):
        load_args = build_load_args(
            target,
            dry_run=False,
            operation_timeout_seconds=spec.operation_timeout_seconds,
        )
        load_ok = False
        load_rc: int | None = None
        load_err: str | None = None
        load_stdout_tail = ""
        load_stderr_tail = ""
        try:
            completed = run_cmd(load_args, timeout=load_timeout)
            load_rc = getattr(completed, "returncode", 1)
            load_stdout_tail = _tail(getattr(completed, "stdout", ""))
            load_stderr_tail = _tail(getattr(completed, "stderr", ""))
            load_ok = load_rc == 0
            if not load_ok:
                load_err = load_stderr_tail or load_stdout_tail or f"models recipes load exited {load_rc}"
        except Exception as exc:
            load_err = str(exc)

        health_res: dict[str, Any]
        if load_ok:
            health_res = _await_target_healthy(
                target,
                health_timeout_seconds=spec.health_timeout_seconds,
                health_poll_seconds=spec.health_poll_seconds,
                operation_timeout_seconds=spec.operation_timeout_seconds,
                run_cmd=run_cmd,
                sleep_fn=sleep_fn,
                monotonic_fn=monotonic_fn,
            )
        else:
            health_res = {"ok": False, "attempts": 0, "skipped": True}

        preflight_res: dict[str, Any]
        if load_ok and health_res["ok"] and target.verify_preflight:
            pf_args = build_preflight_args(
                target,
                dry_run=False,
                timeout_seconds=spec.preflight_timeout_seconds,
            )
            pf_ok = False
            pf_rc: int | None = None
            pf_err: str | None = None
            try:
                pf_completed = run_cmd(pf_args, timeout=spec.preflight_timeout_seconds + 30)
                pf_rc = getattr(pf_completed, "returncode", 1)
                pf_ok = pf_rc == 0
                if not pf_ok:
                    pf_err = (
                        _tail(getattr(pf_completed, "stderr", ""))
                        or _tail(getattr(pf_completed, "stdout", ""))
                        or f"eval preflight exited {pf_rc}"
                    )
            except Exception as exc:
                pf_err = str(exc)
            preflight_res = {
                "enabled": True,
                "ok": pf_ok,
                "returncode": pf_rc,
                "checks": target.preflight_checks,
                "error": pf_err,
            }
        else:
            preflight_res = {
                "enabled": target.verify_preflight,
                "ok": not target.verify_preflight,
                "skipped": target.verify_preflight,
            }

        target_ok = load_ok and bool(health_res.get("ok")) and bool(preflight_res.get("ok"))
        if not target_ok:
            all_ok = False
        events.append(
            {
                "model": target.model,
                "container": target.container,
                "load_ok": load_ok,
                "load_returncode": load_rc,
                "load_error": load_err,
                "load_stdout_tail": load_stdout_tail,
                "load_stderr_tail": load_stderr_tail,
                "health": health_res,
                "preflight": preflight_res,
                "restored_ok": target_ok,
            }
        )

    return all_ok, events


def run_maintenance_window(
    spec: MaintenanceSpec,
    *,
    dry_run: bool = False,
    workload_fn: Callable[[], int | dict[str, Any] | None] | None = None,
    _run_cmd: Callable[..., Any] | None = None,
    _run_smi: Callable[..., Any] | None = None,
    _read_meminfo: Callable[[], dict[str, int] | None] | None = None,
    _sleep: Callable[[float], None] = time.sleep,
    _monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Execute one managed GPU maintenance window with guaranteed ``finally`` restoration."""
    validate_maintenance_spec(spec)
    if not spec.workload_args and workload_fn is None:
        raise MaintenanceConfigError("maintenance run requires either workload_args or workload_fn")

    run_cmd = _run_cmd or _default_run_cmd
    started_at_utc = _utc_now_iso()
    t0 = _monotonic()
    plan = _build_execution_plan(spec)
    before_snapshot = capture_host_snapshot(
        _run_smi=_run_smi,
        _run_cmd=run_cmd,
        _read_meminfo=_read_meminfo,
    )

    if dry_run:
        return {
            "schema_version": MAINTENANCE_RECEIPT_SCHEMA,
            "ok": True,
            "status": "dry_run",
            "dry_run": True,
            "started_at_utc": started_at_utc,
            "completed_at_utc": _utc_now_iso(),
            "elapsed_ms": int((_monotonic() - t0) * 1000),
            "plan": plan,
            "before_snapshot": before_snapshot,
            "post_unload_snapshot": None,
            "after_snapshot": None,
            "unload_events": [],
            "workload_result": None,
            "restore_events": [],
            "receipt_written": False,
        }

    unloaded_targets: list[ManagedRecipeTarget] = []
    unload_events: list[dict[str, Any]] = []
    unload_ok = True
    workload_ok = False
    workload_result: dict[str, Any] = {"executed": False, "ok": False}
    post_unload_snapshot: dict[str, Any] | None = None
    restore_events: list[dict[str, Any]] = []
    restoration_ok = True

    try:
        for target in spec.targets:
            u_args = build_unload_args(
                target,
                dry_run=False,
                operation_timeout_seconds=spec.operation_timeout_seconds,
            )
            try:
                completed = run_cmd(u_args, timeout=spec.operation_timeout_seconds or 120)
                rc = getattr(completed, "returncode", 1)
                stdout_tail = _tail(getattr(completed, "stdout", ""))
                stderr_tail = _tail(getattr(completed, "stderr", ""))
                step_ok = rc == 0
                err_msg = None if step_ok else (stderr_tail or stdout_tail or f"unload exited {rc}")
            except Exception as exc:
                rc = None
                stdout_tail = ""
                stderr_tail = ""
                step_ok = False
                err_msg = str(exc)

            unload_events.append(
                {
                    "model": target.model,
                    "container": target.container,
                    "ok": step_ok,
                    "returncode": rc,
                    "error": err_msg,
                    "stdout_tail": stdout_tail,
                    "stderr_tail": stderr_tail,
                }
            )
            if step_ok:
                unloaded_targets.append(target)
            else:
                unload_ok = False
                break

        if unload_ok:
            post_unload_snapshot = capture_host_snapshot(
                _run_smi=_run_smi,
                _run_cmd=run_cmd,
                _read_meminfo=_read_meminfo,
            )
            w_start = _monotonic()
            try:
                if workload_fn is not None:
                    fn_out = workload_fn()
                    if isinstance(fn_out, dict):
                        raw_rc = fn_out.get("returncode", 0)
                        fn_rc = None if raw_rc is None else int(raw_rc)
                        workload_ok = bool(fn_out.get("ok", fn_rc == 0))
                        workload_result = {
                            "executed": True,
                            "mode": "callable",
                            "ok": workload_ok,
                            "returncode": fn_rc,
                            "details": fn_out,
                            "elapsed_ms": int((_monotonic() - w_start) * 1000),
                        }
                    else:
                        fn_rc = 0 if fn_out is None else int(fn_out)
                        workload_ok = fn_rc == 0
                        workload_result = {
                            "executed": True,
                            "mode": "callable",
                            "ok": workload_ok,
                            "returncode": fn_rc,
                            "elapsed_ms": int((_monotonic() - w_start) * 1000),
                        }
                else:
                    completed = run_cmd(
                        list(spec.workload_args),
                        cwd=spec.workload_cwd,
                        timeout=spec.workload_timeout_seconds,
                    )
                    rc = getattr(completed, "returncode", 1)
                    workload_ok = rc == 0
                    workload_result = {
                        "executed": True,
                        "mode": "subprocess",
                        "ok": workload_ok,
                        "returncode": rc,
                        "stdout_tail": _tail(getattr(completed, "stdout", "")),
                        "stderr_tail": _tail(getattr(completed, "stderr", "")),
                        "elapsed_ms": int((_monotonic() - w_start) * 1000),
                    }
            except subprocess.TimeoutExpired as exc:
                workload_ok = False
                workload_result = {
                    "executed": True,
                    "mode": "subprocess",
                    "ok": False,
                    "timed_out": True,
                    "error": f"workload timed out after {spec.workload_timeout_seconds}s: {exc}",
                    "elapsed_ms": int((_monotonic() - w_start) * 1000),
                }
            except Exception as exc:
                workload_ok = False
                workload_result = {
                    "executed": True,
                    "mode": "callable" if workload_fn is not None else "subprocess",
                    "ok": False,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "elapsed_ms": int((_monotonic() - w_start) * 1000),
                }
    finally:
        if unloaded_targets:
            restoration_ok, restore_events = _restore_targets(
                unloaded_targets,
                spec=spec,
                run_cmd=run_cmd,
                sleep_fn=_sleep,
                monotonic_fn=_monotonic,
            )

    after_snapshot = capture_host_snapshot(
        _run_smi=_run_smi,
        _run_cmd=run_cmd,
        _read_meminfo=_read_meminfo,
    )

    if not restoration_ok:
        status = "restoration_failed"
    elif not unload_ok:
        status = "unload_failed_restored"
    elif not workload_ok:
        status = "workload_failed_restored"
    else:
        status = "completed"

    overall_ok = unload_ok and workload_ok and restoration_ok
    receipt: dict[str, Any] = {
        "schema_version": MAINTENANCE_RECEIPT_SCHEMA,
        "ok": overall_ok,
        "status": status,
        "dry_run": False,
        "started_at_utc": started_at_utc,
        "completed_at_utc": _utc_now_iso(),
        "elapsed_ms": int((_monotonic() - t0) * 1000),
        "plan": plan,
        "before_snapshot": before_snapshot,
        "post_unload_snapshot": post_unload_snapshot,
        "after_snapshot": after_snapshot,
        "unload_events": unload_events,
        "workload_result": workload_result,
        "restore_events": restore_events,
        "restoration_ok": restoration_ok,
        "receipt_path": spec.receipt_path,
        "receipt_written": False,
    }
    if spec.receipt_path:
        _atomic_write_json(Path(spec.receipt_path), receipt)
        receipt["receipt_written"] = True
    return receipt

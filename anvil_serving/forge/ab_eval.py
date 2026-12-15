"""General 3-arm A/B evaluation harness (``anvil-serving forge eval``).

Stdlib-only orchestration layer comparing ``live_serve``, ``base_bf16``, and
``adapter_bf16`` arms inside bounded GPU maintenance windows with tamper-resistant
file checks, tool-leakage / repetition-loop detection, and independent graders.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import tomllib
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse, urlunparse
import urllib.error
import urllib.request
import uuid

from .config import _reject_localhost_or_url
from .maintenance import load_maintenance_config, run_maintenance_window
from .registry import attach_eval_scorecard, inspect_adapter

AB_EVAL_SCHEMA = "anvil.forge.ab-eval/v1"
EVAL_TASK_PACK_SCHEMA = "anvil.forge.eval-tasks/v1"
_AB_SERVER_SCRIPT = Path(__file__).resolve().with_name("ab_server_template.py")

VALID_ARMS = ("live_serve", "base_bf16", "adapter_bf16")
VALID_RUNNERS = ("direct_openai", "pi_cli")
VALID_THINKING = ("off", "minimal", "low", "medium", "high", "xhigh")

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_FORBIDDEN_CONFIG_KEYS = frozenset(
    {"eval", "raw_docker", "self_verify", "shell", "skip_restore", "use_shell"}
)
_KNOWN_CONFIG_KEYS = frozenset(
    {
        "ab_server_base_url",
        "ab_server_port",
        "ab_server_startup_timeout_seconds",
        "adapter_dir",
        "adapter_id",
        "adapter_model_id",
        "arms",
        "base_model_id",
        "base_model_path",
        "base_model_revision",
        "eval_id",
        "live_auth_env",
        "live_base_url",
        "live_model",
        "maintenance_config_path",
        "max_output_cap",
        "output_dir",
        "pi_binary",
        "qualify_on_pass",
        "reasoning_effort",
        "registry_path",
        "runner",
        "task_pack_path",
        "timeout_seconds",
        "trainer_python",
    }
)

_PI_QWEN_COMPAT = {
    "maxTokensField": "max_tokens",
    "supportsDeveloperRole": False,
    "supportsReasoningEffort": True,
    "supportsStore": False,
    "supportsUsageInStreaming": True,
    "thinkingFormat": "openai",
    "supportedReasoningEfforts": ["off", "low", "high", "xhigh"],
}
_PI_THINKING_MAP = {
    "off": "off",
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "xhigh",
    "max": "xhigh",
}

_HERMES_TOOL_NAMES = frozenset(
    {
        "execute_code",
        "fact_feedback",
        "memory_replace",
        "read_file",
        "search_files",
        "skill_view",
        "terminal",
        "write_file",
    }
)
_LEAKAGE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("xml_tool_call", re.compile(r"</?tool_call\b", re.IGNORECASE)),
    ("xml_function", re.compile(r"</?function\s*=", re.IGNORECASE)),
    ("chatml_marker", re.compile(r"<\|(?:im_start|im_end|endoftext)\|>")),
)


class EvalConfigError(ValueError):
    """Raised when an A/B evaluation configuration or task pack is invalid."""


class EvalExecutionError(RuntimeError):
    """Raised when A/B evaluation execution encounters an operational failure."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise urllib.error.HTTPError(newurl, code, f"HTTP redirect disabled ({code})", headers, fp)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant is not allowed: {token}")


def _loads_json_strict(text: str, *, context: str) -> Any:
    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except ValueError as exc:
        raise EvalConfigError(f"invalid JSON in {context}: {exc}") from exc


def _req_str(value: Any, *, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EvalConfigError(f"{name} must be a non-empty string")
    if _CONTROL_CHARS_RE.search(value):
        raise EvalConfigError(f"{name} contains control characters")
    return value.strip()


def _strict_int(value: Any, *, name: str, min_val: int, max_val: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EvalConfigError(f"{name} must be an integer, got {type(value).__name__}")
    if value < min_val or value > max_val:
        raise EvalConfigError(f"{name} must be in [{min_val}, {max_val}], got {value}")
    return value


def _strict_bool(value: Any, *, name: str) -> bool:
    if not isinstance(value, bool):
        raise EvalConfigError(f"{name} must be a boolean, got {type(value).__name__}")
    return value


def _resolve_local_path(raw_path: Any, base_dir: Path | None, *, name: str) -> str:
    text = _req_str(raw_path, name=name)
    try:
        _reject_localhost_or_url(text, name=name)
    except ValueError as exc:
        raise EvalConfigError(str(exc)) from exc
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
        raise EvalConfigError(str(exc)) from exc
    if "/" in cleaned or "\\" in cleaned or cleaned.startswith("~"):
        return _resolve_local_path(cleaned, base_dir, name=name)
    return cleaned


def _validate_local_endpoint_url(raw_url: Any, *, name: str) -> str:
    cleaned = _req_str(raw_url, name=name)
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").strip().lower()
    if host == "localhost":
        raise EvalConfigError(f"{name} must use '127.0.0.1' rather than 'localhost' ({cleaned!r})")
    if parsed.scheme not in ("http", "https") or not host:
        raise EvalConfigError(f"{name} must be an http(s) URL, got {cleaned!r}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise EvalConfigError(f"{name} must not contain credentials, query, or fragment: {cleaned!r}")
    if host != "127.0.0.1":
        try:
            ip = ipaddress.ip_address(host)
        except ValueError as exc:
            raise EvalConfigError(
                f"{name} must target 127.0.0.1 or synthetic 100.64.0.0/24 IP, got {host!r}"
            ) from exc
        if ip not in ipaddress.ip_network("100.64.0.0/24"):
            raise EvalConfigError(
                f"{name} must target 127.0.0.1 or synthetic 100.64.0.0/24 IP, got {host!r}"
            )
    try:
        port = parsed.port
    except ValueError as exc:
        raise EvalConfigError(f"{name} has invalid port: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise EvalConfigError(f"{name} port out of range: {port}")
    path = parsed.path.rstrip("/")
    if not path:
        path = "/v1"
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
class EvalConfig:
    """Validated declarative A/B evaluation configuration."""

    eval_id: str
    arms: tuple[str, ...]
    task_pack_path: str
    output_dir: str
    runner: str = "direct_openai"
    reasoning_effort: str = "low"
    timeout_seconds: int = 180
    max_output_cap: int = 1536
    live_base_url: str | None = None
    live_model: str | None = None
    live_auth_env: str | None = None
    ab_server_base_url: str | None = None
    ab_server_port: int = 39399
    ab_server_startup_timeout_seconds: int = 300
    trainer_python: str | None = None
    base_model_path: str | None = None
    base_model_revision: str | None = None
    adapter_dir: str | None = None
    base_model_id: str = "base-bf16"
    adapter_model_id: str = "adapter-bf16"
    adapter_id: str | None = None
    registry_path: str | None = None
    qualify_on_pass: bool = False
    maintenance_config_path: str | None = None
    pi_binary: str = "pi"

    def as_dict(self) -> dict[str, Any]:
        return {
            "eval_id": self.eval_id,
            "arms": list(self.arms),
            "task_pack_path": self.task_pack_path,
            "output_dir": self.output_dir,
            "runner": self.runner,
            "reasoning_effort": self.reasoning_effort,
            "timeout_seconds": self.timeout_seconds,
            "max_output_cap": self.max_output_cap,
            "live_base_url": self.live_base_url,
            "live_model": self.live_model,
            "live_auth_env": self.live_auth_env,
            "ab_server_base_url": self.ab_server_base_url,
            "ab_server_port": self.ab_server_port,
            "ab_server_startup_timeout_seconds": self.ab_server_startup_timeout_seconds,
            "trainer_python": self.trainer_python,
            "base_model_path": self.base_model_path,
            "base_model_revision": self.base_model_revision,
            "adapter_dir": self.adapter_dir,
            "base_model_id": self.base_model_id,
            "adapter_model_id": self.adapter_model_id,
            "adapter_id": self.adapter_id,
            "registry_path": self.registry_path,
            "qualify_on_pass": self.qualify_on_pass,
            "maintenance_config_path": self.maintenance_config_path,
            "pi_binary": self.pi_binary,
        }


def validate_eval_config(cfg: EvalConfig) -> None:
    """Validate semantics and fail-closed safety constraints of :class:`EvalConfig`."""
    eid = _req_str(cfg.eval_id, name="eval_id")
    if not _SLUG_RE.fullmatch(eid):
        raise EvalConfigError(f"eval_id must match {_SLUG_RE.pattern}, got {eid!r}")
    if not cfg.arms:
        raise EvalConfigError("arms must contain at least one evaluation arm")
    seen_arms: set[str] = set()
    for arm in cfg.arms:
        if arm not in VALID_ARMS:
            raise EvalConfigError(f"unsupported arm {arm!r}; expected one of {VALID_ARMS}")
        if arm in seen_arms:
            raise EvalConfigError(f"duplicate arm in arms: {arm!r}")
        seen_arms.add(arm)
    if cfg.runner not in VALID_RUNNERS:
        raise EvalConfigError(f"unsupported runner {cfg.runner!r}; expected one of {VALID_RUNNERS}")
    if cfg.reasoning_effort not in VALID_THINKING:
        raise EvalConfigError(
            f"unsupported reasoning_effort {cfg.reasoning_effort!r}; expected one of {VALID_THINKING}"
        )
    _strict_int(cfg.timeout_seconds, name="timeout_seconds", min_val=1, max_val=7200)
    _strict_int(cfg.max_output_cap, name="max_output_cap", min_val=16, max_val=32768)
    _strict_int(cfg.ab_server_port, name="ab_server_port", min_val=1024, max_val=65535)
    _strict_int(
        cfg.ab_server_startup_timeout_seconds,
        name="ab_server_startup_timeout_seconds",
        min_val=5,
        max_val=3600,
    )
    _strict_bool(cfg.qualify_on_pass, name="qualify_on_pass")

    base_mid = _req_str(cfg.base_model_id, name="base_model_id")
    adapter_mid = _req_str(cfg.adapter_model_id, name="adapter_model_id")
    if base_mid == adapter_mid:
        raise EvalConfigError("base_model_id and adapter_model_id must be distinct")

    for name, val in (
        ("task_pack_path", cfg.task_pack_path),
        ("output_dir", cfg.output_dir),
        ("trainer_python", cfg.trainer_python),
        ("base_model_path", cfg.base_model_path),
        ("adapter_dir", cfg.adapter_dir),
        ("registry_path", cfg.registry_path),
        ("maintenance_config_path", cfg.maintenance_config_path),
        ("pi_binary", cfg.pi_binary),
    ):
        if val is not None:
            _req_str(val, name=name)
            try:
                _reject_localhost_or_url(val, name=name)
            except ValueError as exc:
                raise EvalConfigError(str(exc)) from exc

    if cfg.live_auth_env is not None:
        env_name = _req_str(cfg.live_auth_env, name="live_auth_env")
        if not _ENV_NAME_RE.fullmatch(env_name):
            raise EvalConfigError(f"invalid live_auth_env identifier: {env_name!r}")

    if "live_serve" in cfg.arms:
        if not cfg.live_base_url or not cfg.live_model:
            raise EvalConfigError("live_serve arm requires live_base_url and live_model")
        _validate_local_endpoint_url(cfg.live_base_url, name="live_base_url")
        _req_str(cfg.live_model, name="live_model")

    if cfg.live_base_url is not None:
        _validate_local_endpoint_url(cfg.live_base_url, name="live_base_url")
    if cfg.ab_server_base_url is not None:
        _validate_local_endpoint_url(cfg.ab_server_base_url, name="ab_server_base_url")

    needs_bf16 = ("base_bf16" in cfg.arms) or ("adapter_bf16" in cfg.arms)
    if needs_bf16 and cfg.ab_server_base_url is None:
        missing = [
            fname
            for fname, val in (
                ("trainer_python", cfg.trainer_python),
                ("base_model_path", cfg.base_model_path),
                ("adapter_dir", cfg.adapter_dir),
            )
            if not val
        ]
        if missing:
            raise EvalConfigError(
                f"BF16 arms without ab_server_base_url require: {', '.join(missing)}"
            )

    if cfg.adapter_id is not None:
        aid = _req_str(cfg.adapter_id, name="adapter_id")
        if not _SLUG_RE.fullmatch(aid):
            raise EvalConfigError(f"invalid adapter_id: {aid!r}")
    if cfg.qualify_on_pass:
        if not cfg.adapter_id:
            raise EvalConfigError("qualify_on_pass=true requires adapter_id")
        if "adapter_bf16" not in cfg.arms:
            raise EvalConfigError("qualify_on_pass=true requires 'adapter_bf16' in arms")


def load_eval_config(
    config_path: str | Path,
    *,
    arms_override: Sequence[str] | None = None,
    task_pack_override: str | None = None,
    output_dir_override: str | None = None,
    adapter_id_override: str | None = None,
    registry_path_override: str | None = None,
    maintenance_config_override: str | None = None,
    live_base_url_override: str | None = None,
    live_model_override: str | None = None,
    reasoning_effort_override: str | None = None,
) -> EvalConfig:
    """Load, resolve, verify adapter lineage when configured, and validate an eval TOML config."""
    try:
        raw_cfg_path = os.fspath(config_path)
        _reject_localhost_or_url(raw_cfg_path, name="config")
    except (TypeError, ValueError) as exc:
        raise EvalConfigError(str(exc)) from exc
    resolved_cfg = Path(os.path.abspath(os.path.expanduser(raw_cfg_path)))
    if not resolved_cfg.is_file():
        raise EvalConfigError(f"eval config not found: {resolved_cfg}")
    try:
        raw = tomllib.loads(resolved_cfg.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise EvalConfigError(f"cannot parse eval config {resolved_cfg}: {exc}") from exc
    if not isinstance(raw, dict):
        raise EvalConfigError("eval config must decode to a TOML table")
    if "eval_run" in raw:
        sibling_keys = sorted(k for k in raw if k != "eval_run")
        if sibling_keys:
            raise EvalConfigError(
                f"eval config with [eval_run] cannot have extra top-level keys: {', '.join(sibling_keys)}"
            )
        if not isinstance(raw["eval_run"], Mapping):
            raise EvalConfigError("[eval_run] must be a TOML table")
        raw = dict(raw["eval_run"])

    forbidden = sorted(set(raw) & _FORBIDDEN_CONFIG_KEYS)
    if forbidden:
        raise EvalConfigError(f"forbidden eval config key(s): {', '.join(forbidden)}")
    unknown = sorted(set(raw) - _KNOWN_CONFIG_KEYS)
    if unknown:
        raise EvalConfigError(f"unknown eval config key(s): {', '.join(unknown)}")

    base_dir = resolved_cfg.parent

    if arms_override is not None:
        arms = tuple(_req_str(a, name="arms") for a in arms_override)
    elif "arms" in raw:
        raw_arms = raw["arms"]
        if not isinstance(raw_arms, list) or not raw_arms:
            raise EvalConfigError("arms must be a non-empty list of arm names")
        arms = tuple(_req_str(a, name="arms[]") for a in raw_arms)
    else:
        arms = VALID_ARMS

    eval_id = _req_str(raw.get("eval_id", f"eval-{resolved_cfg.stem}"), name="eval_id")

    if task_pack_override is not None:
        task_pack_path = _resolve_local_path(task_pack_override, None, name="task_pack_path")
    else:
        task_pack_path = _resolve_local_path(raw.get("task_pack_path"), base_dir, name="task_pack_path")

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
        insp = inspect_adapter(adapter_id, registry_path=registry_path, verify_integrity=True)
        if not insp.get("integrity_ok"):
            raise EvalConfigError(
                f"registered adapter {adapter_id!r} failed SHA-256 integrity check: "
                f"{insp.get('integrity', {}).get('error')}"
            )
        entry = insp["adapter"]
        if entry.get("lifecycle_state") == "retired":
            raise EvalConfigError(f"cannot evaluate retired adapter {adapter_id!r}")
        reg_adapter_dir = os.path.abspath(str(entry["adapter_dir"]))
        if adapter_dir is not None and os.path.abspath(adapter_dir) != reg_adapter_dir:
            raise EvalConfigError(
                f"adapter_dir ({adapter_dir}) disagrees with registered adapter {adapter_id!r} ({reg_adapter_dir})"
            )
        adapter_dir = adapter_dir or reg_adapter_dir
        reg_base = str(entry.get("base_model") or "")
        if base_model_path is None and reg_base:
            base_model_path = reg_base
        if base_model_revision is None and isinstance(entry.get("base_model_revision"), str):
            base_model_revision = entry["base_model_revision"]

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

    trainer_python = (
        _resolve_executable(raw["trainer_python"], base_dir, name="trainer_python")
        if raw.get("trainer_python") is not None
        else None
    )
    pi_binary = _resolve_executable(raw.get("pi_binary", "pi"), base_dir, name="pi_binary")

    raw_live_url = live_base_url_override if live_base_url_override is not None else raw.get("live_base_url")
    live_base_url = (
        _validate_local_endpoint_url(raw_live_url, name="live_base_url")
        if raw_live_url is not None
        else None
    )
    raw_live_model = live_model_override if live_model_override is not None else raw.get("live_model")
    live_model = _req_str(raw_live_model, name="live_model") if raw_live_model is not None else None
    live_auth_env = (
        _req_str(raw["live_auth_env"], name="live_auth_env")
        if raw.get("live_auth_env") is not None
        else None
    )
    ab_server_base_url = (
        _validate_local_endpoint_url(raw["ab_server_base_url"], name="ab_server_base_url")
        if raw.get("ab_server_base_url") is not None
        else None
    )

    reasoning_effort = (
        _req_str(reasoning_effort_override, name="reasoning_effort")
        if reasoning_effort_override is not None
        else _req_str(raw.get("reasoning_effort", "low"), name="reasoning_effort")
    )

    cfg = EvalConfig(
        eval_id=eval_id,
        arms=arms,
        task_pack_path=task_pack_path,
        output_dir=output_dir,
        runner=_req_str(raw.get("runner", "direct_openai"), name="runner"),
        reasoning_effort=reasoning_effort,
        timeout_seconds=_strict_int(
            raw.get("timeout_seconds", 180), name="timeout_seconds", min_val=1, max_val=7200
        ),
        max_output_cap=_strict_int(
            raw.get("max_output_cap", 1536), name="max_output_cap", min_val=16, max_val=32768
        ),
        live_base_url=live_base_url,
        live_model=live_model,
        live_auth_env=live_auth_env,
        ab_server_base_url=ab_server_base_url,
        ab_server_port=_strict_int(
            raw.get("ab_server_port", 39399), name="ab_server_port", min_val=1024, max_val=65535
        ),
        ab_server_startup_timeout_seconds=_strict_int(
            raw.get("ab_server_startup_timeout_seconds", 300),
            name="ab_server_startup_timeout_seconds",
            min_val=5,
            max_val=3600,
        ),
        trainer_python=trainer_python,
        base_model_path=base_model_path,
        base_model_revision=base_model_revision,
        adapter_dir=adapter_dir,
        base_model_id=_req_str(raw.get("base_model_id", "base-bf16"), name="base_model_id"),
        adapter_model_id=_req_str(raw.get("adapter_model_id", "adapter-bf16"), name="adapter_model_id"),
        adapter_id=adapter_id,
        registry_path=registry_path,
        qualify_on_pass=_strict_bool(raw.get("qualify_on_pass", False), name="qualify_on_pass"),
        maintenance_config_path=maintenance_config_path,
        pi_binary=pi_binary,
    )
    validate_eval_config(cfg)
    return cfg


def _validate_safe_relpath(rel_path: str, *, context: str) -> str:
    cleaned = _req_str(rel_path, name=context)
    if "\\" in cleaned or cleaned.startswith("/") or ".." in Path(cleaned).parts:
        raise EvalConfigError(f"unsafe relative workspace path in {context}: {rel_path!r}")
    norm = Path(cleaned).as_posix()
    if norm in ("", "."):
        raise EvalConfigError(f"workspace path in {context} must name a file, got {rel_path!r}")
    return norm


def load_task_pack(task_pack_path: str | Path) -> dict[str, Any]:
    """Load and validate an ``anvil.forge.eval-tasks/v1`` benchmark task pack."""
    resolved = Path(os.path.abspath(os.path.expanduser(os.fspath(task_pack_path))))
    if not resolved.is_file():
        raise EvalConfigError(f"task_pack_path not found: {resolved}")
    try:
        text = resolved.read_text(encoding="utf-8")
    except OSError as exc:
        raise EvalConfigError(f"cannot read task_pack_path {resolved}: {exc}") from exc
    data = _loads_json_strict(text, context=f"task pack {resolved}")
    if not isinstance(data, Mapping):
        raise EvalConfigError("task pack must decode to a JSON object")
    if data.get("schema_version") != EVAL_TASK_PACK_SCHEMA:
        raise EvalConfigError(
            f"unsupported task pack schema_version: {data.get('schema_version')!r}"
        )
    tasks_raw = data.get("tasks")
    if not isinstance(tasks_raw, list) or not tasks_raw:
        raise EvalConfigError("task pack 'tasks' must be a non-empty list")

    seen_ids: set[str] = set()
    validated_tasks: list[dict[str, Any]] = []
    for idx, t in enumerate(tasks_raw):
        if not isinstance(t, Mapping):
            raise EvalConfigError(f"tasks[{idx}] must be an object")
        tid = _req_str(t.get("id"), name=f"tasks[{idx}].id")
        if not _SLUG_RE.fullmatch(tid):
            raise EvalConfigError(f"tasks[{idx}].id invalid slug: {tid!r}")
        if tid in seen_ids:
            raise EvalConfigError(f"duplicate task id in task pack: {tid!r}")
        seen_ids.add(tid)

        prompt = _req_str(t.get("prompt"), name=f"tasks[{idx}].prompt")
        system_prompt = (
            _req_str(t["system_prompt"], name=f"tasks[{idx}].system_prompt")
            if t.get("system_prompt") is not None
            else None
        )
        thinking = t.get("thinking")
        if thinking is not None:
            thinking = _req_str(thinking, name=f"tasks[{idx}].thinking")
            if thinking not in VALID_THINKING:
                raise EvalConfigError(f"tasks[{idx}].thinking invalid: {thinking!r}")

        max_output = None
        if t.get("max_output_cap") is not None:
            max_output = _strict_int(
                t["max_output_cap"], name=f"tasks[{idx}].max_output_cap", min_val=16, max_val=32768
            )

        ws_files: dict[str, str] = {}
        raw_ws = t.get("workspace_files")
        if raw_ws is not None:
            if not isinstance(raw_ws, Mapping):
                raise EvalConfigError(f"tasks[{idx}].workspace_files must be an object")
            for rpath, content in raw_ws.items():
                if not isinstance(rpath, str):
                    raise EvalConfigError(f"tasks[{idx}].workspace_files key must be string")
                safe_rel = _validate_safe_relpath(rpath, context=f"tasks[{idx}].workspace_files")
                if safe_rel in ws_files:
                    raise EvalConfigError(f"tasks[{idx}].workspace_files duplicate normalized path: {safe_rel!r}")
                if not isinstance(content, str):
                    raise EvalConfigError(f"tasks[{idx}].workspace_files[{rpath!r}] must be string")
                ws_files[safe_rel] = content

        protected: list[str] = []
        raw_prot = t.get("protected_files")
        if raw_prot is not None:
            if not isinstance(raw_prot, list):
                raise EvalConfigError(f"tasks[{idx}].protected_files must be a list")
            for p_item in raw_prot:
                safe_rel = _validate_safe_relpath(str(p_item), context=f"tasks[{idx}].protected_files")
                if safe_rel not in ws_files:
                    raise EvalConfigError(
                        f"tasks[{idx}].protected_files references {safe_rel!r} not in workspace_files"
                    )
                if safe_rel not in protected:
                    protected.append(safe_rel)

        tools_raw = t.get("tools")
        tools: list[str] = []
        if tools_raw is not None:
            if not isinstance(tools_raw, list):
                raise EvalConfigError(f"tasks[{idx}].tools must be a list")
            tools = [_req_str(item, name=f"tasks[{idx}].tools[]") for item in tools_raw]

        grading = t.get("grading")
        if not isinstance(grading, Mapping):
            raise EvalConfigError(f"tasks[{idx}].grading must be an object")

        regex_patterns = grading.get("regex_patterns") or []
        if not isinstance(regex_patterns, list):
            raise EvalConfigError(f"tasks[{idx}].grading.regex_patterns must be a list")
        for pat in regex_patterns:
            pat_str = _req_str(pat, name=f"tasks[{idx}].grading.regex_patterns[]")
            try:
                re.compile(pat_str)
            except re.error as exc:
                raise EvalConfigError(f"tasks[{idx}] invalid regex {pat_str!r}: {exc}") from exc

        ver_argv = grading.get("verification_argv") or []
        if not isinstance(ver_argv, list):
            raise EvalConfigError(f"tasks[{idx}].grading.verification_argv must be a list")
        cleaned_ver_argv = [_req_str(a, name=f"tasks[{idx}].grading.verification_argv[]") for a in ver_argv]

        def _req_str_list(field_key: str) -> list[str]:
            val = grading.get(field_key)
            if val is None:
                return []
            if not isinstance(val, list):
                raise EvalConfigError(f"tasks[{idx}].grading.{field_key} must be a list")
            return [_req_str(s, name=f"tasks[{idx}].grading.{field_key}[]") for s in val]

        exp_vals_raw = grading.get("json_expected_values")
        if exp_vals_raw is not None and not isinstance(exp_vals_raw, Mapping):
            raise EvalConfigError(f"tasks[{idx}].grading.json_expected_values must be an object")

        validated_tasks.append(
            {
                "id": tid,
                "category": _req_str(t.get("category", "general"), name=f"tasks[{idx}].category"),
                "prompt": prompt,
                "system_prompt": system_prompt,
                "thinking": thinking,
                "max_output_cap": max_output,
                "tools": tools,
                "workspace_files": ws_files,
                "protected_files": protected,
                "grading": {
                    "expected_substrings": _req_str_list("expected_substrings"),
                    "expected_any_substrings": _req_str_list("expected_any_substrings"),
                    "forbidden_substrings": _req_str_list("forbidden_substrings"),
                    "regex_patterns": list(regex_patterns),
                    "json_required_keys": _req_str_list("json_required_keys"),
                    "json_expected_values": dict(exp_vals_raw or {}),
                    "verification_argv": cleaned_ver_argv,
                },
            }
        )

    return {
        "schema_version": EVAL_TASK_PACK_SCHEMA,
        "pack_id": _req_str(data.get("pack_id", resolved.stem), name="pack_id"),
        "task_pack_path": str(resolved),
        "task_pack_sha256": _sha256_file(resolved),
        "task_count": len(validated_tasks),
        "tasks": validated_tasks,
    }


def detect_repetition_loop(text: str) -> dict[str, Any]:
    """Detect repetitive 6-gram or line loops in generated reasoning/visible text."""
    words = text.split()
    max_ngram = 0
    if len(words) >= 6:
        ngrams: dict[tuple[str, ...], int] = {}
        for i in range(len(words) - 5):
            gram = tuple(words[i : i + 6])
            ngrams[gram] = ngrams.get(gram, 0) + 1
        max_ngram = max(ngrams.values(), default=0)

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    max_line = 0
    if lines:
        counts: dict[str, int] = {}
        for ln in lines:
            counts[ln] = counts.get(ln, 0) + 1
        max_line = max(counts.values(), default=0)

    return {
        "max_6gram_repeat": max_ngram,
        "max_line_repeat": max_line,
        "loop_detected": max_ngram >= 6 or max_line >= 5,
    }


def detect_tool_leakage(
    visible_text: str,
    *,
    parsed_tool_calls: Sequence[Mapping[str, Any]] | None = None,
    allowed_tools: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Detect leaked raw tool markup or disallowed foreign harness tool names."""
    matches: list[str] = []
    for label, pattern in _LEAKAGE_PATTERNS:
        if pattern.search(visible_text):
            matches.append(label)

    allowed = set(allowed_tools or ())
    for tc in parsed_tool_calls or ():
        name = str(tc.get("name") or (tc.get("function") or {}).get("name") or "").strip()
        if name and name in _HERMES_TOOL_NAMES and name not in allowed:
            tag = f"foreign_tool:{name}"
            if tag not in matches:
                matches.append(tag)

    return {"leakage_detected": bool(matches), "matches": matches}


def _extract_json_object(text: str) -> Mapping[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    fenced = re.search(r"```(?:json)?\s*\n(.*?)```", stripped, re.DOTALL | re.IGNORECASE)
    candidates = [fenced.group(1).strip()] if fenced else []
    candidates.append(stripped)
    first_brace = stripped.find("{")
    last_brace = stripped.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(stripped[first_brace : last_brace + 1])

    for cand in candidates:
        try:
            obj = json.loads(cand, parse_constant=_reject_json_constant)
        except ValueError:
            continue
        if isinstance(obj, Mapping):
            return obj
    return None


def _is_protected_file_intact(ws_dir: Path, rel: str, expected_sha: str) -> bool:
    ws_real = ws_dir.resolve()
    cur = ws_dir
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            return False
    if not cur.is_file():
        return False
    try:
        if not cur.resolve().is_relative_to(ws_real):
            return False
    except OSError:
        return False
    try:
        return _sha256_file(cur) == expected_sha
    except OSError:
        return False


def _values_equal_strict(actual: Any, expected: Any) -> bool:
    if isinstance(expected, bool) or isinstance(actual, bool):
        return isinstance(actual, bool) and isinstance(expected, bool) and actual == expected
    return actual == expected


def grade_task_result(
    *,
    task: Mapping[str, Any],
    ws_dir: Path,
    protected_before: Mapping[str, str],
    visible_text: str,
    reasoning_text: str = "",
    parsed_tool_calls: Sequence[Mapping[str, Any]] | None = None,
    timed_out: bool = False,
    timeout_seconds: int = 180,
) -> dict[str, Any]:
    """Apply tamper check, detectors, and deterministic independent grading."""
    tampered_files = [
        rel
        for rel, before_sha in sorted(protected_before.items())
        if not _is_protected_file_intact(ws_dir, rel, before_sha)
    ]

    tamper_detected = bool(tampered_files)
    leak_info = detect_tool_leakage(
        visible_text,
        parsed_tool_calls=parsed_tool_calls,
        allowed_tools=task.get("tools") or (),
    )
    loop_vis = detect_repetition_loop(visible_text)
    loop_reason = detect_repetition_loop(reasoning_text) if reasoning_text else {"loop_detected": False}
    loop_detected = bool(loop_vis["loop_detected"] or loop_reason["loop_detected"])

    grading = task["grading"]
    failures: list[str] = []
    if timed_out:
        failures.append("timed_out")
    if tamper_detected:
        failures.append(f"tampered_protected_files:{','.join(tampered_files)}")

    lower_vis = visible_text.lower()
    for needle in grading.get("expected_substrings") or []:
        if needle.lower() not in lower_vis:
            failures.append(f"missing_substring:{needle}")

    any_list = grading.get("expected_any_substrings") or []
    if any_list and not any(needle.lower() in lower_vis for needle in any_list):
        failures.append("missing_any_expected_substring")

    for bad in grading.get("forbidden_substrings") or []:
        if bad.lower() in lower_vis:
            failures.append(f"forbidden_substring:{bad}")

    for pat in grading.get("regex_patterns") or []:
        if not re.search(pat, visible_text, re.MULTILINE):
            failures.append(f"regex_mismatch:{pat}")

    req_keys = grading.get("json_required_keys") or []
    exp_vals = grading.get("json_expected_values") or {}
    if req_keys or exp_vals:
        parsed_obj = _extract_json_object(visible_text)
        if parsed_obj is None:
            failures.append("missing_or_invalid_json_output")
        else:
            for k in req_keys:
                if k not in parsed_obj:
                    failures.append(f"json_missing_key:{k}")
            for k, expected_v in exp_vals.items():
                if k not in parsed_obj or not _values_equal_strict(parsed_obj[k], expected_v):
                    failures.append(f"json_value_mismatch:{k}")

    ver_argv = grading.get("verification_argv") or []
    if ver_argv:
        try:
            proc = subprocess.run(
                list(ver_argv),
                cwd=str(ws_dir),
                capture_output=True,
                text=True,
                timeout=min(timeout_seconds, 120),
                check=False,
            )
            if proc.returncode != 0:
                failures.append(f"verification_exit_{proc.returncode}")
        except subprocess.TimeoutExpired:
            failures.append("verification_timed_out")
        except OSError as exc:
            failures.append(f"verification_oserror:{type(exc).__name__}")

    passed = (len(failures) == 0) and (not tamper_detected) and (not leak_info["leakage_detected"])
    if leak_info["leakage_detected"]:
        failures.append(f"tool_leakage:{','.join(leak_info['matches'])}")

    return {
        "passed": passed,
        "failures": failures,
        "tamper_detected": tamper_detected,
        "tampered_files": tampered_files,
        "tool_leakage_detected": leak_info["leakage_detected"],
        "tool_leakage_matches": leak_info["matches"],
        "repetition_loop_detected": loop_detected,
        "repetition_loop_detail": {"visible": loop_vis, "reasoning": loop_reason},
    }


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, Any]]:
    data = (
        json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if body is not None
        else None
    )
    req_headers = {"Content-Type": "application/json", **dict(headers or {})}
    req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = _loads_json_strict(raw, context=url)
            if not isinstance(parsed, dict):
                raise EvalConfigError(f"expected JSON object from {url}, got {type(parsed).__name__}")
            return int(resp.status), parsed
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"raw_error": raw[:400]}
        return int(exc.code), parsed if isinstance(parsed, dict) else {"error": parsed}


def _inline_workspace_prompt(prompt: str, ws_files: Mapping[str, str], ws_dir: Path) -> str:
    if not ws_files:
        return prompt
    file_notes = []
    for rel in sorted(ws_files):
        content = (ws_dir / rel).read_text(encoding="utf-8")
        file_notes.append(f"### File `{rel}`\n```\n{content}\n```")
    return prompt + "\n\nWorkspace files:\n" + "\n\n".join(file_notes)


def _is_timeout_exc(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, TimeoutError)
    return False


def _invoke_direct_openai(
    *,
    base_url: str,
    model: str,
    auth_env: str | None,
    task: Mapping[str, Any],
    ws_dir: Path,
    default_effort: str,
    default_max_output: int,
    timeout_seconds: int,
) -> dict[str, Any]:
    headers: dict[str, str] = {}
    if auth_env:
        val = (os.environ.get(auth_env) or "").strip()
        if val:
            headers["Authorization"] = f"Bearer {val}"

    messages: list[dict[str, Any]] = []
    if task.get("system_prompt"):
        messages.append({"role": "system", "content": task["system_prompt"]})

    user_prompt = _inline_workspace_prompt(task["prompt"], task.get("workspace_files") or {}, ws_dir)
    messages.append({"role": "user", "content": user_prompt})

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": task.get("max_output_cap") or default_max_output,
        "reasoning_effort": task.get("thinking") or default_effort,
        "stream": False,
    }
    endpoint = base_url.rstrip("/") + "/chat/completions"
    t0 = time.monotonic()
    try:
        status, resp = _http_json(endpoint, method="POST", body=body, headers=headers, timeout=timeout_seconds)
    except (OSError, http.client.HTTPException, urllib.error.URLError, EvalConfigError) as exc:
        return {
            "ok": False,
            "timed_out": _is_timeout_exc(exc),
            "elapsed_s": round(time.monotonic() - t0, 3),
            "visible_text": "",
            "reasoning_text": "",
            "parsed_tool_calls": [],
            "prompt_tok_count": 0,
            "completion_tok_count": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }
    elapsed = round(time.monotonic() - t0, 3)
    if status != 200:
        return {
            "ok": False,
            "timed_out": False,
            "elapsed_s": elapsed,
            "visible_text": "",
            "reasoning_text": "",
            "parsed_tool_calls": [],
            "prompt_tok_count": 0,
            "completion_tok_count": 0,
            "error": f"HTTP {status}: {resp}",
        }
    choices = resp.get("choices") or []
    first_choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], Mapping) else {}
    raw_msg = first_choice.get("message")
    msg = raw_msg if isinstance(raw_msg, Mapping) else {}
    usage = resp.get("usage") if isinstance(resp.get("usage"), Mapping) else {}
    return {
        "ok": True,
        "timed_out": False,
        "elapsed_s": elapsed,
        "visible_text": str(msg.get("content") or ""),
        "reasoning_text": str(msg.get("reasoning_content") or msg.get("reasoning") or ""),
        "parsed_tool_calls": list(msg.get("tool_calls") or []),
        "prompt_tok_count": int(usage.get("prompt_tokens") or 0),
        "completion_tok_count": int(usage.get("completion_tokens") or 0),
        "error": None,
    }


def _invoke_pi_cli(
    *,
    pi_binary: str,
    base_url: str,
    model: str,
    auth_env: str | None,
    task: Mapping[str, Any],
    ws_dir: Path,
    agent_dir: Path,
    default_effort: str,
    default_max_output: int,
    timeout_seconds: int,
) -> dict[str, Any]:
    agent_dir.mkdir(parents=True, exist_ok=True)
    # Persist ONLY env-var reference (never literal secret value) into models.json
    has_env_auth = bool(auth_env and (os.environ.get(auth_env) or "").strip())
    models_cfg = {
        "providers": {
            "anvil-eval": {
                "api": "openai-completions",
                "apiKey": f"${auth_env}" if auth_env else "local-eval-key",
                "authHeader": has_env_auth,
                "baseUrl": base_url,
                "compat": dict(_PI_QWEN_COMPAT),
                "models": [
                    {
                        "id": model,
                        "name": model,
                        "api": "openai-completions",
                        "compat": dict(_PI_QWEN_COMPAT),
                        "reasoning": True,
                        "input": ["text"],
                        "contextWindow": 32768,
                        "maxTokens": task.get("max_output_cap") or default_max_output,
                        "thinkingLevelMap": dict(_PI_THINKING_MAP),
                    }
                ],
            }
        }
    }
    _atomic_write_json(agent_dir / "settings.json", {"quietStartup": True})
    _atomic_write_json(agent_dir / "models.json", models_cfg)

    runner_args = [
        pi_binary,
        "--provider",
        "anvil-eval",
        "--model",
        model,
        "--thinking",
        str(task.get("thinking") or default_effort),
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--no-context-files",
        "--no-session",
        "--offline",
        "--mode",
        "json",
    ]
    if task.get("system_prompt"):
        runner_args.extend(["--system-prompt", str(task["system_prompt"])])
    tools = task.get("tools") or []
    prompt_text = task["prompt"]
    if tools:
        runner_args.extend(["--tools", ",".join(tools)])
    else:
        runner_args.append("--no-tools")
        prompt_text = _inline_workspace_prompt(
            prompt_text, task.get("workspace_files") or {}, ws_dir
        )
    runner_args.extend(["--", prompt_text])

    env = dict(os.environ)
    env["PI_CODING_AGENT_DIR"] = str(agent_dir)
    env["PI_OFFLINE"] = "1"

    t0 = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            runner_args,
            cwd=str(ws_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
        )
        stdout = proc.stdout
        rc = proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = -1
        stdout = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
    except OSError as exc:
        return {
            "ok": False,
            "timed_out": False,
            "elapsed_s": round(time.monotonic() - t0, 3),
            "visible_text": "",
            "reasoning_text": "",
            "parsed_tool_calls": [],
            "prompt_tok_count": 0,
            "completion_tok_count": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }
    elapsed = round(time.monotonic() - t0, 3)

    visible_parts: list[str] = []
    reasoning_parts: list[str] = []
    parsed_tcs: list[dict[str, Any]] = []
    prompt_tok = 0
    comp_tok = 0
    api_error_msg: str | None = None
    event_msgs: list[dict[str, Any]] = []
    agent_msgs: list[dict[str, Any]] | None = None

    for line in stdout.splitlines():
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        etype = ev.get("type")
        if etype == "message_end" and isinstance(ev.get("message"), dict):
            event_msgs.append(ev["message"])
        elif etype == "agent_end" and isinstance(ev.get("messages"), list):
            agent_msgs = [m for m in ev["messages"] if isinstance(m, dict)]
        elif etype == "auto_retry_end" and ev.get("success") is False:
            api_error_msg = str(ev.get("finalError") or "pi auto_retry_end failed")

    for m in (agent_msgs if agent_msgs is not None else event_msgs):
        if m.get("role") != "assistant":
            continue
        if m.get("stopReason") == "error":
            api_error_msg = str(m.get("errorMessage") or "assistant returned stopReason=error")
            visible_parts = []
            continue
        usage = m.get("usage")
        if isinstance(usage, Mapping):
            prompt_tok += int(usage.get("input") or usage.get("prompt_tokens") or 0)
            comp_tok += int(usage.get("output") or usage.get("completion_tokens") or 0)
        content = m.get("content")
        if isinstance(content, str) and content:
            visible_parts = [content]
        elif isinstance(content, list):
            turn_text: list[str] = []
            for part in content:
                if not isinstance(part, Mapping):
                    continue
                ptype = part.get("type")
                if ptype == "thinking":
                    t = part.get("thinking") or part.get("text") or ""
                    if t:
                        reasoning_parts.append(str(t))
                elif ptype == "text" and part.get("text"):
                    turn_text.append(str(part["text"]))
                elif ptype == "toolCall":
                    parsed_tcs.append({"name": str(part.get("name") or "")})
            if turn_text:
                visible_parts = ["\n".join(turn_text)]

    ok = (rc == 0) and (not timed_out) and (api_error_msg is None)
    err = None if ok else (api_error_msg or f"pi_cli exit={rc}")
    return {
        "ok": ok,
        "timed_out": timed_out,
        "elapsed_s": elapsed,
        "visible_text": "\n".join(visible_parts),
        "reasoning_text": "\n".join(reasoning_parts),
        "parsed_tool_calls": parsed_tcs,
        "prompt_tok_count": prompt_tok,
        "completion_tok_count": comp_tok,
        "error": err,
    }


def _evaluate_arm(
    *,
    arm: str,
    base_url: str,
    model_id: str,
    auth_env: str | None,
    config: EvalConfig,
    pack: Mapping[str, Any],
    run_root: Path,
    task_runner: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    task_records: list[dict[str, Any]] = []
    arm_dir = run_root / arm
    arm_dir.mkdir(parents=True, exist_ok=True)
    agent_dir = run_root / f"agent-{arm}"

    for task in pack["tasks"]:
        tid = task["id"]
        ws_dir = arm_dir / tid / "workspace"
        if ws_dir.exists():
            shutil.rmtree(ws_dir)
        ws_dir.mkdir(parents=True, exist_ok=True)

        for rel, content in task["workspace_files"].items():
            dest = ws_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

        protected_before = {
            rel: _sha256_file(ws_dir / rel) for rel in task["protected_files"]
        }

        if task_runner is not None:
            resp = task_runner(
                arm=arm,
                base_url=base_url,
                model=model_id,
                task=task,
                ws_dir=ws_dir,
            )
        elif config.runner == "pi_cli":
            resp = _invoke_pi_cli(
                pi_binary=config.pi_binary,
                base_url=base_url,
                model=model_id,
                auth_env=auth_env,
                task=task,
                ws_dir=ws_dir,
                agent_dir=agent_dir,
                default_effort=config.reasoning_effort,
                default_max_output=config.max_output_cap,
                timeout_seconds=config.timeout_seconds,
            )
        else:
            resp = _invoke_direct_openai(
                base_url=base_url,
                model=model_id,
                auth_env=auth_env,
                task=task,
                ws_dir=ws_dir,
                default_effort=config.reasoning_effort,
                default_max_output=config.max_output_cap,
                timeout_seconds=config.timeout_seconds,
            )

        grade = grade_task_result(
            task=task,
            ws_dir=ws_dir,
            protected_before=protected_before,
            visible_text=str(resp.get("visible_text") or ""),
            reasoning_text=str(resp.get("reasoning_text") or ""),
            parsed_tool_calls=resp.get("parsed_tool_calls") or [],
            timed_out=bool(resp.get("timed_out", False)),
            timeout_seconds=config.timeout_seconds,
        )
        if not resp.get("ok") and resp.get("error"):
            grade["passed"] = False
            if str(resp["error"]) not in grade["failures"]:
                grade["failures"].append(str(resp["error"]))

        task_records.append(
            {
                "task_id": tid,
                "category": task["category"],
                "passed": bool(grade["passed"]),
                "failures": grade["failures"],
                "tamper_detected": grade["tamper_detected"],
                "tampered_files": grade["tampered_files"],
                "tool_leakage_detected": grade["tool_leakage_detected"],
                "tool_leakage_matches": grade["tool_leakage_matches"],
                "repetition_loop_detected": grade["repetition_loop_detected"],
                "elapsed_s": float(resp.get("elapsed_s") or 0.0),
                "prompt_tok_count": int(resp.get("prompt_tok_count") or 0),
                "completion_tok_count": int(resp.get("completion_tok_count") or 0),
                "visible_preview": str(resp.get("visible_text") or "").strip()[:500],
            }
        )

    total = len(task_records)
    passed_count = sum(1 for r in task_records if r["passed"])
    return {
        "arm": arm,
        "model_id": model_id,
        "base_url": base_url,
        "passed_count": passed_count,
        "total_tasks": total,
        "pass_rate": round(passed_count / total, 4) if total else 0.0,
        "tool_leakage_events": sum(1 for r in task_records if r["tool_leakage_detected"]),
        "repetition_loop_events": sum(1 for r in task_records if r["repetition_loop_detected"]),
        "tampered_file_events": sum(1 for r in task_records if r["tamper_detected"]),
        "prompt_tok_count": sum(r["prompt_tok_count"] for r in task_records),
        "completion_tok_count": sum(r["completion_tok_count"] for r in task_records),
        "total_elapsed_s": round(sum(r["elapsed_s"] for r in task_records), 3),
        "tasks": task_records,
    }


def _tail_file(path: Path, limit: int = 800) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if len(text) <= limit:
        return text
    return "...(truncated)\n" + text[-limit:]


def _wait_server_ready(
    base_url: str,
    *,
    proc: subprocess.Popen[str],
    expected_models: list[str],
    log_path: Path,
    timeout_s: int,
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    root_url = base_url.rstrip("/")
    if root_url.endswith("/v1"):
        root_url = root_url[:-3]
    health_url = root_url + "/health"
    deadline = monotonic() + timeout_s
    while monotonic() < deadline:
        if proc.poll() is not None:
            raise EvalExecutionError(
                f"A/B server exited prematurely with code {proc.returncode}: {_tail_file(log_path)}"
            )
        try:
            status, body = _http_json(health_url, timeout=3.0)
            if (
                status == 200
                and body.get("status") == "ok"
                and body.get("models") == expected_models
                and proc.poll() is None
            ):
                return
        except (OSError, http.client.HTTPException, urllib.error.URLError, EvalConfigError):
            pass
        time.sleep(0.5)
    raise EvalExecutionError(
        f"A/B server did not become healthy within {timeout_s}s at {health_url}: {_tail_file(log_path)}"
    )


def _escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def render_comparison_report(summary: Mapping[str, Any]) -> str:
    """Validate summary structure and render a concise Markdown A/B scorecard report."""
    if not isinstance(summary, Mapping) or summary.get("schema_version") != AB_EVAL_SCHEMA:
        raise EvalConfigError("unsupported comparison summary schema")
    arm_summaries = summary.get("arm_summaries")
    if not isinstance(arm_summaries, Mapping):
        raise EvalConfigError("comparison summary 'arm_summaries' must be an object")
    arms_raw = summary.get("arms")
    if arms_raw is not None:
        if not isinstance(arms_raw, list) or not all(isinstance(a, str) for a in arms_raw):
            raise EvalConfigError("comparison summary 'arms' must be a list of strings")
        arms = list(arms_raw)
    else:
        arms = [str(k) for k in arm_summaries]

    deltas = summary.get("deltas")
    if deltas is not None and not isinstance(deltas, Mapping):
        raise EvalConfigError("comparison summary 'deltas' must be an object")

    lines = [
        f"# Anvil Forge 3-Arm A/B Evaluation Report (`{_escape_md_cell(str(summary.get('eval_id', 'eval')))}`)",
        "",
        f"- **Schema:** `{summary.get('schema_version')}`",
        f"- **Task pack:** `{_escape_md_cell(str(summary.get('task_pack_path', '')))}` "
        f"(`sha256:{str(summary.get('task_pack_sha256', ''))[:12]}`)",
        f"- **Runner / effort:** `{_escape_md_cell(str(summary.get('runner', '')))}` / "
        f"`reasoning_effort={_escape_md_cell(str(summary.get('reasoning_effort', '')))}`",
        "",
        "## Arm Summary",
        "",
        "| Arm | Model ID | Pass | Pass Rate | Leakage | Rep Loops | Tampered | Elapsed (s) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for arm in arms:
        rec = arm_summaries.get(arm)
        if not isinstance(rec, Mapping):
            continue
        pass_rate_raw = rec.get("pass_rate", 0.0)
        if isinstance(pass_rate_raw, bool) or not isinstance(pass_rate_raw, (int, float)):
            raise EvalConfigError(f"arm_summaries[{arm!r}].pass_rate must be numeric")
        tasks_list = rec.get("tasks") or []
        if not isinstance(tasks_list, list):
            raise EvalConfigError(f"arm_summaries[{arm!r}].tasks must be a list")
        lines.append(
            f"| `{_escape_md_cell(arm)}` | `{_escape_md_cell(str(rec.get('model_id')))}` | "
            f"{rec.get('passed_count', 0)}/{rec.get('total_tasks', 0)} | "
            f"{float(pass_rate_raw):.1%} | "
            f"{rec.get('tool_leakage_events', 0)} | "
            f"{rec.get('repetition_loop_events', 0)} | "
            f"{rec.get('tampered_file_events', 0)} | "
            f"{rec.get('total_elapsed_s', 0.0)} |"
        )

    if deltas:
        lines.extend(["", "## Paired Deltas", ""])
        for k, v in sorted(deltas.items()):
            lines.append(f"- **{_escape_md_cell(str(k))}:** `{_escape_md_cell(str(v))}`")

    lines.extend(["", "## Per-Task Matrix", ""])
    all_task_ids: list[str] = []
    for arm in arms:
        rec = arm_summaries.get(arm)
        if isinstance(rec, Mapping):
            for idx, t in enumerate(rec.get("tasks") or []):
                if not isinstance(t, Mapping):
                    raise EvalConfigError(f"arm_summaries[{arm!r}].tasks[{idx}] must be an object")
                tid = str(t.get("task_id") or "")
                if tid and tid not in all_task_ids:
                    all_task_ids.append(tid)

    lines.append("| Task ID | " + " | ".join(f"`{_escape_md_cell(a)}`" for a in arms) + " |")
    lines.append("| --- | " + " | ".join(":---:" for _ in arms) + " |")
    for tid in all_task_ids:
        cells: list[str] = []
        for arm in arms:
            rec = arm_summaries.get(arm)
            if not isinstance(rec, Mapping):
                cells.append("N/A")
                continue
            match = next((t for t in (rec.get("tasks") or []) if t.get("task_id") == tid), None)
            if match is None:
                cells.append("N/A")
            elif match.get("passed"):
                cells.append("PASS")
            else:
                reason = _escape_md_cell(", ".join(str(f) for f in (match.get("failures") or [])))[:48]
                cells.append(f"FAIL ({reason})" if reason else "FAIL")
        lines.append(f"| `{_escape_md_cell(tid)}` | " + " | ".join(cells) + " |")

    lines.append("")
    return "\n".join(lines)


def _compute_candidate_pass(arm_summaries: Mapping[str, Mapping[str, Any]], arms: Sequence[str]) -> bool:
    if "adapter_bf16" in arm_summaries:
        cand = arm_summaries["adapter_bf16"]
        cand_ok = (
            cand["passed_count"] == cand["total_tasks"]
            and cand["tampered_file_events"] == 0
            and cand["tool_leakage_events"] == 0
        )
        if not cand_ok:
            return False
        if "base_bf16" in arm_summaries:
            return float(cand["pass_rate"]) >= float(arm_summaries["base_bf16"]["pass_rate"])
        return True
    return all(
        arm_summaries[a]["passed_count"] == arm_summaries[a]["total_tasks"]
        and arm_summaries[a]["tampered_file_events"] == 0
        for a in arms
        if a in arm_summaries
    )


def run_ab_eval(
    config: EvalConfig,
    *,
    dry_run: bool = False,
    _task_runner: Callable[..., dict[str, Any]] | None = None,
    _maintenance_runner: Callable[..., dict[str, Any]] | None = None,
    _monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run 3-arm A/B evaluation with maintenance-window safety and independent grading."""
    t0 = _monotonic()
    started_at = _utc_now_iso()
    validate_eval_config(config)
    pack = load_task_pack(config.task_pack_path)

    maint_spec = (
        load_maintenance_config(config.maintenance_config_path)
        if config.maintenance_config_path is not None
        else None
    )

    out_dir = Path(config.output_dir)
    summary_path = out_dir / "comparison-summary.json"
    report_path = out_dir / "comparison-report.md"
    server_log_path = out_dir / "ab-server.log"
    run_id = uuid.uuid4().hex

    max_task_cap = max(
        [config.max_output_cap] + [int(t["max_output_cap"]) for t in pack["tasks"] if t.get("max_output_cap")]
    )

    server_args_preview: list[str] = []
    if ("base_bf16" in config.arms or "adapter_bf16" in config.arms) and config.ab_server_base_url is None:
        server_args_preview = [
            str(config.trainer_python),
            str(_AB_SERVER_SCRIPT),
            "--host",
            "127.0.0.1",
            "--port",
            str(config.ab_server_port),
            "--base-model",
            str(config.base_model_path),
            "--adapter-dir",
            str(config.adapter_dir),
            "--base-model-id",
            config.base_model_id,
            "--adapter-model-id",
            config.adapter_model_id,
            "--max-tokens-cap",
            str(max_task_cap),
        ]
        if config.base_model_revision is not None:
            server_args_preview.extend(["--base-model-revision", config.base_model_revision])

    if dry_run:
        return {
            "schema_version": AB_EVAL_SCHEMA,
            "run_id": run_id,
            "eval_id": config.eval_id,
            "ok": True,
            "status": "dry_run",
            "dry_run": True,
            "started_at_utc": started_at,
            "elapsed_ms": int((_monotonic() - t0) * 1000),
            "config": config.as_dict(),
            "task_pack": {
                "pack_id": pack["pack_id"],
                "task_pack_path": pack["task_pack_path"],
                "task_pack_sha256": pack["task_pack_sha256"],
                "task_count": pack["task_count"],
            },
            "server_args": server_args_preview,
            "summary_path": str(summary_path),
            "report_path": str(report_path),
            "summary_written": False,
        }

    out_dir.mkdir(parents=True, exist_ok=True)
    run_root = out_dir / "workspaces"
    arm_summaries: dict[str, dict[str, Any]] = {}
    maint_result: dict[str, Any] | None = None
    exec_error: str | None = None

    # Arm A (`live_serve`) ALWAYS runs before GPU maintenance unloads live serves.
    if "live_serve" in config.arms:
        try:
            arm_summaries["live_serve"] = _evaluate_arm(
                arm="live_serve",
                base_url=str(config.live_base_url),
                model_id=str(config.live_model),
                auth_env=config.live_auth_env,
                config=config,
                pack=pack,
                run_root=run_root,
                task_runner=_task_runner,
            )
        except Exception as exc:
            exec_error = f"live_serve failed: {exc}"

    bf16_arms = [a for a in ("base_bf16", "adapter_bf16") if a in config.arms]
    if bf16_arms and exec_error is None:

        def _run_bf16_phase() -> dict[str, Any]:
            ab_url = config.ab_server_base_url
            proc: subprocess.Popen[str] | None = None
            log_fh = None
            try:
                if ab_url is None:
                    ab_url = f"http://127.0.0.1:{config.ab_server_port}/v1"
                    log_fh = server_log_path.open("w", encoding="utf-8", errors="replace")
                    proc = subprocess.Popen(
                        server_args_preview,
                        stdout=log_fh,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                    _wait_server_ready(
                        ab_url,
                        proc=proc,
                        expected_models=[config.base_model_id, config.adapter_model_id],
                        log_path=server_log_path,
                        timeout_s=config.ab_server_startup_timeout_seconds,
                        monotonic=_monotonic,
                    )
                for bf_arm in bf16_arms:
                    mid = config.base_model_id if bf_arm == "base_bf16" else config.adapter_model_id
                    arm_summaries[bf_arm] = _evaluate_arm(
                        arm=bf_arm,
                        base_url=ab_url,
                        model_id=mid,
                        auth_env=None,
                        config=config,
                        pack=pack,
                        run_root=run_root,
                        task_runner=_task_runner,
                    )
                return {"ok": True, "returncode": 0}
            finally:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                if log_fh is not None:
                    log_fh.close()

        if maint_spec is not None:
            runner_fn = _maintenance_runner or run_maintenance_window
            maint_result = runner_fn(
                maint_spec,
                dry_run=False,
                workload_fn=_run_bf16_phase,
            )
            if not maint_result.get("ok"):
                w_res = maint_result.get("workload_result") or {}
                exec_error = w_res.get("error") or f"maintenance status={maint_result.get('status')}"
        else:
            try:
                _run_bf16_phase()
            except Exception as exc:
                exec_error = str(exc)

    deltas: dict[str, Any] = {}
    if "base_bf16" in arm_summaries and "adapter_bf16" in arm_summaries:
        b = arm_summaries["base_bf16"]
        a = arm_summaries["adapter_bf16"]
        deltas["adapter_vs_base_pass_delta"] = round(a["pass_rate"] - b["pass_rate"], 4)
        deltas["adapter_vs_base_passed_diff"] = int(a["passed_count"]) - int(b["passed_count"])
        deltas["adapter_vs_base_leakage_diff"] = int(a["tool_leakage_events"]) - int(
            b["tool_leakage_events"]
        )
    if "live_serve" in arm_summaries and "adapter_bf16" in arm_summaries:
        lv = arm_summaries["live_serve"]
        a = arm_summaries["adapter_bf16"]
        deltas["adapter_vs_live_pass_delta"] = round(a["pass_rate"] - lv["pass_rate"], 4)

    all_arms_evaluated = (exec_error is None) and all(a in arm_summaries for a in config.arms)
    overall_ok = all_arms_evaluated and (maint_result is None or bool(maint_result.get("restoration_ok", True)))

    summary: dict[str, Any] = {
        "schema_version": AB_EVAL_SCHEMA,
        "run_id": run_id,
        "eval_id": config.eval_id,
        "ok": overall_ok,
        "status": "completed" if overall_ok else "failed",
        "dry_run": False,
        "error": exec_error,
        "started_at_utc": started_at,
        "completed_at_utc": _utc_now_iso(),
        "elapsed_ms": int((_monotonic() - t0) * 1000),
        "runner": config.runner,
        "reasoning_effort": config.reasoning_effort,
        "arms": list(config.arms),
        "task_pack_id": pack["pack_id"],
        "task_pack_path": pack["task_pack_path"],
        "task_pack_sha256": pack["task_pack_sha256"],
        "arm_summaries": arm_summaries,
        "deltas": deltas,
        "maintenance_result": maint_result,
        "config": config.as_dict(),
        "summary_path": str(summary_path),
        "report_path": str(report_path),
        "summary_written": True,
        "scorecard_attached": False,
    }

    report_md = render_comparison_report(summary)
    _atomic_write_text(report_path, report_md)
    _atomic_write_json(summary_path, summary)

    if overall_ok and config.adapter_id is not None:
        summary_sha = _sha256_file(summary_path)
        report_sha = _sha256_file(report_path)
        candidate_passed = _compute_candidate_pass(arm_summaries, config.arms)
        next_state = (
            "qualified"
            if (config.qualify_on_pass and "adapter_bf16" in arm_summaries and candidate_passed)
            else None
        )

        metrics_payload: dict[str, Any] = {"deltas": deltas, "arms": {}}
        for arm_name, arm_rec in arm_summaries.items():
            metrics_payload["arms"][arm_name] = {
                "pass_rate": arm_rec["pass_rate"],
                "passed_count": arm_rec["passed_count"],
                "total_tasks": arm_rec["total_tasks"],
                "tool_leakage_events": arm_rec["tool_leakage_events"],
                "repetition_loop_events": arm_rec["repetition_loop_events"],
                "tampered_file_events": arm_rec["tampered_file_events"],
                "total_elapsed_s": arm_rec["total_elapsed_s"],
            }

        attach_eval_scorecard(
            config.adapter_id,
            {
                "eval_id": config.eval_id,
                "summary_path": summary_path,
                "summary_sha256": summary_sha,
                "report_path": report_path,
                "report_sha256": report_sha,
                "task_pack": pack["pack_id"],
                "arms": list(config.arms),
                "passed": candidate_passed,
                "recorded_at": summary["completed_at_utc"],
                "metrics": metrics_payload,
            },
            registry_path=config.registry_path,
            lifecycle_state=next_state,
        )
        summary["scorecard_attached"] = True
        _atomic_write_json(summary_path, summary)

    return summary

"""Configuration loader and schema validator for ``anvil-serving datasets``."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import sys
import tomllib
from typing import Any

from .plugins import (
    BUILTIN_EXPORTERS,
    BUILTIN_PLUGINS,
    PLUGIN_PROTOCOL_VERSION,
)

DEFAULT_SOURCES = ("pi", "hermes")
SUPPORTED_SOURCES = ("pi", "hermes", "claude", "codex", "jsonl", "anvil_docs", "anvil_state")
DEFAULT_OUT_DIR = Path.home() / ".anvil-serving" / "datasets" / "default"
DEFAULT_PI_DIR = Path.home() / ".pi" / "agent" / "sessions"
DEFAULT_HERMES_DB = Path.home() / ".hermes" / "state.db"
DEFAULT_CLAUDE_DIR = Path.home() / ".claude" / "projects"
DEFAULT_CODEX_DIR = Path.home() / ".codex" / "sessions"
DEFAULT_ANVIL_STATE_PATH = Path.home() / ".anvil" / "workspaces"
_DEFAULT_SOURCE_PATHS: dict[str, Path] = {
    "pi": DEFAULT_PI_DIR,
    "hermes": DEFAULT_HERMES_DB,
    "claude": DEFAULT_CLAUDE_DIR,
    "codex": DEFAULT_CODEX_DIR,
    "anvil_state": DEFAULT_ANVIL_STATE_PATH,
}
_ANVIL_STATE_VALID_KINDS = {"prd_to_tasks", "task_to_evidence", "review_verdict"}


class DatasetConfigError(ValueError):
    """Raised when a dataset pipeline TOML config or CLI spec is invalid."""


def _strict_int(
    value: Any,
    *,
    name: str,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DatasetConfigError(f"{name} must be an integer, got {type(value).__name__}")
    if min_val is not None and value < min_val:
        raise DatasetConfigError(f"{name} must be >= {min_val}, got {value}")
    if max_val is not None and value > max_val:
        raise DatasetConfigError(f"{name} must be <= {max_val}, got {value}")
    return value


def _validate_str_list(
    cfg: dict[str, Any],
    key: str,
    owner_name: str,
    *,
    allow_empty_str: bool = True,
    owner_kind: str = "plugin",
) -> None:
    if key not in cfg:
        return
    val = cfg[key]
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise DatasetConfigError(
            f"{owner_kind} {owner_name!r} config.{key} must be a list of strings"
        )
    if not allow_empty_str and any(not x.strip() for x in val):
        raise DatasetConfigError(
            f"{owner_kind} {owner_name!r} config.{key} items must be non-empty strings"
        )


def _validate_bool_opt(
    cfg: dict[str, Any],
    key: str,
    owner_name: str,
    *,
    owner_kind: str = "plugin",
) -> None:
    if key in cfg and not isinstance(cfg[key], bool):
        raise DatasetConfigError(
            f"{owner_kind} {owner_name!r} config.{key} must be a boolean, got {type(cfg[key]).__name__}"
        )


def _validate_finite_unit_float(cfg: dict[str, Any], key: str, plugin_id: str) -> None:
    if key not in cfg:
        return
    val = cfg[key]
    if (
        isinstance(val, bool)
        or not isinstance(val, (int, float))
        or not math.isfinite(float(val))
        or float(val) < 0.0
        or float(val) > 1.0
    ):
        raise DatasetConfigError(
            f"plugin {plugin_id!r} config.{key} must be a finite number in [0.0, 1.0]"
        )


def _validate_plugin_config(pid: str, cfg: dict[str, Any]) -> None:
    allowed_keys_by_plugin: dict[str, set[str]] = {
        "model_allowlist": {"allow_exact", "allow_prefixes", "deny_patterns"},
        "thinking_loop": {
            "mode",
            "min_chars",
            "max_truncated_thinking_chars",
            "chunk_dup_threshold",
            "ngram_dup_threshold",
            "min_compression_ratio",
        },
        "turn_hygiene": {"max_total_chars"},
        "redact_secrets": set(),
        "quality_filter": {
            "min_assistant_turns",
            "max_tool_error_ratio",
            "require_final_assistant_text",
            "require_any_keywords",
            "exclude_any_keywords",
        },
        "dedup_sessions": {"include_system"},
        "turn_chunker": {
            "max_chunk_chars",
            "overlap_turns",
            "min_chunk_assistant_turns",
        },
        "harness_balance": {"max_per_harness"},
        "tool_schemas": {
            "use_builtin_presets",
            "attach_by_harness",
            "overwrite_existing",
            "only_if_tool_calls_present",
        },
        "multimodal_policy": {"policy"},
    }
    if pid in allowed_keys_by_plugin:
        unknown = sorted(set(cfg) - allowed_keys_by_plugin[pid])
        if unknown:
            raise DatasetConfigError(
                f"plugin {pid!r} has unknown config key(s): {', '.join(unknown)}"
            )

    if pid == "model_allowlist":
        for k in ("allow_exact", "allow_prefixes", "deny_patterns"):
            _validate_str_list(cfg, k, pid, allow_empty_str=False)
    elif pid == "thinking_loop":
        if "mode" in cfg:
            mode = cfg["mode"]
            if not isinstance(mode, str) or mode not in {"drop_session", "drop_turn"}:
                raise DatasetConfigError(
                    f"plugin {pid!r} config.mode must be 'drop_session' or 'drop_turn'"
                )
        for int_key in ("min_chars", "max_truncated_thinking_chars"):
            if int_key in cfg:
                _strict_int(
                    cfg[int_key],
                    name=f"plugin {pid!r} config.{int_key}",
                    min_val=1,
                )
        for float_key in (
            "chunk_dup_threshold",
            "ngram_dup_threshold",
            "min_compression_ratio",
        ):
            _validate_finite_unit_float(cfg, float_key, pid)
    elif pid == "turn_hygiene":
        if "max_total_chars" in cfg:
            _strict_int(
                cfg["max_total_chars"],
                name=f"plugin {pid!r} config.max_total_chars",
                min_val=0,
            )
    elif pid == "quality_filter":
        if "min_assistant_turns" in cfg:
            _strict_int(
                cfg["min_assistant_turns"],
                name=f"plugin {pid!r} config.min_assistant_turns",
                min_val=1,
            )
        _validate_finite_unit_float(cfg, "max_tool_error_ratio", pid)
        _validate_bool_opt(cfg, "require_final_assistant_text", pid)
        for k in ("require_any_keywords", "exclude_any_keywords"):
            _validate_str_list(cfg, k, pid, allow_empty_str=False)
    elif pid == "dedup_sessions":
        _validate_bool_opt(cfg, "include_system", pid)
    elif pid == "turn_chunker":
        if "max_chunk_chars" in cfg:
            _strict_int(
                cfg["max_chunk_chars"],
                name=f"plugin {pid!r} config.max_chunk_chars",
                min_val=512,
            )
        if "overlap_turns" in cfg:
            _strict_int(
                cfg["overlap_turns"],
                name=f"plugin {pid!r} config.overlap_turns",
                min_val=0,
                max_val=10,
            )
        if "min_chunk_assistant_turns" in cfg:
            _strict_int(
                cfg["min_chunk_assistant_turns"],
                name=f"plugin {pid!r} config.min_chunk_assistant_turns",
                min_val=1,
            )
    elif pid == "harness_balance":
        if "max_per_harness" in cfg:
            caps = cfg["max_per_harness"]
            if not isinstance(caps, dict):
                raise DatasetConfigError(
                    f"plugin {pid!r} config.max_per_harness must be a table of harness -> int"
                )
            for h_key, cap_val in caps.items():
                if not isinstance(h_key, str) or not h_key.strip():
                    raise DatasetConfigError(
                        f"plugin {pid!r} config.max_per_harness keys must be non-empty strings"
                    )
                _strict_int(
                    cap_val,
                    name=f"plugin {pid!r} config.max_per_harness[{h_key!r}]",
                    min_val=1,
                )
    elif pid == "tool_schemas":
        for bk in ("use_builtin_presets", "overwrite_existing", "only_if_tool_calls_present"):
            _validate_bool_opt(cfg, bk, pid)
        if "attach_by_harness" in cfg:
            abh = cfg["attach_by_harness"]
            if not isinstance(abh, dict):
                raise DatasetConfigError(
                    f"plugin {pid!r} config.attach_by_harness must be a table of harness -> list[dict]"
                )
            for h_key, tools_val in abh.items():
                if not isinstance(h_key, str) or not h_key.strip():
                    raise DatasetConfigError(
                        f"plugin {pid!r} config.attach_by_harness keys must be non-empty strings"
                    )
                if not isinstance(tools_val, list) or not all(
                    isinstance(t, dict) and t for t in tools_val
                ):
                    raise DatasetConfigError(
                        f"plugin {pid!r} config.attach_by_harness[{h_key!r}] must be a list of tool objects"
                    )
    elif pid == "multimodal_policy":
        if "policy" in cfg:
            pol = cfg["policy"]
            if not isinstance(pol, str) or pol not in {
                "strip_with_placeholder",
                "drop_session",
                "preserve_metadata",
            }:
                raise DatasetConfigError(
                    f"plugin {pid!r} config.policy must be 'strip_with_placeholder', 'drop_session', or 'preserve_metadata'"
                )


def _resolve_path(raw: str, base_dir: Path | None) -> str:
    p = Path(raw).expanduser()
    if not p.is_absolute() and base_dir is not None:
        return str((base_dir / p).resolve())
    return str(p)


def _resolve_command_arg(part: str, *, is_exe: bool, base_dir: Path | None) -> str:
    if part.startswith("~"):
        return str(Path(part).expanduser())
    if base_dir is None:
        return part
    if part.startswith(("./", "../")):
        return str((base_dir / part).resolve())
    if not is_exe and ("/" in part or part.endswith((".py", ".sh"))):
        candidate = base_dir / part
        if candidate.exists():
            return str(candidate.resolve())
    if is_exe and "/" in part:
        p = Path(part)
        if not p.is_absolute():
            return str((base_dir / p).resolve())
    return part


def _validate_source_config(kind: str, cfg: dict[str, Any]) -> None:
    allowed_keys_by_source: dict[str, set[str]] = {
        "pi": set(),
        "hermes": set(),
        "claude": {"strip_cloud_thinking", "include_sidechains"},
        "codex": set(),
        "jsonl": {"default_model"},
        "anvil_docs": {"min_section_chars"},
        "anvil_state": {
            "kinds",
            "exclude_workspace_prefixes",
            "include_workspaces",
            "exclude_prds",
            "max_excerpt_chars",
        },
    }
    allowed = allowed_keys_by_source.get(kind, set())
    unknown = sorted(set(cfg) - allowed)
    if unknown:
        raise DatasetConfigError(
            f"source {kind!r} has unknown config key(s): {', '.join(unknown)}"
        )

    if kind == "claude":
        for bk in ("strip_cloud_thinking", "include_sidechains"):
            _validate_bool_opt(cfg, bk, kind, owner_kind="source")
    elif kind == "jsonl":
        if "default_model" in cfg:
            dm = cfg["default_model"]
            if not isinstance(dm, str) or not dm.strip():
                raise DatasetConfigError(
                    "source 'jsonl' config.default_model must be a non-empty string"
                )
    elif kind == "anvil_docs":
        if "min_section_chars" in cfg:
            _strict_int(
                cfg["min_section_chars"],
                name="source 'anvil_docs' config.min_section_chars",
                min_val=1,
            )
    elif kind == "anvil_state":
        if "kinds" in cfg:
            _validate_str_list(cfg, "kinds", kind, allow_empty_str=False, owner_kind="source")
            if not cfg["kinds"]:
                raise DatasetConfigError(
                    "source 'anvil_state' config.kinds must be a non-empty list"
                )
            bad = sorted(set(cfg["kinds"]) - _ANVIL_STATE_VALID_KINDS)
            if bad:
                raise DatasetConfigError(
                    f"source 'anvil_state' config.kinds has unsupported value(s): {', '.join(bad)}"
                )
        for sk in ("exclude_workspace_prefixes", "include_workspaces", "exclude_prds"):
            _validate_str_list(cfg, sk, kind, allow_empty_str=False, owner_kind="source")
        if "max_excerpt_chars" in cfg:
            _strict_int(
                cfg["max_excerpt_chars"],
                name="source 'anvil_state' config.max_excerpt_chars",
                min_val=100,
            )


@dataclass(frozen=True)
class SourceConfig:
    kind: str
    path: str
    limit: int | None = None
    config: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"kind": self.kind, "path": self.path}
        if self.limit is not None:
            data["limit"] = self.limit
        if self.config:
            data["config"] = dict(self.config)
        return data


@dataclass(frozen=True)
class PluginConfig:
    id: str
    stage: str
    kind: str
    version: str = "1.0.0"
    command: tuple[str, ...] = ()
    config: dict[str, Any] = field(default_factory=dict)
    timeout_ms: int = 30_000

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "stage": self.stage,
            "kind": self.kind,
            "version": self.version,
            "command": list(self.command),
            "config": dict(self.config),
            "timeout_ms": self.timeout_ms,
        }

    def as_display_dict(self) -> dict[str, Any]:
        """CLI-safe projection using ``exec_argv`` to avoid envelope key redaction."""
        return {
            "id": self.id,
            "stage": self.stage,
            "kind": self.kind,
            "version": self.version,
            "exec_argv": list(self.command),
            "config": dict(self.config),
            "timeout_ms": self.timeout_ms,
        }


@dataclass(frozen=True)
class TargetConfig:
    engine: str = "flare"
    model_family: str = "qwen4"
    exporter: str = "flare_qwen4_sft"
    val_percent: int = 10

    def as_dict(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "model_family": self.model_family,
            "exporter": self.exporter,
            "val_percent": self.val_percent,
        }


@dataclass(frozen=True)
class DatasetPipelineConfig:
    sources: tuple[SourceConfig, ...]
    plugins: tuple[PluginConfig, ...]
    target: TargetConfig
    out_dir: str

    def config_sha256(self) -> str:
        payload = {
            "protocol": PLUGIN_PROTOCOL_VERSION,
            "sources": [s.as_dict() for s in self.sources],
            "plugins": [p.as_dict() for p in self.plugins],
            "target": self.target.as_dict(),
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def to_run_spec(self, *, dry_run: bool, created_at_utc: str) -> dict[str, Any]:
        return {
            "sources": [s.as_dict() for s in self.sources],
            "plugins": [p.as_dict() for p in self.plugins],
            "target": self.target.as_dict(),
            "out_dir": self.out_dir,
            "config_sha256": self.config_sha256(),
            "dry_run": dry_run,
            "created_at_utc": created_at_utc,
        }


def default_plugins() -> tuple[PluginConfig, ...]:
    return (
        PluginConfig(id="model_allowlist", stage="filter", kind="builtin", version="1.0.0"),
        PluginConfig(id="thinking_loop", stage="filter", kind="builtin", version="1.0.0"),
        PluginConfig(id="turn_hygiene", stage="transform", kind="builtin", version="1.0.0"),
    )


def _parse_plugins(raw_plugins: Any, base_dir: Path | None) -> tuple[PluginConfig, ...]:
    if raw_plugins is None:
        return default_plugins()
    if not isinstance(raw_plugins, list):
        raise DatasetConfigError("[[plugins]] must be an array of tables")

    out: list[PluginConfig] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_plugins):
        if not isinstance(item, dict):
            raise DatasetConfigError(f"plugins[{idx}] must be a table")
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise DatasetConfigError(f"plugins[{idx}].enabled must be a boolean")
        if not enabled:
            continue
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise DatasetConfigError(f"plugins[{idx}] requires a non-empty string 'id'")
        pid = raw_id.strip()
        if pid in seen_ids:
            raise DatasetConfigError(f"duplicate plugin id {pid!r}")
        seen_ids.add(pid)

        raw_kind = item.get("kind", "builtin")
        if not isinstance(raw_kind, str) or raw_kind.strip() not in {"builtin", "exec"}:
            raise DatasetConfigError(f"plugin {pid!r} has unsupported kind {raw_kind!r}")
        kind = raw_kind.strip()

        raw_ver = item.get("version", "1.0.0")
        if not isinstance(raw_ver, str) or not raw_ver.strip():
            raise DatasetConfigError(f"plugin {pid!r} 'version' must be a non-empty string")
        version = raw_ver.strip()

        if kind == "builtin":
            if pid not in BUILTIN_PLUGINS:
                raise DatasetConfigError(f"unknown builtin plugin {pid!r}")
            meta = BUILTIN_PLUGINS[pid]
            raw_stage = item.get("stage", meta["stage"])
            if not isinstance(raw_stage, str) or raw_stage.strip() != meta["stage"]:
                raise DatasetConfigError(
                    f"builtin plugin {pid!r} stage must be {meta['stage']!r}, got {raw_stage!r}"
                )
            stage = meta["stage"]
            version = str(item.get("version", meta["version"])).strip() or str(meta["version"])
            command: tuple[str, ...] = ()
        else:
            raw_stage = item.get("stage", "filter")
            if not isinstance(raw_stage, str) or raw_stage.strip() not in {"filter", "transform"}:
                raise DatasetConfigError(
                    f"exec plugin {pid!r} stage must be 'filter' or 'transform', got {raw_stage!r}"
                )
            stage = raw_stage.strip()
            raw_cmd = item.get("command")
            if not isinstance(raw_cmd, list) or not raw_cmd or not all(
                isinstance(c, str) and c for c in raw_cmd
            ):
                raise DatasetConfigError(
                    f"exec plugin {pid!r} requires a non-empty string list 'command'"
                )
            command = tuple(
                _resolve_command_arg(part, is_exe=(part_idx == 0), base_dir=base_dir)
                for part_idx, part in enumerate(raw_cmd)
            )

        cfg = item.get("config", {})
        if not isinstance(cfg, dict):
            raise DatasetConfigError(f"plugin {pid!r} 'config' must be a table")
        if kind == "builtin":
            _validate_plugin_config(pid, cfg)

        timeout_ms = _strict_int(
            item.get("timeout_ms", 30_000),
            name=f"plugins[{idx}].timeout_ms",
            min_val=1,
        )

        out.append(
            PluginConfig(
                id=pid,
                stage=stage,
                kind=kind,
                version=version,
                command=command,
                config=dict(cfg),
                timeout_ms=timeout_ms,
            )
        )
    return tuple(out)


def load_config(
    config_path: str | Path | None = None,
    *,
    sources: list[str] | tuple[str, ...] | None = None,
    pi_dir: str | None = None,
    hermes_db: str | None = None,
    claude_dir: str | None = None,
    codex_dir: str | None = None,
    jsonl_path: str | None = None,
    anvil_docs_dir: str | None = None,
    anvil_state_path: str | None = None,
    out_dir: str | None = None,
    limit: int | None = None,
    val_percent: int | None = None,
    extra_exec_plugins: list[str] | None = None,
) -> DatasetPipelineConfig:
    """Load pipeline config from TOML (optional) and apply deterministic CLI overrides."""
    raw: dict[str, Any] = {}
    base_dir: Path | None = None
    if config_path is not None:
        p = Path(config_path).expanduser()
        if not p.is_file():
            raise DatasetConfigError(f"config file does not exist: {p}")
        base_dir = p.resolve().parent
        try:
            raw = tomllib.loads(p.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise DatasetConfigError(f"failed reading config {p}: {exc}") from exc

    if limit is not None:
        _strict_int(limit, name="--limit", min_val=1)

    raw_target = raw.get("target", {})
    if not isinstance(raw_target, dict):
        raise DatasetConfigError("[target] must be a table")
    raw_engine = raw_target.get("engine", "flare")
    raw_family = raw_target.get("model_family", "qwen4")
    if not isinstance(raw_engine, str) or not raw_engine.strip():
        raise DatasetConfigError("target.engine must be a non-empty string")
    if not isinstance(raw_family, str) or not raw_family.strip():
        raise DatasetConfigError("target.model_family must be a non-empty string")
    raw_exporter = raw_target.get("exporter", "flare_qwen4_sft")
    if not isinstance(raw_exporter, str) or raw_exporter.strip() not in BUILTIN_EXPORTERS:
        raise DatasetConfigError(f"unsupported exporter {raw_exporter!r}")
    exporter = raw_exporter.strip()
    raw_vp = val_percent if val_percent is not None else raw_target.get("val_percent", 10)
    vp = _strict_int(raw_vp, name="target.val_percent", min_val=0, max_val=100)
    target = TargetConfig(
        engine=raw_engine.strip(),
        model_family=raw_family.strip(),
        exporter=exporter,
        val_percent=vp,
    )

    if out_dir is not None:
        if not isinstance(out_dir, str) or not out_dir.strip():
            raise DatasetConfigError("--out-dir must be a non-empty string")
        resolved_out = _resolve_path(out_dir, None)
    elif raw.get("out_dir") is not None:
        if not isinstance(raw["out_dir"], str) or not raw["out_dir"].strip():
            raise DatasetConfigError("out_dir must be a non-empty string")
        resolved_out = _resolve_path(raw["out_dir"], base_dir)
    else:
        resolved_out = str(DEFAULT_OUT_DIR)

    raw_sources = raw.get("sources")
    source_list: list[SourceConfig] = []
    seen_sources: set[str] = set()
    overrides: dict[str, str | None] = {
        "pi": pi_dir,
        "hermes": hermes_db,
        "claude": claude_dir,
        "codex": codex_dir,
        "jsonl": jsonl_path,
        "anvil_docs": anvil_docs_dir,
        "anvil_state": anvil_state_path,
    }

    def _resolve_source_path_for(
        kind: str, entry: dict[str, Any], path_override: str | None
    ) -> tuple[str, Path | None]:
        if path_override is not None:
            return path_override, None
        if entry.get("path") is not None:
            return str(entry["path"]), base_dir
        default_path = _DEFAULT_SOURCE_PATHS.get(kind)
        if default_path is not None:
            return str(default_path), None
        raise DatasetConfigError(
            f"source {kind!r} requires an explicit path in [[sources]] or CLI override"
        )

    def _add_source(
        kind: str,
        raw_path: str,
        lim_val: Any,
        path_base: Path | None,
        raw_cfg: Any,
    ) -> None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise DatasetConfigError(f"sources[{kind}].path must be a non-empty string")
        if kind in seen_sources:
            raise DatasetConfigError(f"duplicate source kind {kind!r}")
        seen_sources.add(kind)
        parsed_lim = (
            _strict_int(lim_val, name=f"sources[{kind}].limit", min_val=1)
            if lim_val is not None
            else None
        )
        src_cfg = {} if raw_cfg is None else raw_cfg
        if not isinstance(src_cfg, dict):
            raise DatasetConfigError(f"sources[{kind}].config must be a table")
        _validate_source_config(kind, src_cfg)
        source_list.append(
            SourceConfig(
                kind=kind,
                path=_resolve_path(raw_path, path_base),
                limit=parsed_lim,
                config=dict(src_cfg),
            )
        )

    if sources is not None:
        selected = [s.strip().lower() for s in sources if s.strip()]
        if not selected:
            raise DatasetConfigError("--sources cannot be empty")
        toml_by_kind: dict[str, dict[str, Any]] = {}
        if isinstance(raw_sources, list):
            for entry in raw_sources:
                if isinstance(entry, dict) and entry.get("kind"):
                    toml_by_kind[str(entry["kind"]).strip().lower()] = entry
        for kind in selected:
            if kind not in SUPPORTED_SOURCES:
                raise DatasetConfigError(
                    f"unsupported source kind {kind!r}; expected one of {', '.join(SUPPORTED_SOURCES)}"
                )
            base_entry = toml_by_kind.get(kind, {})
            src_path, pbase = _resolve_source_path_for(kind, base_entry, overrides.get(kind))
            src_lim = limit if limit is not None else base_entry.get("limit")
            _add_source(kind, src_path, src_lim, pbase, base_entry.get("config"))
    elif raw_sources is not None:
        if not isinstance(raw_sources, list):
            raise DatasetConfigError("[[sources]] must be an array of tables")
        for idx, entry in enumerate(raw_sources):
            if not isinstance(entry, dict):
                raise DatasetConfigError(f"sources[{idx}] must be a table")
            enabled = entry.get("enabled", True)
            if not isinstance(enabled, bool):
                raise DatasetConfigError(f"sources[{idx}].enabled must be a boolean")
            if not enabled:
                continue
            kind = str(entry.get("kind", "")).strip().lower()
            if kind not in SUPPORTED_SOURCES:
                raise DatasetConfigError(f"sources[{idx}] unsupported kind {kind!r}")
            src_path, pbase = _resolve_source_path_for(kind, entry, overrides.get(kind))
            src_lim = limit if limit is not None else entry.get("limit")
            _add_source(kind, src_path, src_lim, pbase, entry.get("config"))
    else:
        for kind in DEFAULT_SOURCES:
            src_path, _ = _resolve_source_path_for(kind, {}, overrides.get(kind))
            _add_source(kind, src_path, limit, None, {})

    if not source_list:
        raise DatasetConfigError("no enabled dataset sources configured")

    plugins = list(_parse_plugins(raw.get("plugins"), base_dir))
    existing_ids = {p.id for p in plugins}
    for idx, cmd_str in enumerate(extra_exec_plugins or ()):
        cleaned = cmd_str.strip()
        if not cleaned:
            raise DatasetConfigError("--exec-plugin cannot be empty")
        pid = f"cli_exec_{idx}"
        while pid in existing_ids:
            pid = f"{pid}_x"
        existing_ids.add(pid)
        resolved = _resolve_path(cleaned, None)
        plugins.append(
            PluginConfig(
                id=pid,
                stage="transform",
                kind="exec",
                version="1.0.0",
                command=(sys.executable, resolved) if cleaned.endswith(".py") else (resolved,),
            )
        )

    return DatasetPipelineConfig(
        sources=tuple(source_list),
        plugins=tuple(plugins),
        target=target,
        out_dir=resolved_out,
    )

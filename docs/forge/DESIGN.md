# Anvil Forge — Architecture, CLI, and Standalone Design

**Anvil Forge** is the data-curation, fine-tuning, adapter-lineage, A/B
evaluation, and candidate-packaging family of Anvil Serving. Today it ships inside
`anvil-serving` under the `datasets` and `forge` command namespaces while
maintaining clean internal seams so it can be extracted into a dedicated
standalone `anvil-forge` repository without rewriting user workflows or
artifact schemas.

Related references:

- [Product family overview](../journeys/anvil-forge.md) and [Product families](../PRODUCT-FAMILIES.md#anvil-forge)
- CLI manuals: [Datasets](../cli/datasets.md) and [Forge](../cli/forge.md)
- Live campaign proof: [2026-12-05 Anvil Forge v2 Qwen4 LoRA & A/B eval finding](../findings/2026-12-05-anvil-forge-qwen4-lora-v2.md)
- Dataset batch engine: `dataset_engine/` (Rust binary with stdlib Python parity)

---

## 1. Core architecture

Anvil Forge treats adapter creation as an auditable, restartable state pipeline
between two strict boundaries:

1. **Upstream curation boundary (`datasets`)**: Reads local trajectories and
   project records in read-only mode, applies deterministic privacy and quality
   filters plus external `exec` plugins, and emits checksummed JSONL splits plus
   an immutable `anvil.dataset.manifest/v1` receipt.
2. **Downstream serving boundary (`forge` -> `Model Serving`)**: Acquires GPUs
   exclusively through managed recipe lifecycle verbs (`models recipes unload`,
   `load`, `status`) and `eval preflight`, records SHA-256 lineage across
   training and merging, evaluates candidates against live serves, and emits an
   isolated `status = "candidate"` TOML file (`anvil-serving.serve-recipes/v1`).
   Promotion to `served` or router traffic remains a separate human-gated step.

```mermaid
flowchart LR
    SRC["Local Sources (pi, hermes, claude, codex, jsonl, anvil_docs, anvil_state)"] --> DS["datasets run (Rust / Python IR + Plugins)"]
    DS --> MAN["Dataset Manifest (anvil.dataset.manifest/v1)"]
    MAN --> TR["forge train run (Isolated PEFT / Unsloth Worker)"]
    MAINT["forge maintenance (Unload -> Workload -> Restore + Preflight)"] -. "exclusive GPU window" .-> TR
    TR --> REG["forge adapters (adapters.json + SHA-256 Lineage)"]
    REG --> EV["forge eval run (3-Arm A/B: Live Serve vs Base vs LoRA)"]
    MAINT -. "exclusive GPU window" .-> EV
    EV --> PKG["forge package run (Merge + Ignition Export + Candidate Recipe)"]
    MAINT -. "exclusive GPU window" .-> PKG
    PKG --> CAND["Isolated candidate-recipe.toml (promotion_applied = false)"]
```

### Core invariants

- **Stdlib-only orchestrator imports**: Neither `anvil_serving/datasets/` nor
  `anvil_serving/forge/` imports heavy ML dependencies (`torch`, `transformers`,
  `peft`, `datasets`, `numpy`) at module import time. Heavy ML work runs in
  isolated subprocess workers (`_train_worker.py`, `_merge_worker.py`) under an
  explicit configured `trainer_python`.
- **Managed custody over raw Docker**: Maintenance wrappers only call
  `anvil-serving models recipes running|unload|load|status` and `anvil-serving eval preflight`.
  Any config requesting `raw_docker`, `docker_command`, `skip_restore`, or
  `shell = true` fails validation offline (`UsageError`, exit code `2`).
- **No silent auto-promotion**: `forge package` refuses shared promoted
  registries (`serve-recipes.toml`, `promoted-recipes.toml`) and any existing
  `verified`, `promoted`, or `[recipe.activation]` recipe even when
  `overwrite_candidate_recipe = true`. Every packaging receipt records
  `promotion_applied = false`.
- **Public/private hygiene**: Tracked configs and findings use synthetic labels
  and `127.0.0.1` loopback URLs; `localhost` fails endpoint validation everywhere,
  evaluation/packaging endpoints reject embedded credentials, query strings, and
  fragments, and unredacted secret/payload keys fail output hygiene checks.

---

## 2. Standalone repository extraction boundary

Anvil Forge is structured so extraction from `anvil-serving` into an independent
`anvil-forge` repository (with a planned standalone `anvil-forge` CLI entrypoint)
requires only swapping a serving-custody/preflight adapter interface.

### Code & asset ownership split

| Responsibility | Owned by standalone `anvil-forge` | Owned by `anvil-serving` (consumed via contract) |
| --- | --- | --- |
| Trajectory extraction, Rust engine, filters, plugin SDK | `dataset_engine/`, `anvil_forge/datasets/` | `anvil-serving datasets` CLI pass-through / integration |
| GPU maintenance window orchestration | `anvil_forge/maintenance.py` via `ServingCustodyAdapter` | `models recipes running/unload/load/status`, `eval preflight` |
| LoRA config/worker, family presets, training receipts | `anvil_forge/config.py`, `trainer.py`, `_train_worker.py` | Base model host paths in private operator storage |
| Adapter catalog, SHA-256 integrity, retirement | `anvil_forge/registry.py`, `adapters.json` | Read-only lineage inspection during promotion review |
| 3-arm A/B eval, local OpenAI server wrapper, graders | `anvil_forge/ab_eval.py`, `ab_server_template.py` | Live FLARE / vLLM serve arm endpoint over `127.0.0.1` |
| Weight merge, Ignition export wrapper, candidate recipe emitter | `anvil_forge/package.py`, `_merge_worker.py` | `eval preflight` gate and `serve_recipes.load_registry()` / `validate_recipe()` (`anvil-serving.serve-recipes/v1`) |

### Seam contracts for decoupling

1. **Serving custody and preflight seam**: Today both `maintenance.py` (for
   `models recipes running|unload|load|status` and post-restore `eval preflight`)
   and `package.py` (`run_packaging` invoking `eval preflight` when
   `run_preflight = true`) shell out to `sys.executable -m anvil_serving.cli`.
   On extraction, both call a `ServingCustodyAdapter` interface backed by either
   the `anvil-serving` subprocess CLI (default), an HTTP/MCP controller client,
   or a no-op local lock adapter when running on a dedicated training node without
   co-resident serves.
2. **Configuration & operator home**: Today Forge stores adapter lineage under
   `ANVIL_SERVING_HOME` (`<home>/forge/adapters.json`, `<home>/forge/`, defaulting
   to `~/.anvil-serving`) and datasets default to `~/.anvil-serving/datasets/default`.
   Upon standalone extraction, a planned `ANVIL_FORGE_HOME` env var can take
   precedence while falling back to `ANVIL_SERVING_HOME` so existing operator
   installations preserve adapter lineage seamlessly.
3. **Candidate recipe handoff**: `forge package` emits pure TOML conforming to
   `anvil-serving.serve-recipes/v1` with `status = "candidate"`, `[recipe.serve]`,
   and `[recipe.lineage]`. No import of `anvil_serving.serve_recipes` is needed
   by the generator, keeping the package boundary completely decoupled.

---

## 3. CLI design specification

Anvil Forge exposes two root command namespaces (`datasets` and `forge`) with
the standard `anvil-serving` JSON envelope (`ok`, `command`, `context`, `data`,
`warnings`, and structured `error` with `class`, `code`, `message`, `details`),
`--dry-run` preview, and `--confirm` mutation gating.

### Command tree

| Namespace | Subcommands | Read vs Mutate | Confirmation Gate |
| --- | --- | --- | --- |
| `datasets` | `plugins`, `validate`, `inspect` | Read / validate | None |
| `datasets` | `run` | Mutating (`--confirm`) | `--dry-run` or `--confirm` |
| `forge maintenance` | `snapshot`, `validate` | Read / validate | None |
| `forge maintenance` | `run` | Mutating (`--confirm`) | `--dry-run` or `--confirm` |
| `forge train` | `validate` | Read / validate | None |
| `forge train` | `run` | Mutating (`--confirm`) | `--dry-run` or `--confirm` |
| `forge adapters` | `list`, `inspect` | Read | None |
| `forge adapters` | `register`, `retire` | Mutating (`--confirm`) | `--dry-run` or `--confirm` |
| `forge eval` | `validate`, `report` | Read / render | None |
| `forge eval` | `run` | Mutating (`--confirm`) | `--dry-run` or `--confirm` |
| `forge package` | `validate` | Read / validate | None |
| `forge package` | `run` | Mutating (`--confirm`) | `--dry-run` or `--confirm` |

### Exit code contract

| Code | Error class | Meaning across Forge commands |
| --- | --- | --- |
| `0` | Success | Command completed, validation passed, or `--dry-run` preview succeeded |
| `1` | `OperatorError` | Runtime execution failure, corrupt registry I/O, worker exit/timeout, `forge adapters inspect` integrity failure, or serves restored after workload error |
| `2` | `UsageError` | Invalid CLI flags, schema/TOML parse error, forbidden safety-bypass config keys, missing inputs, or lineage/digest mismatch at `validate`/`run`/`register` boundaries |
| `3` | `SafetyError` | Mutating action invoked without `--confirm` / `--dry-run` or interactive confirmation declined |
| `5` | `PartialResultError` | GPU workload or teardown succeeded/failed and promoted serve restoration or post-check failed (`restoration_ok = false`) |

---

## 4. Versioned schemas and programmatic API

All library modules return deterministic `dict[str, Any]` payloads (never print
as a side effect) suitable for direct Python consumption, CLI `--json` wrappers,
or thin REST/MCP adapters.

### Schema versions

| Schema identifier | Producer | Role |
| --- | --- | --- |
| `anvil.dataset.ir/v1` | Extractors (`pi`, `hermes`, `claude`, `codex`, `jsonl`, `anvil_docs`, `anvil_state`) | Normalized multi-turn conversation intermediate representation |
| `anvil.dataset.plugin/v1` | External `exec` filter/redactor scripts | Line-delimited JSON stdin/stdout protocol (`transform`) |
| `anvil.dataset.manifest/v1` | `datasets run` | Provenance record with `config_sha256` and per-split SHA-256 digests |
| `anvil.forge.maintenance-receipt/v1` | `forge maintenance run` | Unload order, workload timing/exit, reload/preflight verification, `restoration_ok` |
| `anvil.forge.training-receipt/v1` | `forge train run` | Pinned base model + dataset SHA-256, LoRA hyperparameters, `metrics_path`/`metrics`, and `adapter_digests` |
| `anvil.forge.adapter-registry/v1` | `forge adapters` | Durable registry (`adapters.json`) tracking per-file SHA-256 digests and lifecycle state (`candidate`, `qualified`, `promoted`, `retired`) |
| `anvil.forge.eval-tasks/v1` | `forge eval` | Deterministic evaluation task pack (`expected_substrings`, `expected_any_substrings`, `forbidden_substrings`, `regex_patterns`, `json_required_keys`, `json_expected_values`, `verification_argv`) |
| `anvil.forge.ab-eval/v1` | `forge eval run` | 3-arm comparison metrics (`pass_rate`, `total_elapsed_s`, per-task elapsed/scores) |
| `anvil.forge.merge-metrics/v1` | `forge/_merge_worker.py` | Isolated `merge_and_unload()` execution status, `effective_dtype`, parameter count, and merged file list |
| `anvil.forge.package-receipt/v1` | `forge package run` | Offline merge metrics, exported `.safetensors` SHA-256, `candidate-recipe.toml` SHA-256, `promotion_applied = false` |
| `anvil-serving.serve-recipes/v1` | `forge package run` | Isolated `status = "candidate"` serve recipe ready for `models recipes show/load` |

### Python and future service API contract

| Capability | Stable Python API | Future HTTP / MCP mapping (planned post-extraction) |
| --- | --- | --- |
| Dataset execution | `datasets.runner.run_pipeline(config, engine=..., dry_run=...)` (re-exported as `datasets.run_pipeline`) | `POST /v1/datasets/runs` / `forge_datasets_run` |
| Host snapshot & maintenance | `forge.maintenance.capture_host_snapshot()` / `run_maintenance_window(...)` | `GET /v1/host/snapshot`, `POST /v1/maintenance/windows` |
| Declarative training | `forge.config.load_training_config(...)` / `forge.trainer.run_training(...)` | `POST /v1/train/jobs` / `forge_train_run` |
| Adapter lifecycle registry | `forge.registry.{list_adapters,inspect_adapter,register_adapter,retire_adapter}(...)` | `GET|POST /v1/adapters` / `forge_adapters_*` |
| 3-arm A/B evaluation | `forge.ab_eval.{load_eval_config,run_ab_eval,render_comparison_report}(...)` | `POST /v1/eval/runs` / `forge_eval_run` |
| FLARE / BF16 packaging | `forge.package.{load_package_config,run_packaging}(...)` | `POST /v1/packages` / `forge_package_run` |

Future HTTP/MCP exposure preserves the same safety guarantees: mutations require
explicit confirmation flags, return bounded redacted metadata (no secret values
or unbounded raw logs), and never cross the human promotion boundary.

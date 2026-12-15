# Forge

[CLI overview](../CLI.md) · [Product families](../PRODUCT-FAMILIES.md#anvil-forge) · [Anvil Forge design](../forge/DESIGN.md) · [2026-12-05 v2 campaign finding](../findings/2026-12-05-anvil-forge-qwen4-lora-v2.md)

`anvil-serving forge` provides managed training and evaluation lifecycle
wrappers that preserve production serving state around exclusive GPU work.

## Command map {#maintenance}

| Command | Purpose |
| --- | --- |
| `anvil-serving forge maintenance snapshot` | Capture local GPU VRAM (`nvidia-smi`), host RAM (`/proc/meminfo`), and running managed recipe containers (`models recipes running --json`). |
| `anvil-serving forge maintenance validate` | Validate a `maintenance.toml` spec offline, checking target definitions, timeouts, `127.0.0.1` preflight URLs, and managed-recipe invariants. |
| `anvil-serving forge maintenance run` | Unload declared promoted recipes via `models recipes unload`, run one bounded workload inside `try / finally`, and guarantee reverse-order restoration (`models recipes load` + `models recipes status` + `eval preflight`). |
| `anvil-serving forge train validate` | Validate a declarative LoRA `train.toml` spec and verify `manifest.json` + JSONL SHA-256 checksums offline. |
| `anvil-serving forge train run` | Run isolated LoRA fine-tuning (optionally inside a managed maintenance window), emitting `training-metrics.json` and `training-receipt.json`. |
| `anvil-serving forge adapters list` | List registered LoRA adapters and filter by lifecycle state or base model. |
| `anvil-serving forge adapters inspect` | Inspect one registered adapter and verify SHA-256 checksums across all adapter files. |
| `anvil-serving forge adapters register` | Register an adapter directory and bind it to its dataset manifest, training receipt, and artifact digests. |
| `anvil-serving forge adapters retire` | Transition a registered adapter to `retired` state with an audit reason. |
| `anvil-serving forge eval validate` | Validate an A/B evaluation TOML config, `anvil.forge.eval-tasks/v1` task pack, and optional adapter lineage offline. |
| `anvil-serving forge eval run` | Execute 3-arm (`live_serve`, `base_bf16`, `adapter_bf16`) A/B evaluation inside optional maintenance windows with tamper checks and deterministic graders. |
| `anvil-serving forge eval report` | Render a Markdown A/B comparison scorecard from `comparison-summary.json`. |
| `anvil-serving forge package validate` | Validate a FLARE packaging TOML config, adapter digests, and promoted-recipe overwrite guards offline. |
| `anvil-serving forge package run` | Merge LoRA weights offline, run optional `ignition export`, emit a digest-anchored `candidate-recipe.toml`, and optionally run `eval preflight` without auto-promoting. |

## Safety and lifecycle guarantees

- **Managed recipe verbs only:** Maintenance windows never issue raw `docker stop`, `docker rm`, or `docker run` commands. Config keys such as `raw_docker`, `docker_command`, `skip_managed_recipes`, or `skip_restore` fail offline validation immediately.
- **Guaranteed `finally` restoration:** If unloading partially fails or the bounded workload exits non-zero, raises an error, or times out, every previously unloaded recipe is still reloaded in reverse order and verified via `anvil-serving models recipes status` (and `anvil-serving eval preflight` unless `--no-preflight` / `verify_preflight = false`).
- **Atomic receipts:** When `receipt_path` / `--receipt` is provided on a confirmed run, the maintenance receipt (`anvil.forge.maintenance-receipt/v1`) is written via `tempfile.mkstemp` + `os.fsync` + `os.replace`. `--dry-run` previews the exact managed plan and initial snapshot without mutations or disk writes.

## Configuration schema (`maintenance.toml`)

```toml
workload = ["python3", "train_lora.py", "--config", "run.toml"]
workload_cwd = "."
workload_timeout_seconds = 7200
health_timeout_seconds = 300
health_poll_seconds = 2.0
preflight_timeout_seconds = 120
receipt_path = "./artifacts/maintenance-receipt.json"

[[targets]]
model = "primary-candidate"
container = "anvil-primary-serve"
preflight_base_url = "http://127.0.0.1:30001/v1"
preflight_model = "primary-candidate"
preflight_checks = "smoke"
# Optional (> 0): pass --reasoning-headroom-tokens N for thinking models (0 keeps CLI default).
preflight_reasoning_headroom_tokens = 1024
verify_preflight = true
```

## CLI reference {#cli-reference}

### `anvil-serving forge maintenance snapshot` {#maintenance-snapshot}

Inspect current GPU VRAM, host RAM, and running managed recipes in JSON or text:

```bash
anvil-serving forge maintenance snapshot --json
```

### `anvil-serving forge maintenance validate` {#maintenance-validate}

Validate a `maintenance.toml` configuration offline before running:

```bash
anvil-serving forge maintenance validate --config ./maintenance.toml --json
```

### `anvil-serving forge maintenance run` {#maintenance-run}

Preview the exact unload, workload, reload, status, and preflight plan first,
then run with `--confirm`:

```bash
anvil-serving forge maintenance run --config ./maintenance.toml --dry-run --json
anvil-serving forge maintenance run --config ./maintenance.toml --confirm --json
```

## Declarative LoRA training {#train}

### `anvil-serving forge train validate` {#train-validate}

Validate a declarative LoRA `train.toml` (such as `examples/forge/qwen4-lora.example.toml`)
and verify both `manifest.json` (optional `--expected-manifest-sha256` against
`sha256sum manifest.json`) and the underlying `train.jsonl`/`val.jsonl` SHA-256 digests:

```bash
anvil-serving forge train validate --config ./examples/forge/qwen4-lora.example.toml --json
```

### `anvil-serving forge train run` {#train-run}

Execute isolated LoRA fine-tuning in the configured external `trainer_python`
virtual environment (`torch`, `transformers`, and `peft` never enter `anvil_serving/`).
When `maintenance_config_path` is set, training automatically runs inside
`anvil-serving forge maintenance`:

```bash
anvil-serving forge train run --config ./examples/forge/qwen4-lora.example.toml --dry-run --json
anvil-serving forge train run --config ./examples/forge/qwen4-lora.example.toml --confirm --json
```

## Adapter registry & lineage {#adapters}

Adapter metadata lives in `<ANVIL_SERVING_HOME>/forge/adapters.json` (or `--registry PATH`)
under schema `anvil.forge.adapter-registry/v1` and tracks lifecycle states
`candidate`, `qualified`, `promoted`, and `retired`.

### `anvil-serving forge adapters list` {#adapters-list}

List registered adapters, optionally filtering by lifecycle state or base model:

```bash
anvil-serving forge adapters list --state candidate --json
```

### `anvil-serving forge adapters inspect` {#adapters-inspect}

Inspect lineage and recompute SHA-256 digests for every file in the registered adapter
directory (pass `--no-verify` to skip disk hashing):

```bash
anvil-serving forge adapters inspect my-qwen4-v2 --json
```

### `anvil-serving forge adapters register` {#adapters-register}

Register a trained LoRA adapter, verifying artifact digests and lineage against its
`training-receipt.json` and dataset `manifest.json`:

```bash
anvil-serving forge adapters register \
  --id my-qwen4-v2 \
  --training-receipt ./artifacts/training-receipt.json \
  --dry-run --json

anvil-serving forge adapters register \
  --id my-qwen4-v2 \
  --training-receipt ./artifacts/training-receipt.json \
  --confirm --json
```

### `anvil-serving forge adapters retire` {#adapters-retire}

Retire an adapter while preserving its lineage history:

```bash
anvil-serving forge adapters retire my-qwen4-v2 --reason "superseded by v3" --confirm --json
```

## 3-Arm A/B evaluation {#eval}

Evaluate `live_serve`, `base_bf16` (adapter disabled), and `adapter_bf16` (LoRA enabled)
arms using identical prompts, `reasoning_effort`, protected-file SHA-256 tamper checks,
tool-leakage/repetition-loop detection, and independent deterministic graders (`examples/forge/tasks-anvil-core.json`).

### `anvil-serving forge eval validate` {#eval-validate}

Validate `examples/forge/ab-eval.example.toml` and its task pack offline:

```bash
anvil-serving forge eval validate --config ./examples/forge/ab-eval.example.toml --json
```

### `anvil-serving forge eval run` {#eval-run}

Preview the A/B server launch plan and task-pack digest with `--dry-run`, or execute inside
the declared maintenance window with `--confirm`:

```bash
anvil-serving forge eval run --config ./examples/forge/ab-eval.example.toml --dry-run --json
anvil-serving forge eval run --config ./examples/forge/ab-eval.example.toml --confirm --json
```

### `anvil-serving forge eval report` {#eval-report}

Render a Markdown scorecard from a saved `comparison-summary.json`:

```bash
anvil-serving forge eval report --summary ./ab-eval-out/comparison-summary.json
```

## FLARE & BF16 candidate packaging {#package}

Merge trained LoRA adapters back into standalone BF16 weights (`PeftModel.merge_and_unload()`),
optionally export an NVFP4/CSF `.safetensors` artifact via Ignition's positional `export` CLI
(`ignition export <merged_dir> --output <file>.safetensors ...`), run bounded `eval preflight`
checks (supporting `preflight_reasoning_headroom_tokens > 0` for thinking models), and emit a digest-anchored `candidate-recipe.toml` (`schema = "anvil-serving.serve-recipes/v1"`,
`status = "candidate"`). Emitted candidate recipes validate directly with
`anvil-serving models recipes show/load --registry <candidate-recipe.toml>`, and packaging
never mutates promoted recipes or live routes (`promotion_applied = false`).

### `anvil-serving forge package validate` {#package-validate}

Validate `examples/forge/flare-package.example.toml`, adapter integrity, and target paths offline:

```bash
anvil-serving forge package validate --config ./examples/forge/flare-package.example.toml --json
```

### `anvil-serving forge package run` {#package-run}

Preview the merge, export, and candidate-recipe plan with `--dry-run`, or execute with `--confirm`:

```bash
anvil-serving forge package run --config ./examples/forge/flare-package.example.toml --dry-run --json
anvil-serving forge package run --config ./examples/forge/flare-package.example.toml --confirm --json
```

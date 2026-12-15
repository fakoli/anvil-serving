# Datasets

[CLI overview](../CLI.md) · [Product families](../PRODUCT-FAMILIES.md#anvil-forge) · [Anvil Forge design](../forge/DESIGN.md)

`anvil-serving datasets` provides a fast, deterministic, pluggable batch
pipeline that extracts local coding-agent session trajectories, applies ordered
filter and redaction plugins without invoking an LLM, and exports FLARE-aligned
Qwen4 SFT JSONL datasets with SHA-256-verified manifests.

## Architecture

```mermaid
flowchart LR
    S["Sources (pi, hermes, claude, codex, jsonl, anvil_docs, anvil_state)"] --> IR["Canonical IR (anvil.dataset.ir/v1)"]
    IR --> F1["model_allowlist (ToS gate)"]
    F1 --> F2["thinking_loop (GLM-5.3 loop filter)"]
    F2 --> F3["turn_hygiene (tool IDs & turn windowing)"]
    F3 --> EP["External exec plugins (anvil.dataset.plugin/v1)"]
    EP --> EX["Exporter: flare_qwen4_sft (qwen4-flare-v1)"]
    EX --> OUT["train.jsonl + val.jsonl + dropped.jsonl + manifest.json"]
    OUT --> LORA["LoRA Training & Before/After Validation"]
    LORA --> FLARE["Merged Checkpoint -> FLARE Serving"]
```

## Command map

| Command | Purpose |
| --- | --- |
| `anvil-serving datasets plugins` | List built-in and configured plugins (`anvil.dataset.plugin/v1`) and report whether the compiled Rust batch binary (`anvil-dataset-engine`) is available. |
| `anvil-serving datasets validate` | Validate a TOML pipeline configuration offline, resolve relative paths, check plugin schemas, and emit its deterministic `config_sha256`. |
| `anvil-serving datasets run` | Execute extraction, filtering, external plugins, and FLARE SFT export (`--dry-run` previews counts without writes; `--confirm` writes outputs atomically). |
| `anvil-serving datasets inspect --manifest PATH` | Validate and summarize an existing `manifest.json` artifact. |

## Execution engines (`--engine auto|rust|python`)

- **`rust` (`anvil-dataset-engine`):** Multi-core batch engine compiled from `dataset_engine/` (`rayon` parallelism, bundled read-only `rusqlite`, `flate2`, `sha2`). Build locally with:
  ```bash
  cargo build --release --manifest-path dataset_engine/Cargo.toml
  ```
- **`python`:** Pure Python standard-library reference engine with 100% behavioral parity on IR normalization, filtering, deterministic train/val splitting, and JSONL output.
- **`auto` (default):** Selects `anvil-dataset-engine` when present (`ANVIL_DATASET_ENGINE_BIN`, `dataset_engine/target/release/anvil-dataset-engine`, or `PATH`) and falls back to the stdlib Python engine otherwise.

## Sources (`pi`, `hermes`, `claude`, `codex`, `jsonl`, `anvil_docs`, `anvil_state`)

| Source | Input path | Extraction behavior |
| --- | --- | --- |
| `pi` | Directory tree of `*.jsonl` files (default `~/.pi/agent/sessions`) | Reconstructs the active root-to-leaf branch along `parentId`, tracks `model_change` events and per-turn models, strips `thinkingSignature`, and normalizes `toolCall` arguments to JSON objects. |
| `hermes` | SQLite database (default `~/.hermes/state.db`) | Opens strict read-only (`mode=ro`, 5s busy timeout), joins `system_prompts` and `session_model_usage`, excludes inactive (`active = 0`), compacted (`compacted = 1`), and summary (`_compressed_summary != 0`) rows, and normalizes stringified `tool_calls[].function.arguments`. |
| `claude` | File or tree of `*.jsonl` files (default `~/.claude/projects`) | Reconstructs active `uuid`/`parentUuid` branches (skipping `isSidechain` and `isApiErrorMessage` entries), translates `tool_use`/`tool_result` blocks, suppresses proprietary cloud `thinking` blocks by default (`strip_cloud_thinking = true`), and records `model` provenance (`<synthetic>` ignored). |
| `codex` | File or tree of `*.jsonl` files (default `~/.codex/sessions`) | Reads `session_meta`, `turn_context`, and `response_item` entries, maps `developer` role to `system`, groups `function_call` / `custom_tool_call` turns cleanly, and unconditionally omits encrypted `reasoning` items. |
| `jsonl` | Single `.jsonl` or directory of `*.jsonl` files (path required) | Ingests generic OpenAI `messages` or ShareGPT `conversations` records using `default_model` (default `"anvil.first_party"`) when unset. |
| `anvil_docs` | Markdown file or tree (path required) | Splits `##`/`###` sections (skipping fenced code blocks and YAML frontmatter, `min_section_chars = 80`) into first-party `(system, user, assistant)` Q&A records tagged `anvil.first_party` with per-file `split_group`. |
| `anvil_state` | Workspaces root (default `~/.anvil/workspaces`) or `state.db` | Opens read-only (`mode=ro`, 5s timeout), excludes fixture workspace prefixes, extracts `prd_to_tasks`, `task_to_evidence`, and `review_verdict` records (`anvil.first_party`), and sets `split_group = "anvil_state:<ws>:<prd_id>"` so all records from one PRD land in the same train/val split. |

## Built-in plugins

| Plugin | Stage | Config keys & defaults | Drop / tag codes |
| --- | --- | --- | --- |
| `model_allowlist` | `filter` | `allow_exact = ["llm.primary", "llm.secondary", "llm.thinking", "anvil.first_party"]`, `allow_prefixes = []`, `deny_patterns = ["gpt-", "claude-", "codex", "openai", "anthropic", "gemini", "o1", "o3", "o4", "stealth/"]` | Drops mixed-model or proprietary sessions with `disallowed_source_model`; tags `model_allowlist:pass`. |
| `thinking_loop` | `filter` | `mode = "drop_session"` (or `"drop_turn"`), `min_chars = 1500`, `max_truncated_thinking_chars = 4000`, `chunk_dup_threshold = 0.20`, `ngram_dup_threshold = 0.30`, `min_compression_ratio = 0.22` | Drops or trims repetitive/truncated reasoning traces (`chunk_repetition_loop`, `tail_ngram_loop`, `low_entropy_compression`, `length_exhausted_thinking`). |
| `turn_hygiene` | `transform` | `max_total_chars = 65536` | Drops empty or orphaned `tool` turns, normalizes `tool_calls[].function.arguments`, windows long trajectories cleanly at `user` turn boundaries, or drops empty sessions (`empty_or_no_valid_turns`). |
| `redact_secrets` | `transform` | *(none)* | Redacts API keys (`sk-`, `ghp_`, `github_pat_`, `hf_`, `AKIA`, `xox*-`), `Bearer` tokens, and PEM private keys across content, reasoning, and tool-call arguments; tags `redacted:secrets`. |
| `quality_filter` | `filter` | `min_assistant_turns = 1`, `max_tool_error_ratio = 0.75`, `require_final_assistant_text = false`, `require_any_keywords = []`, `exclude_any_keywords = []` | Drops low-signal or off-topic sessions (`too_few_assistant_turns`, `high_tool_error_ratio`, `missing_final_assistant_text`, `missing_required_keyword`, `excluded_keyword`). |
| `dedup_sessions` | `filter` | `include_system = false` | Deterministically deduplicates identical normalized `(role, content)` trajectories (`duplicate_session`). |
| `turn_chunker` | `transform` | `max_chunk_chars = 16000`, `overlap_turns = 2`, `min_chunk_assistant_turns = 1` | Splits oversized conversations into `<id>#c0`, `<id>#c1`, ... preserving system prefix and atomic tool call/result groups; split hashing strips `#c<idx>` so all chunks land in the same train/val split. |
| `harness_balance` | `filter` | `max_per_harness = {}` | Deterministically caps surviving sessions per harness by base session ID hash (`harness_cap_exceeded`). |
| `tool_schemas` | `transform` | `use_builtin_presets = true`, `attach_by_harness = {}`, `overwrite_existing = false`, `only_if_tool_calls_present = false` | Attaches canonical OpenAI-style function tool schemas per harness (`pi`, `hermes`, `claude`, `codex`) or custom definitions; tags `tool_schemas:attached`. |
| `multimodal_policy` | `transform` | `policy = "strip_with_placeholder"` (`"drop_session"`, `"preserve_metadata"`) | Replaces multimodal descriptors with `[multimodal:<kind>(:<media_type>)]`, drops sessions with `multimodal_content_dropped`, or preserves `multimodal_parts` metadata; tags `multimodal:placeholder` / `multimodal:preserved`. |

## External plugin protocol (`anvil.dataset.plugin/v1`)

Attach external plugins (such as Gitleaks secret scanners, custom PII scrubbers,
deduplicators, or future source adapters) in `datasets.toml` via `[[plugins]]`
with `kind = "exec"` or on the CLI via `--exec-plugin PATH`:

- **Environment variables:**
  - `ANVIL_DATASET_PLUGIN_PROTOCOL=anvil.dataset.plugin/v1`
  - `ANVIL_DATASET_PLUGIN_ID=<plugin id>`
  - `ANVIL_DATASET_PLUGIN_CONFIG=<JSON object>`
- **Stdin (one JSONL envelope per line):**
  ```json
  {"protocol":"anvil.dataset.plugin/v1","plugin_id":"redact_secrets","stage":"transform","record":{"schema_version":"anvil.dataset.ir/v1", "...": "..."}}
  ```
- **Stdout (one JSONL decision per line, multiplexed concurrently):**
  ```json
  {"action":"keep|drop|transform","record":null,"reason":"optional_drop_code","tags":["optional:tag"]}
  ```
- **Timeouts:** Controlled per plugin via `timeout_ms` (default `30000` ms).

See [`examples/datasets/datasets.example.toml`](https://github.com/fakoli/anvil-serving/blob/main/examples/datasets/datasets.example.toml)
and [`examples/datasets/redact_secrets_plugin.py`](https://github.com/fakoli/anvil-serving/blob/main/examples/datasets/redact_secrets_plugin.py).

## Exporters (`flare_qwen4_sft`, `openai_sft`, `preference_jsonl`)

- **`flare_qwen4_sft` (default, contract `qwen4-flare-v1`):**
  - `reasoning_effort` is strictly `"high"` (when plaintext `reasoning_content` is present) or `"off"`.
  - `preserve_thinking` is `true` and `loss_mask_policy` is `"assistant_only"` (masking system, user, and tool-output tokens during SFT).
  - Every `tool_calls[].function.arguments` field is a JSON object, and every `tool` message links to a preceding `tool_call_id`.
- **`openai_sft` (contract `openai-chat-v1`):** Emits `{id, messages, [tools], metadata: {harness, source_model, split}}` with OpenAI-standard compact JSON-stringified `tool_calls[].function.arguments` and optional safe `multimodal_parts` metadata.
- **`preference_jsonl` (contract `preference-dpo-v1`, `loss_mask_policy = "preference_pair"`):** Emits `{id, split, prompt, chosen, rejected, metadata}` DPO/ORPO pairs from explicit `rejected` / `rejected_response` fields or paired `anvil_state` `task_to_evidence` + `Decision: rejected` review verdicts (recording unpaired sessions in `dropped.jsonl` with `no_preference_pair`).
- Train/validation assignment is deterministic from `sha256(metadata.split_group)` when present (used by `anvil_state` per `(workspace, prd_id)` and `anvil_docs` per file), otherwise from `sha256(base_session_id)` (stripping any `#c<idx>` chunk suffix so all chunks of one conversation land in the same split; `--val-percent`, default `10`).
- `dropped.jsonl` records only metadata (`session_id`, `harness`, `source_model`, `plugin`, `reason`) so dropped private text is not copied into telemetry ledgers.

## Downstream LoRA & validation workflow

1. Extract and audit the corpus offline:
   ```bash
   anvil-serving datasets run --config /path/to/datasets.toml --dry-run --json
   anvil-serving datasets run --config /path/to/datasets.toml --confirm --json
   ```
2. Measure held-out `val.jsonl` loss/perplexity and fixed prompt responses on the base `Qwen/Qwen4-35B-A3B` checkpoint before training.
3. Fine-tune Attention LoRA (`q_proj`, `k_proj`, `v_proj`, `o_proj`) with assistant-only loss masking while keeping the routed MoE experts, vision encoder, and 20.5B PLE engram frozen.
4. Re-run the exact same held-out `val.jsonl` and fixed prompt evaluations after LoRA training, then restore/promote the target FLARE serve and verify with `anvil-serving eval preflight`.

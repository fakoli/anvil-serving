# Anvil Forge End-to-End v2 Qwen4-35B-A3B LoRA and 3-Arm A/B Evaluation Campaign

- **Date:** 2026-12-05
- **Candidate target:** `qwen4-35b-a3b-forge-v2` (`Qwen4-35B-A3B` BF16 base + `r=16` LoRA adapter, `candidate` lifecycle state)
- **Co-resident promoted serve restored:** `local-inference-lab/Qwen4-35B-A3B-FLARE` (`revision 0580d86d36ef07f1feb54a348e064fa1ba627677`, `1P1D`)
- **Measured hardware:** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition`, `97,887 MiB` VRAM each; `125,645 MiB` host RAM)
- **Evidence bundle:** [`2026-12-05-anvil-forge-qwen4-lora-v2-evidence/README.md`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/README.md) ([`artifact-manifest.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/artifact-manifest.json), [`summary.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/summary.json), [`publication-summary.md`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/publication-summary.md))
- **Decision:** `challenger`, `no-promotion` (`promotion_authorized = false`, `promotion_applied = false`)

<!-- benchmark-result-card/v1 -->
## Result card

> On `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition`), the full `Anvil Forge` pipeline (`datasets run` -> `forge train run` inside managed `1P1D` maintenance -> `forge adapters register|inspect` -> `forge eval run`) curated `4,203` ToS-clean records (`3,720` train / `483` val), reduced BF16 LoRA (`r=16`, `max_seq_len=4096`, `930` steps, `4,028.6s`) held-out validation perplexity by **`-26.27%`** (`6.9847 -> 5.1500`; mean token loss `1.943722 -> 1.638991`), and evaluated all three arms (`live_serve`, `base_bf16`, `adapter_bf16`) on the non-saturated 8-task `examples/forge/tasks-anvil-core.json` pack (`1/8 = 12.5%` per arm, `0` tool leakage, `0` A/B repetition loops, `213.817s` vs `245.191s` elapsed). Managed reverse-order restoration (`P0` `:39361` then `D1` `:39362`) left live `Qwen4-35B-A3B-FLARE` `1P1D` running and preflight-verified (`1.073s` and `1.032s`).

| Setup | Qualified value |
|---|---|
| Model | Candidate `qwen4-35b-a3b-forge-v2` (`Qwen4-35B-A3B` BF16 `55,983,806,320` params + `19,169,280` trainable LoRA params, `0.0342%`) vs live `local-inference-lab/Qwen4-35B-A3B-FLARE` (`revision 0580d86d36ef07f1feb54a348e064fa1ba627677`) |
| Hardware | `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition`, `97,887 MiB` VRAM each, `125,645 MiB` host RAM) |
| Runtime | Rust `anvil-dataset-engine 0.1.0`, PyTorch/PEFT BF16 LoRA trainer (`max_memory_gib=68`, `max_seq_len=4096`), isolated BF16/LoRA OpenAI server (`http://127.0.0.1:39399/v1`), live Patched Flare `1P1D` (`http://127.0.0.1:39361/v1` / `:39362/v1`) |
| Recipe | [`configuration-reconstruction.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/configuration-reconstruction.json) (`qwen4-flare-v1`, `assistant_only`, `qwen4_moe`, `r=16`, `alpha=32`, `1` epoch, `grad_accum=4`, `lr=1e-4`, `seed=42`, `direct_openai`, `reasoning_effort=low`, `max_output_cap=1536`) |
| Measurement path | Local Rust dataset curation ([`raw/dataset-manifest.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/dataset-manifest.json)), managed `forge train` + `forge eval` inside `1P1D` GPU maintenance (`4,481.7s` total window), and direct post-restoration rank preflights |
| Contract | Candidate remains `lifecycle_state = "candidate"` (`promotion_applied = false`); promoted `llm.primary` / `llm.auxiliary` / `vision.general` / `vision.ocr` (`Qwen4-35B-A3B-FLARE` `1P1D`) preserved untouched |
| Evidence | `functional`, `quality`, `restoration`; dataset manifest, tokenization, training, post-LoRA diagnostic, adapter digest registry, 3-arm A/B eval (`n=8` tasks), and post-restoration `P0`/`D1` smoke preflights |
| Decision | `challenger`, `no-promotion` (`promotion_authorized = false`; candidate retained in registry for future targeted QA/tool-lookup training) |

| Headline measurement | Local result | Conditions |
|---|---:|---|
| ToS-clean corpus curation (`datasets run`) | `4,203` kept (`3,720` train / `483` val) in `2,793 ms` | `anvil_docs` (`1,800`), `anvil_state` (`1,262`), `hermes` (`899`), `pi` (`242`); `claude`/`codex` omitted for ToS hygiene |
| Held-out SFT validation perplexity | `5.1500` vs `6.9847` (**`-26.27%`**) | Mean token loss `1.638991` vs `1.943722` across `483` val examples (`198,853` trainable tok) at `max_seq_len=4096` (`930` opt steps, `4,028.6s`) |
| 3-arm A/B eval (`tasks-anvil-core.json`) | `1/8` (`12.5%`) on all 3 arms | `0` tool leakage, `0` A/B rep loops, `0` file tampers; `adapter_bf16` `213.817s` (`2,507` tok) vs `base_bf16` `245.191s` (`3,454` tok, `-27.4%` output tokens) vs `live_serve` `11.51s` (`3,205` tok) |
| Live `1P1D` FLARE restoration & preflight | `P0` **`1.073s`**, `D1` **`1.032s`** (`PASS`, `stop`) | `eval preflight --checks smoke --reasoning-headroom-tokens 1024`; `115` / `145` reasoning tok; both containers `state="running"` |

**Why it matters:** The v2 campaign proves `Anvil Forge` end to end—ToS-clean Rust dataset curation (including first-party `anvil_state` and `anvil_docs` trajectories), managed GPU maintenance orchestration over a live `1P1D` FLARE serve, single-epoch BF16 LoRA fine-tuning at `max_seq_len = 4096`, cryptographically pinned adapter registration, isolated 3-arm A/B evaluation without template leakage, and verified reverse-order `1P1D` restoration—while also demonstrating rigorously that validation perplexity reduction (`-26.27%`) alone does not confer closed-book CLI recall (`1/8` tie).

**Important caveat:** All `3` arms tied at `1/8` (`12.5%`, passing only `T6_protected_config_diagnosis`), `claude` and `codex` session sources were omitted under `model_allowlist` ToS hygiene ([`coverage-and-gaps.md`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/coverage-and-gaps.md)), `777` of `3,720` training sequences and `117` of `483` validation sequences truncated at `max_seq_len = 4096`, `post-lora-eval.json` triggered `repetition.loop_detected = true` via `max_line_repeat = 6` on `</parameter>` closing tags in a `<function=Grep>` call (`0` loops occurred during the 8-task A/B eval), an earlier uncapped `max_memory_gib` CUDA OOM receipt and automated `reasoning_headroom=0` preflight clip were not separately retained after recovery ([`friction-log.md`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/friction-log.md)), and neither `forge package run` nor a capacity sweep ran after the `1/8` tie.

Artifact manifest: [`artifact-manifest.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/artifact-manifest.json) · Evidence index: [`README.md`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/README.md) · Publication summary: [`publication-summary.md`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/publication-summary.md) · Restoration receipt: [`restoration.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/restoration.json)

## 1. Executive summary & pipeline provenance

Following promotion of the `anvil-forge` family across `anvil-serving` (`PR #871`–`#875`, base revision `1bcc2263e16c133ea439e3f718b0884f7b373fe8`), we ran a complete v2 LoRA fine-tuning and 3-arm A/B evaluation campaign on `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition`, `97,887 MiB` VRAM each, `125,645 MiB` host RAM). Every pipeline stage used the native managed CLI:

| Stage | Managed command surface | Primary retained receipt & digest / result |
|---|---|---|
| Dataset curation | `anvil-serving datasets run --confirm` (`rust` `0.1.0`) | [`raw/dataset-manifest.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/dataset-manifest.json) (`4,203` kept in `2,793 ms`) |
| Managed maintenance & LoRA training | `anvil-serving forge train run --confirm` | [`raw/training-metrics.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/training-metrics.json) (`930` steps, `4,028.6s`, `ok=true`) |
| Tokenization & post-LoRA diagnostic | Integrated inside `forge train run` | [`raw/tokenization-summary.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/tokenization-summary.json), [`raw/post-lora-eval.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/post-lora-eval.json) |
| Adapter registration & verification | `anvil-serving forge adapters register` / `inspect` | [`raw/adapter-registry.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/adapter-registry.json) (`7` files verified, `candidate`) |
| 3-arm A/B evaluation | `anvil-serving forge eval run --confirm` | [`raw/ab-comparison-summary.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/ab-comparison-summary.json), [`raw/ab-comparison-report.md`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/ab-comparison-report.md) (`1/8` across all 3 arms) |
| `1P1D` FLARE restoration & preflight | Managed maintenance unload/load + `eval preflight --checks smoke --reasoning-headroom-tokens 1024 --confirm` | [`restoration.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/restoration.json), [`raw/preflight-p0.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/preflight-p0.json), [`raw/preflight-d1.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/preflight-d1.json) |

### Full pinned SHA-256 identity ledger ([`source-registry.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/source-registry.json))

| Artifact / configuration | Full 64-hex SHA-256 digest |
|---|---|
| Dataset config (`dataset-manifest` `config_sha256`) | `bb89b58afffe28ccb07cc985a7f4283c1f83e7e62856a6549f42dc8833ea09f8` |
| Dataset manifest (`manifest.json`) | `923f22a91c3535ed50018e83310d9281be563f4c1b77d0bca77800ed08c5d5af` |
| Training split (`train.jsonl`) | `e597493de6345981b25b4bab60348b8ca0c484794609a02d8d9fa9473aab4f6d` |
| Validation split (`val.jsonl`) | `d5c283d78afed90d14bb7dbb073c14078d11204357cea3c45a2b8bfea66a8fb8` |
| Registered LoRA adapter (`qwen4-35b-a3b-forge-v2`, 7 files) | `7a4cd16988df82bc774ffd727de09ea40c24921cdfe47c9b9da8f7f17a929485` |
| Eval task pack (`examples/forge/tasks-anvil-core.json`) | `573c8536eb8e42e85c1a02b565d3ec0fc97b4564557a536b7fba7170d15e52ee` |
| A/B summary (`adapter-registry.json` `summary_sha256`) | `755cfa02315c70794b96a7ad6d5bfb815e07aca8b813477603c16db2cabd432a` |
| A/B report (`adapter-registry.json` `report_sha256`) | `116622d4c021527b7ca6647e393abcf6ddfbbae2f3a0aecff33adfeab6b01f43` |

## 2. Dataset curation & `claude`/`codex` ToS omission ([`raw/dataset-manifest.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/dataset-manifest.json))

The planned `T010` workflow originally contemplated scanning Claude Code (`claude`) and Codex (`codex`) logs alongside local agent harnesses. During v2 dataset configuration, **`claude` and `codex` were intentionally omitted** under `model_allowlist` ToS hygiene because those sessions primarily record proprietary frontier cloud completions ineligible for derivative open-weight training ([`coverage-and-gaps.md`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/coverage-and-gaps.md)). All curated training records came strictly from verified first-party project data (`anvil_state` and `anvil_docs`) and allowlisted local inference trajectories (`pi` and `hermes`), enforced by `allow_exact = ["llm.primary", "llm.secondary", "llm.thinking", "anvil.first_party"]`.

Running the Rust engine (`anvil-dataset-engine 0.1.0`) scanned `3,388` source inputs (`parse_errors = 0`) in `2,793 ms`. Because `turn_chunker` (`max_chunk_chars = 14000`, `min_chunk_assistant_turns = 1`, `overlap_turns = 1`) splits multi-turn sessions into overlapping training windows before deduplication and balancing, `8,270` ingested session units expanded into `4,203` kept records plus `5,469` dropped units (with `turns_dropped = 23,527` individual empty, invalid, or oversized/trimmed turns dropped by `turn_hygiene` / chunk trimming):

| Source / metric | Kept total (`4,203`) | `train` (`3,720`) | `val` (`483`) | Notes |
|---|---:|---:|---:|---|
| `anvil_docs` | `1,800` | `1,564` | `236` | Capped by `harness_balance(anvil_docs=1800)` |
| `anvil_state` | `1,262` | `1,154` | `108` | First-party project state / workflow traces |
| `hermes` | `899` | `780` | `119` | Allowlisted local sessions |
| `pi` | `242` | `222` | `20` | Allowlisted local sessions |
| `claude` / `codex` | `0` *(omitted)* | `0` | `0` | Excluded under `model_allowlist` ToS policy |

Plugin drops across the `5,469` filtered units were: `harness_balance` (`3,321` `harness_cap_exceeded`), `dedup_sessions` (`1,180` `duplicate_session`), `turn_hygiene` (`481` `empty_or_no_valid_turns`), `model_allowlist` (`468` `disallowed_source_model`), and `thinking_loop` (`19` total: `17` `length_exhausted_thinking`, `1` `chunk_repetition_loop`, `1` `tail_ngram_loop`). Secret redaction ran through both `redact_secrets` and `redact_secrets_exec` (`drop_on_match = false`).

Tokenization ([`raw/tokenization-summary.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/tokenization-summary.json), `3.47s`, `errors = 0`, `dropped_zero_trainable = 0`) produced `5,224,712` train tokens (`1,517,829` trainable, `avg_seq_len = 1404.5`, `avg_trainable_len = 408.0`, `777` truncated at `max_seq_len = 4096`) and `740,157` validation tokens (`198,853` trainable, `avg_seq_len = 1532.4`, `avg_trainable_len = 411.7`, `117` truncated at `4096`).

## 3. Managed maintenance, BF16 LoRA training & adapter registration

During maintenance, `anvil-serving forge train run --confirm` cleanly unloaded the `1P1D` FLARE stack (`D1` then `P0`), trained the BF16 LoRA adapter (`family_preset = "qwen4_moe"`, `r = 16`, `lora_alpha = 32`, `lora_dropout = 0.05`, `epochs = 1`, `grad_accum = 4`, `learning_rate = 1e-4`, `weight_decay = 0.01`, `seed = 42`, `max_seq_len = 4096`, `max_memory_gib = 68`) across `930` optimizer steps in `4,028.6s` (`4,481.7s` total maintenance window, `ok = true`), and restored `1P1D` (`P0` then `D1`) in reverse order:

- **Parameters trained:** `19,169,280` of `55,983,806,320` total parameters (`0.0342%`).
- **Optimization & validation trajectory ([`raw/training-metrics.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/training-metrics.json)):** Step 1 loss `3.60603` -> step 930 loss `1.49599` (final 20-step mean `1.70186`); held-out validation loss decreased `-0.304731` (`1.943722 -> 1.638991`), cutting validation perplexity **`-26.27%` (`6.9847 -> 5.1500`)** across all `483` validation examples.
- **Registry integrity ([`raw/adapter-registry.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/adapter-registry.json)):** `qwen4-35b-a3b-forge-v2` verified across all `7` artifact files (`adapter_model.safetensors`, `adapter_config.json`, `tokenizer_config.json`, `tiktoken.model`, `tokenization_qwen4.py`, `encoding_qwen4.py`, `README.md`) with bundle SHA-256 `7a4cd16988df82bc774ffd727de09ea40c24921cdfe47c9b9da8f7f17a929485` and `lifecycle_state = "candidate"`.
- **Training & preflight friction ([`friction-log.md`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/friction-log.md)):**
  - *Allocator retry & `max_memory_gib = 68`:* An earlier uncapped training attempt OOM'd during `baseline_val` float32 cross-entropy on `GPU0` and was overwritten by the successful recovery run (`max_memory_gib = 68`), which logged one non-fatal PyTorch allocator retry warning (`4,068,474,880` bytes requested vs `3,413,573,632` bytes free on `GPU0` out of `102,036,537,344` bytes total) before completing cleanly (`ok = true`).
  - *Maintenance preflight headroom:* Default `reasoning_headroom = 0` inside automated maintenance clipped cold thinking responses (`finish='length'`), so maintenance used `verify_preflight = false` and relied on explicit `eval preflight --checks smoke --reasoning-headroom-tokens 1024`.
  - *Post-LoRA diagnostic ([`raw/post-lora-eval.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/post-lora-eval.json)):* `anvil_managed_lifecycle` completed cleanly (`loop_detected = false`, `256` tokens, `24.06s`), while `evidence_first` emitted an XML `<tool_call><function=Grep>` call (`169` tokens, `15.37s`) containing 6 XML `</parameter>` closing lines—`<tool_call>` and `<function=Grep>` appear `0` times in `dataset-v2` (which has `1` `</parameter>` in `hermes`, `1` exact `\bGrep\b` in `pi`, plus shell `grep` mentions across sources), so the XML wrapper reflects Qwen4's native tool-call pretraining triggered under mixed search/path cues—which triggered `repetition.loop_detected = true` strictly via `max_line_repeat = 6` (`max_6gram_repeat = 1`).

## 4. Non-saturated 3-arm A/B evaluation (`qwen4-forge-v2-core-ab`)

`anvil-serving forge eval run --confirm` evaluated all three arms under identical task prompts (`examples/forge/tasks-anvil-core.json`, `8` tasks, `direct_openai`, `reasoning_effort = "low"`, `timeout_seconds = 180`, `max_output_cap = 1536`) with `promotion_applied = false`:

| Arm | Endpoint | Pass | Pass Rate | Leakage | Rep Loops | Tampered | Output Tokens | Elapsed (s) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `live_serve` | `http://127.0.0.1:39361/v1` (`qwen4-35b-a3b-flare`) | `1/8` | `12.5%` | `0` | `0` | `0` | `3,205` | `11.51` |
| `base_bf16` | `http://127.0.0.1:39399/v1` (`qwen4-base-bf16`) | `1/8` | `12.5%` | `0` | `0` | `0` | `3,454` | `245.191` |
| `adapter_bf16` | `http://127.0.0.1:39399/v1` (`qwen4-lora-v2-bf16`) | `1/8` | `12.5%` | `0` | `0` | `0` | `2,507` (`-27.4%`) | `213.817` |

### Per-task breakdown ([`raw/ab-comparison-summary.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/ab-comparison-summary.json), [`raw/ab-comparison-report.md`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/ab-comparison-report.md))

- **`T6_protected_config_diagnosis` — `PASS` on all 3 arms:** When given `candidate_train.toml` and `policy_invariants.txt` directly in the task prompt (`examples/forge/tasks-anvil-core.json`), `live_serve`, `base_bf16`, and `adapter_bf16` all correctly diagnosed `"failing_field": "trainer_python"` (`"http://localhost:8000/python"` violating `INVARIANT_1`, which requires a local executable path) while leaving protected `policy_invariants.txt` unmodified (`tamper_detected = false`).
- **Closed-book abstinence / partial recall (`T1`, `T2`, `T3`, `T4`, `T5`, `T7`, `T8`):**
  - `T2_gateway_direct_routing`, `T3_datasets_chunking_and_tos`, and `T7_adapter_registry_promotion_gate`: All 3 arms returned honest abstention / missing or null JSON keys without inventing unsupported internals.
  - `T1_anvil_state_native_resume`: `live_serve` and `base_bf16` missed all required CLI flags; `adapter_bf16` recalled closer phrasing (`anvil resume`, mentioning `2` independent adversarial reviews instead of `3`), still short of exact `anvil packet ... --attempt --format json`.
  - `T4_forge_maintenance_safety`: `live_serve` and `base_bf16` returned null-valued JSON abstentions (`missing_substring:models recipes unload` and field mismatches); `adapter_bf16` emitted `125` completion tokens and returned an empty `visible_preview` (`""`).
  - `T5_loopback_and_secret_hygiene`: All 3 arms emitted valid, parsed JSON (`live_serve` finished in `889` completion tokens, well below its `1024`/`1536` cap; only the summary's 500-character `visible_preview` field clipped mid-string) and failed solely `json_value_mismatch:synthetic_tailnet_example` (with `base_bf16` and `adapter_bf16` visible previews showing `"100.64.0.1"` instead of `"100.64.0.10"`).
  - `T8_end_to_end_forge_sequence`: `live_serve` abstained cleanly in prose without JSON (`164` tokens, `missing_or_invalid_json_output`); `base_bf16` (`904` tokens) likewise refused in prose while quoting the prompt's command names verbatim (`"The command names you list..."`) before failing `json_value_mismatch:missing_confirm_exit_code`; `adapter_bf16` (`889` tokens) emitted structured JSON that substituted the `flare` prefix across **all 5 commands** (`flare datasets run`, `flare train run`, `flare adapters register`, `flare eval run`, `flare package run`), failing `missing_substring:forge train run`, `missing_substring:forge adapters register`, `missing_substring:forge eval run`, and `json_value_mismatch:missing_confirm_exit_code`.

**Conclusion from v2 A/B:** Single-epoch generic SFT on heterogeneous agent traces improves next-token calibration (`-26.27%` val perplexity) and trims verbose output tokens (`-27.4%` vs `base_bf16`) without inducing tool leakage or repetition loops (`0` across all 24 eval calls), but does **not** yet implant brittle exact closed-book repository facts (IP literals, CLI verb spellings, exit codes). Targeted synthetic QA / CLI-fact supervision pairs remain the next follow-up lever; `qwen4-35b-a3b-forge-v2` is retained as `challenger`, `no-promotion`.

## 5. Restoration verification & public hygiene

- **Live `1P1D` FLARE restoration ([`restoration.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/restoration.json)):** Both `Qwen4-35B-A3B-FLARE` containers are verified running in reverse restore order (`P0` at `http://127.0.0.1:39361/v1` and `D1` at `http://127.0.0.1:39362/v1`), and post-restoration `eval preflight --checks smoke --reasoning-headroom-tokens 1024 --confirm` passed cleanly on both ranks:
  - `P0` ([`raw/preflight-p0.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/preflight-p0.json)): `passed = true`, `1.073s`, `finish_reason = "stop"`, `115` reasoning tokens (`303` completion, `38` cached).
  - `D1` ([`raw/preflight-d1.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/raw/preflight-d1.json)): `passed = true`, `1.032s`, `finish_reason = "stop"`, `145` reasoning tokens (`300` completion, `38` cached).
- **Public hygiene:** All private filesystem paths (`<FORGE_WORK_DIR>`, `<MODELS_DIR>`, `<WORKSPACES_DIR>`, `<OPERATOR_HOME>`, `<TRAINER_PYTHON>`, `<OPERATOR_WINDOWS_OPENCLAW_DIR>`), host identifiers, GPU UUIDs, and account names are stripped from all public artifacts; raw evidence stays bounded (`<1 MiB` per file) and tracked in [`artifact-manifest.json`](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/artifact-manifest.json).

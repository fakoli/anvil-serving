# Qwen4-35B-A3B

<!-- benchmark-dossier/v2 -->

## Current status and review date

!!! info "Decision snapshot (2026-12-12 Swift FP8 comparison)"

    **No promotion.** On one RTX PRO 6000 Blackwell Max-Q, Swift FP8 `c9ab7645` and stock FP8 `96ea0a85` used the same vLLM `f247de72b` TP1 settings, NVFP4 KV, MTP-3 and 1,048,576 context. Both passed 20 agent attempts. Swift saved 13% of reasoning tokens while missing one exact repair and three stock-correct choices. Timing was descriptive. Diffbot remains a separate publisher result. [Finding](../../findings/2026-12-12-qwen4-swift-fp8.md) · [Configuration and pins](../../findings/2026-12-12-qwen4-swift-fp8-evidence/configuration-reconstruction.json).

!!! info "Decision snapshot (2026-12-09 FP8 single-GPU lane)"

    - **Product role:** incomplete `no-promotion` direct benchmark record; it carries no public promotion authorization and records no live route, client assignment, or replacement of the separately recorded DeepSeek primary.
    - **Selected configuration:** `Qwen/Qwen4-35B-A3B-FP8` at `96ea0a8503cae69ab63ba4710bce595e50d2998e`, vLLM `f247de72ba79b767ef778ec3b8ae042f77f56c13`, FP8 weights, NVFP4 KV, one RTX PRO 6000 Blackwell Max-Q, `1,048,576` configured context, `max_num_seqs=4`, and three speculative draft tokens.
    - **Evidence and bounded result:** direct functional/context/vision checks passed; `1,048,448` input plus `128` output reserve passed; a warm shared-cache C4 `n=4` cell measured `417.54` aggregate output tok/s, while C1 measured `229.39` decode tok/s p50 (4K shared) and `221.54` tok/s / `694.28 ms` first text (8K unique); a 128-item control recorded FP8 and an unattested BF16 arm at `107/128` each.
    - **Important limitation:** no matched performance arm, sustained-load memory window, or campaign restoration receipt; the BF16 arm identity and subset seed are missing publicly, so it is not an auditable comparison; the 8K C1 historical reference differs in model, engine, tokenizer, and date; no routed-client acceptance.
    - **Evidence cutoff and review date:** 2026-12-09.

!!! info "Decision snapshot (2026-12-05 rollback baseline; promoted 2026-12-04)"

    - **Product role:** Retained `rollback` primary baseline (`llm.primary`, `llm.auxiliary`, `vision.general`, `vision.ocr`) after the `2026-12-05` promotion of [`DeepSeek V4.1 Flash 1017`](deepseek-v41-flash.md) `TP=2`.
    - **Selected configuration:** `local-inference-lab/Qwen4-35B-A3B-FLARE` (`revision 0580d86d36ef07f1feb54a348e064fa1ba627677`) in disaggregated `1P1D` mode (`GPU0` Prefill + `GPU1` Decode via `Selene` `--memory 6G --staging 16G` + `Anvil Serving` `prefill_offload` `min_body_bytes=8192`), `--max-concurrency 4` per rank (`C16` router tier), `--mtp-draft-tokens 5`, `--embedding-table-workers 4`, `1,048,576` context, `65,536` max output, native `qwen` vision (`images_per_request=8`), `temperature=1.0`, `top_p=0.95`, `supportedReasoningEfforts=["off", "low", "high", "xhigh"]`.
    - **Measured hardware:** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Workstation Edition`, `96 GiB` each).
    - **Evidence and bounded result:** `functional`, `capacity`, `quality`, `routed-client-acceptance`; `119/119` across `4K C1..C16`, `Mixed C4/C8`, and `32K–960K C1` (`15,056 tok/s` `C1` prefill, `303.0 tok/s` `Mixed C8` decode p50 at `3.79 ms` ITL p95), `context` `4/4` (`262K`/`524K`), native vision + `102/102` `P0->D1` multimodal KV transfer, `SWE-bench_Verified` 5-task `scout` `2/4` graded (`2/5` overall), `aider` Py `1/1`, and post-promotion `6G+16G` optimization cutting `524K`/`960K` TTFT `2.02x–2.04x` (`32.412s` and `69.236s`, `100%` cached, `NoWindows=0`).
    - **Decision:** `rollback` on `Primary Node` as of `2026-12-05` (superseded by [`DeepSeek V4.1 Flash 1017`](deepseek-v41-flash.md) `TP=2`; `current`, `promoted` as of `2026-12-04`).
    - **Important limitation:** Small sweep samples (`n=2..32`); upstream returns HTTP `400` on `reasoning_effort="medium"` or `"none"`; `aider` Go (`alphametics`) scored `0/1` (`16,384`-token reasoning budget exhaustion); `--lossless-kv-compression gpu` is unsupported without embedded core cubins; post-optimization `524K/960K` checks are `n=1` routed probes.
    - **Evidence cutoff:** 2026-12-05.
    - **Review date:** 2026-12-05.

The immutable identity, topology, and recipe sections below describe the retained 2026-12-04 FLARE rollback lane. The bounded identity for the 2026-12-09 FP8 lane is in its snapshot and [dated finding](../../findings/2026-12-09-qwen4-35b-a3b-fp8-single-gpu.md).

## Immutable identity

- **Model artifact:** `local-inference-lab/Qwen4-35B-A3B-FLARE` (`revision 0580d86d36ef07f1feb54a348e064fa1ba627677`, signed & verified).
- **Quantization & architecture:** `W4A16/NVFP4/MXFP8` + `NVFP4` PLE Engram (`9.6 GiB` disk weights + `1.28 GiB` resident scales + `4096 MiB` row cache), `FP8` KV (`748 KiB/page`, `64` tok/page, `70.94 GiB` KV cache per rank), `MTP-5`, native `qwen` vision (`1,048,576` image tokens, `--image-concurrency 4`).
- **Engine & runtime:** Patched Flare `1P1D` (`6871ea1`, PR `#1/#2` rebased onto upstream `f705086` + `#716` Qwen4 PLE Engram) + `Selene` (`6871ea1`) + `Anvil Serving` `prefill_offload` (`ed8aff306` router; `feat/recipe-security-opt` worktree for `seccomp=unconfined` Engram `io_uring` support).
- **Sanitized recipe reconstruction:** See [`configuration-reconstruction.json`](../../findings/2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark-evidence/configuration-reconstruction.json) (private host paths and container IDs remain in operator storage).

## Tested hardware and topology

- **Primary topology (`1P1D`):** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Workstation Edition`, `96 GiB` each; `GPU0` `P0` prefill-only worker + `GPU1` `D1` decode worker connected over `/dev/shm` `Selene` pool and routed via `prefill_offload` with `min_body_bytes = 8192`).

## Engine, quantization, KV, context, and concurrency recipe

- **Router contract (`llm.primary`, `llm.auxiliary`, `vision.general`, `vision.ocr`):** `1,048,576` context, `65,536` max output tokens, `C16` router concurrency, `modalities = ["text", "image"]` (`images_per_request = 8`), `supportedReasoningEfforts = ["off", "low", "high", "xhigh"]`, Thinking Mode defaults `temperature = 1.0`, `top_p = 0.95`.
- **Worker settings:** `--gpus 0` per container (`24,576 MiB` container memory limit, `12,288 MiB` host reserve, `seccomp=unconfined`, `no-new-privileges:true`), `--max-concurrency 4`, `--mtp-draft-tokens 5`, `--kv-cache-limit memory`, `--embedding-table-workers 4`, `P0` `--prefix-cache-memory 0` (`11.8 GiB` `pool_only` capture buffer), `D1` `--prefix-cache-memory 1G` (`0.9 GiB` warm buffer).
- **Selene pool:** `--user 10001:10001 --memory 6G --staging 16G` (`22 GiB` total) for a contiguous `16 GiB` buddy-allocator staging block covering `0..1M` `1P1D` exports.

## Evidence by measurement class

### 2026-12-04 qualification & post-promotion optimization

- **Preflight & vision:** `eval preflight --reasoning-headroom-tokens 1024` passed all gates (`smoke` `0.8s`, `json` `stop`, `128K` needle `0.3s`, `tools` `20/20`). Valid `16x16`, `64x64`, and `256x256` PNG vision probes returned `HTTP 200` and proved `102/102` `P0->D1` multimodal KV transfer (`multimodal_tokens: {"image": 64}`).
- **Fixed `4K` & `Mixed` sweeps (`temp=0.6`, `--max-tokens 4096`):** `119/119` requests passed (`0` failures). `C1` reached `15,056 tok/s` effective prefill (`326.1 tok/s` dec p50, `8.37s` wall); `C16` hit `867.1 tok/s` agg (`13.91s` wall); `Mixed C8` hit `303.0 tok/s` dec p50 and `3.21 / 3.79 ms` ITL p50/p95 (`39.73s` wall), outperforming Inkling 2 Mini `1P1D` (`200.8 tok/s`, `5.85 ms`, `51.8s`).
- **Max-context `C1` ladder (`32K–960K`):** Initial `16G+6G` Selene sweep hit `100%` pool transfer through `310K` (`16,682–18,522 tok/s` prefill) but fell back to `D1` prefill at `>=524K` (`NoWindows = 8`). After rebalancing to `--memory 6G --staging 16G` + `--embedding-table-workers 4`, live `:8000` single-stream probes verified `100%` `P0->D1` transfer (`NoWindows = 0`), reducing `524K` TTFT from `66.03s` to **`32.412s` (`2.04x`)** and `960K` TTFT from `140.15s` to **`69.236s` (`2.02x`)**.
- **Software suites:** `context` `4/4` (`262K`), `context-524k` `4/4` (`524K`), `aider` Py `1/1`, `aider` Go `alphametics` `0/1` (`low/0.6` and `high/1.0`), `SWE-bench_Verified` 5-task `scout` (`high`, 60-step cap) `2/4` graded (`50%`, `2/5` overall, resolving `sympy__sympy-12096` and `pydata__xarray-4356`).

### 2026-12-05 Anvil Forge v2 BF16 LoRA & 3-arm A/B evaluation (unpromoted candidate)

- **SFT corpus & training (`forge train run`, `Primary Node`):** Curated `4,203` ToS-clean records (`anvil_docs` `1,800`, `anvil_state` `1,262`, `hermes` `899`, `pi` `242`; `claude`/`codex` excluded via `model_allowlist`) and trained `qwen4-35b-a3b-forge-v2` (`r=16`, `alpha=32`, `1` epoch, `max_seq_len=4096`, `max_memory_gib=68`, `930` steps, `4,028.6s`), cutting held-out validation perplexity **`-26.27%`** (`6.9847 -> 5.1500`; mean loss `1.943722 -> 1.638991`).
- **3-arm A/B (`forge eval run`, `tasks-anvil-core.json`, `8` tasks, `low`, `promotion_applied=false`):** All three arms (`live_serve`, `base_bf16`, `adapter_bf16`) tied at `1/8` (`12.5%`, passing `T6` only) with `0` tool leakage and `0` A/B repetition loops (`adapter_bf16` completed in `213.817s` / `2,507` tok vs `245.191s` / `3,454` tok on `base_bf16`). Live `1P1D` FLARE was restored in reverse order (`P0` `1.073s`, `D1` `1.032s`, `PASS`); candidate remains unpromoted (`challenger`, `no-promotion`).

## Decision and promotion state

!!! warning "Promotion remains human-gated"

    Benchmark reports, dossier entries, and artifacts never authorize live promotion or routing changes on their own.

After user authorization (`2026-12-04`), `local-inference-lab/Qwen4-35B-A3B-FLARE` `1P1D` served as `current`, `promoted` primary on `Primary Node` (`route_revision = 2`). Following the `2026-12-05` promotion of [`DeepSeek V4.1 Flash 1017`](deepseek-v41-flash.md) `TP=2` (`route_revision = 4`; see [2026-12-05 finding](../../findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark.md)), `Qwen4-35B-A3B-FLARE` `1P1D` (weights, P0/D1 recipes, stopped `selene-1p1d-qwen4`, and cutover config) is retained as **`rollback`**.

## Failures and gotchas

- **Reasoning contract incompatibility (`HTTP 400`):** Clients must not send `reasoning_effort="medium"` or `"none"`; Pi and OpenClaw configs were converged to `["off", "low", "high", "xhigh"]` with `"medium" -> "high"` mapping.
- **`eval preflight` headroom:** Default `--reasoning-headroom-tokens 0` clipped the `256`-token smoke response inside reasoning (`finish='length'`); use `--reasoning-headroom-tokens 1024`.
- **`aider` Go `alphametics` (`0/1`):** Both `low/0.6` and `high/1.0` (`16K` response cap) failed (`16,384` reasoning tokens, `0` visible code tokens on follow-up).
- **Selene power-of-two buddy allocator (`Arena`):** Non-power-of-two `--staging 14G` splits into `{8G, 4G, 2G}`, capping single exports at `8 GiB` (`~680K` tokens). Supporting `700K–1M` `1P1D` exports requires `--staging 16G` (with `--user 10001:10001` matching the Flare container UID).
- **Engram `seccomp=unconfined` & `--lossless-kv-compression gpu`:** Disk+`io_uring` Engram requires allowlisted `security_opt` (`feat/recipe-security-opt`, pending merge/PyPI release). `--lossless-kv-compression gpu` is unsupported on this checkpoint because it lacks embedded GPU codec kernels; Prometheus metrics showed the default `4096 MiB` Engram row cache (`<1.5%` full, `~72 µs/gather` wait) needed neither `8G` inflation nor `ram` storage.

## Dated run history

- **2026-12-12** · [Swift Qwen4 FP8 versus stock FP8](../../findings/2026-12-12-qwen4-swift-fp8.md) on one Max-Q, direct C1/C4, quality and restoration, `no-promotion`. [Evidence](../../findings/2026-12-12-qwen4-swift-fp8-evidence/README.md).

- **2026-12-09:** [Qwen4-35B-A3B-FP8 single-GPU direct benchmark record](../../findings/2026-12-09-qwen4-35b-a3b-fp8-single-gpu.md) (one RTX PRO 6000 Blackwell Max-Q; direct functional, context, vision, C4 warm shared-cache, and 128-item FP8/unattested-BF16 control; incomplete `no-promotion`, not a qualification; [artifact index](../../findings/2026-12-09-qwen4-35b-a3b-fp8-single-gpu-evidence/README.md)).
- **2026-12-05:** [Anvil Forge End-to-End v2 Qwen4-35B-A3B LoRA and 3-Arm A/B Evaluation Campaign](../../findings/2026-12-05-anvil-forge-qwen4-lora-v2.md) (`Primary Node`, `2x RTX PRO 6000`, `max_seq_len=4096`, `r=16` BF16 LoRA, `challenger`, `no-promotion`; [artifact index](../../findings/2026-12-05-anvil-forge-qwen4-lora-v2-evidence/README.md)).
- **2026-12-04:** [Qwen4-35B-A3B FLARE 1P1D Qualification, 1M Staging Optimization, and Primary Promotion](../../findings/2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark.md) (`Primary Node`, `2x RTX PRO 6000`, `1,048,576` context, `C16`, `current`, `promoted`; [artifact index](../../findings/2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark-evidence/README.md)).

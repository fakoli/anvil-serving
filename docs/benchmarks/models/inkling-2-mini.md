# Inkling 2 Mini

<!-- benchmark-dossier/v2 -->

## Current status and review date

!!! info "Decision snapshot (2026-12-03 Primary Node promotion)"

    - **Product role:** Retained `rollback` primary deployment (`current`, `promoted` as of `2026-12-03`; superseded as active `llm.primary` on `2026-12-04` by [`Qwen4-35B-A3B-FLARE`](qwen4-35b-a3b.md) `1P1D`).
    - **Selected configuration:** `JMNI-Labs/Inkling-2-Mini-FLARE` `1P1D` (`GPU0` Prefill + `GPU1` Decode via Selene shared-memory pool `16G + 6G` + Anvil Serving `prefill_offload` `min_body_bytes=8192`), `1,048,576` tokens configured context, `65,536` max output tokens, `C16` concurrency, OpenAI `supportedReasoningEfforts` (`low`, `medium`, `high`, `xhigh`).
    - **Measured hardware (primary route):** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Workstation Edition`, `96 GiB` each); `Secondary Node` (`RTX 5090`) RTX 5090 bounded evaluation remains separate below.
    - **Evidence and bounded result:** `functional`, `capacity`, `quality`, `routed-client-acceptance`; `4K C16` `1,516.6 tok/s` agg (`32/32`), `Mixed C8` `16/16` (`200.8 tok/s` decode p50, `5.85 ms` ITL p95), `C1` `960K` `2/2`, `context`/`context-524k` `4/4`, `aider` `2/2`, `SWE-bench` `1/1` graded (`1/5` overall at 60-step cap); post-promotion `pool_only()` commit `736ed84` reduced host RSS from `46.02 GiB` to `41.77 GiB`.
    - **Decision:** `current`, `promoted` on `Primary Node`; stock Flare v0.5.3 `2x TP1` replicas recorded as `1.95x` faster on `524K` needle (`84.04s` vs `163.87s`) and `1.97x–1.98x` faster on `768K–960K` `C1` TTFO (`3/5` SWE, `6.74 GiB` RAM), incumbent GLM-5.3 retained as rollback.
    - **Important limitation:** Small capacity samples (`n=2..32`); `--max-tokens 4096` required to avoid reasoning-token truncation; 2026-11-26 RTX 5090 Q8 lane remains incomplete and must not be conflated with RTX PRO 6000 FLARE `1P1D`.
    - **Evidence cutoff:** 2026-12-03.
    - **Review date:** 2026-12-03.

### Historical RTX 5090 bounded snapshot (2026-11-26)

On single `NVIDIA GeForce RTX 5090`, Inkling 2 Mini original mixed-precision C1/24K at `16,384` max output scored `44/60` (`4` length stops, `no-promotion`), with Q8 incomplete (`OOM`). Full dual RTX PRO 6000 FLARE `1P1D` vs `2x TP1` evidence lives in [2026-12-03 Inkling 2 Mini FLARE 1P1D four-stack benchmark](../../findings/2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark.md).

## Immutable identity

### 2026-12-03 Primary Node promotion (`JMNI-Labs/Inkling-2-Mini-FLARE`)

- **Model artifact:** `JMNI-Labs/Inkling-2-Mini-FLARE` (`FLARE NVFP4`, `1,048,576` max context).
- **Selected engine (`T3` `1P1D`):** Patched Flare `1P1D` (fork PR `#1/#2`, commit `736ed84`) + Selene (`16G+6G`) + Anvil Serving `5d709c987` (`prefill_offload`, `PR #858`).
- **Comparison engine (`T4` `2x TP1`):** Stock Flare `v0.5.3` homogeneous replicas behind Anvil Serving `round_robin` (`model_identity=true`).
- **Checkpoint SHA / image digest provenance:** exact HF snapshot SHA and image digests remain private operator provenance (`not recorded in retained public packet`; see [`source-registry.json`](../../findings/2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark-evidence/source-registry.json)).

### Historical RTX 5090 identity (2026-11-26)

[Inkling 2 Mini](https://huggingface.co/thinkingmachines/Inkling-2-Mini) original checkpoint; Q8 is a separate fallback lane.

## Tested hardware and topology

### 2026-12-03 Primary Node (`2x RTX PRO 6000`)

- **Primary promoted topology (`T3` `1P1D`):** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Workstation Edition`, `96 GiB` each; `GPU0` Prefill + `GPU1` Decode over `Selene` DRAM shared-memory pool + `Anvil Serving` `prefill_offload`).
- **Homogeneous replica baseline (`T4` `2x TP1`):** `Primary Node` (`2x TP1` stock Flare replicas on `GPU0` + `GPU1`).

### Historical RTX 5090 topology (2026-11-26)

One NVIDIA GeForce RTX 5090; direct C1 bounded requests.

## Engine, quantization, KV, context, and concurrency recipe

### 2026-12-03 Selected `1P1D` recipe (`llm.primary`)

- **Contract:** `1,048,576` total tokens, `65,536` max output tokens, `C16` router concurrency, `prefill_offload` enabled (`min_body_bytes = 8192`), OpenAI `supportedReasoningEfforts` (`low`, `medium`, `high`, `xhigh`).
- **Selene & prefix-cache controls:** Selene shared-memory pool (`16G` memory, `6G` staging, `24G` `/dev/shm`); post-promotion commit `736ed84` `pool_only()` on prefill worker (`capture buffer 9.1 GiB / 8,293 slots`, `--prefix-cache-memory 0`) + decode worker (`--prefix-cache-memory 1G`, `slab 4.6 GiB / 4,156 slots`), yielding `41.77 GiB` combined RSS (`37 GiB` host RAM free).
- **Alternative `2x TP1` replica lane (`T4`):** `1,048,576` total tokens, `16`/replica (`32` router tier `round_robin`), `6.74 GiB` combined host RAM.

### Historical RTX 5090 recipe (2026-11-26)

Original mixed-precision runtime at C1/24K with a 16,384-token maximum output; Q8 results are separate.

## Evidence by measurement class

### 2026-12-03 Primary Node four-stack comparison (`1P1D` & `2x TP1`)

- **Fixed `4K` concurrency (`--max-tokens 4096`, `response_words=80`):** `1P1D` (`T3`) achieved `1,516.6 tok/s` aggregate at `C16` (`32/32`, `0.81s` TTFO p50, `8.63 ms` ITL p95) and `880.6 tok/s` at `C4` (`12/12`); `2x TP1` (`T4`) hit `1,060.0 tok/s` at `C4` (`12/12`, `3.99 ms` ITL p95).
- **Mixed-context saturation (`--ctx-tokens 0`):** `1P1D` completed `Mixed C8` `16/16` (`200.8 tok/s` decode p50, `4.67 / 5.85 ms` ITL p50/p95, `369.0 tok/s` agg), beating `2x TP1` (`157.6 tok/s`, `6.34 / 8.55 ms` ITL p50/p95, `15/16`) and GLM-5.3 (`137.6 tok/s`, `7.13 / 13.13 ms` ITL, `16/16`); Selene logged `1,000` ok puts, `0` errors, `433` `Copied` claims.
- **Max-context `C1` ladder (`32K–960K`, `n=2..3`):** both `1P1D` and `2x TP1` passed `2/2` through `960,000` tokens (`1P1D` `344.84s` vs `2x TP1` `173.78s`, `1.98x` faster on `2x TP1`).
- **Software harnesses:** `context` `4/4` (`262K`), `context-524k` `4/4` (`1P1D` `163.87s` vs `2x TP1` `84.04s`, `1.95x`), `aider` `2/2` (`Go` + `Py`), `SWE-bench_Verified` 5-task `scout` (`60`-step cap): `1P1D` `1/1` graded (`1/5` overall) vs `2x TP1` `3/3` graded (`3/5` overall).
- **Routed client acceptance:** Pi (`supportedReasoningEfforts` compatibility fix) & Hermes live smokes passed on `Primary Node` and `Companion Node`, OpenClaw updated `llm.primary` to `1,048,576`, and post-`736ed84` routed Selene smoke passed (`7,765` cached tokens, `0` errors).

### Historical RTX 5090 evidence (2026-11-26)

### Original runtime fixed set

**Status:** completed bounded C1/24K lane. **Measured:** 44/60 correct and complete-correct, four length stops. **Limits:** no matched Swift control. **Evidence:** dated finding and `inkling-original-summary.json`.

At the matched 16,384-token maximum output, the [original Inkling checkpoint](https://huggingface.co/thinkingmachines/Inkling-2-Mini) runtime transported
all 60 fixed-set requests; 44/60 were correct and complete-correct, with four
length stops and a 4.274-second median for complete-correct responses. The
earlier reduced 4,096-token cap result was 42/60 scored correct and 41/60
complete-correct, with 13 length stops. These are bounded local corpus results,
not a quality comparison with another model.

### Q8 protocol lane

**Status:** bounded protocol checks completed; quality incomplete. **Measured:** short coding, JSON, and 20/20 shared-prefix tools passed. **Limits:** quality run ended OOM; no fixed-set or throughput result. **Evidence:** `inkling-q8-summary.json`.

Direct coding, chart, JSON, tool, tool-result, streaming, and image/protocol
checks passed in their stated bounded scopes. The distinct Q8 lane passed short
coding, structured JSON, and 20/20 shared-prefix tools, but its quality run
ended OOM and it supplies no fixed-set or throughput result.

### Controls and limits

Inkling C2/8K was refused before container creation (38.6 GiB available versus
45.1 GiB required). A separate existing Swift on-demand recipe was also refused
before creation after cache reclaim (41.3 GiB available versus 58.0 GiB
required). No matched Swift comparison was fabricated.
The original split-mode baseline was restored with no active Swift or media
owner and 22 MiB observed GPU use.

## Decision and promotion state

!!! warning "Promotion remains human-gated"

    Benchmark reports, dossier entries, and artifacts never authorize live promotion or routing changes on their own.

### Retained or selected (`2026-12-03` `Primary Node` promotion)

After clean post-campaign incumbent restoration and explicit user authorization (`2026-12-03`), `JMNI-Labs/Inkling-2-Mini-FLARE` `1P1D` (`1,048,576` context, `65,536` max output, `C16`, `prefill_offload` + Selene) is **`current`, `promoted`** for `llm.primary` (`llm.auxiliary`, `vision.general`, `vision.ocr`) on `Primary Node`. Incumbent `AxonZeta/GLM-5.3-Flash-AZ-Focus-EXL3` (`TP2`) remains retained as rollback, and stock Flare v0.5.3 `2x TP1` replicas remain documented as an unpromoted comparison option favoring single-stream `524K–960K` latency and low host RAM (`6.74 GiB`).

### Historical RTX 5090 outcome (`2026-11-26`, rejected / unpromoted)

`no-promotion`; no cutover. See the [dated finding](../../findings/2026-11-26-ernie-inkling-runtime-evaluation.md) and the [historical same-hardware Swift finding](../../findings/2026-09-25-swift15-ninfer-5090-promotion.md).

## Failures and gotchas

### 2026-12-03 Primary Node limits (`1P1D` vs `2x TP1`)

- **Reasoning token budget:** Inkling 2 Mini consumed `~300–1,300+` reasoning tokens before visible output (`completion_tokens p50 = 1,021–1,829` on `4K`/`Mixed` runs), failing `--max-tokens 1024` capacity probes; `--max-tokens 4096` resolved this. Five cells (`T3 C8` `14/16`, `T4 C1` `5/6`, `T4 C8` `15/16`, `T4 C16` `30/32`, `T4 Mixed C8` `15/16`) still recorded 1–2 `length@4096` or `8,192`-char capture-limit misses.
- **SWE-bench step cap:** Four of five `1P1D` tasks and two of five `2x TP1` tasks hit the `60`-step `LimitsExceeded` cap (`1/1` graded / `1/5` overall on `1P1D` vs `3/3` graded / `3/5` overall on `2x TP1`).
- **Host RAM & single-stream tradeoff:** `1P1D` traded higher host RSS (`46.90 GiB` Phase 2, `46.02 GiB -> 41.77 GiB` post-`736ed84` `pool_only()`) and `1.95x–1.98x` slower `524K` needle / `768K–960K` `C1` TTFO (versus `2x TP1` at `6.74 GiB`) for mixed-concurrency decode isolation (`5.85 ms` vs `8.55 ms` ITL p95 at `Mixed C8`).
- **Client compatibility fix:** Pi `models.json` required replacing GLM-5.3 `chatTemplateKwargs` (`preserve_thinking`, rejected by Flare with `HTTP 400`) with OpenAI `supportedReasoningEfforts` `["low", "medium", "high", "xhigh"]`; fork `736ed84` also added duplicate `X-Flare-Prefill-Only` `HTTP 400` validation.

### Historical RTX 5090 limits (2026-11-26)

Inkling C2/8K and a separate existing Swift on-demand recipe were refused by
host-memory admission; Q8 quality ended OOM.

## Dated run history

- **2026-12-04:** Retained as `rollback` baseline after user-authorized `llm.primary` promotion of [`Qwen4-35B-A3B-FLARE`](qwen4-35b-a3b.md) `1P1D` ([2026-12-04 Qwen4-35B-A3B FLARE 1P1D benchmark](../../findings/2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark.md)).
- **2026-12-03:** [Inkling 2 Mini FLARE 1P1D versus 2x TP1, GLM-5.3-Flash, and Swift-1.5 27B Four-Stack Benchmark](../../findings/2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark.md) (`Primary Node`, `2x RTX PRO 6000`, `1,048,576` context, `C16`, `current`, `promoted`; [artifact index](../../findings/2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark-evidence/README.md)).
- 2026-11-26 — bounded original and Q8 lanes, `no-promotion`.

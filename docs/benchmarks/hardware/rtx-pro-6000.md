# RTX PRO 6000 benchmark view

## Hardware note — system memory since 2026-12-13

`Primary Node` now has `256 GB` of system memory (`8 x 32 GB` ECC DDR5 at
`5600 MT/s`, all eight channels populated, about `246.6 GiB` OS-usable). The
GPUs are unchanged. Every entry below dated before 2026-12-13 was measured with
`128 GB` (about `122.7 GiB` usable, four channels populated). Their memory
margins, including the 2026-12-05 `keep 128 GB` result, describe that earlier
configuration and are not current limits. The following campaign used the larger memory.

## 2027-01-02 — Flash 1214 LIL BVT4.1 HYB-E4M3 (2.54 bpw, `7101e1599a`) on stock Flare v0.8.1

Measured on the same two 96 GB Max-Q GPUs at `325 W` enforced each with `256 GB` DDR5. The [Flare v0.8.1 `7101e1599a` refresh finding](../../findings/2027-01-02-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-7101e159-flare-v081.md) promoted `gb202-tp1+tp2-202701020447` (`0` weight shard changes vs `6b8ee21736`, `8,475,904` pure-VRAM KV tokens, `14.0 GiB` / `55,606` host prefix slots, `112G` hybrid Engram `83.8%` hit / `0` evictions). Prefill `24,318 / 24,465`, `C1` `232.1 / 238.9 / 229.3`, `C8` `790.4 / 792.1 / 776.8`, `C16` `1,099.7 / 1,096.7 / 1,072.4`, `C32` `1,541.0 / 1,547.7 / 1,543.4` tok/s, `shared 32K C12` warm `2,452` tok/s (`0.03 s` p50). `126.4 / 156.0 GiB` cgroup (`0` swap), `75.2 GiB` `MemAvailable`. [Model dossier](../models/deepseek-v41-flash.md).

## 2027-01-01 — Flash 1214 LIL BVT4.1 HYB-E4M3 (2.54 bpw) on stock Flare v0.8.1

Measured on the same two 96 GB Max-Q GPUs at `325 W` enforced each with `256 GB` DDR5 (`246.6 GiB` usable). The [Flare v0.8.1 LIL 2.54 bpw finding](../../findings/2027-01-01-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-flare-v081.md) promoted `local-inference-lab/DeepSeek-V4.1-Flash-1214-BVT4.1-HYB-E4M3-2.54bpw-QAD-FLARE@6b8ee21736` (`gb202-tp2`, `Bvt33DecodeLayerKernel` megakernel, `C=32`, `8,432,128` pure-VRAM KV) with `112G` hybrid Engram (`82.9%` hit rate, `0` evictions) and `16G` host prefix cache (`14.0 GiB` / `55,606` slots; `2,942` agg tok/s warm `32K C12`, `0.03 s` TTFT p50). Removing `CUDA_DEVICE_MAX_CONNECTIONS=32` and `--mtp-adaptive-verification` cleared initial `0/20` warm shared-prefix corruption (`140/140` clean). Prefill `24,342 / 24,474`, `C1` `229.8–236.8` (`+9.7%..+14.8%` vs `2.52 bpw`), `C8` `782.5–791.2`, `C16` `1,092.9–1,109.2`, `C32` `1,534.6–1,552.7` tok/s. Cgroup steady `126.3 / 156.0 GiB` (`0` swap), `51 GiB` `MemAvailable`. [Model dossier](../models/deepseek-v41-flash.md).

## 2026-12-30 — Flash 1214 LIL BVT-HYB-INT8 (2.52 bpw) on stock Flare v0.8.1

Measured on the same two 96 GB Max-Q GPUs at `325 W` enforced each with `256 GB` host RAM (`246.6 GiB` usable). The [Flare v0.8.1 LIL 2.52 bpw finding](../../findings/2026-12-30-deepseek-v41-flash-1214-lil-hyb-int8-252bpw-flare-v081.md) promoted `local-inference-lab/DeepSeek-V4.1-Flash-1214-BVT-HYB-INT8-PoC-2.52bpw-FLARE@9d915a3a` (`DCP=2`, `C=32`, `9,291,520` pure-VRAM KV) with `112G` hybrid Engram (`2/4` shards / Table 0 `97.3 GiB` in RAM + `20,936 MiB` row cache, **`~80%` NVMe read cut**, `91.86%` Table 1 hit rate, `0` evictions) and `24G` host prefix cache (`21.0 GiB` / `83,409` slots; `100.0%` warm `32K C12` hit, `0.05 s` TTFT p50, `1,816` agg tok/s). Prefill `24,314 / 25,136` (`+3.3% / +5.9%`), `C8 @ 128K` `979.4` (`+21.9%`), `C1` `205.5–209.4`, `C16` `1,053.6–1,066.9`, `C32` `1,527.5–1,562.9` tok/s. Cgroup steady `147.7 GiB` (`168.0 GiB` cap, `0` swap), `63.9 GiB` `MemAvailable`. [Model dossier](../models/deepseek-v41-flash.md).

## 2026-12-29 — Flash 1214 BVT v3.1 (2.42 bpw) on stock Flare v0.8.0

Measured on the same two 96 GB Max-Q GPUs at `325 W` enforced each with `256 GB` host RAM. The [Flare v0.8.0 finding](../../findings/2026-12-29-deepseek-v41-flash-1214-bvt3-flare-v080.md) promoted stock HyperFlare `v0.8.0` on unchanged `eidonix` BVT3 (`0964e5b4`): `C8` `829.1 / 814.9 / 803.6`, `C16` `1,160.0 / 1,157.5 / 1,148.7`, `C32` `1,616.5 / 1,613.5 / 1,600.1` tok/s, `19,048,960` KV (`19,107,328` after `#1594` `--prefix-cache-memory 0` hardening). [Model dossier](../models/deepseek-v41-flash.md).

## 2026-12-26 — Flash 1214 & NemoChonk-Nano-95B 6-way 325 W qualification

Measured on the same two 96 GB Max-Q GPUs at `325 W` enforced each with `256 GB` host RAM under patched Flare `v0.7.10`. The [6-way qualification finding](../../findings/2026-12-26-deepseek-v41-flash-1214-top5-flare-v0710.md) compared `eidonix` BVT3 `2.42 bpw` (`19.05M` KV, `C32 1,534–1,622 tok/s`) against `TrellisMX v2`, `WARMIND v4.0` PAIR8K, `LIL Stock` PAIR8K, blocked `NemoChonk LocalSpark`, and `WARMIND NemoChonk-Nano-95B` (`25.20M` KV, `C16 2,313.6 tok/s`, `2.32 GiB` steady RAM). `no-promotion`; incumbent restored. [Model dossier](../models/deepseek-v41-flash.md).

## 2026-12-23 — Flash 1214 BVT v3.1 (2.42 bpw) on patched Flare v0.7.10

Measured on the same two 96 GB Max-Q GPUs at 300 W each with 256 GB host RAM.
The [Flare v0.7.10 BVT v3.1 finding](../../findings/2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710.md)
compared `eidonix` BVT3 (`0964e5b4`, `DCP=2`, `C=32`) and `WARMIND` BVT3.1 DUO v3.5
(`23445530`, `DCP=1`, `C=16`) back-to-back on Flare `v0.7.10` against the Dec 20
`2.35 bpw` QAD incumbent on `v0.7.7`: `eidonix` lifted `C=1` decode `+9.0%` to
`+12.3%`, lifted `C=8`/`C=16` decode `+34.7%` to `+40.1%`, sustained `C=32` at
`1,500–1,525 tok/s` flat through `128K`, and expanded pure-VRAM KV `+84.9%`
(`18,961,664` tokens, `15.9 GiB`), while passing native vision/OCR, `9/9` `32K`
quality, and `cache_salt` isolation on patched `v0.7.10` (`22ca7b2d8b`).
`WARMIND` led `C=16` (`1,113–1,142 tok/s`) with `8,696,960` KV tokens and live
DUO steering (`challenger`, `no-promotion`).
[Model dossier](../models/deepseek-v41-flash.md).

<!-- benchmark-records:metrics:2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710 -->

## 2026-12-20 — Flash 1214 QAD on patched Flare v0.7.7

Measured on the same two 96 GB Max-Q GPUs at 300 W each with 256 GB host RAM.
The [Flare v0.7.7 upgrade finding](../../findings/2026-12-20-deepseek-v41-flash-1214-qad-flare-v077.md)
held checkpoint `41a528b8` fixed while moving from `0.7.5-lil-dcp` to patched
`v0.7.7` (`7af4768127` + `ff8441ea`): LIL `standard/1` stayed within −1.9% to +3.0%
(`11/11`, `0` errors), `9/9` `32K` quality passed, `cache_salt` isolation passed,
and GPU KV pool moved from `11,141,120` to `10,252,672` tokens (−8.0%).
[Model dossier](../models/deepseek-v41-flash.md).

<!-- benchmark-records:metrics:2026-12-20-deepseek-v41-flash-1214-qad-flare-v077 -->

## 2026-12-17 — Flash 1214 QAD comparison

Measured on the same two 96 GB Max-Q GPUs at 300 W each with 256 GB host RAM.
The [QAD finding](../../findings/2026-12-17-deepseek-v41-flash-1214-qad.md) separates sustained decode,
completion diagnostics and scheduler screening. Host available RAM fell slightly
even though container accounting fell sharply. No extra cache allocation followed.
[Model dossier](../models/deepseek-v41-flash.md).

[Public LIL comparison](../../findings/2026-12-17-deepseek-v41-flash-1214-qad.md#public-local-inference-lab-comparison) · [Pre-QAD](https://docker.local-inference-lab.ai/bench/runs/3cNUXRz8Lh_p) · [QAD](https://docker.local-inference-lab.ai/bench/runs/qPg-Mlm-bgnK). Single-stream decode gained 4.6–6.1% across the three contexts. At 16 streams, throughput stayed within 0.8% of pre-QAD.

The [QAD output budget test](../../findings/2026-12-17-deepseek-v41-flash-1214-qad.md#qad-output-budgets) recorded five truncations at 8K and none at 32K or 64K across five prompts repeated three times per budget.

<!-- benchmark-records:metrics:2026-12-17-deepseek-v41-flash-1214-qad -->

## 2026-12-15 — Flash 1214 with 256 GB of host RAM

Two 96 GB Max-Q GPUs shared the model over PCIe 5.0 x16 at 300 W per GPU.
The [disk vs RAM trials](../../findings/2026-12-15-deepseek-v41-flash-1214.md) left 91.5 GiB available
after returning to 16 slots and disk Engram, up from 25.6 GiB with eight slots
and RAM Engram. The slot ceiling and prefix cache also changed.
[Model dossier](../models/deepseek-v41-flash.md) · [Local Inference Lab run](https://docker.local-inference-lab.ai/bench/runs/3cNUXRz8Lh_p#performance)

<!-- benchmark-records:metrics:2026-12-15-deepseek-v41-flash-1214 -->

## 2026-12-12 — Swift Qwen4 FP8 versus stock FP8

One Blackwell Max-Q (97,887 MiB) ran both vLLM TP1 configurations with GPU embedding placement requested, NVFP4 KV and MTP-3. Both retrieved a marker at 1,048,448 input tokens and completed 26 capacity requests each across C1 and C4. Natural answer lengths limit timing comparisons. No promotion. [Finding](../../findings/2026-12-12-qwen4-swift-fp8.md) · [Capacity observations](../../findings/2026-12-12-qwen4-swift-fp8-evidence/raw/capacity.json).

## 2026-12-09 — Qwen4-35B-A3B-FP8 one-GPU limited benchmark

One RTX PRO 6000 Blackwell Max-Q (`97,887 MiB`) ran the exact FP8 revision through a `1,048,448`-input-token boundary probe plus a `128`-token reserve. A warm shared-cache C4 natural-output cell (`n=4`) measured `417.54` aggregate output tok/s. That C4 cell is not comparable to cold or unique-cache results, nor to a multi-GPU lane. `no-promotion`: absent restoration and BF16-control identity mean this is not a qualification. [Finding](../../findings/2026-12-09-qwen4-35b-a3b-fp8-single-gpu.md).

## 2026-12-05 — DeepSeek V4.1 Flash 1017 FLARE TP2 128 GB validation, 1M qualification, and primary promotion

Measured directly on `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition`, `97,887 MiB` each, `300 W` TDP; `128 GB` / `122.70 GiB` OS-usable RAM; PCIe Gen5 NVMe). User-authorized primary promotion selected `local-inference-lab/DeepSeek-V4.1-Flash-1017-TrellisMX-2.35bpw-FLARE` `TP=2` (`1,048,576` context, `65,536` max output, `C16`, NVMe `O_DIRECT+io_uring` Engram `32 GiB` row cache + `4` disk workers, `6.63M` GPU KV tokens, zero Selene pool): Phase 1 (`C=1`, `1 GiB` cache) passed `139/139` (`9.51 GiB` peak cgroup, `78.12 GiB` min `MemAvailable`, `12`-min soak); Phase 2 (`C=16`, `32 GiB` cache) passed `200/200` server requests (`42.56 GiB` peak cgroup, `47.36 GiB` min `MemAvailable`, `0` swap-outs, `0.0%` PSI, `97.9%` Engram hit rate), `10/10` `eval preflight`, `8/8` unique-prefix needle retrieval through **`1,035,640` actual tokens** (`73.85s` cold TTFT, `14,024 tok/s` prefill, `99.9%` hit), `4/4` concurrent `4×208K` (`832,840` tokens in `48.33s`, `17,232 tok/s` agg), `328.3 tok/s` `C=1` decode p50 (`192.0 tok/s` non-thinking prose), `991.6 tok/s` `4K C16` agg (`32/32`), and `607.0 tok/s` `Mixed C16` agg (`32/32`; shared-cache sweeps, `4K C1` truncated `1/6` `low` / `2/6` `default` at `4096` cap, no `aider`/`SWE` run in this window). See [2026-12-05 DeepSeek V4.1 Flash 1017 FLARE TP2 benchmark](../../findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark.md) and [DeepSeek V4.1 Flash dossier](../models/deepseek-v41-flash.md).

## 2026-12-05 — Anvil Forge Qwen4-35B-A3B v2 LoRA & 3-arm A/B evaluation

Measured on `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition`, `97,887 MiB` each; `125,645 MiB` host RAM). Inside a managed maintenance window (`4,481.7s` total) over the live `Qwen4-35B-A3B-FLARE` `1P1D` deployment, `anvil-serving forge train run` fine-tuned a BF16 `r=16` LoRA adapter (`qwen4-35b-a3b-forge-v2`, `max_memory_gib=68`, `max_seq_len=4096`, `930` steps, `4,028.6s`) on `4,203` ToS-clean records (`3,720` train / `483` val), lowering held-out validation perplexity `-26.27%` (`6.9847 -> 5.1500`). Across the 8-task `examples/forge/tasks-anvil-core.json` A/B pack (`reasoning_effort=low`), `live_serve`, `base_bf16`, and `adapter_bf16` all scored `1/8` (`12.5%`) with `0` leakage and `0` A/B repetition loops; reverse-order `1P1D` restoration passed post-restoration smoke preflight (`P0` `1.073s`, `D1` `1.032s`). `challenger`, `no-promotion`. See [2026-12-05 Anvil Forge v2 campaign](../../findings/2026-12-05-anvil-forge-qwen4-lora-v2.md) ([artifact index](../../findings/2026-12-05-anvil-forge-qwen4-lora-v2-evidence/README.md)).

## 2026-12-04 — Qwen4-35B-A3B FLARE 1P1D vs Inkling 2 Mini 1P1D

Measured directly on `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Workstation Edition`, `96 GiB` each; `GPU0` Prefill + `GPU1` Decode via Selene shared-memory pool). User-authorized primary promotion selected `local-inference-lab/Qwen4-35B-A3B-FLARE` `1P1D` (`1,048,576` context, `65,536` max output, `C16`): `119/119` requests completed across `4K C1..C16`, `Mixed C4/C8`, and `32K–960K` `C1` (`15,056 tok/s` `C1` prefill, `867.1 tok/s` `4K C16` agg in `13.91s`, `Mixed C8` `303.0 tok/s` dec p50 at `3.79 ms` ITL p95 vs `200.8 tok/s` / `5.85 ms` on Inkling 2 Mini `1P1D`), `context` `4/4` (`262K`) & `context-524k` `4/4` (`524K`), native vision + `102/102` `P0->D1` multimodal transfer, `aider` Py `1/1`, `aider` Go `0/1` (`16K` reasoning cap), and 5-task `SWE-bench` `2/4` graded (`2/5` overall). Post-promotion Selene `--memory 6G --staging 16G` buddy rebalancing + `--embedding-table-workers 4` eliminated `NoWindows` (`8 -> 0`) and cut `524K`/`960K` TTFT `2.02x–2.04x` (`32.412s` and `69.236s`, `100%` cached). See [2026-12-04 Qwen4-35B-A3B FLARE 1P1D benchmark](../../findings/2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark.md).

## 2026-12-03 — Inkling 2 Mini FLARE 1P1D vs 2x TP1 and GLM-5.3-Flash TP2

Measured directly on `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Workstation Edition`, `96 GiB` each); `Secondary Node` (`1x RTX 5090`) is documented separately on [rtx-5090](rtx-5090.md). User-authorized primary promotion selected `JMNI-Labs/Inkling-2-Mini-FLARE` `1P1D` (`1,048,576` context, `C16`): `4K C16` reached `1,516.6 tok/s` aggregate (`32/32`), `Mixed C8` completed `16/16` with `200.8 tok/s` decode p50 and `5.85 ms` ITL p95 (vs `157.6 tok/s` / `8.55 ms` for `2x TP1` replicas and `137.6 tok/s` / `13.13 ms` for `GLM-5.3-Flash` `TP2`), `960K C1` passed `2/2`, `context`/`context-524k` passed `4/4`, and `aider` passed `2/2` (`1/1` graded / `1/5` overall on 60-step `SWE-bench` vs `3/3` / `3/5` for `2x TP1`). Post-promotion `pool_only()` hardening reduced `1P1D` host RSS from `46.02 GiB` to `41.77 GiB` (vs `6.74 GiB` for `2x TP1`). See [2026-12-03 Inkling 2 Mini FLARE 1P1D four-stack benchmark](../../findings/2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark.md).

## 2026-11-30 — GLM-5.3 Flare versus AZ-Focus bounded comparison

Two RTX PRO 6000 Blackwell Max-Q GPUs in TP2 produced a retained 50/60 tie on
the matched quality set. Flare trailed the five-issue SWE scout 2/5 to 4/5 and
Flare raw agentic tasks scored 2/3; AZ reported 3/3 is undated and lacks its native artifact. The fresh cold three-request check was 3/3 per
arm and 5.64 s versus 3.39 s. Fresh 2K/C1 and one-wave 32K/C4 were zero-reuse;
the latter nearest-rank p50 values were 11.84 s versus 13.33 s. Other Flare cells reused cache.
`no-promotion`; no hardware capacity maximum or promotion claim. Subsequent normal-service recovery passed authenticated memory retain and recall. [Finding](../../findings/2026-11-30-glm53-flare-az-focus.md) · [Evidence](../../findings/2026-11-30-glm53-flare-az-focus-evidence/README.md).

## 2026-11-26 — ERNIE 5.5 Flash Preview bounded evaluation

Two RTX PRO 6000 Blackwell Max-Q GPUs in TP2 ran a text-only candidate against
the retained AZ-Focus text baseline. The fixed 60-case result was 46/60 for
ERNIE and 49/60 for AZ-Focus; no primary-route change followed. ERNIE completed
one single-target 999,990-actual-input-token lookup and bounded C8/C16 output
cells, but neither proves broad context reliability or full-window capacity.
The detailed [finding](../../findings/2026-11-26-ernie-inkling-runtime-evaluation.md)
keeps the external-LIL workload, hardware, cache, and timing-boundary mismatch
explicit.

**2026-11-21 Sage S2.1 Flash TensorFold qualification:** two NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition GPUs, TP2, completed four bounded profiles. R2 native MTP at 64K/C4 was 8/8 natural requests at 115.09 aggregate output tok/s; R4 native MTP at 327K/C2 was 8/8 at 103.77 aggregate output tok/s and 4/4 single-request retrievals through 259,774 actual input tokens. Startup was 147.6s; preflight 5/5/tools 20/20; agentic/context/image evidence remains retained. Neither is simultaneous full-window capacity or a promotion decision; both strict C1 arms failed 20/20. [Finding](../../findings/2026-11-21-sage-s21-flash-qualification.md) · [Evidence](../../findings/2026-11-21-sage-s21-flash-qualification-evidence/README.md).

**2026-11-13 Mia TensorFold functional checks:** two96GiB Max-Q cards at300W passed the [runtime delta](../../findings/2026-11-13-tensorfold-mia-runtime-functional.md): truncated Messages500 fixed,128-entry prompt scoring, tools/image, C4 canaries and cache restart.1164 coherent telemetry samples observed four active streams; this is not a speed or simultaneous-full-window capacity measurement.

**2026-11-09 TensorFold reasoning controls:** the dual-card GLM EXL3
[quality investigation](../../findings/2026-11-09-tensorfold-reasoning-budget.md)
keeps the response cap at 16K while changing request-local Max/Low effort.
Both Low repetitions passed their first contained Go test; both Max
repetitions failed after response-cap starvation. The newer disk-cache/process baseline
and coexisting user traffic preclude a historical or isolated performance
comparison. No deployment or global model-policy change follows.

**2026-11-09 request-control rollout follow-up:** merged support is deployed
in the local CLI/router. The separate dual-card C1 check on one Go task
retains ten responses: Max/8,192 passed 1/2 jobs and Low/unset 1/1 at a 16,384
response cap. Second Max failed both attempts at that cap without exhausting
whole-job time/call budgets; 8,192 is not established as a reliable fix or
default. Sharded-KV runtime differs from the original disk-only matrix, with
no contemporary unbounded-Max control or causal quality/speed claim. B10
remains partial: remote-controller numeric admission is unsupported and
observer migration is deferred. No hardware-capacity or promotion claim
follows.
[Follow-up](../../findings/2026-11-09-tensorfold-reasoning-budget.md#source-and-rollout-follow-up-2026-11-09)
· [Summary](../../findings/2026-11-09-tensorfold-thinking-budget-rollout-evidence/summary.json)
· [Evidence index](../../findings/2026-11-09-tensorfold-thinking-budget-rollout-evidence/README.md).

**2026-11-08 TensorFold Go validation:** the dual-card GLM EXL3 lane passed
the selected Go task on its first 32K attempt, while both 16K attempts failed
after length-finished responses. Two targeted profile checks on one task
provide `quality` evidence, with no hardware-capacity, performance or promotion
claim. [Finding](../../findings/2026-11-08-tensorfold-go-validation.md) ·
[Evidence index](../../findings/2026-11-08-tensorfold-go-validation-evidence/README.md).

**2026-11-02 FP8+DFlash2 challenger:** one RTX PRO 6000 Blackwell Max-Q
measured bounded native evidence, but strict 128-word/canary passed 0 of 6.
`no-promotion`; pretrial service was restored with tighter RAM containment. [Finding](../../findings/2026-11-02-swift-fp8-dflash2.md).

**2026-11-02 routed observational follow-up:** one unchanged TP1 profile
passed chat-family checks except a Responses authorization block and returned a
needle at 108,178 actual prompt tokens in 30.337 seconds. The 64K/C1 cell was
0/6 performance-eligible, the 224K nominal request was rejected before
upstream, and remaining capacity cells were skipped. This is not capacity,
speed, or promotion evidence. [Finding](../../findings/2026-11-02-swift-fp8-dflash2-live-followup.md).

**2026-11-01 Swift TP1 qualification accepted:** one RTX PRO 6000 Blackwell Max-Q
measured the final TP1 capacity population (10 cells, 72 requests), resource
window, and final functional/quality evidence. C2 is the selected interactive
setting with a retained 32K decode soft miss; C1 remains latency-first. This is
not sixteen-active-request or stable-p99 evidence. [Finding](../../findings/2026-11-01-swift-tp1-gpu0.md).

**2026-11-01 — keep the current configuration:** the dual-card
[cache-layout and DFlash scouts](../../findings/2026-11-01-runtime-scouts.md)
each completed 144 timed requests at ~6K/~25K actual input and requested C1/C4.
Neither met the 10% E2E improvement gate against both baseline controls.
The layout candidate added 38.60% reported KV slots; DFlash2 K3 reduced them
40.63%. Both original configurations were restored; `no-promotion`.
Target identity is private. These are bounded natural-output scouts, not
controlled speculative-speedup, full-context or broad quality evidence.
[Dossier](../models/private-runtime-scouts.md) ·
[Raw evidence](../../findings/2026-11-01-runtime-scouts-evidence/README.md).

**2026-10-26 Qwen3.8 Flash Next three-recipe scout — final, no-promotion:** Ignis 0.8.0, vLLM r2, and Flare r2 each used one RTX PRO 6000 Blackwell Max-Q in serialized single-request functional/context scouts. Agentic passed 6/6 and context 9/9 per recipe, up to 114,588 observed prompt tokens. Coding results were mixed and historical output attribution is uncertain because the shared router's buffered-text path collapses repeated spaces; original HTTP bodies were not retained. The second card was not used for performance evidence. vLLM and Flare C1 each ended 0/8 performance-eligible. Exact prior route/output-cap configuration and GLM incumbent readmission passed local checks; router uses reviewed PR #704 overlay, not original image. No speed result, capacity qualification, engine ranking, or promotion claim. [Finding](../../findings/2026-10-26-flash-next-engine-qualification.md) · [evidence](../../findings/2026-10-26-flash-next-engine-qualification-evidence/README.md).

**2026-10-26 Ignis 0.8 mandatory-tool qualification:** [one-card functional evidence](../../findings/2026-10-26-ignis-080-preflight.md) retains the original unseeded `auto` tools result at 3/4. On the same immutable Ignis/model/recipe, the documented request-level `required` path with normal thinking passed 3/3 mechanism cells, a 5/5-check and 9/9-observation preflight, and a 4/4 different-seed repeat. The candidate point snapshot recorded 96,027 MiB on the measured card and 0 MiB on the protected equal card; phase-two managed cgroup peak was 41.86 GiB with zero OOM events. Exact operational restoration passed. These are functional/resource observations, not capacity or performance evidence. No promotion.

**2026-10-26 reasoning-close GPU marker trace:** [bounded actual-GPU diagnostic](../../findings/2026-10-26-marker-gpu-trace.md). One Max-Q ran the preweight marker and sampling gates; the dual-Max-Q pair served one C1 request. The exact-answer response had one close at index 64 with matching budget-store observations on both ranks, but the frozen analyzer remained `unknown` because the trace had one token after the 75-token API response. No second close reproduced. Operational restoration passed; strict JSON functional acceptance remained incomplete. No hardware ranking, capacity, speed, resolution or promotion claim. [Summary](../../findings/2026-10-26-marker-gpu-trace-evidence/summary.json) · [Evidence index](../../findings/2026-10-26-marker-gpu-trace-evidence/README.md).

**2026-10-25 sampling upstream-tolerance trial:** [Bounded kernel and model evidence](../../findings/2026-10-25-sampling-upstream-tolerance.md). The prospective upstream count gate passed all eight forced cases and 272 ordinary rows. One model request avoided the earlier token-0 loop but emitted closing markers at positions 64 and 126 and failed strict output. Exact operational restoration passed; matched JSON smokes failed before and after, with no established regression. No promotion; Ignis held. [Summary](../../findings/2026-10-25-sampling-upstream-tolerance-evidence/summary.json) · [Evidence index](../../findings/2026-10-25-sampling-upstream-tolerance-evidence/README.md).

**2026-10-25 sampling-reference diagnostic:** [independent synthetic split-top-p checks](../../findings/2026-10-25-sampling-reference.md) measured one RTX PRO 6000 Blackwell Max-Q. All eight forced cases passed, but the patch retained one extra token on one of 272 ordinary rows and failed the strict local no-worse gate. Candidate weights and model inference never started; two GPUs were only reserved for the planned serve. Exact operational restoration passed, while the restored incumbent failed its single strict JSON smoke. No hardware ranking, capacity, speed, end-to-end fix, or promotion claim. [Summary](../../findings/2026-10-25-sampling-reference-evidence/summary.json) · [Evidence index](../../findings/2026-10-25-sampling-reference-evidence/README.md).

**2026-10-25 sampling-fix trial:** [synthetic sampling-kernel checks](../../findings/2026-10-25-sampling-fix.md) measured CUDA device 0 on one RTX PRO 6000 Blackwell Max-Q. Two GPUs were reserved for the planned candidate serve, but model weights and distributed inference never started. Ordinary-mask parity failed after partial forced-token success. No hardware ranking, capacity or speed claim. [Authoritative summary](../../findings/2026-10-25-sampling-fix-evidence/summary.json) · [Evidence index](../../findings/2026-10-25-sampling-fix-evidence/README.md).

**2026-10-25 isolated reasoning-boundary diagnostic:** one C1 request on the dual RTX PRO 6000 Blackwell Max-Q incumbent failed the numeric budget transition. See the [measured outcome and limitations](../../findings/2026-10-25-glm-diagnostics.md#isolated-reasoning-boundary-follow-up). Functional diagnostic; `no-promotion`, Ignis held, runtime unchanged.

**2026-10-25 GLM Go/Rust diagnostics:** the [16K/32K Aider completion-cap diagnostic](../../findings/2026-10-25-glm-diagnostics.md) completed six measurements on the dual-card GLM configuration, with one passing and five failing task grades. Two supported cells remained unstarted and four reasoning controls were blocked. All six jobs have complete engine/GPU/host/cgroup telemetry and verified closure. Raw grades remain separate from completed measurements; this diagnostic establishes no causal cap benefit or hardware ranking. No Ignis run or promotion. [Authoritative summary](../../findings/2026-10-25-glm-diagnostics-evidence/summary.json) · [Evidence index](../../findings/2026-10-25-glm-diagnostics-evidence/README.md).

Closure through the final postcheck took 26.73 minutes. Sampled host available RAM ranged from 69.30 to 71.49 GiB; observed host and serving-cgroup OOM counters did not increase. Three additional Aider request starts lack captured responses, so their usage remains unknown; completed measurement eligibility does not imply complete token accounting.

**2026-10-25 R12/R13 successor:** the dual-card GLM FP4 incumbent completed 44 measured/graded jobs (38 pass, six fail), with four cancelled unknowns. R13's configured one-card Ignis candidate was refused before creation; it supplied no GPU workload or capacity result. Exact incumbent restoration and explicit minimal-thinking Pi acceptance passed; historical thinking-off failure remains open. No hardware/engine comparison or promotion follows. [Finding](../../findings/2026-10-24-evaluation-platform-ignis.md#2026-10-25-successor-r12-baseline-and-r13-admission-refusal) · [Authoritative summary](../../findings/2026-10-25-evaluation-platform-r12-r13-evidence/summary.json) · [Evidence index](../../findings/2026-10-25-evaluation-platform-r12-r13-evidence/README.md) · [Manifest](../../findings/2026-10-25-evaluation-platform-r12-r13-evidence/artifact-manifest.json).

**Historical R5–R10 evaluation-platform diagnostics, 2026-10-24–25:** the dual-card GLM FP4 incumbent executed the coding/tool workload; the one-card Ignis 0.8 candidate reached startup only. R8 retains 42 complete incumbent grades (32 pass, ten fail) with censored remaining rows and unknown final interval. A separate mixed-C4 canary verified four complete measurements and shared closure, with one valid task failure. R9 host-reserve refusal and R10 monitoring identity refusal supply no candidate inference or hardware-capacity result. Exact incumbent service restoration passed, while strict Pi final-text acceptance failed. The pilot remains incomplete; no comparative performance or promotion claim follows. [Finding and population boundaries](../../findings/2026-10-24-evaluation-platform-ignis.md).

**2026-10-21–23 Flare engine investigations:** the dual-card TP2 reports are
bounded diagnostic evidence, not a hardware ranking or a promotion. The
[engine-testing index](../engine-testing.md) links every retained finding and
its restoration boundary.

**Historical primary decision, 2026-10-17:** the operator selected the pinned NVIDIA
GLM-5.3-Flash FP4 recipe as the best current fit for this deployment. Its
TP2/DCP2, FP8-KV, 327,680-token/C4/MTP3 configuration is human-approved and
promoted; EXL3 r11 is retained as rollback. Direct/routed and fresh C1/C2/C4
acceptance passed. Subsequent checks accepted five Pi process combinations,
both primary Hermes CLI profiles, Companion Node/Mac OpenClaw Gateway, and
WebUI catalog reconciliation. The complete controlled A/B remains the numeric
comparison: faster C1 prefill/decode, mixed concurrent latency, and narrow GPU
headroom. Full fleet catalog/session propagation remains blocked by the older
13-target NativeWorkflows custody gap; public web publication remains pending.
[Promotion record and KV accounting](../../findings/2026-10-17-glm53-nvidia-fp4-promotion.md).

**2026-10-17 GLM serving-performance comparison:** on the dual RTX PRO 6000 Blackwell Max-Q pair, 12 matched EXL3 r11-control/NVIDIA-FP4 candidate pairs produced 24 accepted cells and 84 requests per arm across four actual-input strata and C1/C2/C4. The retained canonical finding carries the full measured table and coverage, including per-device memory and runtime-KV observations; allocated KV tokens are not proof of simultaneous full-window capacity. The original 42-cell matrix closed partial with one visible-output-overrun failure and 17 stop-rule-blocked cells. The candidate was not qualified or promoted when that comparison closed; SWE, endurance, no-speculation, and MTP-off comparisons were not measured. Exact r11 restoration passed direct and routed smokes, router readmission, and protected-state checks. [Finding](../../findings/2026-10-17-glm53-serving-performance.md).

**2026-10-16 SGLang, Qwen, and Nemotron comparison:** The original GLM baseline C1 and Nemotron C1 each had 0/4 performance-eligible requests. SGLang GLM and Qwen FP4 passed preflight/Oracle prerequisites but terminal SWE evidence was 0/5 resolved (2/5 graded) and 2/5 resolved (4/5 graded). Nemotron passed preflight 6/6, vision 18/18, and context 2/2, but Oracle was 48/54. No candidate entered C4 or a controlled throughput population; the exact GLM restoration remains the campaign boundary. [Finding](../../findings/2026-10-16-sglang-qwen-comparison.md).

**2026-10-16 GLM v0.9.1 trial:** on the dual RTX PRO 6000 Blackwell Max-Q pair, the R2 candidate passed functional, Oracle, image, bounded-context, and sampled reserve checks, but resolved 3/5 pinned SWE cases below the four-case replacement gate. It is `rejected`/`no-promotion`; the original GLM was exactly restored. The fresh original control also resolved the same five cases at 3/5. Its 1725/1745 MiB sampled minima use the historical incumbent waiver and are not a challenger reserve pass. No capacity, stability, DFlash, throughput, causal, comparative-quality, or model-family claim is made. [Finding](../../findings/2026-10-16-glm-v091-trial.md).

**Historical bounded recommendation, 2026-10-13:** The retained recommendation was the non-abliterated official-base GLM TR3 EXL3 4-bpw R11 baseline: TP2/EP2/DCP1, FP8 DS-MLA KV, 327680 configured tokens, C4, APC, no speculation, and vision 8. R19 accepted exact restoration with direct 13/13, routed tools/SSE/JSON_OBJECT and vision/OCR, Pi settled read, Hermes, OpenClaw high 9/9, and Hindsight recall/retain. Thinking-off remains failed and unified evaluation is not blanket green. The fresh fixed-five baseline is 2/5; retention does not claim a universal quality winner or a new full-context C4 measurement. [Exact configuration and evidence](../../findings/2026-10-13-full-qualification.md).

**2026-10-13 full qualification:** only TP1/TP2 measurements on the dual RTX PRO 6000 Blackwell Max-Q pair are included. The GLM baseline capacity cells retained actual prompt means of 25,280.5 (32K/C1), 25,281.125 (32K/C4), 106,520 (128K/C1), and 216,194.67 (256K/C1); their 3–8 request populations do not support a p99 claim. The baseline fixed-five result was 2/5. Terminal Ignis was 2/5 resolved, 2/5 graded, and three empty, with C8 6/13 preflight, serial C1 6/6, and 24 recovered SWE engine-full retry notices retained separately. No candidate was promoted. [Finding](../../findings/2026-10-13-full-qualification.md).

**2026-10-06 replacement-quality scout:** MiMo V2.6 Flash RL TP2 no-spec and Lovesenko GLM-5.3-Flash TR3 4-bpw Abliterated TP2 were tested on the dual-Max-Q pair. MiMo passed preflight 25/25 and frozen SWE 4/5 but missed all three 18/18 native agentic profiles; the abliterated GLM passed preflight 25/25 and agentic 18/18 but reached 3/5 SWE. Both are `not-qualified` and `no-promotion`. The configured 327,680-token/C4/eight-image settings are not capacity, context, multimodal, or speed measurements. Exact r11 restoration was verified with direct 25/25, routed 7/7, unchanged configuration hashes, readmission, zero cgroup OOM counters, and no shared-memory offload mapping. [Finding](../../findings/2026-10-06-mimo-qualification.md).

**2026-10-05 Xeon qualification campaign:** an evaluated Qwen replacement was
rejected at frozen-primary SWE 3/5 and strict C4 0/4 performance eligibility.
The GLM CSF/QAD scout retained max functional 25/25, original Oracle 17/18,
corrected max-only Oracle 18/18, initial five-task SWE 4/5 with only Django
failed, and strict C4 0/4. Fresh-reload A1 then resolved 2/5 attempts and 2/4
graded tasks (Sphinx/Xarray); Django and Pylint graded false and Sympy was
ungraded at 60 steps, below the 4/5 floor. The candidate is rejected and r11
is retained; B1/B2/A2 did not run. The earlier SWE result does not prove
reliability or improvement over r11;
exact eight-image 4/4, two context gates 4/4 (247,617–247,638 +65,536 and
316,766–316,774 +8,192), and offered-C4 summary 4/4 at 165,903–165,908 actual
tokens have now passed. They are not full-window, simultaneous-C4, or speed
evidence. The quality stop leaves no comparative speed result. Exact r11
restoration completed with direct 25/25, routed 7/7, and a fresh Pi read-tool
turn; routes and manifest hashes were unchanged. Independent review follows
closure. This produces no measured speed, hardware capacity, promotion, or
route claim.
[Finding](../../findings/2026-10-05-xeon-model-qualification.md).

During matched candidate A1 SWE work, the upgraded host exposed PCIe Gen5 x16
on both cards under actual model load (100% GPU utilization, 292.24/286.35 W
under 300 W limits, and 72/74 °C). This [point-in-time
observation](../../findings/artifacts/2026-10-05-xeon-model-qualification/hardware-loaded-link.json)
is not PCIe bandwidth, comparative speed, or thermal-peak evidence.

**2026-09-26 Swift TP2 campaign:** bounded functional observations were retained, but SWE was 2/5 against the 4/5 floor. The candidate was not qualified or promoted; the exact GLM incumbent was restored on the current host. No performance, full-window, production, or route claim follows. [Evidence](../../findings/2026-09-26-swift-tp2-jev.md).

**2026-09-26 single-GPU qualification:** one-card Swift Flash, Swift27, and ThinkingCap candidate configurations each passed their retained deterministic agentic/image/context gates but did not clear the frozen 4/5 coding floor. Flash r3 resolved 3/5, Swift27 r2 2/5 with four graded, and ThinkingCap stopped with two known unresolved tasks and a maximum possible 3/5; its raw coding trajectories are missing after managed cancellation. Exact dual-card GLM r11 was restored and readmitted. No performance winner or promotion follows. [Finding](../../findings/2026-09-26-single-gpu-qualification.md).

**2026-09-23 runtime investigation:** the DCP2 EXL3 configuration reproduced
an illegal-memory-access/Xid31 crash during 175K decode plus a fresh 32K
prefill, while its serial control passed. A single-setting DCP1 trial passed
three matched overlaps, with a smaller reported KV pool. It remains an
experimental mitigation; the exact baseline was restored. First-fault
attribution and broader qualification remain open. See the
[dated finding](../../findings/2026-09-23-glm-runtime-stability.md).

**2026-09-23 DCP1 r11:** the exact batch-2,048/C4/0.97 recipe was selected and
deployed at that time after retained direct/routed preflights and native-client acceptance.
Independent reviews, dashboard receipt, successful Pages publication, and
HTTP/browser readback are retained. The 825,268-KV pool is 41.73% below retained
DCP2's 1,416,244, so four full 327K windows are unsupported. It makes no
general hardware maximum, speed, crash-rate, or C8 claim. [Finding](../../findings/2026-09-23-glm-dcp1-qualification.md).

**Eight-image follow-up, 2026-09-18:** [GLM EXL3 r9](../../findings/2026-09-18-glm53-vision.md#eight-image-follow-up) passed four eight-image comparison requests, one eight-image high-resolution request. Limit now eight/request; no concurrent eight-image soak.


**2026-09-18 update:** [GLM EXL3 vision](../../findings/2026-09-18-glm53-vision.md) passed 10/10 synthetic image attempts plus routed acceptance and a matching Pi output transcript on this GPU pair. Configured 327K/C4 retained; 260K retrieval passed on retry after an initial refusal. No new speed or broad quality ranking. The prior text-only record below is historical.

**2026-09-19 APC performance lineage (historical):** [GLM-5.3-Flash r10 APC](../../findings/2026-09-19-glm53-apc-promotion.md) received explicit human approval and fresh bounded acceptance at that time. The 32-request shared-prefix finalist reduced mean visible TTFT 23.70 s → 7.62 s (−67.84%) and raised requests/s 0.146 → 0.462; unique-prefix requests/s changed 0.144 → 0.141 (−2.39%), inside the frozen 5% gate. The [historical campaign](../../findings/2026-09-19-glm53-apc.md) retains the 75.58% cache-reuse measurement, failures, and restored-r9 close. Publication-verified r11 DCP1 superseded r10; r10 is its documented rollback. This is not a full-window concurrency, video, soak, or broad intelligence result.

**2026-09-23 GLM Spark and Qwen Flash Next qualification:** Qwen medium resolved 4/5 frozen SWE tasks and passed Oracle7 18/18, while Spark resolved 2/5 attempted tasks; three were submitted/graded and two attempts hit the 60-call limit. It reached Oracle7 16/18. Strict C4 capacity failed for Qwen medium 0/4, Spark 0/16, and the incumbent control 0/16; none is eligible for a performance claim. The exact incumbent was restored with authenticated smoke and JSON checks passing. Retain selected GLM r11 DCP1; no rollout followed. See the [finding](../../findings/2026-09-23-glm-spark-qwen-next-qualification.md).

**2026-09-21 MiMo replacement trial:** the GLM control completed a nominal-32K/C4 16-word final cell 100/100 eligible; its short-output limits and possible first-eight warm prefixes remain explicit. MiMo V3 loaded at 81.41 GiB/rank but both correctness probes exhausted reasoning without visible content, so no capacity or throughput test ran. This is `no-promotion`, not a MiMo hardware performance result; the one-task GLM SWE official 0/1 is infrastructure-confounded and final restoration is verified. See the [finding](../../findings/2026-09-21-mimo-v26-qualification.md).

**2026-09-22 Qwen3.8 Flash Next shortlist trial:** the RadixArk NVFP4 candidate used TP2 with C4 configured admission; all direct and agentic checks were serial C1. It loaded at 65.55 GiB/rank without OOM and passed six direct preflight groups. Qwen recorded 16/18 greedy and 15/18 native-sampling observations, while paired GLM recorded 16/18; retained fixture/scorer defects block broad agentic ranking. No context, capacity, throughput, vision, or quality result follows; retain GLM and do not promote this candidate. See the [finding](../../findings/2026-09-22-model-shortlist-validation.md).


**2026-09-14 update:** [GLM Flash EXL3 r7 no-spec](../../findings/2026-09-13-intelligence-context-scout.md) was the selected September 14 text-only lane: 327,680 total tokens with a 65,536-token output reserve at C4, 90/100 one-pass MMLU-Pro, agentic 30/30, SWE 4/5, strict120 120/120, and 9/9 post-promotion 258K-class context. The one matched no-spec C4 population measured 38.908 tok/s median decode. This is not an exhaustive intelligence ranking, a general speed claim, or proof of concurrent full-window capacity; fresh boot/reboot coverage is absent. Earlier deployment descriptions below are historical.

**Hardware:** 2× NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition,
96 GB each (192 GB aggregate), sm_120. **Host:** Primary Node; native Linux
measurements on 2026-09-09, with retained Windows 11/Docker Desktop/WSL2
history. **Last locally measured:** 2026-12-03 (four-stack campaign and user-authorized `Inkling-2-Mini-FLARE` `1P1D` primary promotion). **Evidence
interpretation reviewed:** 2026-12-03.

> Side-by-side speed and recipe links for every configuration measured on this
> card or both cards in TP=2: [model comparison table](../comparison.md).

This page's result tables contain only measurements made on one or both PRO
6000 cards. Tests that merely kept a card running or described its topology belong in the
[mention audit](../rtx-pro-6000-audit.md), not the result tables.

## Recorded topology and service history

The two GPU roles are symmetric. Split mode can place independent workloads on
the cards. Exclusive TP=2 mode assigns both roles to one declared owner and
blocks every other inference workload until the mode is left; the cards are
connected over PCIe without NVLink, so 192 GB is aggregate rather than unified
memory. The public 2026-09-02 promotion finding records the pinned ormandj
GLM-5.3-Flash SGLang W4A16/NVFP4 adaptive-MTP profile as the 2026-09-02
exclusive TP=2 text/image/OCR reference at 393,216 tokens and C1. It passed
the complete direct qualification, managed and routed promotion gates, and
real Pi/OpenClaw/Hermes acceptance under an explicit model-only reserve
waiver. The corrected 524K EXL3 K3 plus DFlash2 K5 profile was its immediate
same-model rollback. The 2026-08-26 RadixArk Qwen3.8 Flash Next NVFP4 profile
was its immediate video-capable rollback. The retained September 14 rollback is the
original Qwen3.8 27B FP8 path; it was not exercised after the 2026-09-14 promotion.
The 2026-09-04 Qwen3.8 27B campaign measured current-SGLang TP1, TP2, and two
independent TP1 replicas, plus Inferact/RadixArk targets and kelnei/vLLM
MTP2/no-spec. DP2 won the bounded aggregate-throughput workload; TP2 was slower
than TP1 and failed strict JSON. Exact baseline restoration passed; the
published service and route did not change.
The earlier Qwen3.8 27B single-service and split profiles and
the DeepSeek Infernal Invocation r18/r15 promotions remain retained history.
Earlier findings also retain the r16
650K promotion, 262K retune, and r27 image-upgrade history. Active assignments
remain private operator state;
Companion Node is model-free in the reference topology and reaches Dark remotely.

## Native Linux migration comparison (2026-09-08)

The same physical pair, exact GLM-5.3-Flash model/image and TP2/393,216/C1
profile measured warm direct median decode of 149.02/125.03/124.46/120.29
versus retained WSL 112.07/96.17/102.42/99.79 tok/s at nominal
4K/120K/262K/380K. These n3 shared-prefix, variable-short-output cells show
20.5–33.0% higher decode with long effective prefill within approximately
±2.3%. Endurance completed 60/60 at 142.64 versus 102.19 tok/s (+39.6%).
Coding 15/15, image corpus 12/12, agentic 30/30 and official SWE smoke 1/1
are bounded quality evidence; SWE agent time increased to 115.69 from
34.22 seconds. The extended direct context suite passed 128/150 through 376,484 actual
prompt tokens, with 9 empty length-terminated and 13 incorrect visible
answers; nominal 8K/32K/131K/262K/380K buckets passed 27/18/24/30/29 of 30.
This non-monotonic default-thinking curve has no matched Windows arm; its
threshold-derived 8,192 effective-context field is not a physical cap or
Linux-caused regression. Strict output 0/3 and unique canaries 1/10 are
excluded failed populations. Routed 380K admission and reasoning evidence remain failures;
the direct image phrase-sensitive miss is retained. The native stack adds
`NCCL_P2P_DISABLE=1` and changes OS/driver/cache history, so this is not an
OS-only causal experiment or strict finalist qualification. `no-promotion`;
prior promotion decisions remain dated history. See the
[finding and artifacts](../../findings/2026-09-08-glm53-linux-wsl-comparison.md).

## Native NCCL P2P transport A/B (2026-09-09)

Latest functional measurement (2026-09-11): [GLM Pi completion-budget comparison](../../findings/2026-09-11-glm53-output-budget.md) on this native Max-Q pair. Same rc14/393K/C1 backend; 16 valid runs and eight invalid coding runs. No output-default or hardware-setting change; this is not throughput qualification.

The 2026-09-09 pinned GLM TP=2/C1 native recipe retained P2P enabled after the bounded
transport A/B: 4K n12 and 120K n3 matched cells lowered median TTFT by about
9% and E2E by 7.4–8.9%, while decode changed by +1.4–2.1%. Both 380K strict
capacity cells failed the required 32-word count and are excluded from
performance claims. See the [finding and evidence](../../findings/2026-09-09-glm53-native-nccl-p2p.md).

## September 17 mixed-quant startup failure

A [mixed 3.5-bpw GLM EXL3 startup](../../findings/2026-09-17-glm53-mixed35-startup.md)
on the dual Max-Q host exhausted host RAM and all 8 GiB swap before readiness.
The two workers reached approximately 77 GiB combined resident memory; the
desktop session shut down. No candidate inference or GPU-capacity result was
produced. The exact 4-bpw baseline was restored and passed direct and routed
short checks. This is a host-loader and containment failure, not proof of a
model-quality defect; no promotion occurred.

## September 17 bounded loader fix-forward

The [R7 streaming fix-forward](../../findings/2026-09-17-glm53-mixed35-fix-forward.md)
loaded all 120 shards under 60 GiB RAM/no additional swap and passed C1/C4
functional and repeated C4 quality scouts. It retrieved exact `ZEBRA` at
216,307 actual input tokens. One strict C4 capacity cell passed 4/4 at 98.17
tok/s for itself, but the next failed at 3/4 (65/64 code words); the baseline
also had a 2/4 strict failure (63/64). No overall win, full 327K/C4 context,
or repository/session/client qualification is established. The baseline remains
selected and the candidate is `no-promotion`.

## October 6 replacement scout

The dual-Max-Q pair ran direct isolated quality scouts for MiMo V2.6 Flash RL and an abliterated GLM-5.3-Flash TR3 variant. MiMo passed preflight 25/25 and SWE 4/5 but missed its 18/18 agentic gate in all three native profiles (15/18, 17/18, 17/18). The abliterated GLM passed preflight 25/25 and agentic 18/18, then resolved 3/5 frozen SWE tasks, below the 4/5 floor. Both are `not-qualified` and `no-promotion`. Configured 327,680 tokens, C4, and eight images are not measurements of capacity, context, or multimodal behavior. No speed comparison ran. [Evidence](../../findings/2026-10-06-mimo-qualification.md). Exact r11 restoration is verified: direct 25/25, routed 7/7, unchanged protected configuration hashes, and router readmission.

## Recorded promotion, rollback, and challenger state

The 2026-09-09 ormandj v0.4.2 runtime candidate passed direct gates and
bounded matched capacity, but strict turnover was 58/60 then 57/60. The user
selected `retain-baseline/no-promotion`; the exact baseline was restored. See the
[dated finding](../../findings/2026-09-09-glm53-ormandj-v042.md).

| Order | Model | Decision | Contract |
|---:|---|---|---|
| 1 | [GLM-5.3-Flash EXL3 r7 no-spec](../models/glm53-flash.md) | historical, selected 2026-09-14 text-only lane | EXL3 4-bpw, 327,680 total / 65,536 output tokens at C4; one-pass MMLU-Pro 90/100, agentic 30/30, SWE 4/5, strict120 120/120, and context 9/9 through 255,647–255,672 prompt tokens plus reserve. Pi, Hermes, and OpenClaw tool checks pass; no full-window concurrency soak or fresh boot/reboot proof. |
| 2 | [GLM-5.3-Flash SGLang W4A16](../models/glm53-flash.md) | historical 2026-09-02 human-approved 393K/C1 profile | Exact rc14 SGLang image and W4A16/NVFP4 checkpoint at exclusive TP=2, 393,216 tokens, C1, 4,096 maximum output, FP8 KV, adaptive EAGLE, image/OCR, and explicit thinking control; direct, managed, routed, and real-client gates passed under a recorded model-only reserve waiver |
| 3 | [GLM-5.3-Flash](../models/glm53-flash.md) | historical same-model rollback | EXL3 K3 target plus DFlash2 K5 at exclusive TP=2, 524,288 tokens, router c16, up to 16 images, and 8,192 maximum output; both matched arms passed 28/28 functional observations, C2 nominal 250K completed 2/2, and exact router plus real Hermes/Pi/OpenClaw acceptance passed; no video; noncommercial draft boundary |
| 4 | [Qwen3.8 27B FP8](../models/qwen38-27b.md) | retained September 14 rollback | Original FP8 text-only rollback path; declared but unexercised after the 2026-09-14 promotion |
| 5 | [Qwen3.8 Flash Next](../models/qwen38-flash-next.md) | historical 2026-08-26 video-capable rollback | RadixArk ModelOpt NVFP4 retains text/image/OCR/video evidence at exclusive TP=2, 262,144 tokens, router concurrency one, four-image/one-video admission, and an 8,192-token output reserve; direct vision 30/30, live repeats 57/60 strict, edges 8/8, full-reserve capacity, routed identity, and real-client acceptance passed |
| 6 | [Qwen3.8 27B](../models/qwen38-27b.md) | historical DP2 throughput winner, TP2 rejected, `no-promotion` | Current SGLang/Inferact NVFP4 plus DFlash2 K12/chunk1K: two TP1 replicas 1,401.8–1,423.4 aggregate tok/s at C16 versus one TP1 764.3 and TP2 587.9; 100/100 canaries, but TP2 strict JSON failed twice; RadixArk is the TTFT tradeoff and kelnei/vLLM MTP2 is an alternate-runtime gain; exact GLM baseline restored |
| 7 | [DeepSeek V4 Flash 0731](../models/deepseek-v4-flash.md) | former `current`, 2026-08-21 r18 promotion | Retained Infernal Invocation r18 B12X/DSpark K5 TP=2/1,048,576 promotion evidence |
| 8 | [DeepSeek V4 Flash 0731](../models/deepseek-v4-flash.md) | former `current`, 2026-08-16 r15 promotion | Retained Infernal Invocation r15 B12X/DSpark K5 TP=2/393,216 promotion evidence |
| 9 | [Qwen3.8 27B](../models/qwen38-27b.md) | former single service and split | Retained official-FP8 SGLang text/image/OCR/video profile and FP8/BF16 vLLM split recipes |
| 10 | [Qwen3.5 122B](../models/qwen35-122b.md) | retained qualified recipe | Historical qualification evidence |
| 11 | [Agents-A1](../models/agents-a1.md) plus Omni | historical managed split | Agents-A1 retains FP8 text/image/video evidence |
| 12 | [Laguna S 2.1](../models/laguna-s-2.1.md) | retained historical recipe | Thinking disabled |
| 13 | [GPT-OSS Puzzle 88B](../models/gpt-oss-puzzle-88b.md) | retained historical recipe | Strict unified-diff caveat |

## Comparable quality and context

### Exclusive dual-card TP=2

| Candidate | Repeated quality | Capacity and context evidence | Decision |
|---|---|---|---|
| GLM-5.3-Flash EXL3 r7 no-spec, TP=2/C4 | MMLU-Pro 90/100 one pass; agentic 30/30; frozen SWE 4/5; Pi/Hermes/OpenClaw tool checks pass | 327,680 total / 65,536 output; 9/9 through 255,647–255,672 actual prompt tokens plus reserve; concurrent full-window capacity unmeasured | September 14 text-only reference; strict120 120/120; one C4 no-spec median 38.908 tok/s; no full-window soak or fresh boot/reboot proof |
| GLM-5.3-Flash ormandj W4A16/NVFP4, SGLang adaptive EAGLE, TP=2, 393K/C1 | thinking-disabled preflight 10/10, tools 20/20, long needle/tool, and image/OCR; thinking-enabled contract; coding 15/15, media 12/12, endurance 60/60; managed/routed gates and real Pi/OpenClaw/Hermes pass; fixed SWE-bench Verified smoke officially resolved 1/1 through 11 routed requests | 304,491 actual prompt tokens at the 380K target; median decode 112.07/96.17/102.42/99.79 tok/s and effective prefill 16,729/5,749/5,579/5,457 tok/s at 4K/120K/262K/380K; 2,101 MiB/card after qualification and 2,543 after client work; SWE agent/grader 34.216/29.076 s | historical 2026-09-02 text/image/OCR selection; C1 and 4,096 output; explicit model-only zero-reserve waiver; one-instance SWE smoke only; 240K conservative fallback; 499K rejected/unverified |
| GLM-5.3-Flash EXL3 K3 target plus corrected DFlash2 K5, TP=2, 524K/c16 | intelligence 6/6, session 3/3, tools 20/20 plus repeated tools 3/3; image/OCR; authenticated route and fresh Hermes/Pi/OpenClaw acceptance | 206,296-actual-token retrieval; 2,493,817 KV tokens / 4.76 complete windows; median decode 83.08 tok/s at 4K and pooled 69.99 at 240K; C2 nominal 250K 2/2 | historical rollback; K5/batch2,048; 16 images, no video; DFlash2 noncommercial boundary |
| Qwen3.8 Flash Next RadixArk NVFP4, SGLang QSA-fast MTP3, TP=2, 262K/c1 | thinking-disabled intelligence 6/6, session 3/3, tools 3/3; direct media 30/30; isolated router 27/30 then 30/30; live router 29/30 then 28/30; edge suite 8/8; exact routed identity and fresh OpenClaw/Hermes/Pi acceptance | 253,703 actual prompt tokens with 8,192 output request; 516,032 maximum server tokens; 6.275 GiB KV per rank; six-size sweep 25/25; median decode 155.9/114.7/112.9 tok/s at 4K/128K/254K targets and 102.0 at full reserve | historical text/image/OCR/video rollback; hash-gated PR #36556 SM120 fast path; c1, four images or one video |
| GLM-5.3-Flash TR3/EXL3 4 bpw, fixed K5/no-spec, TP=2 | vision/OCR, tools 20/20, agent protocols, and high-reasoning bounded coding 15/15 pass; adaptive arm tools only 12/20 and rejected | vision fixed K5 72.8/55.7 tok/s decode at 4K/128K, exact retrieval at a 250K target / 206,296 actual prompt tokens, and 560,866 KV tokens; 524K text arms pass 495,045-token retrieval and 497,976-token tool use; no-spec reports 1,603,111 KV tokens | historical GLM starting point and GLM-specific rollback evidence |
| DeepSeek V4 Flash 0731, Infernal Invocation r18 B12X + DSpark K5, batch 4,096, maxseq8, 1M | complete direct and routed functional gates; clean post-reload gate; intelligence/session/tools 12/12; additional structured tools 160/160; real Hermes/Pi/OpenClaw acceptance | K5/no-spec 4K decode 142.1/76.4 tok/s and 32K decode 129.5/76.3; calibrated 1,040,063 actual prompt tokens pass; c8 short 8/8 and c2 at 490,861 prompt tokens/request; 1,323,176 KV tokens / 1.26 full windows | former human-approved text Primary; retained evidence |
| DeepSeek V4 Flash 0731, Infernal Invocation r15 B12X + DSpark K5, batch 4,096, maxseq8, 393K | full direct functional gate; repeated tools/session/unified-diff/timeout 12/12; authenticated routed tools and OpenClaw-compatible Anthropic basic/tool paths pass | K5/no-spec 4K decode 150.0/76.4 tok/s and 32K decode 119.245/76.767; direct 351,118 and routed 340,119 actual prompt tokens pass; c8 short 8/8 and c2 long 2/2; 797,689 KV tokens / 2.03 full windows | former human-approved text Primary; retained evidence; actual Mini OpenClaw turn remained open |
| DeepSeek V4 Flash 0731, r33 B12X + DSpark K5, batch 4,096, maxseq16, 393K | prior repeated high-reasoning suite retained; routed functional checks passed except legacy long-needle calibration and trivial-prompt reasoning-evidence checks; OpenClaw/Hermes 393K/32K/high client paths passed | direct 238,507/339,310/359,900 actual prompt tokens passed; largest 65.2 s TTFT and 5,599 effective prefill tok/s; engine 725,543 KV tokens / 1.845 full windows | historical Primary; now managed TP=2 rollback; routed/OpenClaw/Hermes >300K and SWE score remain open |
| DeepSeek V4 Flash 0731, r33 B12X target-only/no-spec, batch 4,096 | functional preflight 6/6 at high reasoning; same repeated broad-quality suite not rerun | 119,503 actual prompt tokens; 17.364 s TTFT, 7,344 effective prefill tok/s, 75.20 decode tok/s; minimum-rank KV 15.99 GiB; engine reports 553,243 KV tokens with unresolved byte/token-accounting caveat | healthy direct-only A/B winner for capacity; next arm GPU-only 393K; `no-promotion` |
| DeepSeek V4 Flash 0731, r33 B12X target-only/no-spec | intelligence 6/6, session 3/3, tools 3/3 at high reasoning; functional preflight 6/6 | 119,503 actual prompt tokens; 17.445 s TTFT, 7,537 effective prefill tok/s, 73.86 decode tok/s; 283,917-token GPU KV allocation; context-target calibration caveat retained | priority `challenger`, `no-promotion`; 393K FP8-KV plus 16 GiB host-offload recipe translated but not loaded |
| Qwen3.5 122B NVFP4 | intelligence 6/6, session 3/3, tools 3/3 | 32K 12/12 at 2.32 s TTFT and 67.5 tok/s decode; 128K 4/4 at 14.59 s and 65.0 tok/s | TP=2 `no-promotion`; single-card profile remains `rollback` |
| Nemotron 3 Super 120B NVFP4, TP=2 + EP=2 | intelligence 6/6, session 3/3, tools 3/3 | 32K 12/12 at 2.84 s and 59.5 tok/s; 60K 4/4 at 5.58 s and 60.0 tok/s | `no-promotion` |
| Laguna S 2.1 NVFP4 | intelligence 6/6, session 3/3, tools 3/3 | 32K 12/12 at 1.97 s and 70.9 tok/s; 240K 4/4 at 31.85 s and 66.0 tok/s | TP=2 `no-promotion`; single-card profile remains `rollback` |
| DeepSeek V4 Flash 0731, r16 B12X + DSpark K5 | coding/intelligence/session/tools 27/27; low/high/max functional gates pass | 128K pass; warmed 125,785-token row 19.44 s TTFO, 23.81 s visible TTFT, 128.9 tok/s decode; matched 4K decode 130.7 tok/s | priority intelligence `challenger`, `no-promotion`; DSpark preferred for experiments, both lanes fail 3 GiB reserve |
| DeepSeek V4 Flash 0731, r16 B12X + DSpark K5, GPU-only Pi contexts | 650K/maxseq16 passed the low-reasoning gate plus Dark Pi, Mini Pi, and Mini OpenClaw high-reasoning smokes; 1M retained two fatal client-shaped workspace failures | 640K retrieval 120.6 s; matched 32K decode 141.6 tok/s at 650K; 1M qualification reached 985K before later client failures | 2026-08-02 promotion record; later retuned to 262K and upgraded to r27; 1M experimental only; 3 GiB reserve explicitly waived |
| DeepSeek V4 Flash 0731, remote benchmark-worker benchmark worker | 8K context 1/1; tool-error retry protocol passed but final answer failed; SWE-bench Verified official-grader smoke resolved 1/1 | 6,102 observed prompt tokens in the 8K context case; larger buckets not attempted | benchmark substrate qualified for scout; no promotion change |
| DeepSeek V4 Flash 0731, r16 B12X + DSpark K5 + native KV offload | full functional preflight passes; 128K and 256K CPU reload proven | 8 GiB cold 249,573-token row: 43.75 s TTFO, 45.58 s visible TTFT, 5,705 effective prefill tok/s, 135.2 tok/s decode; 16 GiB exact 113,674-token replay: 113,408 external hits, 1.002 GB CPU-to-GPU, 0.825 s TTFO; managed mmap cleanup passes | capacity extension, `no-promotion`; no 256K per-card reserve sample |
| DeepSeek V4 Flash 0731, earlier SGLang lane | intelligence 6/6, session 3/3, tools 3/3 at low reasoning | 32K 11/12; 2.70 s TTFO, 29.11 s first-visible TTFT, 11.5 tok/s combined reasoning/visible decode | retained low-reasoning point-in-time lane; one reasoning-only exhaustion; see the r16 and r15 rows for later DSpark evidence |
| Inkling Small NVFP4 | intelligence 6/6, session 3/3, tools 3/3 at low reasoning | 32K 12/12; 2.79 s TTFO, 4.63 s first-visible TTFT, 73.5 tok/s combined reasoning/visible decode; reasoning-off lane also 12/12 | `no-promotion`; reasoning-off Responses caveat retained |

The historical rows below used both physical cards as measured hardware, exclusive
ownership, one admitted request, and no co-resident inference. See the
[dated campaign](../../findings/2026-08-01-dual-pro-tp2-model-campaign.md) for
exact revisions, raw artifacts, protocol differences, and failure records.

#### DeepSeek 0731 research priority and r16 result

DeepSeek identifies 0731 as a re-post-trained official Flash generation with
the same 284B/13B-active target architecture as Preview and a bundled DSpark
draft module. Artificial Analysis independently scores the max-effort model at
50, number 3 of 101 comparable models, but reports 210 million evaluation
output tokens. That verbosity signal is consistent with the earlier 11/12
run's reasoning-only exhaustion and makes reasoning-budget policy a first-class
capacity gate.

The follow-up translated a pinned r16 B12X/InstantTensor recipe to WSL2 and
qualified the official release revision at 131K with DSpark K5. Low, high, and
max reasoning preflights passed, as did a 27/27 coding-agent slice and a warmed
125,785-prompt-token request. Against the same image and checkpoint without
speculative decoding, DSpark improved median per-request decode by 101.4% and
reduced median E2E by 58.8%. It also consumed 1.6-2.3 GiB more VRAM, and neither
lane retained 3 GiB reported free on each card. See the
[r16 qualification](../../findings/2026-08-01-deepseek-v4-flash-0731-r16-dspark-qualification.md).

Current 0731-specific NVFP4 conversions are community artifacts. The strongest
conversion receipt reports TP=2 generation on two DGX Spark systems; the
strongest RTX PRO performance report uses four cards and an out-of-tree DSpark
path. Neither proves fit, quality, or speed on this two-card topology. See the
[research update](../../findings/2026-08-01-deepseek-v4-flash-0731-research-update.md)
for pinned identities, benchmark deltas, conversion recipes, GGUF sizes, and
the publisher-reasoning/DSpark/NVFP4 qualification sequence.

### Single-card and historical profiles

| Candidate | Repeated quality | Context evidence | Decision |
|---|---|---|---|
| Qwen3.8 27B 2026-09-04 SGLang comprehensive campaign | TP1/DP2, RadixArk, and kelnei/vLLM passed smoke/JSON/tools/Responses; all 100-request headline cells passed 100/100 canaries; TP2 failed JSON twice | sustained-output aggregate: TP1 764.3, TP2 587.9, DP2 1,401.8–1,423.4 tok/s; RadixArk 746.7 with 46.9% lower median TTFT but 6.8% higher median E2E; kelnei MTP2 503.4 versus 315.2 no-spec; unique 82K/C8 median E2E 93.7-137.6 s | DP2 bounded throughput winner, TP2 rejected, all `no-promotion`; balancing/failover, broad quality, clients, multimodal, and power/energy remain open; exact baseline restored |
| Qwen3.8 27B SGLang official FP8, remote benchmark-worker worker | agentic smoke 2/2; agentic scout 16/18 with both failures in debug-loop; fixed SWE-bench Verified scout 5/5 officially graded and resolved | 393,216-token service; SWE tasks required 19-57 model requests and completed in 42m29s overall | bounded coding-agent evidence from the former service; larger stratified SWE and efficiency-aware debugging follow-up |
| Qwen3.8 27B SGLang official BF16 / official FP8 / Inferact NVFP4, MTP=3 multimodal | All pass the same earlier 18/18 image corpus; the official FP8 arm later passed direct 30/30 including video 14/14 and live admitted 28/28 | 393,216 configured tokens; at 4K BF16/FP8/NVFP4 measure 62.7/111.4/97.7 decode tok/s; official-FP8 direct video p50/p95 is 2.935/9.904 s | Official FP8 is the former human-promoted single service; NVFP4 is the lowest-latency third-party `no-promotion` alternative with video still open |
| Qwen3.8 27B official BF16 / official FP8 vLLM split | Both passed intelligence/session/tools at 3/3 and adaptive low/medium/xhigh control; final routed BF16 media 30/30 and 32-image request 1/1; all 16 TP/MTP matrix arms passed complete functional gates | Split TP=1 and exclusive TP=2 passed 388,979 actual tokens; TP=2 also passed 598,729 and 985,107 on both checkpoints, with 13.0-13.7 minute near-1M TTFT | managed rollback at TP=1/393K/MTP=3; TP=2 remains batch-like |
| Qwen3.8 27B SGLang official FP8 / Inferact NVFP4, MTP=3 | Both pass intelligence 6/6, session 3/3, tools 3/3, plus CPU-transport image/OCR; the later corpus adds repeated two-image ordering | Both pass 389K retrieval; at 4K official FP8 averages 111.3 decode tok/s while NVFP4 averages 98.1, with NVFP4 retaining lower TTFT and higher prefill | official FP8 former deployment; Inferact NVFP4 `no-promotion` |
| Qwen3.8 27B SGLang official FP8 / Inferact NVFP4 | Both pass full functional gates on two card placements plus intelligence 6/6, session 3/3, and tools 3/3; text-only, no speculation | Both pass 388,979 actual tokens; NVFP4 248.75 s TTFT / 1,564 prefill tok/s versus official FP8 258.13 s / 1,507; at 4K NVFP4 averages 57.9 versus 48.0 decode tok/s across five runs | NVFP4 text `challenger`; both `no-promotion`; former vLLM MTP=3 was faster and SGLang multimodal was unqualified on WSL2 |
| Qwen3.8 27B official FP8 MTP=4/5 | Both pass tools 20/20 and repeated deterministic intelligence/session/tools; the quality artifacts are behavioral rather than timing evidence | Both pass one cold 388,979-token request; cross-card 4K runs show MTP=5 only 0.4-1.3% above MTP=4 decode on a fixed card and no E2E win | MTP=4/5 `no-promotion`; MTP=3 remained the selected Qwen depth |
| Qwen3.5 122B NVFP4 | Passed protocol-v3, tools 10/10, image/OCR | 128K and 240K retrieval; 262,144 served | `rollback` |
| Laguna S 2.1 NVFP4 | Passed protocol-v3 with thinking disabled | 32K/128K/240K passed; TTFT 2.26/21.15/50.64 s | `rollback` |
| GPT-OSS Puzzle 88B | Tools/session/timeout 3/3; unified diff 2/3 | 32K and 128K retained | `rollback` |
| Agents-A1 | Official FP8 passed three-repetition protocol-v3; BF16/FP8 retain the identical 28/30 multimodal corpus | 240K on a 262,144 serve; 35.21 s promotion-quality TTFT, 32.97 s capacity TTFT p50 at 231,426 actual tokens | historical promotion |
| Gemma 4 12B QAT W4A16 | Historical protocol-v3 control passed | 240K passed | `no-promotion` |
| ThinkingCap Qwen3.6 27B FP8 | Historical strict-quality control passed | 240K retained | `no-promotion` |

## Capacity and recipe comparisons

Configured concurrency is not full-window capacity. In the GLM rows below,
`maxseq16` means the scheduler may run sixteen requests; it does not mean the
KV pool can hold sixteen requests at the served context ceiling. The historical
393K SGLang profile was configured and qualified at C1. The corrected 524K rollback
proved C2 at 206,630 prompt tokens/request, while the historical BrandonMusic
C16 artifacts used 4K prompts. See the
[cross-run capacity interpretation](../../findings/2026-09-03-glm53-concurrency-capacity-interpretation.md).

| Model/configuration | Served context | Admission | Capacity note |
|---|---:|---:|---|
| GLM-5.3-Flash EXL3 r7 no-spec, TP=2 | 327,680 | C4; text only | Selected 2026-09-14; 65,536 output reserve; 9/9 context through 255,647–255,672 prompt tokens; [1,638,400 reported shared KV tokens](../../findings/2026-09-13-intelligence-context-scout-evidence/native/glm-r7/mtp3-nospec-matched120-comparison.json) is allocation, not proof of simultaneous full-window correctness |
| GLM-5.3-Flash ormandj W4A16/NVFP4, SGLang adaptive EAGLE, TP=2 | 393,216 | 1; image/OCR; video zero | historical 2026-09-02 selection; FP8 KV; 304,491 actual prompt tokens at the 380K target; 2,101 MiB/card after qualification and 2,543 after client work under an explicit model-only zero-reserve waiver; 240K remains the conservative verified fallback |
| GLM-5.3-Flash EXL3 K3 plus corrected DFlash2 K5, TP=2 | 524,288 | router 16; measured C2 at nominal 250K; up to 16 images, no video | historical rollback; FP8 DS-MLA target KV and BF16 draft KV; 2,493,817 KV tokens / 4.76 complete windows; 206,296-actual-token retrieval; C2 2/2; batch4,096 rejected |
| Qwen3.8 Flash Next RadixArk NVFP4, SGLang QSA-fast MTP3, TP=2 | 262,144 | 1; four images or one video | historical video-capable rollback; 516,032 maximum server tokens; 6.275 GiB KV per rank / 12.55 GiB aggregate; 253,703 actual prompt tokens with an 8,192-token output request; direct media 30/30; BF16 KV, no PLE CPU offload; exact PR #36556 SM120 QSA path; matched NEXTN `3/1/4` qualification |
| GLM-5.3-Flash TR3/EXL3 4 bpw, vision fixed K5, TP=2 | 262,144 | 16 configured; c1 long-context measured; one image proven | NVFP4 DS-MLA KV; reports 560,866 KV tokens / 2.14 configured windows, measures 72.8/55.7 tok/s decode at 4K/128K, passes a 250K target / 206,296 actual prompt-token retrieval, and completes c16 short 16/16 at 28.3 aggregate output tok/s; image/OCR pass, video disabled |
| GLM-5.3-Flash TR3/EXL3 4 bpw, text fixed K5, TP=2 | 262,144 / 524,288 | 16 configured; c1 long-context measured | NVFP4 DS-MLA KV; 262K lane reports 688,890 KV tokens and measures 69.8/61.9 tok/s decode at 4K/128K; 524K lane reports 565,898 KV tokens, passes 495,045-token retrieval and 497,976-token tool use, and is single-user due to the 1.08x KV envelope |
| GLM-5.3-Flash TR3/EXL3 4 bpw, no spec, TP=2 | 262,144 / 524,288 | 16 configured; c1 long-context measured | NVFP4 DS-MLA KV; 262K lane reports 1,775,814 KV tokens and completes c16 short 16/16; 524K lane reports 1,603,111 KV tokens, passes 495,045-token retrieval and 497,976-token tool use, and is the preferred maximum-context/headroom profile |
| DeepSeek V4 Flash 0731 Infernal Invocation r18 B12X + DSpark K5, batch 4,096, TP=2 | 1,048,576 | 8 engine; router 1 | FP8 compressed MLA KV, GPU-only; 1,323,176 reported KV tokens; 1,040,063 actual prompt tokens pass; c8 short and c2 at 490,861 tokens/request pass; matched no-spec control retained; former Primary |
| DeepSeek V4 Flash 0731 Infernal Invocation r15 B12X + DSpark K5, batch 4,096, TP=2 | 393,216 | 8 engine; router 2 | FP8 compressed MLA KV, GPU-only; 797,689 reported KV tokens; 351,118 direct and 340,119 routed actual prompt tokens passed; c8 short and c2 at 99,175 tokens/request passed; matched no-spec control retained |
| Qwen3.8 27B 2026-09-04 SGLang Inferact/RadixArk and kelnei/vLLM | 262,144 | C8 per TP1/TP2 service; aggregate C16 across two TP1 replicas | SGLang K12/chunk1K/Mamba96 selected; TP1/TP2/DP2 and RadixArk measured; kelnei vLLM MTP2/no-spec measured; all unique 82K/C8 arms completed but were non-interactive; TP2 rejected for speed and strict JSON |
| Qwen3.8 27B SGLang official BF16 / official FP8 / Inferact NVFP4, TP=1 MTP=3 multimodal | 393,216 | 1 each | All pass the earlier 18/18 image corpus; official FP8 later passed video 14/14 and live admitted 28/28 at two images/one video; NVFP4 video plus broader concurrency, memory-pressure, and quality gates remain open |
| Qwen3.8 27B SGLang official FP8 / Inferact NVFP4, TP=1 MTP=3 | 393,216 | 1 each | Both pass 389K retrieval and cross-card gates; official FP8 averages 111.3 decode tok/s, NVFP4 98.1 with 0.448 s TTFT; CPU transport passes bounded image/OCR on both but full media and host-memory-pressure gates remain open |
| Qwen3.8 27B SGLang official FP8 / Inferact NVFP4, TP=1 no-spec | 393,216 | 1 each | Both pass 388,979 actual prompt tokens and cross-card functional gates; official FP8 reports 1,665,740 KV tokens and 48.0 tok/s 4K decode, NVFP4 1,805,068 and 57.9 tok/s; text-only because WSL2 CUDA-IPC multimodal warmup failed |
| Qwen3.8 27B official FP8 text, TP=2 control/MTP=3 | 393,216 / 600,000 / 1,010,000 | 1 | All three limits passed at 388,979 / 598,729 / 985,107 actual tokens; control reports ~4.65-4.67M KV tokens; MTP reports ~4.22-4.33M and 85.9-91.6 tok/s 4K decode; no P2P |
| Qwen3.8 27B official BF16 multimodal, TP=2 control/MTP=3 | 393,216 / 600,000 / 1,010,000 | 1 | All three limits passed; control reports ~3.77-3.78M KV tokens; MTP reports ~3.42-3.50M and 67.4-75.6 tok/s 4K decode; no P2P |
| Qwen3.8 27B official FP8 text | 262,144 control / 1,010,000 continuation | 5 control / 1 continuation | Control reports 1,825,809 KV tokens and 51 aggregate output tok/s at c5; 1M arm reports 1,845,432 KV tokens and passes 825,049 actual prompt tokens 3/3, but cold E2E is ~956.7 s |
| Qwen3.8 27B official BF16 multimodal | 262,144 | 2 | FP8 KV reports 1,036,311 tokens / 3.95 full windows; 241,250-token retrieval and 30/30 media corpus pass |
| DeepSeek V4 Flash 0731 r33 B12X + DSpark K5, batch 4,096, TP=2 | 393,216 | 16 configured; c1 long-context measured | FP8 DS-MLA KV, GPU-only; 725,543 reported KV tokens; 359,900 actual prompt tokens passed; managed exclusive rollback |
| DeepSeek V4 Flash 0731 r33 B12X target-only, batch 4,096, TP=2 | 131,072 measured; GPU-only 393,216 next | 1 | FP8 DS-MLA KV; 119,503 actual prompt tokens passed; lowering batch tokens reduced activation 34.1% and increased minimum-rank KV 15.27 to 15.99 GiB; engine reports 553,243 tokens, but >300K remains unproven pending a configured long-context request |
| DeepSeek V4 Flash 0731 r33 B12X target-only, TP=2 | 131,072 measured; 393,216 translated only | 1 | FP8 DS-MLA KV; 119,503 actual prompt tokens at 73.86 decode tok/s; 283,917-token GPU KV pool cannot support 393K without host capacity; translated recipe adds 16 GiB native offload |
| Agents-A1 FP8 multimodal | 262,144 | c1 at 262K; earlier 131K c32 | 188 tok/s decode at 8K c1; 156 tok/s decode and 32.97 s TTFT at 240K; 51.93 GiB KV; generated MoE tune rejected |
| Agents-A1 NVFP4 compact text | 131,072 | 16 | 198 tok/s at 8K c16; 128K c4 pass; vision excluded |
| Qwen3.5 122B NVFP4 | 262,144 | 1 | BF16 KV; near-ceiling prefill is slow |
| Laguna S 2.1 NVFP4 | 262,144 | recorded recipe | FP8 KV; disabled-thinking contract |
| DeepSeek V4 Flash 0731 r16 B12X + DSpark K5, TP=2 | 131,072 | 8 configured; c1 measured | FP8 MLA KV; 130.7 tok/s matched decode; 128K pass; 3 GiB reserve failed |
| DeepSeek V4 Flash 0731 r16 B12X + DSpark K5 GPU-only Pi, TP=2 | 650,000 historical / 1,000,000 experimental | 16 | 650K: 640K retrieval, 141.6 tok/s matched 32K decode, live Pi/OpenClaw smokes; 1M: retained client-shaped workspace failures; reserve waived |
| DeepSeek V4 Flash 0731 r16 B12X + DSpark K5 + native offload, TP=2 | 262,144 | 8 configured; c1 measured | 8 GiB cold 250K capacity; 16 GiB CPU tier proves 113,408-token external reload; per-card reserve not sampled |
| DeepSeek 0731 Vision (NVFP4), webbrain-one SGLang, TP=2 | 4,096 | 1; one image per request | ~175.6 GB mixed FP8/NVFP4 weights, 88.08/87.87 GB per card; `--mem-fraction-static 0.97` against an engine-measured KV floor of 0.9411; steady-state 95,164/93,992 MiB of 97,887 MiB; marlin MoE JIT first-compile requires a persistent tvm-ffi cache volume |
| GPT-OSS Puzzle 88B MXFP4 | 131,072 | 8 | FP8 KV; pinned Anvil vLLM |
| Nemotron 3 Super 120B NVFP4 | 131,072 | 5 | 1M advertised is not locally validated |
| Qwen3.6 27B community NVFP4 + MTP | 262,144 | 5 | 262K needle validated |
| Mistral Small 4 119B NVFP4 | 131,072 | 5 | Low short-request TTFT; weaker quality slice |

## External recipe watch and local follow-up

The [2026-08-15 Qwen3.8 recipe refresh](../../findings/2026-08-15-qwen38-27b-external-recipe-refresh.md)
recorded two test-next directions. The first is now complete: the
[MTP-depth qualification](../../findings/2026-08-15-qwen38-27b-mtp-depth-qualification.md)
found no meaningful MTP=4/5 E2E win against the then-current official-FP8
TP=1/393K MTP=3 lane. SGLang's
commit-pinned cookbook supplies explicit RTX PRO 6000 official-FP8/BF16 cells,
SM120 FlashInfer guidance, 2,048-token prefill chunks, and GDN state-cache
sizing controls. The SGLang 200+ tok/s headline uses third-party NVFP4 and
DSpark artifacts and is not comparable with the local official-weight result.

Dormant vLLM MTP=4/5 recipes remain measured `no-promotion` controls. The
[SGLang official-FP8/NVFP4 qualification](../../findings/2026-08-15-qwen38-27b-sglang-nvfp4-qualification.md)
completed the second direction with a digest-pinned runtime, exact revisions,
cross-card measurements, and exact restoration. NVFP4 improved the matched
no-spec SGLang lane. The later
[MTP/multimodal qualification](../../findings/2026-08-15-qwen38-27b-sglang-mtp-multimodal-qualification.md)
raised official-FP8 decode to 111.3 tok/s and NVFP4 to 98.1, while bounded
image/OCR passed on both with CPU feature transport. The official-FP8 arm was
subsequently human-promoted as the single-service Primary/general-vision/OCR
profile and then qualified for one video; Inferact NVFP4 remains no-promotion.

## 2026-10-15 replacement evaluation

The GLM, MiMo, and Mistral replacement gates were measured on the dual RTX PRO 6000 Blackwell Max-Q configuration and produced no eligible challenger. DeepSeek Stage 2 is separately one-GPU numerical evidence; Stage 3 r12 is a two-GPU dummy-path pass only. Stage 4 adds bounded real-weight 64K/C1/image=0 evidence; full-role r2/r3 are exact resource-policy failures and r4 failed its first required Oracle8 round after passing resources. Exact GLM was restored. No DeepSeek quality, throughput, route, or promotion result follows. [Finding](../../findings/2026-10-15-replacement-evaluation.md)

## Recent changes

- 2026-10-25: [R12/R13 successor](../../findings/2026-10-24-evaluation-platform-ignis.md#2026-10-25-successor-r12-baseline-and-r13-admission-refusal) — identity-bound engine/GPU/host/cgroup coverage and shared closure for the released incumbent batches; complete interval coverage does not establish request overlap or simultaneous full-window capacity. R13's 49 GiB RAM plus 16 GiB host-reserve requirement was refused before creation; exact refusal-time available memory is unknown. No candidate hardware measurement or ranking.
- 2026-10-24–25: [Evaluation-platform diagnostic pilot](../../findings/2026-10-24-evaluation-platform-ignis.md) — measured incumbent tools/coding on the dual-card pair; candidate startup on one card without generation; censored attempts and incomplete real-client acceptance retained.
- 2026-09-08: native Linux / retained WSL GLM comparison added above; same
  measured dual-card pair, faster historical-style decode with explicit failed
  strict-output and routed gates; no new promotion.

- 2026-09-04: the current-runtime Qwen3.8 27B campaign optimized SGLang through
  draft depth, chunking, compile, Mamba allocation, topology, and target
  checkpoint rounds, then ran kelnei/vLLM MTP2/no-spec. On the matched
  100-request sustained-output workload, one TP1 measured 764.3 aggregate
  tok/s, TP2 587.9, and two TP1 replicas 1,401.8–1,423.4 at aggregate C16. TP2 also
  failed strict JSON twice. RadixArk is the lower-TTFT tradeoff; kelnei MTP2
  improved 59.7% over no-spec. Unique 82K/C8 remained non-interactive and
  broader quality/power/client gates are open. The exact GLM service, route,
  GPU ownership, and clean shared memory were restored; no promotion occurred.
- 2026-09-03: a cross-run GLM review separated scheduler ceilings,
  shared/reported KV-token pools, short-request batching, and measured
  long-context concurrency. The current 393K SGLang profile remains C1; the
  immediate corrected 524K rollback retains a measured C2 206,630-token/request
  gate; historical BrandonMusic maxseq16 results remain short-request evidence.
  No model was loaded and no route, recipe, or deployment changed.
- 2026-09-02: the pinned ormandj GLM-5.3-Flash W4A16/NVFP4 rc14 SGLang
  profile was translated to WSL2, qualified through 304,491 actual prompt
  tokens at TP=2/393,216/C1, and human-promoted under an explicit model-only
  reserve waiver. Direct, managed, routed, and real Pi/OpenClaw/Hermes gates
  passed; post-client free VRAM was 2,543 MiB/card with no OOM, restart, crash,
  CUDA error, or shared-memory residue. The first promotion attempt exposed a
  missing media-fixture manifest contract, which was fixed and tested before
  the successful retry. The exact 524K profile is retained as rollback.
- 2026-09-02: the GLM 393K subject resolved the fixed
  `django__django-11099` SWE-bench Verified smoke 1/1 under the official
  grader from an isolated macOS worker. The run used 11 routed requests and completed
  its agent/grader stages in 34.216/29.076 seconds. Revision-bound harness
  dependencies and ambient worker configuration were fixed forward before the
  retained run; the result is bounded infrastructure and repository-agent
  evidence, not a full-suite score.
- 2026-08-31: a digest-pinned xgrammar correction removed the DFlash2
  structured-generation failure, and the matched 524K K5 arm improved decode
  from 42.61 to 83.08 tok/s at 4K and from 43.63 to a pooled 69.99 at 240K.
  The engine reported 2,493,817 KV tokens, C2 nominal 250K completed 2/2, and
  direct, rollback, router, OpenClaw, Hermes, and Pi forward gates passed. The
  corrected profile is current; the former 1M profile is the first rollback.
- 2026-08-30: the exact GLM-5.3-Flash EXL3 K3 target plus DFlash2 K5 draft
  became the human-authorized one-week text/image/OCR default at
  TP=2/1,048,576/maxseq16/router-c16. It measured 82.1/67.4/67.9 tok/s at
  4K/131K/240K, passed exact 950K-target retrieval, tools 20/20, image/OCR
  12/12, bounded quality 12/12, routed identity, and real Hermes/Pi/OpenClaw
  acceptance. K3 remains a verified alternate; batch4,096 is rejected. Video
  remains unsupported and the DFlash2 draft is noncommercial without separate
  permission. Qwen3.8 Flash Next is the immediate video-capable rollback.
- 2026-08-29: the exact Cardillo/Purtell GLM-5.3-Flash TR3/EXL3 4 bpw
  checkpoint/runtime pair qualified under WSL2 at TP=2/DCP=2. Fixed K5 passed
  vision/OCR, tools 20/20, a bounded high-reasoning coding suite 15/15, and
  a 250K-target / 206,296-actual retrieval while measuring 72.8/55.7 tok/s decode at
  4K/128K. Both 524K text profiles passed exact retrieval at 495,045 actual
  prompt tokens and valid tool use at 497,976; no-speculation retained
  1,603,111 reported KV tokens. Adaptive K1-K5 plus ReplaySSM was rejected for
  repeated tool corruption, and 0xSero 3.0-bpw remains watch-only. The
  candidate remains `no-promotion`, the current Qwen route is unchanged, and
  the direct vision service is running for hands-on.
- 2026-08-26: the exact RadixArk Qwen3.8 Flash Next NVFP4 revision and
  digest-pinned SGLang image qualified at exclusive TP=2/262,144/c1, then
  fixed forward to the hash-gated PR #36556 SM120 QSA fast path and matched
  MTP3 `3/1/4`. MTP3 passed tools 20/20, bounded quality 12/12, the
  full-reserve request, exact routed identity, and fresh OpenClaw/Hermes/Pi
  acceptance. It measured 154.9 tok/s at 4K, 134.1 at 128K, and 102.0 at
  full reserve, without a bounded quality regression. A same-service vision
  campaign then passed direct media 30/30, live routed repeats 57/60 strict,
  admission/SSE/tool/error edges 8/8, and 25/25 requests across a six-size
  context curve through 245,000 actual prompt tokens. The route now owns
  image/OCR/video at four images or one video; the portable 12.8 tok/s lane
  remains a superseded correctness baseline.
- 2026-08-21: the exact digest-pinned Infernal Invocation r18 K5 profile
  qualified at 1,048,576 tokens with 1,040,063-token retrieval, complete
  functional and post-reload gates, agentic 12/12, additional tools 160/160,
  client-shaped reserves, c8 short, c2 long, and a matched no-spec A/B. The
  operator-authorized guarded promotion, exact routed identity/API/tool gate,
  Mini generation-2 convergence, and real Hermes/Pi/OpenClaw acceptance passed.
  r18 was the current text Primary until the 2026-08-26 Qwen promotion.
- 2026-08-16: after explicit human approval, the digest-pinned DeepSeek
  Infernal Invocation r15 K5 profile became the exclusive TP=2 text Primary at
  393,216 tokens. Matched K5/no-spec performance, 351,118-token direct and
  340,119-token routed retrieval, repeated quality 12/12, c8 short, c2 long,
  tools, streaming, Responses, exact managed routing, and rollback checks
  passed. The r33 393K profile is the fixed-port managed rollback. Martin
  Vit's upstream receipt covered 131,072 tokens on native Linux with two RTX
  PRO 6000 Blackwell GPUs on direct PCIe root ports; the 393K WSL2 result is
  independently qualified. Actual Mini OpenClaw remains open because the
  installed Mini controller lacks the current status tool.
- 2026-08-16: the then-current official-FP8 SGLang service passed direct
  media 30/30 with video 14/14. A managed router-only expansion added
  `vision.video` and fail-closed two-image/one-video admission; live admitted
  media passed 28/28 plus overflow, malformed-input, SSE, tool, and Primary
  regression gates. The model was not restarted and the second card remained
  dormant.
- 2026-08-15: the exact official-FP8 SGLang TP=1/393K/MTP `3/1/4` profile was
  human-promoted on one card, with the other card left empty. Guarded 108K and
  20-tool checks, direct+routed 18/18 media, routed Responses, and fresh
  Hermes/OpenClaw Primary turns passed. Initial admission was one request, two
  images, and no video; the former vLLM FP8/BF16 split remains rollback.
- 2026-08-15: a matched SGLang consolidation A/B added official BF16 to the
  MTP=3 CPU-transport comparison and ran 18 repeated media attempts per model,
  including two-image ordering. All three passed. Official FP8 cut media p50
  35.8% and raised 4K decode 77.7% versus BF16; NVFP4 cut media p50 51.1% and
  halved TTFT but decoded 12.3% slower than official FP8. Official FP8 is the
  preferred single-service challenger; the current split was restored and
  routed, with no promotion.
- 2026-08-15: SGLang EAGLE MTP `3/1/4` raised matched official-FP8 decode
  from 48.0 to 111.3 tok/s and Inferact NVFP4 from 57.9 to 98.1. Both passed
  389K retrieval, repeated deterministic quality, and bounded image/OCR after
  forcing CPU feature transport around the failing CUDA-IPC path. The exact
  vLLM split was restored and readmitted; no route or promotion changed.
- 2026-08-15: digest-pinned SGLang official FP8 and audited Inferact NVFP4
  both passed full functional, repeated deterministic-quality, cross-card 4K,
  and 388,979-token gates at TP=1/393K. NVFP4 averaged 22.6% lower TTFT and
  20.6% higher decode than the official SGLang control, but remained well
  behind current vLLM MTP=3 decode. The exact current split was restored and
  readmitted; both SGLang recipes remain `no-promotion` and text-only.
- 2026-08-15: official-FP8 MTP=4 and MTP=5 both passed functional,
  deterministic-quality, and 388,979-token gates. A cross-card swap showed
  the first-placement speed gap followed the GPU lane; MTP=5 beat MTP=4
  decode by only 0.4-1.3% on the same card and did not improve E2E. The exact
  MTP=3 FP8/BF16 split was restored and readmitted; MTP=4/5 remain
  `no-promotion`.
- 2026-08-15: external research queued a matched official-FP8 MTP=3/4/5
  vLLM A/B (now completed above) and an official-weight SGLang compatibility
  spike. Third-party
  NVFP4, DSpark, GGUF, AutoRound, and custom-runtime artifacts remain excluded.
  This is an `external-prior` update, not a new hardware measurement.
- 2026-08-14: human approval promoted the matched 393K TP=1/MTP=3 split.
  Official FP8 is the text Primary and official BF16 handles explicit
  general-vision/OCR with a 32-image request ceiling. Routed FP8 functional
  gates, BF16 media 30/30, one 32-image request, and Hermes/OpenClaw client
  paths passed without fallback.
- 2026-08-14: the matched Qwen3.8 BF16/official-FP8 matrix completed split
  TP=1 at 393K and exclusive TP=2 at 393K/600K/1.01M, each with control and
  MTP=3. All 16 arms passed full functional gates and cold retrieval at
  388,979/598,729/985,107 actual prompt tokens. MTP raised 4K decode 1.76-2.40x
  while consuming 7-11% of reported KV tokens; TP=2 cut 393K control TTFT
  35-38%. The exact 262K split baselines were restored; no route changed.
- 2026-08-14: the official Qwen3.8 27B FP8 checkpoint was configured for
  1,010,000 tokens on one card and passed retrieval through 825,049 actual
  prompt tokens at 3/3. Mean cold request-to-completion latency was 956.739
  seconds, so the result is stable offline/batch capacity rather than an
  interactive recommendation. The post-stress gate passed and the exact 262K
  FP8 lane was restored; decision remains `challenger`, `no-promotion`.
- 2026-08-14: official Qwen3.8 27B BF16 multimodal and official FP8 text
  checkpoints qualified on concurrent one-card split lanes. Both passed the
  functional, adaptive-reasoning, repeated-quality, 4K capacity, and 241,250
  actual-prompt-token gates; BF16 passed 30/30 media attempts. FP8 MTP=3 raised
  c1 decode 47.9 to 94.8 tok/s, prefix caching reduced a repeated 30K-prefix
  burst to 0.41 s TTFT, and unquantized KV halved full-window capacity without
  a 4K speed gain. Decision `challenger`, `no-promotion`; no route changed.
- 2026-08-11: after human approval, the r33 DSpark K5 GPU-only profile became
  `llm.primary` at 393,216 tokens, maxseq16, and batch 4,096. Direct capacity
  passed through 359,900 actual prompt tokens; OpenClaw and Hermes were aligned
  to 393,216 context, 32,768 output, and high reasoning, then passed client-path
  requests after gateway restarts. The
  legacy routed nominal-320K needle failed 413 because its conservative byte
  estimate exceeded the route limit, and the SWE smoke did not submit because
  installed benchmark profiles were missing. Both limitations remain explicit.
- 2026-08-10: a matched r33 A/B halved `max_num_batched_tokens` from 8,192
  to 4,096. Fresh bracketed starts reproduced the 8,192 baseline and measured
  a 34.1% activation reduction plus a 0.72 GiB minimum-rank KV increase. The
  4,096 arm passed the same 6/6 functional and 119,503-prompt-token capacity
  gates and was healthy/direct-only at campaign close. Its 553,243 reported KV tokens are
  not treated as >300K proof because KV bytes increased only 4.715%; the next
  gate is a GPU-only 393K configured serve and actual >300K request.
- 2026-08-10: the digest-pinned r33 B12X target-only control passed the full
  functional preflight, repeated high-reasoning intelligence/session/tool
  checks, and a 119,503-prompt-token request at 73.86 decode tok/s. The engine
  exposed 283,917 GPU KV tokens, below the 393K target; a quality-first 393K
  recipe retains FP8 DS-MLA KV and adds 16 GiB native host offload but was not
  loaded. Requested context targets were non-monotonic versus API-reported
  prompt tokens, so a benchmark-integrity ticket remains open. No route or
  promotion changed.
- 2026-08-07: a WebBrain DeepSeek 0731 vision-adapter (NVFP4) package
  first-loaded and served on TP=2 via SGLang, marlin/marlin kernels, and
  `--mem-fraction-static 0.97` against an engine-measured KV floor of 0.9411.
  ~175.6 GB of mixed FP8/NVFP4 weights split 88.08/87.87 GB per card, with
  steady-state usage of 95,164/93,992 MiB of 97,887 MiB; the first marlin MoE
  call required a persistent tvm-ffi JIT cache volume. Image conditioning was
  grounded, but OCR/GUI reading confabulated and the checkpoint has no chat
  template. Decision `no-promotion`; the 650K Primary was restored and
  verified healthy in the same session.
- 2026-08-03: benchmark-worker completed the first managed remote context, agentic
  recovery, and SWE-bench Verified smoke against the unchanged 650K DeepSeek
  Primary. The 8K context and one-instance official grader paths passed. The
  tool-error case retried correctly but failed its final answer. This qualifies
  the worker and artifact path for a scout campaign without changing routes.
- 2026-08-02: after human approval, the 650K/maxseq16 profile became
  `llm.primary` with high reasoning as the client default and a generic
  per-tier 32,768 output cap. Dark Pi, Mini Pi, and Mini OpenClaw passed. The
  1M/maxseq16 profile was removed after two real client-shaped B12X workspace
  crashes, including one with only 5,120 requested output tokens.
- 2026-08-02: moving display output to the AMD iGPU allowed the DeepSeek 0731
  maxseq16 envelope to start. GPU-only 650K/maxseq16 and 1M/maxseq4/maxseq16
  passed near-limit retrieval and Pi protocol gates. The 650K profile is the
  preferred everyday Pi experiment; 1M/maxseq16 is the preferred explicit
  deep-session alternative. A retained
  1M/maxseq1 B12X workspace crash and sub-1-GiB post-workload free VRAM keep all
  profiles `no-promotion`.
- 2026-08-02: the derived DeepSeek 0731 WSL2 native-offload lane qualified a
  262,144-token serve through a 249,573-prompt-token request. A 16 GiB CPU tier
  also reloaded a 113,408-token external prefix after GPU eviction. An
  ownership-aware Anvil lifecycle now blocks cleanup while workers map the
  file and reclaims both 8 and 16 GiB mmaps after teardown. The decision remains
  `no-promotion`.
- 2026-08-01: the pinned DeepSeek 0731 r16 B12X lane qualified DSpark K5,
  low/high/max reasoning, 128K, and 27/27 coding-agent attempts. DSpark doubled
  matched decode versus same-image no-spec, but both lanes failed the 3 GiB
  reserve and remain `no-promotion`.
- 2026-08-01: DeepSeek V4 Flash 0731 became the priority intelligence
  challenger after official and independent research was reconciled with its
  exact local low-reasoning TP=2 evidence. The decision remains
  `no-promotion`; no new GPU run or route change occurred in the research pass.
- 2026-08-01: the hardware became a symmetric two-PRO topology. The exclusive
  TP=2 campaign qualified Qwen3.5, Nemotron 3 Super, Laguna S, DeepSeek V4
  Flash 0731, and Inkling Small without changing production aliases.
- 2026-07-29: Agents-A1 official FP8 passed the missing three-repetition
  protocol-v3 suite at the 262K profile and was promoted through the managed
  transaction. Qwen3.5 is now the immediate rollback.
- 2026-07-29: Agents-A1 official FP8 passed the same 262K/240K functional
  and capacity shape as Qwen. It used 35.31 versus 73.22 GiB model memory,
  halved 240K TTFT, and delivered the unchanged video corpus. Qwen passed all
  images but its exact NGC image lacked an H.264 decoder. Agents-A1 wins the
  bounded comparison; Qwen remains Primary pending matched repeated quality.
- 2026-07-28: Agents-A1 BF16/FP8 image and direct-video capability passed,
  but both reached only 28/30 on the strict multimodal corpus. NVFP4 qualified
  as a compact text-only profile. Isolated routed video passed after bounded
  thinking/error-classification fixes, and the FP8 tune was rejected; no route
  changed.
- 2026-07-28: Qwen3.5 122B became the human-gated Primary; Laguna moved to
  immediate rollback.
- 2026-07-27: Agents-A1 qualified as a thinking-disabled challenger without
  promotion.
- 2026-07-26: Laguna S 2.1 passed repeated quality and 240K retrieval.
- 2026-07-18: Puzzle established the pinned secondary recipe and strict-format
  caveat.

## Run history

The complete PRO 6000 history, including failed loads and incomplete runs, is
in the [run catalog](../runs.md#rtx-pro-6000-runs). Every row links its dated
finding and a stable [model dossier](../models/index.md).
## 2026-10-16 measured dual-GPU baseline

The dated GLM baseline used a dual-GPU resident serve with shared host/router traffic; it was not an isolated hardware benchmark. See [the finding](../../findings/2026-10-16-glm-natural-baseline.md).

## 2026-10-19 Ignis 0.7.2

Measured on one RTX PRO6000 Blackwell Max-Q: bounded C1 and short C8 tool checks passed, but the five-task coding run remained incomplete and unsuccessful. The candidate was removed and the incumbent restored. This is not a hardware capacity or performance comparison. [Finding](../../findings/2026-10-19-ignis-072.md).

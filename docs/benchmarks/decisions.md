# Benchmark decision log

Every dated benchmark decision and recommendation in full, newest first.
The [benchmarks overview](index.md) lists the latest findings automatically. Labels such as `current`,
`rollback`, and `promoted` describe the decision at that date, not live
deployment state. Each entry links to the dated finding that holds the exact
configuration, raw artifacts, failures, and caveats.

For one comparable table of every finding, use
[benchmark results](results.md). For every retained run by hardware, use the
[run catalog](runs.md).

## January 2027

**2027-01-02 · [Flash 1214 LIL BVT4.1 HYB-E4M3 (2.54 bpw, `7101e1599a`) kernel/graph refresh on stock Flare v0.8.1](../findings/2027-01-02-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-7101e159-flare-v081.md).** Promoted `7101e1599a` (`gb202-tp1+tp2-202701020447`, `0` weight shard changes vs `6b8ee21736`) on stock HyperFlare `v0.8.1` incorporating `flashinfer#1006`, `flashinfer#1014`, and `hyperflare-blackwell-recipes#959`. All direct gates, `v0.8.1` feature probes, `shared 32K C12` (`100.0%` warm hit, `0.03 s` p50, `2,452` tok/s), matched `325 W` throughput (`−3.2%` to `+1.2%` vs `6b8ee21736`, `8,475,904` KV tokens), and routed acceptance passed (`0` router restarts). Superseded `6b8ee21736` files cleaned up; `LIL 2.52 bpw` and `eidonix 2.42 bpw` retained as `rollback`.

**2027-01-01 · [Flash 1214 LIL BVT4.1 HYB-E4M3 (2.54 bpw) on stock Flare v0.8.1](../findings/2027-01-01-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-flare-v081.md).** Promoted non-PoC `local-inference-lab/DeepSeek-V4.1-Flash-1214-BVT4.1-HYB-E4M3-2.54bpw-QAD-FLARE@6b8ee21736` (`gb202-tp2`, unified `LCM=2` core, `Bvt33DecodeLayerKernel` megakernel) on stock HyperFlare `v0.8.1` replacing `LIL 2.52 bpw` PoC (retained with `eidonix 2.42 bpw` as `rollback`). Removing `CUDA_DEVICE_MAX_CONNECTIONS=32` and `--mtp-adaptive-verification` eliminated initial `0/20` warm shared-prefix corruption (`140/140` clean across 7 consecutive runs). Matched `325 W`: `C1` `+9.7%` to `+14.8%` (`229.8–236.8 tok/s`), `C16` `+2.4%` to `+5.3%`, `C32` `1,534.6–1,552.7`, `shared 32K C12` warm `2,942` tok/s (`0.03 s` p50, `+62.0%`), `thinking_token_budget=4096` `29.49 s` (`−34.2%`). Live router `route_revision=2` metadata refresh deferred.

## December 2026

**2026-12-31 · [Muse-Glimmer-1.5-30B (Abliterated GGUF + Vision + DFlash2) + FLUX.2 Klein 4B FP8 co-resident on RTX 5090](../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident.md).** Owner-authorized co-resident secondary selection on `Secondary Node` (`1× RTX 5090`, `32,607 MiB`): Arm 1B (`Kujirachan` V3 `UD-Q4_K_XL` + `mmproj-Q4_K_M` + `DFlash2 n_max=15`, `llama.cpp` b13849, `131K` unified `Q8_0` KV, `C=2`, `4/4` `/metrics`) passed `9/9` `eval preflight` (`101,922`-token `long-tools`, `image`, `ocr`), `123/123` frozen coding (`21/21` whole), `+80.7%` warm 4K prose speedup (`150.93` vs `83.51 tok/s` no-spec control), and `0`-error simultaneous overlap with `FLUX.2 Klein 4B FP8` (`ComfyUI v0.35.2`, CPU `qwen_3_4b` encoder, `--cache-lru 1`) at `26,762 MiB` clean combined peak (`5,426 MiB` free) and `6.98s`/`7.68s` warm `768`/`1024` renders. A 3-arm follow-up tuning sweep promoted `--ubatch-size 1024 --threads-batch 16` (`+4.0%` 32K/64K prefill, `4,021`/`3,740 tok/s`) and 8-bit `mmproj-Q8_0` (`1.914 GiB`) with `Q8_0` KV (`21,129 MiB` solo steady / `11,059 MiB` free; live MCP acceptance `6.77s` warm `768×768` at `26,146 MiB` combined / `6,042 MiB` free). Arm 3 (`UD-Q3_K_XL`) stays a VRAM-tight `challenger`, `no-promotion` due to 3-bit short-prose reasoning inflation; prior `Swift-1.5` and legacy H3 media manifests remain retained for rollback.

**2026-12-30 · [Flash 1214 LIL BVT-HYB-INT8 (2.52 bpw) on stock Flare v0.8.1](../findings/2026-12-30-deepseek-v41-flash-1214-lil-hyb-int8-252bpw-flare-v081.md).** Promoted `local-inference-lab/DeepSeek-V4.1-Flash-1214-BVT-HYB-INT8-PoC-2.52bpw-FLARE@9d915a3a` (`gb202-tp2-dcp2`, `C=32`, 1,024-step QAD v2.1) on stock HyperFlare `v0.8.1` (`#1594` closed) replacing Dec 29 `v0.8.0` `eidonix` BVT3 `2.42 bpw` (retained as `rollback`). Hybrid `112G` Engram promoted Table 0 (`97.3 GiB`, `2/4` shards) into RAM + `20,936 MiB` row cache for Table 1, cutting NVMe reads `~80%` (`~254.6 GiB/day` vs `~1.26 TB/day`, `91.86%` Table 1 hit rate, `0` evictions); re-enabled `24G` host prefix cache (`21.0 GiB` / `83,409` slots) hit `100.0%` warm at `32K` `C=12` (`0.05 s` TTFT p50, `1,816` agg tok/s). Cleared clamped `temperature`/`top_p` router defaults (`+0` clamping delta). Fleet convergence pending recovery of an unrelated router custody loop at `2026-12-31T11:58:43Z`.

**2026-12-29 · [Flash 1214 BVT v3.1 (2.42 bpw) on stock Flare v0.8.0](../findings/2026-12-29-deepseek-v41-flash-1214-bvt3-flare-v080.md).** Runtime-only upgrade from patched `v0.7.10` to stock HyperFlare `v0.8.0` on unchanged `eidonix` BVT3 `2.42 bpw`: `C8` `+9.6%` to `+14.8%` (`0K`/`64K`), `C16` `+5.7%` to `+9.1%`, `C32` `+3.4%` to `+4.3%` (`64K`/`128K`), `19.05M` KV (`19.11M` after hardening to `--prefix-cache-memory 0` against `#1594`). Later superseded by `v0.8.1`; retained as `rollback`.

**2026-12-26 · [Flash 1214 & NemoChonk-Nano-95B 6-way 325 W qualification on patched Flare v0.7.10](../findings/2026-12-26-deepseek-v41-flash-1214-top5-flare-v0710.md).** `no-promotion`; bounded 6-way `325 W` eval restored `eidonix` BVT3 `2.42 bpw` (`19.05M` KV, `C=32 1,534–1,622 tok/s`, best Tetris `2/3`). `WARMIND NemoChonk-Nano-95B` led KV (`25.20M`) and decode (`C16 2,313.6 tok/s`) and served temporarily as a single-GPU TP1 split before TP2 restoration on `2026-12-27`.

**2026-12-23 · [Flash 1214 BVT v3.1 (2.42 bpw) on patched Flare v0.7.10](../findings/2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710.md).** Owner-approved upgrade from `TrellisMX 2.35 bpw` QAD (`41a528b8`) on Flare `v0.7.7` to `eidonix` BVT3 (`0964e5b4`, `DCP=2`, `C=32`, `--kv-cache-extend off`) on patched Flare `v0.7.10` (`94820e10a3` + `cache_gpu_n`/`cache_host_n` timing patch `22ca7b2d8b`). Against Dec 20 `v0.7.7`, `eidonix` lifted `C=1` decode `+9.0%` to `+12.3%`, `C=8`/`C=16` decode `+34.7%` to `+40.1%`, sustained `C=32` at `1,500–1,525 tok/s` through `128K`, and expanded pure-VRAM KV `+84.9%` (`18,961,664` tokens), passing vision/OCR, `9/9` `32K` quality, `cache_salt` isolation, and routed acceptance while closing upstream `#1277`. `jcartu/WARMIND-1214-BVT31-DUO-v3.5` (`23445530`, `DCP=1`, `C=16`) led `C=16` by `+2.1%` to `+5.8%` with live DUO steering and remains a qualified `challenger`, `no-promotion`. The Dec 20 `v0.7.7` QAD recipe remains retained for rollback; fleet provisioning stays `harness_convergence_pending`.

**2026-12-20 · [Flash 1214 QAD on patched Flare v0.7.7](../findings/2026-12-20-deepseek-v41-flash-1214-qad-flare-v077.md).** Owner-approved runtime-only upgrade from `0.7.5-lil-dcp` (`8fee68f4`) to `v0.7.7` (`7af4768127` + `cache_gpu_n`/`cache_host_n` timing patch `ff8441ea`) on unchanged checkpoint `41a528b8`. LIL `standard/1` stayed within −1.9% to +3.0% (`11/11`, `0` errors), `9/9` `32K` quality passed, and `cache_salt` isolation passed. GPU KV pool is `10,252,672` tokens (−8.0% vs `0.7.5-lil-dcp`). `0.7.5-lil-dcp` remains retained for rollback; fleet provisioning stays `harness_convergence_pending`.

**2026-12-17 · [Flash 1214 QAD](../findings/2026-12-17-deepseek-v41-flash-1214-qad.md).** The owner selected the QAD package after bounded functional checks. Balanced scheduling, adaptive MTP-7 and both 64 GiB host caches remain selected. No tuning arm established the requested single-user improvement with concurrency preserved. Weights and runtime changed together, and broad intelligence remains unmeasured.

**2026-12-15 · [Flash 1214 upgrade](../findings/2026-12-15-deepseek-v41-flash-1214.md).** The owner selected disk Engram with 16 slots and kept 1017 for rollback. The RAM table squeezed the prefix budget to 4 GiB and showed little throughput advantage. Reducing slots gave mixed results for time to visible text. The [standard run](https://docker.local-inference-lab.ai/bench/runs/3cNUXRz8Lh_p#performance) measures capacity. Coding quality remains open.

**2026-12-12 · [Swift Qwen4-35B-A3B FP8 versus stock FP8](../findings/2026-12-12-qwen4-swift-fp8.md).** `no-promotion`; bounded direct TP1 comparison on one RTX PRO 6000 Blackwell Max-Q (`vLLM f247de72b`, NVFP4 KV, MTP-3, `1,048,576` context). Both passed `20/20` short agent attempts; Swift cut reasoning tokens by `13%` (`3,108` vs `3,572`) while missing one exact repair (`11/12` vs `12/12`) and three stock-correct choices (`105/128` vs `107/128`).

**2026-12-09 Qwen4-35B-A3B-FP8 one-GPU direct benchmark record:** `no-promotion`; an incomplete direct record, not a qualification or public promotion authorization. The exact FP8 revision passed direct functional, vision, and near-maximum-context checks on one RTX PRO 6000 Blackwell Max-Q. A 128-item control recorded equal FP8 and unattested-BF16 counts, but the BF16 identity and subset seed were not retained publicly, so it is not an auditable comparison. The public record does not claim a live route, client assignment, or replacement of the separately recorded DeepSeek primary. [Finding](../findings/2026-12-09-qwen4-35b-a3b-fp8-single-gpu.md) · [evidence](../findings/2026-12-09-qwen4-35b-a3b-fp8-single-gpu-evidence/README.md).

**2026-12-05 DeepSeek V4.1 Flash 1017 FLARE TP2 128 GB validation, 1M qualification, and primary promotion:** following the [2026-12-05 DeepSeek V4.1 Flash 1017 benchmark](../findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark.md), user-authorized promotion switched `llm.primary` (plus `llm.auxiliary`, `vision.general`, `vision.ocr`) to `local-inference-lab/DeepSeek-V4.1-Flash-1017-TrellisMX-2.35bpw-FLARE` `TP=2` (`1,048,576` context, `65,536` max output, `C16` native concurrency, `32 GiB` NVMe `O_DIRECT+io_uring` Engram row cache + `4` disk workers, `6,626,304` GPU KV tokens, zero Selene pool, `["text", "image"]`, `images_per_request=8`, `temperature=0.6`, `top_p=0.95`, `supportedReasoningEfforts=["minimal", "low", "medium", "high", "xhigh", "max"]`) via zero-restart `route_revision=4` (`RestartCount=0`), proving `keep 128 GB` (`42.56 GiB` peak cgroup / `47.36 GiB` min host `MemAvailable`, `+9 GiB` more free RAM than `Qwen4` `1P1D` + Selene) and `8/8` unique-prefix needle retrieval through `1,035,640` actual tokens; [`Qwen4-35B-A3B-FLARE`](models/qwen4-35b-a3b.md) `1P1D` remains retained for rollback.

**2026-12-04 Qwen4-35B-A3B FLARE 1P1D primary promotion and 1M staging optimization:** following the [2026-12-04 Qwen4-35B-A3B benchmark](../findings/2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark.md), user-authorized promotion switched `llm.primary` (plus `llm.auxiliary`, `vision.general`, `vision.ocr`) to `local-inference-lab/Qwen4-35B-A3B-FLARE` `1P1D` (`1,048,576` context, `65,536` max output, `C16`, `prefill_offload`, `["text", "image"]`, `images_per_request=8`, `temperature=1.0`, `top_p=0.95`, strict `supportedReasoningEfforts=["off", "low", "high", "xhigh"]`) via zero-restart `route_revision=2`, then rebalanced Selene to `--memory 6G --staging 16G` (fixing binary-buddy `NoWindows` through `960K`, cutting `524K`/`960K` TTFT `2.02x–2.04x`) with `--embedding-table-workers 4`; [`JMNI-Labs/Inkling-2-Mini-FLARE`](models/inkling-2-mini.md) `1P1D` remains retained for rollback.

**2026-12-03 Inkling 2 Mini FLARE 1P1D primary promotion and secondary C2 cap:** following the [2026-12-03 four-stack campaign](../findings/2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark.md), user-authorized promotion switched `llm.primary` (plus `llm.auxiliary`, `vision.general`, `vision.ocr`) to `JMNI-Labs/Inkling-2-Mini-FLARE` `1P1D` (`1,048,576` context, `65,536` max output, `C16`, `prefill_offload` + Selene, `41.77 GiB` host RSS after `pool_only()` commit `736ed84`), retained `AxonZeta/GLM-5.3-Flash-AZ-Focus-EXL3` `TP2` as rollback, and capped `Secondary Node` (`Swift-1.5 27B`, `llm.secondary`) at `max_concurrency = 2` after mixed long-context concurrent requests exhausted its `282,112`-token KV pool at `C4`/`C8`.

## November and October 2026

**2026-11-26 ERNIE and Inkling bounded evaluation:** ERNIE's single-target
999,990-token retrieval passed; the matched fixed-set scores were AZ-Focus
49/60 and ERNIE 46/60. Inkling's original runtime completed 44/60 correct and
complete-correct at the matched output budget. Inkling C2/8K and a separate
Swift on-demand recipe were refused before creation by memory admission, so no
matched Swift comparison exists. `no-promotion`; retained primary and split-mode
baselines restored. [Finding](../findings/2026-11-26-ernie-inkling-runtime-evaluation.md).

**2026-11-21 Sage S2.1 Flash TensorFold challenger:** the bounded
[qualification](../findings/2026-11-21-sage-s21-flash-qualification.md) retains
two practical recipes on the dual RTX PRO 6000 pair: 64K/C4 native MTP for
concurrent natural-output work (8/8, 115.09 aggregate output tok/s), and
327K/C2 native MTP for long-context work (8/8, 103.77 aggregate output tok/s,
plus 4/4 single-request retrievals through 259,774 actual input tokens).
Matched GLM C2 had lower visible latency, while Sage had higher output rate;
small non-fixed-output populations prevent a broad speed ranking. Both strict
C1 arms failed 20/20. Serving and router restoration are verified; the
historical monitoring gap remains separate. `challenger`, `no-promotion`; no
alias, route, or selected model changed. [Dossier](models/sage-s21-flash.md)
· [evidence](../findings/2026-11-21-sage-s21-flash-qualification-evidence/README.md).

**2026-11-09 TensorFold reasoning investigation:** the
[Max/Low Go controls](../findings/2026-11-09-tensorfold-reasoning-budget.md)
retain the same 16K total response budget and separate effort instructions
from a numeric thinking limit. The two reviewed Low repetitions passed their
first contained tests; proposed forwarding support is not deployed or
measured here. No broad Go or performance claim follows.

**2026-11-09 source and rollout follow-up:** merged request-local
[thinking-budget support](../findings/2026-11-09-tensorfold-reasoning-budget.md#source-and-rollout-follow-up-2026-11-09)
is deployed in the local CLI/router. A separate three-job check on one Go task
retains ten responses: Max/8,192 passed 1/2 jobs and Low/unset passed 1/1 at a
16,384 response cap. The second Max job failed both coding attempts at that
cap; 8,192 is not established as a reliable fix or default. Its sharded-KV
runtime differs from the original disk-only matrix, with no contemporary
unbounded-Max control or causal quality/speed claim. Remote-controller
numeric admission remains unsupported (B10 partial); no global model-policy
change or promotion follows.
[Summary](../findings/2026-11-09-tensorfold-thinking-budget-rollout-evidence/summary.json)
· [Evidence index](../findings/2026-11-09-tensorfold-thinking-budget-rollout-evidence/README.md).

**2026-11-08 TensorFold Go validation:** the
[focused quality check](../findings/2026-11-08-tensorfold-go-validation.md)
records a passing first attempt at 32K and length-finished failures at 16K on
one selected Go task. It establishes no broad coding score, performance
comparison, causal cap benefit or promotion.
[GLM dossier](models/glm53-flash.md#tensorfold-go-diagnostic-2026-11-08).

**2026-11-03 RTX5090 research update:** the
[candidate campaign](../findings/2026-11-03-rtx5090-campaign.md) records bounded
coding and synthetic capability results without changing any deployment decision.
The [Ignis note](../findings/2026-11-03-ignis-improvements.md) separates model,
runtime and evaluator improvements. [Dossier](models/rtx5090-campaign-candidates.md).

**2026-11-02 routed FP8+DFlash2 follow-up:** the no-change single-profile
follow-up passed the chat family except for Responses authorization, and one
needle returned at 108,178 actual prompt tokens in 30.337 seconds. The 64K/C1
cell was 0/6 performance-eligible, the 224K nominal request was rejected
before upstream, and other capacity cells were skipped. This is not a capacity,
speculative-speed, or promotion result. [Finding](../findings/2026-11-02-swift-fp8-dflash2-live-followup.md).

**2026-11-02 FP8+DFlash2 challenger:** the strict 128-word/canary gate passed
0 of 6, so this bounded challenger is `no-promotion`; the pretrial service was
restored with tighter RAM containment. Native capacity/context/agentic/image/stability artifacts do
not override the frozen strict gate. [Finding](../findings/2026-11-02-swift-fp8-dflash2.md).

**Current review, 2026-11-01:** Swift TP1 has qualification accepted on one
RTX PRO 6000 Blackwell Max-Q. This is a qualification result; the measured C2/C1 tradeoff, strict-format
failure, and SWE limit are retained in the [dated finding](../findings/2026-11-01-swift-tp1-gpu0.md).

**Separate private-target scouts, 2026-11-01: original configuration retained.**
The [cache-layout and DFlash scouts](../findings/2026-11-01-runtime-scouts.md)
each completed 144 timed requests on the dual RTX PRO 6000 pair. Neither
candidate improved median response latency by 10% against both controls.
Cache slots increased 38.60% with the layout change and decreased 40.63% with
DFlash2 K3. Both candidates were removed and the original configuration was
restored. That scout target identity is private; the named October reference
below is historical evidence, not a statement of today's selected checkpoint.
[Private-target dossier](models/private-runtime-scouts.md).

**Historical primary recommendation, 2026-10-17:** the operator selected
`nvidia/GLM-5.3-Flash-FP4-Local` as the best current fit for this deployment.
The pinned TP2/DCP2, FP8-KV, 327,680-token/C4/MTP3 configuration is promoted;
EXL3 r11 is retained as rollback. The matched two-recipe comparison measured
faster C1 prefill and decode, with mixed concurrent latency and narrower GPU
headroom. The [promotion record](../findings/2026-10-17-glm53-nvidia-fp4-promotion.md)
explains the selection, client acceptance, KV accounting, and remaining fleet
workflow blocker. The [full comparison](../findings/2026-10-17-glm53-serving-performance.md)
retains every measured cell and failure; this preference does not establish
an exhaustive quality ranking.

**2026-10-15 replacement evaluation:** the completed [campaign finding](../findings/2026-10-15-replacement-evaluation.md) records no eligible challenger. DeepSeek V4.1 Flash remained bounded to diagnostic gates, and exact GLM was restored and retained. The finding is the detailed gate record; this does not add a new GLM qualification, route change, or performance ranking.

**Historical bounded recommendation, 2026-10-13:** The retained recommendation was the non-abliterated official-base GLM TR3 EXL3 4-bpw R11 baseline: TP2/EP2/DCP1, FP8 DS-MLA KV, 327680 configured tokens, C4, APC, no speculation, and vision 8. R19 accepted exact restoration with direct 13/13, routed tools/SSE/JSON_OBJECT and vision/OCR, Pi settled read, Hermes, OpenClaw high 9/9, and Hindsight recall/retain. Thinking-off remains failed and unified evaluation is not blanket green. The fresh fixed-five baseline is 2/5; retention does not claim a universal quality winner or a new full-context C4 measurement. [Exact configuration and evidence](../findings/2026-10-13-full-qualification.md).

**2026-10-13 full qualification:** [campaign closure](../findings/2026-10-13-full-qualification.md) retains separate GLM, Qwen, DeepSeek, MiMo, and Ignis evidence. The GLM baseline completed 2/5; terminal Ignis was incomplete at 2/5 resolved with three empty cases. No challenger cleared the complete 4/5 plus Django/Pylint requirement, so no challenger was promoted.

**Eight-image follow-up, 2026-09-18:** [GLM EXL3 r9](../findings/2026-09-18-glm53-vision.md#eight-image-follow-up) passed four eight-image comparison requests, one eight-image high-resolution request. Limit now eight/request; no concurrent eight-image soak.


**Historical 2026-09-23 publication-verified decision:** [GLM DCP1 r11](../findings/2026-09-23-glm-dcp1-qualification.md) is selected and deployed after retained direct/routed and native-client acceptance. Independent reviews, dashboard receipt, successful Pages publication, and HTTP/browser readback are retained. Exact r10 is the rollback.

**2026-10-05 qualification decision:** [Qwen replacement and GLM CSF/QAD evidence](../findings/2026-10-05-xeon-model-qualification.md) rejects Qwen at 3/5 and GLM after fresh-reload A1 resolved 2/5 attempts (2/4 graded), below the 4/5 floor. GLM's earlier 4/5 scout, functional 25/25, Oracle 18/18, vision, and bounded context acceptance remain retained but do not establish a reliable quality floor, full-window capacity, or speed. B1/B2/A2 did not run. Exact r11 DCP1 restoration completed with direct 25/25, routed 7/7, and a fresh Pi read-tool turn; independent review follows closure.

## Engine testing

The [October 25 sampling-fix trial](../findings/2026-10-25-sampling-fix.md) stopped at a synthetic ordinary-mask parity failure before model weights or inference. It supplies partial functional kernel evidence, no candidate promotion or proven model-boundary fix.

The [engine-testing reports](engine-testing.md) collect the closed Flare
diagnostics and the 0.7.2 Ignis qualification. They are bounded local evidence:
the incumbent remains selected, no Flare result is promoted, and Ignis coding
qualification is incomplete. Use the reports for their exact evidence and
failure boundaries, not as live deployment status.

## 2026-09-25 secondary update

**2026-09-25 secondary update:** [Swift-1.5 Qwen3.8 27B NInfer](models/swift15-qwen38-27b.md) was the dated selected secondary configuration at 262K/C4 after routed and client acceptance. Near-limit direct retrieval, image/OCR, and frozen official SWE Verified 5/5 passed; 128K/C4 failed 5/10 with queue timeouts. Its output-throughput cells are descriptive because exact word control failed. The [promotion and benchmark finding](../findings/2026-09-25-swift15-ninfer-5090-promotion.md) records the bounded decision.

## 2026-09-24 secondary promotion

**2026-09-24 secondary promotion (historical; superseded September 25):** [ThinkingCap Qwen3.8 27B AWQ](models/thinkingcap-qwen38-27b.md) was selected after the [human-authorized promotion](../findings/2026-09-24-thinkingcap-secondary-promotion.md) of its qualified RTX 5090 128K/C1 profile, with vision and complete local weights. The [direct qualification](../findings/2026-09-24-thinkingcap-context-5090.md) retains 27/27 functional, 9/9 thinking, 18/18 small-image, 30/30 limited quality, 100/100 strict short-output capacity, 60/60 text-context and 2/2 synthetic agentic passes. The selected recipe measured 3,003.045 ms median TTFT and 51.885 tok/s median decode on the controlled short-output workload; the faster qualified 32K alternative measured 455.442 ms and 158.355 tok/s. These compare whole recipes. The final routed contract is 131,072 total / 10,240 output / C1 / two images. Pi tool/result acceptance and managed catalog convergence passed; Open WebUI browser chat, detailed remote throughput monitoring and the intermittent image relay cause remain open. Mixed near-limit vision, C2, exact-limit/one-over, broad SWE and soak are unqualified.

## October and September evidence notes

- **2026-10-06 — Apple English voice:** [quality-first component qualification](../findings/2026-10-06-m4-max-voice-quality-qualification.md) retains all STT/TTS/LLM failures and no promotion. Human-only STT chart, complete and resource-aborted TTS arms, separate off/low / medium LLM profiles and bounded restoration are auditable; failed strict 8K cells are not performance ranked. [Hardware](hardware/apple-m4-max.md#2026-10-06-english-voice-qualification) · [all runs](runs.md#2026-10-06-english-voice-campaign).

- **2026-09-15 — media:** The [media finding](../findings/2026-09-15-media-bringup.md)
  records bounded workflow evidence; use its dossier and finding rather than
  treating it as a text-model selection result.
- **2026-09-12 — efficient Qwen variants:** Signal, Swift, Qwopus, and Minitron
  all passed functional checks on the RTX 5090, but none cleared the exact
  incumbent's output and deployment gates. See the [grouped dossier](models/qwen38-efficient-variants.md).

## Historical bounded APC reference — September 19

<div class="bench-recipe" markdown="1">

**Human-approved GLM-5.3-Flash r10 APC · Dual RTX PRO 6000**

The bounded r10 APC configuration retains the 4-bpw GLM checkpoint, v84 runtime,
FP8 MLA KV, no speculation, 327,680 configured tokens, C4, and the eight-image
contract. On frozen 32-request finalists with about 25K actual prompt tokens,
it improved the shared-prefix path while staying within the unique-prefix gate.

| Matched outcome | r9 | r10 APC |
|---|---:|---:|
| Shared-prefix visible TTFT | 23.70 s | 7.62 s (−67.84%) |
| Shared-prefix requests/s | 0.146 | 0.462 (3.17×) |
| Unique-prefix requests/s | 0.144 | 0.141 (−2.39%) |

The 75.58% isolated cache-reuse fraction supports the intended repeated-prefix
mechanism. This does not prove four simultaneous maximum-context requests,
video readiness, a soak result, or broad intelligence/SWE parity. Roll back to
the exact r9 recipe if correctness, containment, routed readiness, or the
frozen unique-prefix gate fails.

[Read the promotion follow-up](../findings/2026-09-19-glm53-apc-promotion.md) ·
[Inspect the historical campaign](../findings/2026-09-19-glm53-apc.md) ·
[Open the matched chart](../findings/2026-09-19-glm53-apc-evidence/graphs/apc-matrix.svg)

</div>

## September 14 quality and performance baseline

<div class="bench-recipe" markdown="1">

**Historical r7 text and tool qualification · Dual RTX PRO 6000**

### GLM-5.3-Flash · EXL3 4 bpw · speculation off

The [September 13–14 qualification](../findings/2026-09-13-intelligence-context-scout.md)
selected this configuration after bounded quality, context, and client tests.

| What was tested | Result |
|---|---|
| Context / output capacity | 327,680 / 65,536 tokens |
| Long-context retrieval | 9/9 twice, including after cold reload; 255,647–255,672 input tokens plus output reserve |
| Quality / agentic / repository tasks | 90/100 fixed MMLU-Pro sample · 30/30 agentic · 4/5 SWE tasks |
| Controlled requests / decode | 120/120 · 38.91 tok/s median per request at C4 |

**Limits of this baseline:** tested text only; no exhaustive intelligence ranking, prolonged soak,
reboot, or simultaneous full-window proof. These are dated local results,
not a live status display or an automatic model-selection policy.

[Read the qualification](../findings/2026-09-13-intelligence-context-scout.md) ·
[Open the model dossier](models/glm53-flash.md) ·
[Inspect the evidence](../findings/2026-09-13-intelligence-context-scout-evidence/README.md)

</div>

## Decisions and controls through September 11

The collapsed history below preserves earlier decisions through September 11.
Labels such as `current` and `rollback` describe their status at that date;
the September 13–14 selection above supersedes the primary-model guidance.
Use the [run catalog](runs.md) to compare dated configurations.

<details class="bench-history">
<summary>Earlier decisions and controls — historical configurations</summary>
<div markdown="1">

1. **GLM-5.3-Flash ormandj W4A16/NVFP4 SGLang** — `current`
   text/tools/image/OCR published profile at 393,216 tokens/C1 in exclusive
   TP=2 across both RTX PRO 6000 cards, with adaptive EAGLE, explicit thinking
   control, a 4,096-token output cap, and real Pi/OpenClaw/Hermes acceptance.
   The standing reserve was explicitly waived for the model-only pair while
   the post-workload runtime safety gates remained in force.
2. **GLM-5.3-Flash EXL3 K3 plus corrected DFlash2 K5** — immediate exact
   rollback at 524,288 tokens/router-c16, measured C2 at a nominal 250K target,
   8,192 maximum output, and up to 16 images. Video is unsupported and the
   DFlash2 draft is noncommercial without separate permission. The SGLang
   245,760/C1 profile remains a conservative verified fallback.
3. **RadixArk Qwen3.8 Flash Next NVFP4** — immediate retained
   text/image/OCR/video rollback at 262,144 tokens, exclusive TP=2, router c1,
   four-image/one-video admission, and the qualified hash-gated SM120 QSA-fast
   MTP3 profile.
4. **Inferact Qwen3.8 27B NVFP4 plus DFlash2 K12/chunk1K on the PRO pair** —
   bounded aggregate-throughput winner: two independent TP1 replicas measured
   1,401.8–1,423.4 tok/s at C16, versus one TP1 at 764.3 and TP2 at 587.9. All
   headline canaries passed 100/100, but TP2 failed strict JSON twice and is
   rejected. RadixArk is the lower-TTFT tradeoff; kelnei/vLLM MTP2 beat its
   exact no-spec control but not SGLang. Broad quality and a balancing/client
   path remain open; `no-promotion`, exact GLM service and route restored.
5. **Gittensor Qwen3.8 27B RTX5090 NVFP4 target-only SGLang** — preferred
   measured direct RTX 5090 TTFT challenger: 50.9 ms warm median TTFT, 79.5
   tok/s decode, and a 244,002-token actual prompt. The advertised DSpark pair
   failed on incompatible shapes and FP8 KV scales need further validation;
   `no-promotion`, exact GGUF incumbent restored. Unsloth Dynamic V3.0 MTP3
   is the strongest clean bounded-64K speculative arm at 137.7 tok/s with
   tools 20/20.
6. **Qwen3.8 27B NInfer NVFP4 MTP3** — retained direct decode challenger at
   252,928 tokens/C1; 0.430-second median TTFT and 165.9 tok/s decode. Its
   admission, reserve, runtime-image, routed/client, and broader gates remain
   open.
7. **DeepSeek V4 Flash 0731 Infernal Invocation r18/r15** — former text
   Primary profiles with retained TP=2 long-context, performance, quality, and
   real-client evidence.
8. **Qwen3.8 27B official FP8 SGLang single service and FP8/BF16 vLLM split** —
   former text/image/OCR/video deployments with retained managed recipes.
9. **Qwen3.5 122B A10B NVFP4**, **Agents-A1 plus Omni**, **DeepSeek r16 650K**,
   **Laguna S 2.1**, and **GPT-OSS Puzzle 88B** — retained qualified or
   promotion-era recipes, not the immediate selected deployment.
10. **Gemma 4** and **ThinkingCap Qwen3.6 27B** — historical strict-quality
   controls.
11. **Nemotron 3.5 ASR** and **Qwen3-ASR 0.6B** — historical RTX 5090
   measurements. The RTX PRO 6000 was protected, not benchmarked.
12. **RadixArk Qwen3.8 27B NVFP4** — historical RTX 5090 multimodal challenger;
   direct 128K text/tools/image/OCR/video evidence, no route or promotion.
13. **FLUX.2 Klein 4B FP8** — published as available for the RTX 5090 ComfyUI image
   workflow through Hermes/MCP at fixed 512/768/1024-pixel profiles; six of
   eight bounded visual samples passed strict review, with two retained draft
   fidelity/count failures. **Wan2.2 TI2V 5B** remains unavailable after
   its decodable sample failed prompt adherence and spatial quality.

On 2026-09-02, the exact ormandj GLM-5.3-Flash W4A16/NVFP4 checkpoint and
rc14 SGLang image qualified and was human-promoted at 393,216 tokens/C1 on
both PRO 6000 cards. The selected adaptive-MTP lane passed tools 20/20, coding
15/15, media 12/12, endurance 60/60, and 4K/120K/262K/380K capacity through
304,491 actual prompt tokens. After a recorded model-only reserve waiver, the
managed direct/routed gates and real Pi/OpenClaw/Hermes acceptance passed;
2,543 MiB/card remained after client work. The exact 524K incumbent is retained
as rollback. See the
[qualification](../findings/2026-09-02-glm53-sglang-sm120-qualification.md)
and [promotion](../findings/2026-09-02-glm53-sglang-sm120-393k-promotion.md).

A 2026-09-03 cross-run review clarifies that the old `maxseq16` setting is a
scheduler ceiling, not proof of sixteen full-context requests. The current
SGLang profile remains qualified at C1 with a 393,216-token shared pool. The
corrected 524K rollback reports 2,493,817 KV tokens and separately proved C2
at 206,630 prompt tokens/request; the historical BrandonMusic C16 artifacts
used 4K prompts. The review records bounded C2/C4 planning math for a future
current-profile experiment without promoting it to measured evidence. See the
[concurrency and KV-capacity interpretation](../findings/2026-09-03-glm53-concurrency-capacity-interpretation.md).

On 2026-08-31, the exact GLM-5.3-Flash K3 target plus DFlash2 K5 draft moved to
a digest-pinned xgrammar-corrected 524K profile after a matched no-speculation
A/B and full rollback/forward drill. It measured 83.08 tok/s at 4K and a pooled
69.99 at 240K, versus 42.61 and 43.63 without speculation. The engine reported
2,493,817 KV tokens, C2 nominal 250K completed 2/2, and direct structured,
quality, image/OCR, exact router, and real OpenClaw/Hermes/Pi gates passed.
Video remains disabled and the DFlash2 license limits the recipe to
evaluation/noncommercial use without separate permission. The former 1M
profile is the first rollback. See the
[GLM xgrammar qualification](../findings/2026-08-31-glm53-xgrammar-524k-qualification.md).

The 2026-08-29 Cardillo/Purtell TR3/EXL3 262K/524K qualification remains the
historical starting point and GLM-specific rollback evidence. Adaptive MTP
remains rejected and the unserved 0xSero 3.0-bpw release remains watch-only.

On 2026-08-28, exact digest- and revision-pinned ComfyUI v0.33.4 workflows
qualified a 512×512 FLUX.2 Klein PNG and a 17-frame, 512×288 Wan2.2 H.264 MP4
on one RTX 5090. Peak GPU memory was 12,919 MiB and 18,263 MiB respectively
from a 943 MiB worker baseline. The worker was removed afterward; no workflow,
route, or deployment was promoted. See the
[media qualification](../findings/2026-08-28-comfyui-media-qualification.md).
A later exact-build live pass exercised cold approval, real Hermes MCP image
and video jobs, A2A replay, authenticated artifact delivery, cold-backend
failure, and managed teardown. The image samples passed bounded visual review;
the video sample failed spatial/prompt adherence, so neither workflow was
promoted. See the
[live validation](../findings/2026-08-28-media-gateway-live-validation.md).

A subsequent production gate enabled only the exact FLUX.2 image workflow.
Real Hermes completed `draft` 512×512, `standard` 768×768, and `high`
1024×1024 warm requests plus five cold approval/resume requests. Six of eight
images passed strict independent review; two retained draft failures expose
origami/material and exact-count limits. The gateway exposes latency phases,
requires exact same-job resume, rejects arbitrary dimension overrides, and
leaves the worker absent after managed teardown. The final `b46f6ce` regression
copied a server-issued exact resume bundle unchanged, reattached to the same
job, and returned native image bytes matching the authenticated resource. The
image workflow is
`available=true` and
`promoted=false`. Wan2.2 remains `quality_failed`, unavailable, and has no
fallback. See the
[production-enablement finding](../findings/2026-08-28-hermes-image-quality-production.md).

On 2026-08-26, after the explicit human gate, the exact RadixArk Qwen3.8 Flash
Next NVFP4 revision became the text Primary at TP=2/262K/c1 and was then fixed
forward to the hash-gated PR #36556 SM120 QSA fast path with matched MTP3
`3/1/4`. It subsequently expanded in place to image/OCR/video after direct
media 30/30, live routed repeats 57/60 strict, edge cases 8/8, a six-size
context curve, and fresh OpenClaw/Hermes/Pi vision acceptance. It measured
155.9 tok/s at 4K, 114.7 at the new 128K target sweep, and 112.9 at the 254K
target; the separate full-reserve gate retained 102.0 tok/s. See the
[Qwen3.8 Flash Next dossier](models/qwen38-flash-next.md) and
[vision promotion record](../findings/2026-08-26-qwen38-flash-next-vision-promotion.md).

On 2026-08-16, after the explicit human gate, the exact digest-pinned r15
TP=2/393K profile became the text Primary at that date. A matched control measured K5 at
150.0 versus 76.4 tok/s median decode at 4K/c1 and 119.245 versus 76.767 at
32K/c1. Direct retrieval passed at 351,118 actual tokens and authenticated
routed retrieval at 340,119; tools, streaming, Responses, c8, c2 long-context,
and repeated agentic checks passed. The fixed-port r33 393K profile is the
transactional rollback. See the [DeepSeek dossier](models/deepseek-v4-flash.md)
and [r15 promotion record](../findings/2026-08-16-deepseek-v4-flash-0731-infernal-r15-393k-promotion.md).

The upstream r15 recipe was authored by Martin Vit (`voipmonitor`) and was
qualified upstream at 131,072 tokens on native Linux with two RTX PRO 6000
Blackwell GPUs on direct PCIe root ports. The local 393,216-token WSL2 result
is a separate qualification, not a transferred upstream claim.

On 2026-08-15, after a separate human gate, the exact official-FP8 SGLang
TP=1/393K Qwen profile became current. Its guarded acceptance passed 108K
retrieval, tools 20/20, direct and routed media 18/18, the supported Responses
subset, and fresh Hermes/OpenClaw Primary turns without fallback. It is now a
former deployment with retained evidence. See the
[Qwen3.8 dossier](models/qwen38-27b.md) and
[single-service promotion record](../findings/2026-08-15-qwen38-27b-sglang-fp8-single-promotion.md).

On 2026-08-16, the then-current Qwen model passed 30/30 direct deterministic
media attempts, including video 14/14. A managed router-only expansion added
`vision.video` and fail-closed admission for one video; the live admitted
subset passed 28/28 along with streaming, tool-use, malformed-input, overflow,
and Primary regression probes. See the
[video-router finding](../findings/2026-08-16-qwen38-27b-video-router.md).

On 2026-08-17, the separate single-RTX-5090 RadixArk NVFP4 profile advanced
from its 64K baseline to a 131,072-token served window. It returned a retrieval
marker at 119,675 actual prompt tokens, passed tools 20/20, direct
image/OCR/video, the complete media corpus 30/30, and boundary cases 4/4 at
eight images and two videos. It is the preferred 5090 computer-use perception
challenger, but remains direct-only and `no-promotion`; GUI action-loop, routed
admission, concurrency, and FP8-KV scale follow-up remain open. See the
[128K qualification](../findings/2026-08-17-qwen38-27b-radixark-nvfp4-rtx5090-128k.md).

The 2026-08-14 matched vLLM split remains retained historical evidence. Its routed FP8
tools 20/20, BF16 media 30/30, and one 32-image request remain historical
capability evidence, not a current admission declaration.

On 2026-08-15, official-FP8 MTP=4 and MTP=5 both passed functional,
near-393K, and repeated deterministic-quality gates. A cross-card swap showed
that the apparent first-run speed gap followed the GPU lane: MTP=5 exceeded
MTP=4 decode by only 0.4-1.3% on the same card and did not improve E2E. MTP=3
remained selected within the Qwen profile. See the
[MTP-depth qualification](../findings/2026-08-15-qwen38-27b-mtp-depth-qualification.md).

Also on 2026-08-15, a digest-pinned SGLang no-speculation A/B qualified
official FP8 and audited Inferact NVFP4 as TP=1/393K text controls on both card
placements. NVFP4 reduced matched 4K TTFT 22.6% and raised decode 20.6%, while
both candidates passed 388,979 actual prompt tokens and bounded deterministic
quality. See the
[SGLang/NVFP4 qualification](../findings/2026-08-15-qwen38-27b-sglang-nvfp4-qualification.md).

A matched MTP=3 follow-up then raised official-FP8 SGLang decode from 48.0 to
111.3 tok/s and Inferact NVFP4 from 57.9 to 98.1. Both retained the complete
functional and repeated deterministic-quality gate and passed a 389K
retrieval probe. The prior multimodal crash was isolated to SGLang's automatic
CUDA-IPC feature transport in this exact runtime; forcing CPU transport let
both checkpoints pass bounded image understanding and OCR with MTP enabled.
The later matched consolidation corpus added two-image ordering and supported
the human promotion of official FP8; Inferact NVFP4 remains `no-promotion`.
The then-promoted official-FP8 service subsequently qualified one video. The
32-image ceiling, concurrency above one, and host-memory pressure remain open.
See the
[MTP/multimodal qualification](../findings/2026-08-15-qwen38-27b-sglang-mtp-multimodal-qualification.md).

</div>
</details>

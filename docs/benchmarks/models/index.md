# Model dossiers

Each dossier synthesizes immutable dated findings; it does not report live
routes, placement, or availability. Start with the [selection guide](../selection.md)
for a workload decision, or use this complete inventory to find the supporting
evidence by measured hardware.

## RTX PRO 6000

| Model / configuration | Measured result | Limitation / decision | Evidence date | Dossier |
| --- | --- | --- | --- | --- |
| DeepSeek V4.1 Flash 1214 (Flare TP2, disk Engram) | [Standard run](https://docker.local-inference-lab.ai/bench/runs/3cNUXRz8Lh_p#performance) · 186.7 tok/s alone, 791.8 total at 16 streams, empty context | `current`, `promoted` · short-budget answer failures, no coding comparison | 2026-12-15 | [DeepSeek V4.1 Flash](deepseek-v41-flash.md) |
| Qwen4-35B-A3B official FP8 (one GPU) | direct functional/context/vision checks; `1,048,448` input plus `128` reserve; C4 `417.54` aggregate tok/s; FP8 and unattested BF16 `107/128` | incomplete `no-promotion` direct benchmark record; natural-output cells `n=4`; BF16 identity/seed missing; no qualification, matched performance, sustained-load, route, or client claim | 2026-12-09 | [Qwen4-35B-A3B](qwen4-35b-a3b.md) |
| DeepSeek V4.1 Flash 1017 FLARE (`TP2`, NVMe Engram) | `keep 128 GB` (`139/139` Phase 1 soak, `200/200` Phase 2 `C=16` `32 GiB` cache, `42.56 GiB` cgroup / `47.36 GiB` min avail); `10/10` preflight; `8/8` needle to `1,035,640` tok (`73.85s` TTFT, `14,024 tok/s` cold prefill); `4×208K` `4/4` (`48.33s`); `328.3 tok/s` `C1` dec p50 (`192.0` prose); `991.6 tok/s` `4K C16` & `607.0 tok/s` `Mixed C16` agg | `rollback` after 1214, promoted on December 5 (`1,048,576` context, `C16`, `6.63M` KV); shared-cache capacity sweeps (`n=8..32`); `4K C1` 4096-cap truncations; no `aider`/`SWE` run in window; rejects `"off"`; `Qwen4-35B-A3B-FLARE` `1P1D` retained as rollback | 2026-12-05 | [DeepSeek V4.1 Flash](deepseek-v41-flash.md) |
| Qwen4-35B-A3B FLARE (`1P1D`) | `119/119` (`4K C1..C16`, `Mixed C4/C8`, `32K–960K`); `C1` `15,056 tok/s` prefill; `Mixed C8` `303.0 tok/s` dec (`3.79 ms` ITL p95); `context` `4/4` & `4/4`; vision `102/102` `P0->D1`; `SWE` `2/4` (`2/5`); post-opt `6G+16G` `524K` `32.412s` & `960K` `69.236s` (`NoWindows=0`) | `rollback` baseline after `2026-12-05` `DeepSeek V4.1 Flash 1017` `TP2` promotion (`current`, `promoted` as of `2026-12-04`); strict `["off","low","high","xhigh"]`; `aider` Go `0/1`; `GKV1` unsupported without core cubin | 2026-12-04 | [Qwen4-35B-A3B](qwen4-35b-a3b.md) |
| Inkling 2 Mini FLARE (`1P1D` & `2x TP1`) | `1P1D`: `4K C16` `1,516.6 tok/s` agg (`32/32`), `Mixed C8` `200.8 tok/s` dec (`5.85 ms` ITL p95, `16/16`), `960K` `C1` `2/2`, `context`/`context-524k` `4/4`, `aider` `2/2`, `41.77 GiB` RSS (`pool_only()`); `2x TP1`: `84.04s` `524K` needle (`1.95x` faster), `SWE` `3/5` | `rollback` baseline after `2026-12-04` `Qwen4-35B-A3B-FLARE` `1P1D` promotion (`current`, `promoted` as of `2026-12-03`); small samples (`n=2..32`); `--max-tokens 4096` | 2026-12-03 | [Inkling 2 Mini](inkling-2-mini.md) |
| GLM-5.3-Flash (`AZ-Focus-EXL3` `TP2`) | `4K C16` `549.4 tok/s` agg (`32/32`), `Mixed C8` `137.6 tok/s` dec (`13.13 ms` ITL p95, `16/16`), `310K` `C1` `2/2`, `context` `4/4` (`262K`), `aider` `1/2`, `SWE` `3/5` (`60%`) | `rollback` baseline after `2026-12-03` `Inkling-2-Mini-FLARE` `1P1D` primary promotion | 2026-12-03 | [GLM-5.3-Flash](glm53-flash.md) |
| ERNIE 5.5 Flash Preview TP2 | ERNIE 46/60 and AZ-Focus 49/60 on a bounded matched text set; one 999,990-token lookup; bounded C8/C16 cells | Fixed-set scores are not a quality ranking; LIL comparison mismatched; `no-promotion` | 2026-11-26 | [ERNIE 5.5 Flash Preview](ernie-55-flash-preview.md) |
| Sage S2.1 Flash EXL3 4-bit candidate | R2 64K/C4 native MTP 8/8, 115.09 aggregate output tok/s; R4 327K/C2 native MTP 8/8, 103.77 vs GLM 91.85; 4/4 single-request retrieval through 259,774 input tokens | challenger, `no-promotion`; GLM C2 has lower visible latency; small natural populations and no simultaneous full-window capacity; serving restored, pre-existing monitoring gap retained | 2026-11-21 | [Sage S2.1 Flash](sage-s21-flash.md) |
| Private-target cache-layout and DFlash2 K3 scouts | 144/144 timed requests per trial; no 10% E2E win against both controls; cache slots +38.60% / −40.63% | retain original; natural-output scout, private identity, no promotion | 2026-11-01 | [Private runtime scouts](private-runtime-scouts.md) |
| Nemotron 3.5 Super VL 120B-A12B NVFP4 TP2 scout | preflight 6/6, vision 18/18, context 2/2; Oracle 48/54; C1 0/4 eligible | exact Oracle and capacity prerequisite fail; no coding qualification, C4, speed, or promotion | 2026-10-16 | [Nemotron 3.5 Super VL](nemotron35-super-vl-120b.md) |
| 2026-10-16 SGLang, Qwen, and Nemotron comparison | terminal SGLang/Qwen SWE failures; bounded Nemotron functional evidence | no candidate meets replacement gates; no performance comparison | 2026-10-16 | [Campaign finding](../../findings/2026-10-16-sglang-qwen-comparison.md) |
| Mistral Medium 3.5 TP2 | bounded protocol and native reliability evidence | r2 resource-policy and r3 campaign reliability rejection; no promotion | 2026-10-15 | [Mistral Medium 3.5](mistral-medium-35.md) |
| DeepSeek V4.1 Flash | Stage 2 compatibility-only, Stage 3 dummy-path, and Stage 4 bounded real-weight diagnostics | full-role r4 failed its first Oracle8 round; no serving, quality, throughput, or promotion claim | 2026-10-15 | [DeepSeek V4.1 Flash](deepseek-v41-flash.md) |
| 2026-10-15 replacement evaluation | completed replacement gates and bounded DeepSeek diagnostics | no eligible challenger; exact GLM retained after restoration | 2026-10-15 | [Campaign finding](../../findings/2026-10-15-replacement-evaluation.md) |
| GLM official-base TR3 EXL3 R11 retained | Fresh baseline SWE 2/5; R19 bounded restoration accepted | TP2/DCP1, 327K/C4, APC/no-spec/vision8; thinking-off gap; no challenger promotion | 2026-10-13 | [GLM-5.3-Flash](glm53-flash.md) |
| MiMo V2.6 Flash RL TP2 no-spec | preflight 25/25 and frozen SWE 4/5 | Agentic profiles 15/18, 17/18, and 17/18 miss the 18/18 gate; no context, multimodal, C4, or speed measurement; `not-qualified` | 2026-10-06 | [MiMo v2.6 Flash](mimo-v26-flash.md) |
| 2026-10-13 closure lanes | GLM baseline 2/5; terminal Ignis 2/5 resolved/three empty; Qwen, DeepSeek, and MiMo retain bounded native outcomes | No challenger clears complete 4/5 plus Django/Pylint; no promotion or cross-lane ranking | 2026-10-13 | [Campaign finding](../../findings/2026-10-13-full-qualification.md) |
| GLM-5.3-Flash TR3 4-bpw Abliterated TP2 | preflight 25/25 and agentic 18/18 | frozen SWE 3/5 below the 4/5 floor; no capacity or speed result; `not-qualified` | 2026-10-06 | [GLM-5.3-Flash](glm53-flash.md) |
| GLM-5.3-Flash CSF/QAD TP2/DCP2 | max functional 25/25; Oracle 18/18; initial SWE 4/5, then fresh-reload A1 2/5 attempts and 2/4 graded | A1 misses the 4/5 floor; B1/B2/A2 stopped. Strict C4 0/4 is performance-ineligible; acceptance gates do not prove full-window, simultaneous-C4, or speed. `rejected`; exact r11 restored and readmitted | 2026-10-05 | [GLM-5.3-Flash](glm53-flash.md) |
| Qwen prospective primary replacement | frozen coding 3/5 | strict C4 0/4 performance-eligible; evaluated profile rejected, `no-promotion` | 2026-10-05 | [Qwen3.8 Flash Next](qwen38-flash-next.md) |
| MiMo v2.6 Flash RL SGLang TP2 | V3 healthy load, then two probes with zero visible content | `compatibility-only` plus bounded negative correctness; no capacity/throughput or text/vision qualification; `no-promotion` | 2026-09-21 | [MiMo v2.6 Flash](mimo-v26-flash.md) |
| GLM-5.3-Flash mixed 3.5-bpw EXL3 | Startup failed from host RAM exhaustion; no inference requests | Rejected unbounded configuration; selected 4-bpw baseline restored; retry requires containment | 2026-09-17 | [GLM-5.3-Flash](glm53-flash.md) |
| GLM-5.3-Flash mixed 3.5-bpw EXL3, R7 loader fix-forward | C1/C4 functional, repeated C4 quality, 216K actual-token needle; one C4 4/4 cell 98.17 tok/s | Strict capacity inconsistent; no overall win or promotion | 2026-09-17 | [GLM-5.3-Flash](glm53-flash.md) |
| GLM-5.3-Flash EXL3 r7 no-spec | 327,680 configured tokens; C4 strict120 120/120; separate long-context 9/9; MMLU-Pro 90/100, agentic 30/30, SWE 4/5 | historical text-only quality lineage; no concurrent full-window soak or fresh-boot proof | 2026-09-14 | [GLM-5.3-Flash](glm53-flash.md) |
| Qwen3.8 Flash Next EXL3 4.05-bpw | MMLU-Pro 91/100, context 9/9, agentic 21/30, SWE 4/5, image/OCR 12/12 | strict120 had zero performance-eligible responses; `no-promotion` | 2026-09-14 | [Qwen3.8 Flash Next](qwen38-flash-next.md) |
| Qwen3.8 Flash Next NVFP4 TP=2 | 253,703 actual prompt tokens plus 8,192 output; text, image, OCR, and video acceptance | historical rollback evidence | 2026-08-26 | [Qwen3.8 Flash Next](qwen38-flash-next.md) |
| DeepSeek V4 Flash 0731 | Retained TP=2 quality, capacity, and client evidence | former Primary; historical | 2026-08-21 | [DeepSeek V4 Flash](deepseek-v4-flash.md) |
| Qwen3.8 27B official FP8 | Declared text-only rollback after the September selection | unexercised after promotion; no fresh restoration proof | 2026-09-14 | [Qwen3.8 27B](qwen38-27b.md) |
| Qwen3.8 27B NVFP4 TP1 / TP2 / DP2 | DP2 1,401.8–1,423.4 aggregate tok/s; TP1 764.3; TP2 587.9 | TP2 strict JSON failures; all `no-promotion` | 2026-09-04 | [Qwen3.8 27B](qwen38-27b.md) |
| Agents-A1 | Historical FP8 Primary-era evidence | historical promotion | 2026-07-29 | [Agents-A1](agents-a1.md) |
| Qwen3.5 122B NVFP4 / MXFP4 | Single-card qualification and TP=2 topology evidence | retained rollback / `no-promotion` | 2026-08-01 | [Qwen3.5 122B](qwen35-122b.md) |
| Laguna S 2.1 and XS | Qualified S and failed XS paths | rollback / rejected | 2026-08-01 | [Laguna S 2.1](laguna-s-2.1.md) |
| GPT-OSS Puzzle 88B | 40/40 c8 capacity, 20/20 tools, and long-context retrieval | dated rollback; unified-diff only 2/3 | 2026-07-18 | [GPT-OSS Puzzle 88B](gpt-oss-puzzle-88b.md) |
| Gemma 4 official / Unsloth variants | Official 12B passed strict quality and 240K retrieval; 31B 62.3 tok/s | 26B timeout and 31B latency outcomes; `no-promotion` / rejected | 2026-07-17 | [Gemma 4](gemma-4.md) |
| Qwen3.6 27B and ThinkingCap | Four-checkpoint comparison and quality control | `no-promotion` | 2026-07-13 | [Qwen3.6 27B](qwen36-27b.md) |
| Nemotron 3 Super 120B | Historical quality/capacity challenger | `no-promotion` | 2026-08-01 | [Nemotron 3 Super](nemotron3-super-120b.md) |
| Nemotron Puzzle 75B MTP | 131K retrieval, 20/20 tools, and 137.0 tok/s MTP decode | `no-promotion`; later planning recheck 0/5 | 2026-07-12 | [Nemotron Puzzle 75B](nemotron-puzzle-75b.md) |
| GPT-OSS 120B | 128K retrieval, 20/20 tools, and 183.2 tok/s historical decode | historical control; `no-promotion` | 2026-07-12 | [GPT-OSS 120B](gpt-oss-120b.md) |
| Mistral Small 4 | 131K context; 57.82 aggregate tok/s at c1 and 67.04 at c5 | low-TTFT control; `no-promotion` | 2026-07-12 | [Mistral Small 4](mistral-small-4.md) |
| MiniMax M2.7 REAP | 64K retrieval, 2/2 intelligence, and 97.2 tok/s | no 131K headroom; `no-promotion` | 2026-07-11 | [MiniMax M2.7 REAP](minimax-m27-reap.md) |
| Ornith 1.0 35B | 131K needle, 20/20 tools, and 29.2 tok/s | incomplete identity; `no-promotion` | 2026-07-10 | [Ornith 1.0 35B](ornith-35b.md) |
| Inkling Small NVFP4 | Low-reasoning qualification lane | `no-promotion`; Responses caveat | 2026-08-01 | [Inkling Small](inkling-small.md) |

## RTX 5090

| Model / configuration | Measured result | Limitation / decision | Evidence date | Dossier |
| --- | --- | --- | --- | --- |
| Muse-Glimmer-1.5-30B Abliterated `UD-Q4_K_XL` + Vision + `DFlash2` (+ co-resident `FLUX.2 Klein 4B FP8`) | `9/9` preflight (`101,922`-tok `long-tools`, `image`, `ocr`), `123/123` coding (`21/21`), `150.93 tok/s` 4K prose (`+80.7%` vs `83.51` no-spec), `0`-error overlap at `26,762 MiB` clean peak (`5,426 MiB` free) and `6.98s`/`7.68s` warm `768`/`1024`; promoted tuning (`mmproj-Q8_0` + `ubatch 1024`) `+4.0%` prefill, `21,129 MiB` solo / `26,146 MiB` live MCP combined (`6.77s` warm `768`) | `current`, `promoted` co-resident secondary; small natural-output speed cells (`n=3..5`), no `capacity-v3` p99 or 2-slot 131K saturation; `UD-Q3_K_XL` retained as challenger | 2026-12-31 | [Muse-Glimmer-1.5-30B](muse-glimmer-1.5-30b.md) |
| Inkling 2 Mini original mixed-precision C1/24K | 44/60 correct and complete-correct at 16,384 maximum output | Inkling C2/8K and separate Swift on-demand recipe refused by memory admission; no matched comparison; `no-promotion` | 2026-11-26 | [Inkling 2 Mini](inkling-2-mini.md) |
| Swift-1.5 Qwen3.8 27B all-NVFP4 / NInfer DFlash2 | `4K C1..C16 nothink` up to `210.5 tok/s` agg (`32/32`), `254K` `C1` `2/2`, `Mixed C2` `8/8`, `context` `4/4` (`250K`), `aider` `2/2`, `SWE` `2/3` graded (`2/5`); prior `2026-09-25` routed `18/18`, SWE `5/5` | `rollback` baseline after `2026-12-31` `Muse-Glimmer-1.5-30B` co-resident promotion (former `current` secondary capped at `max_concurrency = 2` on `2026-12-03` after `Mixed C4`/`C8` KV exhaustion) | 2026-12-03 | [Swift-1.5 Qwen3.8](swift15-qwen38-27b.md) |
| ThinkingCap Qwen3.8 27B AWQ | 128K/C1; vision 18/18, limited quality 30/30, context 60/60, strict capacity 100/100 | former selected secondary; 128K/C1 qualification and rollback preserved; mixed near-limit vision and soak untested | 2026-09-24 | [ThinkingCap Qwen3.8](thinkingcap-qwen38-27b.md) |
| FLUX.2 Klein 4B | 6/8 bounded visual reviews pass | workflow `available=true`, not promoted | 2026-08-28 | [FLUX.2 Klein](flux2-klein.md) |
| Wan2.2 TI2V 5B | Functional/decode and Hermes acceptance | unavailable, `no-promotion` | 2026-09-15 | [Wan2.2](wan22.md) |
| Qwen3.8 27B GGUF / NVFP4 | 50.9 ms warm TTFT target-only and 137.7 tok/s 64K speculative arm | challengers and incumbent retained; `no-promotion` | 2026-09-03 | [Qwen3.8 27B](qwen38-27b.md) |
| Gemma 4 E2B W4A16 | 30K/60K/120K preflight; 96 aggregate tok/s c1 and 204 c2 at 32K | timeout triage 0/3; `no-promotion` | 2026-07-16 | [Gemma 4 E2B](gemma4-e2b.md) |
| Gemma 4 31B W4A16 Fast lane | 30K/45K/60K protocol preflight; 9/8 aggregate tok/s at 30K c1/c2 | 128K start lacked KV headroom; rejected; dossier also covers a separate PRO lane | 2026-07-17 | [Gemma 4 variants](gemma-4.md) |
| Signal 27B Q6_K/MTP3 | Functional; 9/10 thinking-on quality scout | 262K contract not qualified; strict output failures; `no-promotion` | 2026-09-12 | [Qwen3.8 efficient variants](qwen38-efficient-variants.md) |
| Swift 27B Q6_K/MTP3 | Functional; 9/10 thinking-on quality scout | 262K contract not qualified; strict output failures; `no-promotion` | 2026-09-12 | [Qwen3.8 efficient variants](qwen38-efficient-variants.md) |
| Qwopus Flash 27B Q6_K | Functional; 1/10 thinking-on quality scout | format and budget failures; `no-promotion` | 2026-09-12 | [Qwen3.8 efficient variants](qwen38-efficient-variants.md) |
| Minitron 20B Q6_K | Functional; 3/10 thinking-on quality scout | output and bounded-quality failures; `no-promotion` | 2026-09-12 | [Qwen3.8 efficient variants](qwen38-efficient-variants.md) |
| Qwen3.5 35B-A3B GGUF Q4_K_M | 59,053 actual prompt tokens at the configured 64K window; 20/20 tools; 56.3 tok/s short probe | historical fast candidate, no promotion and no immutable revision retained | 2026-07-11 | [Qwen3.5 35B](qwen35-35b.md) |
| Nemotron Nano/Omni 30B | 20/20 tools, session recall, and 64K context on nightly lane | historical topology record | 2026-07-27 | [Nemotron Nano/Omni](nemotron-omni-30b.md) |
| Qwen2.5-Omni 3B | 128K retrieval and 20/20 tools | challenger, `no-promotion` | 2026-07-27 | [Qwen2.5-Omni](qwen25-omni-3b.md) |
| Parakeet TDT 0.6B v3 | Primary-human micro-WER 3.343% | `current` in dated evidence | 2026-07-28 | [Parakeet](parakeet.md) |
| Qwen3-ASR 0.6B | Primary-human micro-WER 3.621% | challenger, `no-promotion` | 2026-07-28 | [Qwen3-ASR](qwen3-asr.md) |
| Nemotron 3.5 ASR | Primary-human micro-WER 6.685% | rejected; 3.343-point WER regression | 2026-07-28 | [Nemotron 3.5 ASR](nemotron35-asr.md) |
| Kokoro | 289.27 ms TTS and RTF 0.1006 | `current` in dated evidence | 2026-07-28 | [Kokoro](kokoro.md) |
| Gemma 4 E4B Fast | 30K retrieval, 20/20 tools, 61 ms warm TTFT, ~97 tok/s | historical Fast control; `no-promotion` | 2026-07-16 | [Gemma 4 E4B](gemma4-e4b.md) |

## Apple Silicon

### 2026-10-06 English voice campaign

| Configuration | Measured result | Limitation / decision | Dossier |
|---|---|---|---|
| Parakeet Metal control | human WER 3.064%; warm C1 p95 81.68 ms | critical entity failure; retained control, not newly qualified | [Parakeet](parakeet.md) |
| Qwen3-ASR 1.7B q8 | human WER 2.786%; C1 p95 314.25 ms | paired interval overlaps zero, critical error; no promotion | [Qwen MLX](qwen3-asr-1.7b-mlx.md) |
| Granite TurboCTC FP16 | human WER 3.343%; C1 p95 40.16 ms | critical/point regression; q8 static stop separate | [Granite](granite-speech-turboctc.md) |
| Kokoro 0.8.2 MPS | warm 60/60; ASR proxy8.118% | no blind naturalness/client qualification | [Kokoro](kokoro.md) |
| Breeze BF16 / q8 stream / q8 buffer |59/60resource abort;60/60;60/60 | no human winner; exact configurations unqualified | [Breeze](breeze-tts2.md) |
| Fish S2 Pro q8 buffered |56/60; four resource-aborted requests | no partial ranking; streaming unsupported | [Fish](fish-s2-pro.md) |
| 4B / stock9B / private 27B off/low / medium | semantic 132/131/138/144/144 of 144 | all strict 8K ineligible, exact failures/private fixture; no promotion | [Voice LLM MLX](voice-llm-mlx.md) |

[Dated finding](../../findings/2026-10-06-m4-max-voice-quality-qualification.md) binds exact model revisions, runtime controls, all populations, failures and reconstruction limits. English Nemotron is a static integration stop, not a measured quality row.

| Model / configuration | Measured result | Limitation / decision | Evidence date | Dossier |
| --- | --- | --- | --- | --- |
| Qwen3.5-9B MLX 4-bit | Functional 6/6; diagnostic quality 9/12 | spoken 33/36, patch 0/3, output 0/10; `no-promotion` | 2026-09-08 | [Voice LLM MLX](voice-llm-mlx.md) |
| Qwen3.8-27B MLX 4-bit | Compatibility preflight 5/6 | tools 1/3; incomplete, `no-promotion` | 2026-09-08 | [Voice LLM MLX](voice-llm-mlx.md) |
| Qwen3.6-35B-A3B MLX 4-bit | Spoken 36/36 and one SDK session | strict JSON failure; incomplete, `no-promotion` | 2026-09-08 | [Voice LLM MLX](voice-llm-mlx.md) |
| Qwen3 4B MLX 4-bit baseline | Spoken suite 36/36 strict | shared-prefix tools 0/3; unchanged baseline, not a promotion | 2026-09-08 | [Voice LLM MLX](voice-llm-mlx.md) |

The result and decision labels are historical evidence labels. Failed loads and
compatibility-only runs remain visible; none of these rows authorizes serving
or routing changes.

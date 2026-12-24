# Findings index

**2026-12-23 · [Flash 1214 BVT v3.1 (2.42 bpw) on patched Flare v0.7.10](2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710.md).** Back-to-back evaluation of `eidonix` BVT3 (`0964e5b4`, `DCP=2`, `C=32`) and `WARMIND` BVT3.1 DUO v3.5 (`23445530`, `DCP=1`, `C=16`) on Flare `v0.7.10` (`94820e10a3`) vs Dec 20 `2.35 bpw` QAD on `v0.7.7`: `eidonix` lifted `C=1` decode +9.0% to +12.3%, `C=8`/`C=16` decode +34.7% to +40.1%, sustained `C=32` at `1,500–1,525 tok/s` through `128K`, and expanded pure-VRAM KV +84.9% (`18.96M` tokens) with `9/9` `32K` quality and native vision/OCR. Promoted `eidonix` on patched Flare `v0.7.10` (`22ca7b2d8b`) with Dec 20 `v0.7.7` QAD retained for rollback; `WARMIND` retained as `challenger`, `no-promotion`. [Evidence index](2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710-evidence/README.md).

**2026-12-20 · [Flash 1214 QAD on patched Flare v0.7.7](2026-12-20-deepseek-v41-flash-1214-qad-flare-v077.md).** Runtime-only upgrade from `0.7.5-lil-dcp` (`8fee68f4`) to `v0.7.7` (`7af4768127` + `cache_gpu_n`/`cache_host_n` patch `ff8441ea`) on unchanged checkpoint `41a528b8`: throughput −1.9% to +3.0% on matched LIL `standard/1` (`11/11`, `0` errors), `9/9` quality at `32K`, `cache_salt` isolation verified, GPU KV pool `10.25M` (−8.0%). Promoted with `0.7.5-lil-dcp` retained for rollback.

**2026-12-17 · [Flash 1214 QAD vs pre-QAD](2026-12-17-deepseek-v41-flash-1214-qad.md).** Paired speed and completion checks, corrected RAM accounting and a 486-request tuning screen. The owner selected QAD and retained balanced scheduling.

[Public LIL comparison](2026-12-17-deepseek-v41-flash-1214-qad.md#public-local-inference-lab-comparison) · [Pre-QAD](https://docker.local-inference-lab.ai/bench/runs/3cNUXRz8Lh_p) · [QAD](https://docker.local-inference-lab.ai/bench/runs/qPg-Mlm-bgnK). Single-stream decode gained 4.6–6.1% across the three contexts. At 16 streams, throughput stayed within 0.8% of pre-QAD.

The [QAD output budget test](2026-12-17-deepseek-v41-flash-1214-qad.md#qad-output-budgets) recorded five truncations at 8K and none at 32K or 64K across five prompts repeated three times per budget.

**2026-12-15 · [DeepSeek V4.1 Flash 1214 vs 1017](2026-12-15-deepseek-v41-flash-1214.md).** We tested RAM and disk Engram, eight and sixteen slots, and the effect of PCIe relaxed ordering on two RTX PRO 6000s. [Local Inference Lab results](https://docker.local-inference-lab.ai/bench/runs/3cNUXRz8Lh_p#performance) include cold prefill and sustained decode through 128K.

**2026-12-10 · Speech adapter training (observational study, no promotion).** A four-answer listening test traces how changing the training targets affected a model’s ability to keep track of each person’s balance. [Experiment and results](../training/speech-projector.md) · [Training archive](../training/index.md).

**2026-12-09 Apple M4 Max voice model bakeoff:** new STT, TTS and voice-answer models against the live controls on the frozen October corpora. Cohere Transcribe 2.0 cut holdout human WER from 3.433% to 2.361% (paired 95% CI excludes zero) at about 2x latency; Nemotron Unified ASR 0.6B reached 2.629% at Parakeet's latency. Phonon-31m returned complete clips in 211 ms p50 versus Kokoro's 1140 ms with similar observed ASR-proxy WER (8.210% vs 8.118%), pending human listening. NVIDIA MagpieTTS 357M was slower to first audio and less faithful than Kokoro (10.793% vs 8.118%). Gemma 4 12B scored 135/144 versus Qwen3-4B's 132/144 at twice the latency. `no-promotion`. [Finding](2026-12-09-m4-max-voice-model-bakeoff.md) · [Evidence](2026-12-09-m4-max-voice-model-bakeoff-evidence/README.md).

**2026-12-09 Qwen4-35B-A3B-FP8 single-GPU direct benchmark record:** one RTX PRO 6000 Blackwell Max-Q direct-endpoint record passed seven functional preflight gates, four synthetic eight-image cases, and a `1,048,448`-input-plus-`128`-reserve context marker check; a `1,048,577`-input request was rejected at the configured `1,048,576` maximum. Warm shared-cache C4 (`n=4`) measured `417.54` aggregate output tok/s; serial C1 was `229.39` decode tok/s p50 (4K shared) and `221.54` tok/s / `694.28 ms` first visible text (8K unique, `n=4`). A 128-item control recorded `107/128` for FP8 and an unattested BF16 arm; its public identity and subset seed are missing, so it is not an auditable comparison. `no-promotion`; sustained-load, restoration, fleet convergence, and qualification are explicitly unclaimed. [Finding](2026-12-09-qwen4-35b-a3b-fp8-single-gpu.md) · [evidence](2026-12-09-qwen4-35b-a3b-fp8-single-gpu-evidence/README.md).

**2026-12-05 DeepSeek V4.1 Flash 1017 FLARE TP2 128 GB validation, 1M qualification, and primary promotion:** `Primary Node` (`2x RTX PRO 6000 Blackwell Max-Q`, `128 GB` RAM) proved `keep 128 GB` with NVMe `O_DIRECT+io_uring` Engram (`139/139` Phase 1 soak at `9.51 GiB` peak cgroup / `78.12 GiB` min avail; `200/200` Phase 2 `C=16` `32 GiB` row cache at `42.56 GiB` peak cgroup / `47.36 GiB` min avail, `+9 GiB` more free RAM than `Qwen4` `1P1D` + Selene), passed `10/10` `eval preflight`, `8/8` unique-prefix needle retrieval through `1,035,640` actual tokens (`73.85s` cold TTFT, `14,024 tok/s` prefill, `99.9%` Engram hit), `4/4` concurrent `4×208K` (`832,840` tokens in `48.33s`), `328.3 tok/s` `C=1` decode p50 (`192.0 tok/s` non-thinking prose), `991.6 tok/s` `4K C16` agg, and `607.0 tok/s` `Mixed C16` agg (shared-cache sweeps); user-authorized promotion to `llm.primary`/`llm.auxiliary`/`vision.*` via zero-restart `route_revision=4` with `Qwen4-35B-A3B-FLARE` `1P1D` retained as rollback, [the 2026-12-05 DeepSeek V4.1 Flash 1017 FLARE TP2 benchmark](2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark.md) and [artifact index](2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/README.md).

**2026-12-05 Anvil Forge Qwen4-35B-A3B v2 LoRA & 3-arm A/B evaluation:** `Primary Node` (`2x RTX PRO 6000 Blackwell`); Rust `datasets run` (`4,203` ToS-clean records across `anvil_docs`, `anvil_state`, `hermes`, `pi`), isolated `r=16` BF16 LoRA at `max_seq_len=4096` (`930` steps, val perplexity `6.9847 -> 5.1500`, `-26.27%`), and non-saturated 8-task `forge eval run` (`1/8 = 12.5%` across `live_serve`, `base_bf16`, and `adapter_bf16`, `0` leakage, `0` A/B rep loops) with verified `1P1D` FLARE restoration (`1.073s` / `1.032s` smoke preflight); `challenger`, `no-promotion`, [the 2026-12-05 Anvil Forge v2 campaign finding](2026-12-05-anvil-forge-qwen4-lora-v2.md) ([artifact index](2026-12-05-anvil-forge-qwen4-lora-v2-evidence/README.md)).

**2026-12-04 Qwen4-35B-A3B FLARE 1P1D benchmark, 1M staging optimization, and primary promotion:** dual RTX PRO 6000 Blackwell Workstation (`GPU0` Prefill + `GPU1` Decode via Selene SHM pool) across `4K C1..C16`, `Mixed C4/C8`, `32K–960K C1` ladder (`119/119`), `context`/`context-524k` (`4/4`), native vision (`102/102` `P0->D1`), `aider` (`Py 1/1`, `Go 0/1`), and 5-task `SWE-bench_Verified` (`2/4` graded, `2/5` overall); Selene `--memory 6G --staging 16G` buddy rebalancing plus `--embedding-table-workers 4` eliminated `NoWindows` (`8->0`) and cut `524K`/`960K` TTFT `2.02x–2.04x` (`32.412s`/`69.236s`); user-authorized promotion to `llm.primary`/`llm.auxiliary`/`vision.*` with `Inkling-2-Mini-FLARE` retained as rollback, [the 2026-12-04 Qwen4-35B-A3B FLARE 1P1D benchmark](2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark.md) and [artifact index](2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark-evidence/README.md).

**2026-12-03 Inkling 2 Mini FLARE 1P1D four-stack benchmark and primary promotion:** dual RTX PRO 6000 Blackwell Workstation (`1P1D` vs `2x TP1` replicas vs `GLM-5.3-Flash-AZ-Focus-EXL3 TP2`) and Secondary Node RTX 5090 (`Swift-1.5 27B` NVFP4) across `4K C1..C16`, `Mixed C2/C4/C8`, `32K–960K` `C1` context ladders, `context`, `aider`, and 5-task `SWE-bench_Verified`; user-authorized promotion of `Inkling-2-Mini-FLARE` `1P1D` (`1,048,576` context, `C16`, `41.77 GiB` post-`pool_only()` RSS) on `llm.primary` and `C2` cap on `llm.secondary`, [the 2026-12-03 Inkling 2 Mini FLARE 1P1D four-stack benchmark](2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark.md) and [artifact index](2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark-evidence/README.md).

**2026-11-30 GLM-5.3 Flare versus AZ-Focus:** the retained matched 60-question
set tied 50/60, while Flare trailed the five-issue SWE scout (2/5 versus 4/5)
and Flare scored 2/3 on the raw agentic check (AZ reported 3/3 is undated and lacks its native artifact). Fresh cold requests were 3/3 per arm
but took 5.64 s versus 3.39 s. Flare cache reuse limits most multi-request
cells; zero-reuse one-wave 32K/C4 nearest-rank p50 values were 11.84 s versus 13.33 s.
`no-promotion`; this is not full qualification or broad production readiness.
[Finding](2026-11-30-glm53-flare-az-focus.md) · [Evidence](2026-11-30-glm53-flare-az-focus-evidence/README.md).

**2026-11-26 ERNIE and Inkling bounded evaluation:** [ERNIE](2026-11-26-ernie-inkling-runtime-evaluation.md)
completed one correct 999,990-token retrieval, but AZ-Focus led the matched
text set 49/60 to 46/60 and remains the primary decision. Inkling completed
44/60 correct and complete-correct requests on one RTX 5090; fresh Swift
controls were refused by host-memory admission, so no single-GPU cutover or
comparison followed. Both retained baselines were restored; `no-promotion`.
[Evidence index](2026-11-26-ernie-inkling-runtime-evaluation-evidence/README.md).

**2026-11-21 GLM derivative survey:** a [final matched 327K local 60-case comparison](2026-11-21-glm-derivative-survey.md) gave Mia and AZ327-Focus the same literal-parser score (49/60 each), while AZ327-Focus used 55.8% less summed sequential C1 request time (215.195 s versus 487.233 s). All 60 responses were independently reexecuted. The separate matched 327K/C4 summary has near-tied median end-to-end latency and lower AZ aggregate output, so no broad concurrent-speed claim follows. AZ327 image cases passed 12/12 using Mia's exact template; the distinct AZ64 native-template profile remains 0/12. A separate one-card Qwen receipt received 8/8 responses but ended 0/8 performance-eligible on its opening canary. `no-promotion`. [Evidence index](2026-11-21-glm-derivative-survey-evidence/README.md).

The paired official-image SWE-Bench Verified scout resolved 4/5 for AZ327 and 3/5 for Mia under matched controls. It is neither the publisher subset nor a full-suite score. [Per-case evidence](2026-11-21-glm-derivative-survey-evidence/raw/paired-swe-five.json).

**2026-11-21 Sage S2.1 Flash TensorFold qualification:** [four bounded profiles](2026-11-21-sage-s21-flash-qualification.md) establish 64K/C4 native MTP as the best concurrent Sage lane (8/8, 115.09 aggregate output tok/s) and 327K/C2 native MTP as the best long-context lane (8/8 plus 4/4 single-request retrievals through 259,774 tokens). Startup/preflight, agentic/context, and image evidence are retained; strict C1 failed 20/20 per arm. The matched two-stream and long-context GLM controls completed after restoration. Authenticated inference passed. The pre-existing monitoring gap remains. `challenger`, `no-promotion`.

**2026-11-16 media capacity:** [parallel image workers](2026-11-16-media-parallel.md)
passed three paired image cases and two real MCP clients with the original
memory/runtime guards. Video remains exclusive. Exact model identities/native
artifacts remain private; the public projection supports no speed or quality ranking.

**2026-11-13 Mia TensorFold runtime:** [functional validation](2026-11-13-tensorfold-mia-runtime-functional.md) reproduces and fixes a truncated-tool Messages HTTP500, validates128-entry prompt scoring, and preserves tools/image/C4/cache behavior. No speed claim; fleet rollout closure remains separate.

**2026-11-09 numeric-control rollout follow-up:**
[merged local CLI/router control](2026-11-09-tensorfold-reasoning-budget.md#source-and-rollout-follow-up-2026-11-09)
has source-backed boundary evidence, with a separate one-task check retaining
Max/8192 at 1/2 jobs and Low/unset at 1/1. The second Max job failed twice at
the total response cap; 8192 is not a reliable fix/default. A newer sharded-KV
baseline prevents causal comparison with the preserved historical matrix.
Remote-controller admission remains deferred.
[Evidence](2026-11-09-tensorfold-thinking-budget-rollout-evidence/README.md).

**2026-11-09 TensorFold reasoning investigation:**
[bounded Max/Low Go controls](2026-11-09-tensorfold-reasoning-budget.md)
separate prompt effort from a hard thinking-token allocation under the same
16K response cap. The two reviewed Low repetitions passed their first
contained tests. The source-control proposal remains separate from deployed
behavior; this supplies no broad Go score, performance ranking or promotion.

**2026-11-08 TensorFold Go validation:** the pinned GLM EXL3 configuration
passed one of two bounded profile checks on the same Go task: first-attempt
success at 32K, two length-finished failures at 16K. This is targeted quality
evidence, not a broad Go score, causal cap benefit or performance comparison.
[Finding](2026-11-08-tensorfold-go-validation.md) ·
[Evidence index](2026-11-08-tensorfold-go-validation-evidence/README.md).

**2026-11-03 RTX5090 candidate campaign:** three families reached123/123 on selected
coding configurations; private reference114/123. Different capabilities, seven task
types repeated three times, no equivalent replacement or promotion.
[Campaign finding](2026-11-03-rtx5090-campaign.md) ·
[Ignis use and improvements](2026-11-03-ignis-improvements.md) ·
[Sanitized evidence](2026-11-03-rtx5090-campaign-evidence/README.md).

**2026-11-02 Swift FP8+DFlash2 routed follow-up:** a no-change single-profile
check passed the routed chat family except for a Responses authorization block.
One retrieval probe returned the needle at 108,178 actual prompt tokens in
30.337 seconds; all six 64K/C1 rows were canary-ineligible, the 224K nominal
request was rejected before upstream, and the remaining capacity cells were
skipped. No capacity, speculative-speed, quality-ranking, or promotion claim.
[Finding](2026-11-02-swift-fp8-dflash2-live-followup.md).

**2026-11-02 Swift FP8+DFlash2 challenger:** bounded native capacity, context,
agentic, image and stability evidence is retained, but the frozen strict
128-word/canary gate passed 0 of 6. The challenger is `no-promotion`; the
pretrial service was restored with tighter RAM containment. [Finding](2026-11-02-swift-fp8-dflash2.md).

**2026-11-01 Swift TP1 GPU0 qualification and qualification accepted:** retained
functional, context, image, agentic, SWE (4/5 resolved), stability, capacity
(72/72) and resource-window checks supported qualification acceptance. Fresh C2 is the user-preference throughput setting with
a 32K decode soft miss; C1 remains latency-first. Strict formatting 4/4 failure
and R5 rejection are retained. Deployment and client assignments are private. [Finding](2026-11-01-swift-tp1-gpu0.md).

**2026-11-01 cache-layout and DFlash scouts:**
[bounded local results](2026-11-01-runtime-scouts.md) retain 144/144 timed
requests per experiment on the dual RTX PRO 6000 pair, no 10% E2E improvement
against both controls, and +38.60% / −40.63% reported cache-slot changes.
The original private-target configuration was restored after both trials;
retain it, `no-promotion`. Natural output, absent canaries and withheld identity
limit qualification and public reproduction. [Evidence index](2026-11-01-runtime-scouts-evidence/README.md).

**2026-10-26 Qwen3.8 Flash Next three-recipe scout — final, no-promotion:** [finding](2026-10-26-flash-next-engine-qualification.md) records bounded agentic (6/6 each) and context (9/9 each; max observed prompt 114,588) outcomes for distinct Ignis, vLLM, and Flare recipes, plus mixed Aider and official SWE grades. A shared-router whitespace defect makes historical coding attribution uncertain; original HTTP bodies were not retained. vLLM and Flare C1 each ended 0/8 eligible. Exact prior route/output-cap config and GLM incumbent readmission passed local direct/routed checks and one Pi real read-tool turn; router runtime uses reviewed PR #704 overlay, not the original image. No speed ranking or promotion. [Evidence index](2026-10-26-flash-next-engine-qualification-evidence/README.md).

**2026-10-26 Ignis 0.8 mandatory-tool qualification:** the [one-card functional finding](2026-10-26-ignis-080-preflight.md) preserves the original `tool_choice: "auto"` miss at 3/4, then records a separately frozen same-runtime follow-up. `tool_choice: "required"` with normal thinking passed 3/3 mechanism cells, the selected 5/5-check and 9/9-observation preflight, and a 4/4 seed-18 repeat. All 16 phase-two requests have terminal engine events; literal HTTP 200 was retained for 12 captured tool requests. Exact operational restoration passed after both phases. This qualifies the request-level mandatory-tool path only—not automatic-choice reliability, a global agent default, coding/SWE, capacity, performance, or promotion. [Summary](2026-10-26-ignis-080-preflight-evidence/summary.json) · [Evidence index](2026-10-26-ignis-080-preflight-evidence/README.md).

**2026-10-26 GLM reasoning-close GPU marker trace:** the [bounded actual-GPU diagnostic](2026-10-26-marker-gpu-trace.md) passed its preweight marker selftest and 272-row sampling gate. One C1 response returned the exact answer with one close at index 64; both TP ranks observed its budget store, but the frozen analyzer remained `unknown` because the worker trace had one token after the 75-token API response. No second close reproduced, so the target provenance question was not exercised. Exact operational restoration passed; strict JSON failed before and after, with no established regression. No promotion; Ignis held. [Summary](2026-10-26-marker-gpu-trace-evidence/summary.json) · [Evidence index](2026-10-26-marker-gpu-trace-evidence/README.md).

**2026-10-25 sampling upstream-tolerance trial:** [Bounded kernel and model evidence](2026-10-25-sampling-upstream-tolerance.md). The prospective upstream count gate passed all eight forced cases and 272 ordinary rows. One model request avoided the earlier token-0 loop but emitted closing markers at positions 64 and 126 and failed strict output. Exact operational restoration passed; matched JSON smokes failed before and after, with no established regression. No promotion; Ignis held. [Summary](2026-10-25-sampling-upstream-tolerance-evidence/summary.json) · [Evidence index](2026-10-25-sampling-upstream-tolerance-evidence/README.md).

**2026-10-25 sampling-reference diagnostic:** the [independent numerical-reference run](2026-10-25-sampling-reference.md) passed all eight forced-logit cases but failed its stricter ordinary-row gate: stock and patch were identical on 271/272 rows, while the patch retained one extra boundary token on the remaining row. The candidate stopped before weights or inference. Exact operational restoration passed; the restored incumbent failed its single strict JSON smoke, leaving functional restoration acceptance incomplete. Functional diagnostic, no promotion, Ignis held. [Summary](2026-10-25-sampling-reference-evidence/summary.json) · [Evidence index](2026-10-25-sampling-reference-evidence/README.md).

**2026-10-25 sampling-fix trial:** the [pinned kernel patch](2026-10-25-sampling-fix.md) stopped at an ordinary-logit parity failure before candidate weights or inference. Completed forced-token cases remain useful partial evidence; the model boundary fix is unproven. Functional diagnostic, no promotion, Ignis held. [Summary](2026-10-25-sampling-fix-evidence/summary.json) · [Evidence index](2026-10-25-sampling-fix-evidence/README.md).

**2026-10-25 isolated reasoning-boundary diagnostic:** one C1 request on the dual RTX PRO 6000 Blackwell Max-Q incumbent failed the numeric budget transition. See the [measured outcome and limitations](2026-10-25-glm-diagnostics.md#isolated-reasoning-boundary-follow-up). Functional diagnostic; `no-promotion`, Ignis held, runtime unchanged.

**2026-10-25 GLM Go/Rust diagnostics:** the [dated finding](2026-10-25-glm-diagnostics.md) records six completed measurements with one passing and five failing task grades, two unstarted supported cells and four blocked reasoning controls. Raw grades remain distinct from job lifecycle and measurement eligibility. The mixed Rust result establishes no causal benefit from the larger cap; three additional request starts have unknown response and usage. Diagnostic only; no Ignis run or promotion. [Authoritative summary](2026-10-25-glm-diagnostics-evidence/summary.json) · [Evidence index](2026-10-25-glm-diagnostics-evidence/README.md).

**2026-10-25 R12/R13 successor:** [Closed baseline and candidate refusal](2026-10-24-evaluation-platform-ignis.md#2026-10-25-successor-r12-baseline-and-r13-admission-refusal) retains 44 complete incumbent measurements (38 passing and six failing grades), four cancelled unknowns and no candidate measurements. R13 separately refused candidate admission before creation; all 48 jobs remained unsubmitted. Exact incumbent restoration and explicit minimal-thinking Pi acceptance passed; historical thinking-off failure remains open. No comparison or promotion. [Summary](2026-10-25-evaluation-platform-r12-r13-evidence/summary.json) · [Evidence index](2026-10-25-evaluation-platform-r12-r13-evidence/README.md) · [Manifest](2026-10-25-evaluation-platform-r12-r13-evidence/artifact-manifest.json).

**Historical R5–R10 closeout, 2026-10-24–25:** [diagnostic closeout](2026-10-24-evaluation-platform-ignis.md) retains partial GLM incumbent results, failed earlier attempts and an accepted mixed-C4 closure canary. Ignis 0.8 reached no generation: R9 was refused before creation and R10 was blocked by a served-identity integration defect after startup. The exact incumbent service is restored, but strict Pi acceptance and the candidate campaign remain incomplete. No paired comparison or promotion.

**2026-10-21–23 Flare engine investigation series:** [initial scout](2026-10-21-flare-glm53-trial.md), [optimization](2026-10-21-flare-glm53-optimization.md), [inference diagnostics](2026-10-21-flare-inference-diagnostics.md), [cache diagnostics](2026-10-22-flare-cache-diagnostics.md), [cache allocation](2026-10-22-flare-cache-fix.md), [state diagnostics](2026-10-23-flare-state-diagnostics.md), and [upstream refresh](2026-10-23-flare-upstream-refresh.md) retain closed diagnostic evidence and restoration. The incumbent remains selected; no promotion or upstream submission follows.

**2026-10-19 Ignis 0.7.2:** [focused qualification](2026-10-19-ignis-072.md) passed bounded serving checks but failed coding qualification: one graded unresolved patch and four empty ungraded submissions. Incumbent restoration passed; no promotion.

**2026-10-17 GLM NVIDIA FP4 primary promotion follow-up:** the
[decision and evidence](2026-10-17-glm53-nvidia-fp4-promotion.md) record the
operator's selected primary, the exact FP4 recipe, and its EXL3 r11 rollback.
The record links the full 17-family serving comparison, derives KV occupancy
at C4, and preserves fresh direct/routed/capacity, five Pi combinations, two
primary Hermes CLI profiles, Companion Node/Mac OpenClaw, and WebUI acceptance.
The original 13-target workflow is cancelled and verified quiescent; corrected
native profiles passed staging. Full workflow/session acceptance and the
declared secondary dependency remain pending, with historical failures retained.

**2026-10-17 GLM serving-performance comparison:** the [canonical finding](2026-10-17-glm53-serving-performance.md) retains 12 matched NVIDIA FP4 candidate/EXL3 r11-control pairs: 24 accepted cells, 84 requests per arm, four actual-input strata, C1/C2/C4, and complete required plus supplemental measurement coverage. The original 42-cell matrix is `closed_partial` after one visible-output-overrun failure and 17 stop-rule-blocked cells. The candidate was not qualified or promoted when that comparison closed; SWE, endurance, no-speculation, and MTP-off comparisons remain unmeasured. Exact r11 restoration passed direct and routed smokes, router readmission, and protected-state checks. The [earlier quality/context finding](2026-10-17-glm53-nvidia-fp4-ab.md) remains separate evidence, including its 316266-token successful context result and its timing-unmeasured scope.

**2026-10-16 SGLang, Qwen, and Nemotron comparison:** [closed campaign finding](2026-10-16-sglang-qwen-comparison.md) records original GLM baseline C1 0/4 performance-eligible, terminal SGLang SWE 0/5 resolved (2/5 graded), Qwen SWE 2/5 resolved (4/5 graded), and Nemotron preflight 6/6, vision 18/18, context 2/2, Oracle 48/54, C1 0/4 performance-eligible, and terminal SWE 2/5 resolved (4/5 graded). No candidate met the frozen replacement gates; final restoration evidence is retained separately. No promotion, throughput ranking, or graph is published.

**2026-10-16 GLM v0.9.1 trial:** [closed finding](2026-10-16-glm-v091-trial.md) records R2's 6/6 native preflight, 54/54 Oracle, 18/18 vision, bounded context, and sampled reserve pass, followed by a 3/5 SWE coding-gate failure. The fresh restored-original control also completed the matched SWE suite 3/5, with the same resolved cases but distinct retained grader details. Both are below the four-case gate. Exact restoration, zero OOM, candidate removal, and primary router readmission are verified. No promotion, performance, causal, or model-family claim is published.

**2026-10-15 replacement evaluation:** [campaign finding](2026-10-15-replacement-evaluation.md) closes the gate evaluation with no eligible challenger. DeepSeek V4.1 Stage 2, r12 dummy-path, and Stage 4 evidence remain bounded; full-role r2/r3 failed their exact resource gates and r4 failed its first required Oracle8 round after passing the resource gate. Exact GLM was restored; no promotion or permanent route change followed.

**2026-10-13 full qualification:** [campaign report](2026-10-13-full-qualification.md) closes the public evidence transaction for GLM, Qwen, DeepSeek, MiMo, and Ignis lanes. The GLM fixed-five baseline completed at 2/5; terminal Ignis was 2/5 resolved with three empty cases; no challenger met the complete 4/5 plus Django/Pylint floor. Capacity cells retain actual prompt means from 25,280.5 to 216,194.67 under separate C1/C4 conditions. The exact official-base GLM lineage is the restoration choice; no promotion or route change follows.

**2026-10-06 MiMo and uncensored GLM qualification:** [MiMo and uncensored GLM quality scout](2026-10-06-mimo-qualification.md) retained two TP2 candidates on dual RTX PRO 6000 Blackwell Max-Q cards. MiMo reached 4/5 frozen SWE but missed the 18/18 agentic gate in every native policy; the abliterated GLM passed agentic 18/18 but reached 3/5 SWE. Neither candidate qualified or was promoted. Exact r11 restoration is verified with direct 25/25, routed 7/7, unchanged protected configuration hashes, router readmission, zero cgroup OOM counters, and no shared-memory offload mapping. No speed, full-context, C4-capacity, multimodal, or endurance claim follows.

**2026-10-05 Xeon model qualification:** [Qwen and GLM CSF/QAD campaign evidence](2026-10-05-xeon-model-qualification.md) rejects Qwen at 3/5 and GLM after fresh-reload A1 resolved 2/5 attempts and 2/4 graded, below the 4/5 floor. GLM's earlier 4/5 scout plus functional, Oracle, vision, and bounded-context acceptance remain retained; B1/B2/A2 did not run, so no comparison or speed claim exists. Exact r11 restoration passed direct 25/25, routed 7/7, and a fresh Pi read-tool turn, with routes and manifests unchanged. No promotion or route change follows.

**2026-10-05 host-cache promotion:** [Swift15 on RTX 5090](2026-10-05-swift-96gb-baseline.md) passed repeated preflight, 18/18 agentic cases, 36/36 context cases, 12/12 image attempts and 4/5 official SWE tasks. Strict capacity failed 0/12; a separate variable-output service workload passed 48/48 across four cells. A distinct immutable-image SWE replay also resolved 4/5. Initial Flash Next passed protocol/image checks but failed its 12-request practical latency gate; instrumented three-request diagnostics, including fixed-4096, did not establish useful service improvement. Flash was rejected for promotion; larger-context/C4/finalist quality gates were not run. Swift's same-image 8 GiB/eight-slot cache pilot passed with more retained tokens and lower matched-revisit latency; fresh regression and explicitly cache-aware continuation gates passed; final client acceptance passed and the Swift cache bundle is promoted.

**2026-09-26 Swift TP2 campaign:** [Swift TP2 evidence](2026-09-26-swift-tp2-jev.md) retained bounded functional observations but failed the SWE coding gate at 2/5 against a 4/5 floor. It was not qualified or promoted; the exact GLM incumbent was restored on the current host with direct and routed tools 5/5 preflights.

**2026-09-26 single-GPU qualification:** [Swift and Qwen3.8 candidates](2026-09-26-single-gpu-qualification.md) did not clear the frozen 4/5 coding floor. Exact GLM r11 was restored and readmitted; no candidate was promoted. The ThinkingCap coding capture is explicitly partial after managed cancellation.

**2026-09-25 Swift-1.5 RTX 5090:** [2026-09-25 Swift-1.5 RTX 5090 secondary promotion and post-promotion benchmark](2026-09-25-swift15-ninfer-5090-promotion.md) — pinned NInfer DFlash2, 262K route, client acceptance, and 128K/C4 queue-timeout boundary.

**2026-09-23 DCP1 qualification:** [GLM DCP1 r11 evidence](2026-09-23-glm-dcp1-qualification.md)
records selected and deployed r11 after direct/routed preflight and native-client
acceptance. Independent reviews, dashboard imports, successful Pages publication,
and HTTP/browser readback are retained. DCP1 has a 41.73% smaller KV pool than
retained DCP2, so it is a bounded mitigation rather than a speed or root-cause
claim.

**2026-09-23 runtime investigation:** the DCP2 EXL3 configuration reproduced
an illegal-memory-access/Xid31 crash during 175K decode plus a fresh 32K
prefill, while its serial control passed. A single-setting DCP1 trial passed
three matched overlaps, with a smaller reported KV pool. It remains an
experimental mitigation; the exact baseline was restored. First-fault
attribution and broader qualification remain open. See the
[dated finding](2026-09-23-glm-runtime-stability.md).

**Eight-image follow-up, 2026-09-18:** [GLM EXL3 r9](2026-09-18-glm53-vision.md#eight-image-follow-up) passed four eight-image comparison requests, one eight-image high-resolution request. Limit now eight/request; no concurrent eight-image soak.


**2026-09-18:** [GLM EXL3 vision enablement](2026-09-18-glm53-vision.md) — 10/10 image attempts, routed acceptance and a matching Pi output transcript; 260K retrieval passed on retry; initial refusal retained.

**2026-09-19:** [GLM-5.3-Flash r10 APC promotion follow-up](2026-09-19-glm53-apc-promotion.md) — explicit human approval and fresh acceptance followed the retained [campaign](2026-09-19-glm53-apc.md). Shared-prefix visible TTFT improved 67.84%; fresh-prefix request throughput fell 2.39%, within the frozen 5% gate. Exact r9 remains the documented rollback.


Dated evidence snapshots — benchmarks, live validations, and lab notebooks — that ground the
decisions recorded in `docs/adr/` and the PRD task history. Each file is a **point-in-time
record**, accurate as of its date and not maintained afterwards; treat the ADRs and the main
docs as the current source of truth. `.json` files are the machine-readable raw evidence
backing a companion `.md` narrative. For current conclusions, enter through the
[benchmark portal](../benchmarks/index.md), choose
[RTX PRO 6000](../benchmarks/hardware/rtx-pro-6000.md) or
[RTX 5090](../benchmarks/hardware/rtx-5090.md), then use the
[model dossiers](../benchmarks/models/index.md) or
[run catalog](../benchmarks/runs.md). This page remains the complete
chronological evidence index. Newest first.

## 2026-11-21 — GLM derivative matched 327K comparison

[Finding](2026-11-21-glm-derivative-survey.md) · [evidence index](2026-11-21-glm-derivative-survey-evidence/README.md) · [AZ327 C4 raw](2026-11-21-glm-derivative-survey-evidence/raw/az327-natural-c4.json) · [Mia C4 raw](2026-11-21-glm-derivative-survey-evidence/raw/mia-natural-c4.json).

Mia and final AZ327-Focus tied at 49/60 under the literal publisher parser;
AZ327-Focus had independently reexecuted summed sequential C1 request time of
215.195 s versus 487.233 s. This does not establish a concurrent-speed or
quality lead: the matched C4 natural-output population has near-tied median
E2E latency and lower AZ aggregate output. AZ327 passed bounded ~128K retrieval,
20/20 tools, and 12/12 image cases using Mia's exact template; distinct AZ64
native-template image attempts remain 0/12. `no-promotion`.

## 2026-10-06 — Apple M4 Max English voice qualification

[Full finding](2026-10-06-m4-max-voice-quality-qualification.md) · [evidence index](2026-10-06-m4-max-voice-quality-qualification-evidence/README.md) · [result card](2026-10-06-m4-max-voice-quality-qualification.md#outcome-and-decision).

Multiple STT/TTS and local LLM profiles were tested for English personal, noncommercial use. No candidate passes all frozen gates; existing controls remain, without new qualification. Critical STT cases, TTS resource failures and missing human/client gates, exact LLM failures and0/3 eligible strict 8K cells are retained. Low/medium semantic 144/144 does not override their historical/capacity failures; private LMcache0 is unshipped. Bounded restoration passed; full macOS product gate did not. No promotion, release, deployment or external publication is implied.

## Policy

Latest runtime decision: [NVIDIA FP4 primary promotion](2026-10-17-glm53-nvidia-fp4-promotion.md) — operator-selected tested configuration with EXL3 r11 retained rollback. The dated APC, DCP1 and earlier restoration decisions below remain historical evidence.

Historical 2026-09-11 bounded run: [GLM output-budget diagnosis](2026-09-11-glm53-output-budget.md), 2026-09-11 — retain 4K; 16 valid tasks, eight invalid coding runs.

Latest media bringup: [managed Anvil Media bringup](2026-09-15-media-bringup.md), 2026-09-15 — fixed image smoke and Wan v1/v2 functional diagnostics; Wan remains unavailable pending quality.

These findings remain public as durable evidence under
[ADR-0027](../adr/0027-public-findings-are-durable-evidence.md). A later benchmark or ADR can
supersede a recommendation, but it does not erase the historical observation or move its
load-bearing evidence into a private repository.

**Address redaction (2026-07-29):** private tailnet addresses in published findings and raw
evidence files were replaced with the generic placeholder `100.64.0.10`. This is a
publication-safety edit only — one host, one placeholder, applied uniformly — and changes no
measurement, configuration, or conclusion.

- Add and index a sanitized dated narrative with the exact revision/configuration, topology,
  method, evidence type, result, failures, and caveats.
- For local functional, capacity, or quality results, add the result card and companion
  publication summary defined by the [finding format](../benchmarks/finding-format.md).
  Platform copy remains derivative; it never replaces the finding, raw evidence, or promotion
  gate.
- Keep only the bounded raw JSON/CSV/text needed to audit the claim. Each new raw file must be at
  most 1 MiB, and all checked-in raw evidence from one experiment, qualification, promotion, or
  evidence packet must total at most 5 MiB. Splitting paths or narratives does not reset the limit.
  Exceptions must identify the files/total bytes, justify why bounded or external evidence is
  insufficient, and name the approving reviewer.
- Absent an approved exception, put larger, binary, or high-volume evidence at an anonymously
  downloadable, immutable, non-expiring versioned/content-addressed HTTPS URL retained at least as
  long as the citation.
  Record its retention owner/term, byte size, SHA-256 digest, and provenance. Expiring CI artifacts,
  private buckets, and mutable `latest` URLs do not qualify.
- Sanitize both checked-in and externally stored evidence before publication. Never include secrets,
  credentials, private prompts, personal data, machine-local tokens, or unrelated logs in either
  location.
- Retain evidence while any public doc, ADR, benchmark table, or release note depends on it; there
  is no age-based pruning. Publish a linked erratum or superseding finding instead of silently
  overwriting a merged measurement. Corrections use a new artifact path; sensitive/legal removals
  leave a public tombstone with nonsensitive provenance when safe and lawful.
- Private notes may preserve planning history, but private-only citations cannot ground a public
  claim. Restate the claim and its auditable support publicly.

Only existing artifacts' size and format are grandfathered; sanitization, correction, and public
citation requirements still apply. Any future size cleanup is a separate reviewed migration that
must preserve public access, provenance, and content hashes.
The legacy corpus is not retroactively certified: [issue #175](https://github.com/fakoli/anvil-serving/issues/175)
published or gap-recorded the private-only grounding it identified, while the broader machine-local
path and public-artifact audit remains tracked by
[issue #290](https://github.com/fakoli/anvil-serving/issues/290).

| Date | File | Subject |
|------|------|---------|
| 2026-10-26 | [Ignis 0.8 mandatory-tool qualification](2026-10-26-ignis-080-preflight.md) | Original `auto` tools batch 3/4 retained; same-runtime `required`/default-thinking follow-up passed 3/3 mechanism cells, 5/5 checks with 9/9 observations, and a 4/4 different-seed repeat. Exact operational restoration passed after both phases. Request-policy functional evidence only; no coding, capacity, performance, client, or promotion claim. [Evidence index](2026-10-26-ignis-080-preflight-evidence/README.md) |
| 2026-10-26 | [GLM reasoning-close GPU marker trace](2026-10-26-marker-gpu-trace.md) | One exact-answer C1 response had one close at index 64 with matching budget-store observations on both TP ranks, but 76 trace tokens versus 75 API tokens kept the frozen analyzer `unknown`; no second close reproduced. Operational restoration passed; functional JSON acceptance incomplete. No promotion. [Evidence index](2026-10-26-marker-gpu-trace-evidence/README.md) |
| 2026-10-25 | [Sampling upstream-tolerance trial](2026-10-25-sampling-upstream-tolerance.md) | The prospective upstream count gate passed all eight forced cases and 272 ordinary rows. One model request avoided the earlier token-0 loop but emitted closing markers at positions 64 and 126 and failed strict output. Exact operational restoration passed; matched JSON smokes failed before and after, with no established regression. No promotion; Ignis held. [Evidence index](2026-10-25-sampling-upstream-tolerance-evidence/README.md) |
| 2026-10-25 | [Sampling-reference diagnostic](2026-10-25-sampling-reference.md) | Independent binary64 reference: 8/8 forced cases passed; one patched ordinary row over-retained one token and failed the strict local gate. Zero candidate requests. Operational restoration passed; strict JSON smoke failed, so functional acceptance remains incomplete. No end-to-end claim or promotion. [Evidence index](2026-10-25-sampling-reference-evidence/README.md) |
| 2026-10-25 | [Pinned sampling-fix trial](2026-10-25-sampling-fix.md) | Partial forced-logit success; ordinary exact-parity failure stopped before model weights/inference. No promotion or proven end-to-end fix. [Evidence index](2026-10-25-sampling-fix-evidence/README.md) |
| 2026-10-25 | [GLM Go/Rust 16K/32K diagnostics](2026-10-25-glm-diagnostics.md) | Six completed measurements: one passing/five failing grades; two unstarted and four blocked cells. Aider completion-cap diagnostic only; no Ignis run or promotion. [Evidence index](2026-10-25-glm-diagnostics-evidence/README.md) |
| 2026-10-25 | [R12/R13 successor](2026-10-24-evaluation-platform-ignis.md#2026-10-25-successor-r12-baseline-and-r13-admission-refusal) | R12 incumbent: 44 complete measurements, 38 pass / six fail, four cancelled unknowns; separate R13 pre-create host-reserve refusal; exact restoration and minimal-thinking Pi acceptance, thinking-off failure open; no comparison or promotion |
| 2026-10-24 | [Evaluation platform and Ignis 0.8 diagnostic pilot](2026-10-24-evaluation-platform-ignis.md) | R8: 42 complete incumbent grades, 32 pass/10 fail, censored remainder; R9/R10 each retain 48 planned candidate rows and zero generation; service restored, strict Pi acceptance failed; pilot incomplete, no promotion |
| 2026-10-16 | [QUASAR versus Swift15 coding/tools campaign](2026-10-16-quasar-swift15-coding-tools.md) | Matched 32K/C4 functional comparison: QUASAR tools 16/18 versus Swift15 18/18; coding is representation-sensitive (Q 119/123 list, 123/123 tuple; Swift 120/123); original Swift15 restored, `no-promotion` |
| 2026-10-06 | [MiMo and uncensored GLM qualification scout](2026-10-06-mimo-qualification.md) | MiMo passed preflight 25/25 and SWE 4/5 but missed every 18/18 agentic profile; the abliterated GLM passed preflight 25/25 and agentic 18/18 but SWE 3/5, below the frozen floor. Neither is qualified or promoted; exact r11 restoration is verified (direct 25/25, routed 7/7, unchanged protected configuration hashes, and router readmission). |
| 2026-10-13 | [Full qualification campaign](2026-10-13-full-qualification.md) | Public-safe closure across GLM, Qwen, DeepSeek, MiMo, and Ignis lanes: baseline 2/5; terminal Ignis 2/5 resolved, 2/5 graded, three empty; no challenger clears the complete 4/5 and Django/Pylint floor. 100 source priors and native artifacts retained; no promotion. |
| 2026-10-05 | [Xeon model qualification](2026-10-05-xeon-model-qualification.md) | Qwen rejected at frozen-primary 3/5; GLM max functional 25/25, Oracle 18/18, initial SWE 4/5, then fresh-reload A1 2/5 attempts and 2/4 graded, below the 4/5 floor. Strict C4 is 0/4 performance-eligible; B1/B2/A2 did not run. Candidate rejected; exact r11 restored with direct 25/25, routed 7/7, and fresh Pi read-tool acceptance. |
| 2026-09-25 | [Swift-1.5 NInfer post-profile trial](2026-09-25-swift15-ninfer-5090-exact-recipe-feasibility.md) | Publisher card's 48 GiB pinned Host KV sample exceeds this RTX 5090 host's 30.91 GiB physical RAM. The 2 GiB Host KV adaptation is healthy; direct smoke, tools, vision/OCR, C4 tool calls, and 251,715-actual-token retrieval passed. The later [promotion and benchmark finding](2026-09-25-swift15-ninfer-5090-promotion.md) records the completed benchmark. |
| 2026-09-24 | [ThinkingCap 128K secondary promotion](2026-09-24-thinkingcap-secondary-promotion.md) | Human-authorized router promotion, 131072 total / 10240 output / C1 / two images; initial routed gates pass; intermittent multimodal relay and Pi effort compatibility incidents retained. Fleet and UI acceptance tracked separately. |
| 2026-09-24 | [ThinkingCap Qwen3.8 27B AWQ 128K context](2026-09-24-thinkingcap-context-5090.md) | Current user-selected RTX 5090 challenger: configured 131072-total-token MTP3/BF16-KV/default-FP32-SSM C1 with generic UVA3. Completed 27 functional, 9 thinking, 18/18 vision, 30/30 limited diagnostic, and strict 100/100 short-output capacity; 32K and near-126K text scout passed 2/2. Full 60-case text context passed with all `stop` results at 32658–32689 and 125838–125869 actual inputs, retaining a 4096-token reserve; synthetic agentic passed 2/2 across six turns and four tool calls. No promotion. |
| 2026-09-24 | [ThinkingCap Qwen3.8 27B AWQ RTX 5090: earlier 32K qualification](2026-09-23-thinkingcap-5090.md) | Qualified 32K/C1 Triton + MTP3 BF16 KV alternative: 27 functional, 8 thinking, 18/18 image, 30/30 limited diagnostic, 100/100 strict capacity, context 60/60, and agentic 2/2. Retained faster rollback; no promotion, C2, SWE, soak, video, or universal-context claim; FP8 rejected at 27/30. |
| 2026-09-23 | [GLM DCP1 qualification](2026-09-23-glm-dcp1-qualification.md) | Selected and deployed DCP1 r11 with publication verified: bounded 201K/310K observations, quality 12/12, agentic 18/18, absolute SWE 4/5, direct/routed 28/28, 13 semantic client paths, and HTTP/browser public readback. C8 remains stopped after its strict/canary failure; SWE comparison is environment-ineligible and strict-format caveats remain. |
| 2026-09-23 | [GLM Spark and Qwen Flash Next qualification](2026-09-23-glm-spark-qwen-next-qualification.md) | Frozen local qualification retained GLM after Qwen medium resolved 4/5 SWE tasks but strict C4 was 0/4, Spark was 2/5 attempted (3 submitted/graded; 2 at the 60-call limit), with Oracle7 16/18 and strict C4 0/16, and the incumbent control also failed strict C4 0/16; no promotion or rollout |
| 2026-09-22 | [Model shortlist validation](2026-09-22-model-shortlist-validation.md) | Qwen3.8 Flash Next NVFP4 used TP2 with C4 configured admission; all checks were serial C1. It passed six direct preflight groups, but native agentic scouts were 16/18 and 15/18 against the campaign's 18/18 deterministic gate; paired GLM scorer defects block broad ranking; retain GLM, `no-promotion` |
| 2026-09-21 | [MiMo v2.6 Flash replacement qualification](2026-09-21-mimo-v26-qualification.md) | GLM retained after its eligible 100-request C4 baseline cell; MiMo V3 loaded but both correctness probes returned zero visible content; exact GLM restoration verified; SWE official 0/1 is infrastructure-confounded; `no-promotion` |
| 2026-09-22 | [Secondary native vision diagnostic](2026-09-22-secondary-native-vision-diagnostic.md) | One RTX 5090, C1, one-image, 1,024-token compatibility-only diagnostic: exact format passed 11/12; `adversarial-2` retained an extra `Invoice` label. Three native preflights remain separate; `not-qualified`, `no-promotion`. |
| 2026-09-19 | [Qwen3.8 context-envelope investigation](2026-09-19-qwen38-context-envelope.md) | 128K direct-I/O gates passed; final 160K baked profile has startup, direct preflight 8/8, and repeated 150K retrieval 9/9. The 64K results remain a separate comparison; bounded native client compatibility passed. |
| 2026-09-19 | [Huihui Qwen3.8 promotion addendum](2026-09-19-qwen38-huihui-promotion-addendum.md) | Baked compatible-runtime qualification and bounded router preflight passed. Earlier rejected findings remain historical evidence. |
| 2026-09-19 | [Huihui Qwen3.8 NInfer compatible-runtime follow-up](2026-09-19-qwen38-huihui-runtime-followup.md) | Compatible v2 runtime recovers smoke, core, protocol, and vision; matched NInfer MTP3/no-spec strict 32-word 8K/C1 cells pass 12/12 at 176.2/71.4 mean decode; workload-matched cross-profile GGUF is 107.7 tok/s and uses less GPU memory; 32K MTP is unpaired, managed restoration verified, no promotion |
| 2026-09-19 | [Huihui Qwen3.8 27B NInfer NVFP4 RTX 5090 scout](2026-09-19-qwen38-huihui-ninfer.md) | Pinned no-spec 8K/C1 candidate passed direct protocol gates and corrected image-only 12/12, but strict tools failed 0/3 at default and low-effort diagnostics; incumbent control passed 3/3, no speed or footprint comparison, managed restoration verified, `rejected`/`no-promotion` |
| 2026-09-19 | [VoiceChat Apple feasibility stop](2026-09-19-voicechat-feasibility.md) | Whole tool-capable replacement blocked before candidate acquisition; disk arithmetic passes but memory is unresolved; protected audio diagnostics are not candidate latency or quality |
| 2026-09-19 | [GLM-5.3-Flash r10 APC promotion follow-up](2026-09-19-glm53-apc-promotion.md) | Explicit human approval and fresh bounded acceptance after the retained r9/r10 APC campaign; shared-prefix TTFT −67.84%, unique-prefix request throughput −2.39% within the frozen gate, and exact r9 rollback retained |
| 2026-09-19 | [Swift / stock Qwen3.8 Apple artifact feasibility stop](2026-09-19-swift-qwen38-apple-feasibility.md) | Read-only Apple M4 Max storage-policy stop for uncached Swift/stock Qwen3.8 GGUF pairs; memory containment unresolved; no download, launch, benchmark, cleanup, or promotion |
| 2026-09-17 | [GLM mixed 3.5-bpw startup](2026-09-17-glm53-mixed35-startup.md) | Host RAM exhaustion during loading shut down the desktop session; zero candidate inference requests; exact 4-bpw baseline restored; retry requires containment |
| 2026-09-17 | [GLM mixed 3.5-bpw bounded fix-forward](2026-09-17-glm53-mixed35-fix-forward.md) | Loader recovery passed C1/C4 functional and repeated quality checks plus a 216K actual-token needle; strict capacity was inconsistent and the baseline remains selected |
| 2026-09-13 | [GLM Flash EXL3 327K intelligence and context qualification](2026-09-13-intelligence-context-scout.md) | Selected text-only primary after fixed quality, 258K context, agentic, SWE, promotion, and bounded client acceptance; Qwen rollback declared, fresh boot/reboot tests unrun |
| 2026-09-12 | [Qwen3.8 efficient variants on RTX 5090](2026-09-12-qwen38-efficient-variants-rtx5090.md) | Four pinned fine-tuned/pruned variants plus no-spec controls; all functional gates pass, strict output and bounded quality failures retained; Signal/Swift9/10 versus incumbent8/10 on ten questions, but no qualified replacement; exact262K incumbent restored |
| 2026-09-11 | [GLM v0.4.3 qualification](2026-09-11-glm53-v043-native-linux-qualification.md) | Historical native 524K/C4 qualification and promotion acceptance; 14/14 Pi tasks at the then-current 4K output cap |
| 2026-09-08 | [M4 Max local voice refresh](2026-09-08-m4-max-voice-refresh.md) | Historical same-host MLX candidate evidence published September 12: strict output/tool/JSON failures retained, no LLM promotion, separate Kokoro runtime-update receipt; no current deployment claim |
| 2026-09-09 | [GLM-5.3-Flash ormandj v0.4.2 runtime qualification](2026-09-09-glm53-ormandj-v042.md) | Pinned candidate runtime has faster bounded 4K/120K matched cells and direct gates, but strict 60-request turnover remains 58/60 then 57/60; user selected `retain-baseline/no-promotion` and the exact baseline was restored |
| 2026-09-09 | [GLM-5.3-Flash native NCCL P2P transport A/B](2026-09-09-glm53-native-nccl-p2p.md) | P2P enabled on the pinned native TP2/C1 profile after bounded 4K/120K latency evidence and routed restoration; both 380K strict capacity cells and the raw PowerShell diagnostic marker failure remain explicit limitations |
| 2026-09-08 | [GLM-5.3-Flash native Linux versus Windows/WSL](2026-09-08-glm53-linux-wsl-comparison.md) | Same pinned model/image and physical dual-PRO pair; historical-style C1 decode +20.5–33.0% across 4K–380K targets, endurance 60/60 at +39.6%; coding 15/15, images 12/12, agentic 30/30, official SWE smoke 1/1; extended context 128/150 through 376,484 actual tokens with 9 empty and 13 incorrect answers; strict output and canary failures excluded, routed context/reasoning limits retained; whole-stack comparison, `no-promotion` |
| 2026-09-04 | [Qwen3.8 27B RTX PRO 6000 comprehensive optimization campaign](2026-09-04-qwen38-27b-pro6000-possibility-plan.md) | Current SGLang K/chunk/compile/Mamba/target/topology matrix plus kelnei/vLLM MTP2/no-spec: matched sustained-output N100 measured one TP1 at 764.3, TP2 at 587.9, and two TP1 replicas at 1,401.8–1,423.4 aggregate tok/s with 100/100 canaries; TP2 strict JSON failed twice and is rejected; RadixArk is the lower-TTFT tradeoff; kelnei MTP2 improved 59.7% over no-spec; unique 82K/C8 remained non-interactive; exact GLM service and route restored, `no-promotion` |
| 2026-09-03 | [Qwen3.8 27B RTX 5090 quant bakeoff](2026-09-03-qwen38-27b-rtx5090-quant-bakeoff.md) | Fourteen-arm managed quant/speculation comparison after a process-free idle baseline; Gittensor target-only SGLang won TTFT, CometKim won decode but failed tools, new Unsloth Dynamic V3 MTP3 led clean 64K speculation, exact incumbent restored, `no-promotion` |
| 2026-09-03 | [2026-09-03-qwen38-ninfer-nvfp4-rtx5090.md](2026-09-03-qwen38-ninfer-nvfp4-rtx5090.md) | Matched Qwen3.8 27B NInfer NVFP4 qualification on one RTX 5090: MTP3 raised median decode from 75.3 to 165.9 tok/s with near-flat 0.421/0.430-second TTFT, returned the exact marker from a 201,746-token prompt with 8,192-token completion reserve, passed bounded text/tool quality, retained explicit 17/20 C1 overload and 2,354 MiB-free policy caveats, restored the GGUF incumbent, and made no promotion or route change |
| 2026-09-03 | [2026-09-03-qwen38-ninfer-nvfp4-rtx5090-feasibility.md](2026-09-03-qwen38-ninfer-nvfp4-rtx5090-feasibility.md) | Preregistered interval-based RTX 5090 feasibility screen for the Qwen3.8 27B NInfer NVFP4 252,928-token/C1 profile: benchmark-survivor under an explicit 1 GiB model-only reserve, with physical demand bounded at 23,564,681,216–33,117,175,808 bytes and every load-bearing source and uncertainty retained |
| 2026-09-03 | [2026-09-03-glm53-concurrency-capacity-interpretation.md](2026-09-03-glm53-concurrency-capacity-interpretation.md) | Cross-run GLM-5.3-Flash concurrency interpretation on dual RTX PRO 6000: separates scheduler ceilings, shared/reported KV-token pools, short-request batches, and measured long-context concurrency; distinguishes the current 393K/C1 profile, immediate 524K EXL3/DFlash2 rollback, and historical BrandonMusic lanes; records bounded C2/C4 planning math without claiming a new qualification |
| 2026-09-02 | [2026-09-02-glm53-sglang-sm120-swe-smoke.md](2026-09-02-glm53-sglang-sm120-swe-smoke.md) | GLM-5.3-Flash repository-agent smoke from an isolated macOS worker: one fixed SWE-bench Verified instance attempted, officially graded, and resolved; 11 routed requests; revision-bound isolated harness environment; ambient mini-SWE-agent and Docker launch defects fixed forward |
| 2026-09-02 | [2026-09-02-glm53-sglang-sm120-393k-promotion.md](2026-09-02-glm53-sglang-sm120-393k-promotion.md) | Human-approved GLM-5.3-Flash SGLang 393K/C1 promotion on dual RTX PRO 6000: model-only zero-reserve waiver with post-workload telemetry retained, promotion-manifest image/OCR fixture fix-forward, complete direct and routed gates, real Pi/OpenClaw/Hermes acceptance, 2,543 MiB/card after client work, exact 524K rollback preserved, and Operator Node Pi left unchanged pending a host-local router credential |
| 2026-09-02 | [2026-09-02-glm53-sglang-sm120-qualification.md](2026-09-02-glm53-sglang-sm120-qualification.md) | Pinned SGLang rc.14 GLM-5.3-Flash W4A16 qualification on dual RTX PRO 6000 under WSL2: four hash-gated fix-forwards, matched adaptive-MTP A/B, selected 245,760-token/C1 profile at 108.57/93.35/95.00 tok/s for nominal 4K/120K/230K, tools 20/20, coding 15/15, image/OCR 12/12, endurance 60/60, 3,487 MiB post-workload reserve per card, larger-envelope rejections, and exact incumbent restoration with no promotion |
| 2026-08-31 | [2026-08-31-glm53-xgrammar-524k-qualification.md](2026-08-31-glm53-xgrammar-524k-qualification.md) | GLM-5.3-Flash fix-forward replacement on dual RTX PRO 6000: digest-pinned xgrammar correction, matched no-spec/DFlash2 K5 A/B at 524K, 83.08 tok/s at 4K and pooled 69.99 at 240K, 2/2 concurrent 250K-class prompts, strict structured/tool/quality/media gates, exact 1M rollback drill, and real OpenClaw/Hermes/Pi forward acceptance |
| 2026-08-30 | [2026-08-30-anvil-serving-1.0.0-release-readiness.md](2026-08-30-anvil-serving-1.0.0-release-readiness.md) | Major-release readiness for the six-family Anvil Serving umbrella, executable product journeys, first-class Voice and Media boundaries, Fleet JSON diagnostic preservation, package/artifact gates, and publication-only closure with no serving or fleet deployment |
| 2026-08-30 | [2026-08-30-media-envelope-parsing-corrections.md](2026-08-30-media-envelope-parsing-corrections.md) | Client-side parsing corrections from a live Hermes Media run: nested job envelopes, native MCP image content blocks, authenticated artifact retrieval, and preservation of the server contract |
| 2026-08-30 | [2026-08-30-glm53-k3-dflash2-1m-optimization.md](2026-08-30-glm53-k3-dflash2-1m-optimization.md) | Human-authorized one-week GLM-5.3-Flash default on dual RTX PRO 6000: exact EXL3 K3 target plus DFlash2 K5 at 1M/c16 with image/OCR, exact 950K-target retrieval, 82.1/67.4/67.9 tok/s at 4K/131K/240K, K3 and batch-chunk A/Bs, real Hermes/Pi/OpenClaw acceptance, and bounded exact cache cleanup |
| 2026-08-29 | [2026-08-29-glm53-cardillo-purtell-qualification.md](2026-08-29-glm53-cardillo-purtell-qualification.md) | Exact GLM-5.3-Flash TR3/EXL3 4 bpw qualification on dual RTX PRO 6000 under WSL2: vision/OCR fixed-K5 at 72.8/55.7 tok/s for 4K/128K, 250K-target / 206,296-actual retrieval, tools 20/20, bounded coding 15/15, near-500K no-spec context, adaptive-tool corruption rejection, 0xSero 3.0-bpw watch decision, verified recipes, direct hands-on service, and no promotion |
| 2026-08-28 | [2026-08-28-hermes-image-quality-production.md](2026-08-28-hermes-image-quality-production.md) | Production enablement of the exact FLUX.2 Klein image workflow through real Hermes and the authenticated MCP gateway: fixed draft/standard/high profiles, eight independently reviewed images with six strict passes and two retained draft failures, layered latency telemetry, exact cold resume/teardown, twenty-two defects fixed forward, fail-closed overrides, split controller credentials, native artifact verification, Qwen preservation, and video still quality-blocked |
| 2026-08-28 | [2026-08-28-media-gateway-live-validation.md](2026-08-28-media-gateway-live-validation.md) | Exact merged media gateway live validation across Primary Node, Operator Node, and Mini: real Hermes MCP image/video jobs, A2A replay, authenticated artifact checks, cold approval/unavailable controls, two prompt-adherent FLUX.2 images, one decodable but perceptually failed Wan2.2 video, complete teardown, and no promotion |
| 2026-08-28 | [2026-08-28-media-gateway-release-readiness.md](2026-08-28-media-gateway-release-readiness.md) | Source-merge readiness for the unified MCP/A2A media gateway, managed worker, pinned image/video workflows, and Hermes skill: complete source/package gates passed, isolated worker rollback passed, live enablement remains human-required with no route, workflow availability, promotion, client, or serving-state change |
| 2026-08-28 | [2026-08-28-comfyui-media-qualification.md](2026-08-28-comfyui-media-qualification.md) | Exact managed ComfyUI qualification on one RTX 5090: FLUX.2 Klein 4B FP8 produced a decodable 512×512 PNG at 12,919 MiB peak; Wan2.2 TI2V 5B produced a 17-frame H.264 MP4 at 18,263 MiB peak; clean rollback, quality human-required, no route or promotion |
| 2026-08-26 | [2026-08-26-qwen38-flash-next-vision-promotion.md](2026-08-26-qwen38-flash-next-vision-promotion.md) | Qwen3.8 Flash Next vision promotion and comprehensive dual-PRO TP=2 benchmark: direct media 30/30, live routed repeats 57/60 strict with retained literal-rubric misses, admission/SSE/tool edges 8/8, six-size context/throughput sweep through 245K actual prompt tokens, 516,032-token KV pool, and Hermes/Pi/OpenClaw vision convergence |
| 2026-08-26 | [2026-08-26-qwen38-flash-next-qsa-fast-mtp3-promotion.md](2026-08-26-qwen38-flash-next-qsa-fast-mtp3-promotion.md) | Fix-forward RadixArk Qwen3.8 Flash Next QSA-fast/MTP3 text Primary promotion: exact SM120 patch provenance, matched no-spec A/B, 154.9 tok/s at 4K and 134.1 at 128K, full-reserve capacity, bounded quality, and fresh Hermes/Pi/OpenClaw 262K acceptance |
| 2026-08-26 | [2026-08-26-qwen38-flash-next-promotion.md](2026-08-26-qwen38-flash-next-promotion.md) | Human-authorized RadixArk Qwen3.8 Flash Next NVFP4 text Primary promotion on dual RTX PRO 6000 TP=2: exact revision/image pins, 253,325-token direct and routed retrieval with 8,192-token reserve, bounded quality, tools 20/20, Responses, real OpenClaw/Hermes/Pi acceptance, and the SM120/WSL2 fix-forward record |
| 2026-08-24 | [2026-08-24-anvil-serving-0.35.1-release-readiness.md](2026-08-24-anvil-serving-0.35.1-release-readiness.md) | Release-candidate verification for inference-owned model metadata, the explicit capability-meta-router product decision, synchronized `0.35.1` source/local-image defaults, package artifacts, and publication-only closure with no route, promotion, client, or live fleet change |
| 2026-08-22 | [2026-08-22-anvil-serving-0.35.0-release-readiness.md](2026-08-22-anvil-serving-0.35.0-release-readiness.md) | Release-candidate verification for routed model evaluation, context and long-tool qualification, recipe feasibility screening, serving-agnostic routing guidance, and the Qwen3.8 `llm.secondary` evidence; package publication only, with no route, promotion, or fleet deployment change |
| 2026-08-21 | [2026-08-21-qwen38-27b-gguf-250k-rtx5090.md](2026-08-21-qwen38-27b-gguf-250k-rtx5090.md) | Managed llama.cpp Qwen3.8 27B Q4_0/no-spec versus Q4_0/MTP3 qualification on one RTX 5090: exact retrieval through 253,822 actual prompt tokens with 8,192-token reserve, tools after 110K, 18/18 images, 3/3 101-turn endurance, +50.7% short decode, mathematical Q6_K+MTP disqualification, exact baseline restoration, and promotion deferred |
| 2026-08-21 | [2026-08-21-deepseek-v4-flash-0731-infernal-r18-1m-promotion.md](2026-08-21-deepseek-v4-flash-0731-infernal-r18-1m-promotion.md) | Human-approved Infernal Invocation r18 1M Primary promotion on dual RTX PRO 6000 TP=2: exact digest/source pins, 1,040,063-token retrieval, agentic and 160/160 tool gates, matched K5/no-spec A/B, authenticated routed acceptance, Mini generation-2 context/compaction convergence, real Hermes/Pi/OpenClaw passes, and explicit automatic-rollback P1 caveat |
| 2026-08-21 | [2026-08-21-qwen38-27b-rtx5090-recipe-research.md](2026-08-21-qwen38-27b-rtx5090-recipe-research.md) | Extensive current-source RTX 5090 recipe research plus matched MTP3/ReplaySSM qualification: decode +80.5% at 4K and +67.9% at 64K, but only 70,231 KV tokens and 1.9% slower 64K end-to-end; EXL3, NInfer, TurboQuant, alternative NVFP4, GGUF, Reddit, X, and independent-site leads normalized; exact 128K baseline restored, no route or promotion change |
| 2026-08-21 | [2026-08-21-qwen38-27b-radixark-nvfp4-dflash2-rtx5090.md](2026-08-21-qwen38-27b-radixark-nvfp4-dflash2-rtx5090.md) | RTX 5090 NVFP4 DFlash2 diagnosis: exact high-throughput/float32 arm exposed 24,347 KV tokens; BF16, 0.945 memory, disabled radix/prefill graph, and one Mamba slot raised the safe ceiling to 70,262 and passed a 49,549-token retrieval plus tools 20/20, but still failed the 128K contract; exact stock baseline restored, no route or promotion change |
| 2026-08-20 | [2026-08-20-qwen38-sharp-template-ab.md](2026-08-20-qwen38-sharp-template-ab.md) | Same-weight RTX 5090 Qwen3.8 27B stock-versus-Sharp v22.1 chat-template A/B: Sharp functional pass, unchanged 24/30 MMLU-Pro diagnostic with +10.8% completion tokens and +10.7% latency, -5.1% tokens on a thinking-disabled behavior lane but one failed ambiguity check, exact stock restoration, and rejected/no-promotion decision |
| 2026-08-17 | [2026-08-17-qwen38-27b-radixark-nvfp4-rtx5090-128k.md](2026-08-17-qwen38-27b-radixark-nvfp4-rtx5090-128k.md) | Retained direct 128K RadixArk Qwen3.8 27B NVFP4 qualification on one RTX 5090: 119,675-token retrieval, tools 20/20, multimodal 30/30, eight-image/two-video boundary 4/4, corrected invalid corpus expectations retained, 64K rollback, and no route or promotion |
| 2026-08-17 | [2026-08-17-qwen38-27b-radixark-nvfp4-rtx5090.md](2026-08-17-qwen38-27b-radixark-nvfp4-rtx5090.md) | Single-RTX-5090 RadixArk Qwen3.8 27B NVFP4 qualification: exact digest-pinned SGLang recipe, 60K retrieval and tools 20/20, direct image/OCR/video pass, deterministic multimodal 30/30 including temporal and mixed-media cases, LFM2.5-VL auxiliary comparison, FP8-KV warning, and no-promotion decision |
| 2026-08-16 | [2026-08-16-deepseek-v4-flash-0731-infernal-r15-393k-promotion.md](2026-08-16-deepseek-v4-flash-0731-infernal-r15-393k-promotion.md) | Human-approved Infernal Invocation r15 393K Primary promotion on dual RTX PRO 6000 TP=2: matched K5/no-spec A/B, 351,118-token direct and 340,119-token routed retrieval, tools and repeated agentic passes, fixed-port r33 rollback, retained estimator/reasoning/client caveats, and full upstream author credit |
| 2026-08-16 | [2026-08-16-qwen38-27b-video-router.md](2026-08-16-qwen38-27b-video-router.md) | Current official-FP8 SGLang Qwen3.8 video qualification and managed router-only expansion: direct 30/30 with video 14/14, live admitted 28/28, fail-closed two-image/one-video limits, SSE/tool/error edges, Primary regression, and no model restart |
| 2026-08-15 | [2026-08-15-qwen38-27b-agentic-swe-scout.md](2026-08-15-qwen38-27b-agentic-swe-scout.md) | Router-only benchmark-worker qualification of the current Qwen3.8 27B SGLang service: agentic smoke 2/2, agentic scout 16/18 with both failures isolated to debug-loop repetitions, and fixed five-instance SWE-bench Verified scout resolved 5/5 under the official grader; bounded evidence, no promotion change |
| 2026-08-15 | [2026-08-15-qwen38-27b-sglang-fp8-single-promotion.md](2026-08-15-qwen38-27b-sglang-fp8-single-promotion.md) | Human-approved single-card official-FP8 SGLang promotion at TP=1/393K/MTP 3/1/4 with FP8 E4M3 KV and CPU multimodal transport: guarded 108K/tools gate, direct and routed 18/18 media, routed Responses correction, Hermes/OpenClaw acceptance, and the second RTX PRO 6000 left empty |
| 2026-08-15 | [2026-08-15-qwen38-27b-sglang-consolidation-ab.md](2026-08-15-qwen38-27b-sglang-consolidation-ab.md) | Matched SGLang BF16, official-FP8, and Inferact-NVFP4 consolidation A/B at TP=1/393K/MTP=3: all three passed a repeated 18-request image/OCR/chart/UI/spatial/two-image corpus, quantized candidates materially improved multimodal and text latency, official FP8 selected as the preferred single-service challenger, exact current split restored, and no promotion |
| 2026-08-15 | [2026-08-15-qwen38-27b-sglang-mtp-multimodal-qualification.md](2026-08-15-qwen38-27b-sglang-mtp-multimodal-qualification.md) | Matched SGLang MTP=3 qualification for official FP8 and Inferact NVFP4 on both RTX PRO 6000 placements: 111.3 versus 98.1 decode tok/s, complete functional and repeated quality gates, 389K retrieval, and bounded image/OCR recovery through explicit CPU feature transport; exact current split restored, no promotion |
| 2026-08-15 | [2026-08-15-qwen38-27b-sglang-nvfp4-qualification.md](2026-08-15-qwen38-27b-sglang-nvfp4-qualification.md) | Matched SGLang TP=1/393K official-FP8 versus Inferact NVFP4 qualification on two RTX PRO 6000 lanes: audited Safetensors, full functional and bounded-quality passes, 388,979-token retrieval, five-run and cross-card speed comparison, retained WSL2 multimodal limitation, exact current-split restoration, and no-promotion result |
| 2026-08-15 | [2026-08-15-qwen38-27b-mtp-depth-qualification.md](2026-08-15-qwen38-27b-mtp-depth-qualification.md) | Official-FP8 Qwen3.8 27B MTP=4/5 qualification on both RTX PRO 6000 lanes: complete functional and near-393K passes, repeated deterministic quality, cross-card swap proving lane variance, exact MTP=3 split restoration, and no-promotion result |
| 2026-08-15 | [2026-08-15-qwen38-27b-external-recipe-refresh.md](2026-08-15-qwen38-27b-external-recipe-refresh.md) | Current vLLM, SGLang, Hugging Face, Reddit, X, and community recipe refresh for Qwen3.8 27B on RTX PRO 6000: dormant official-FP8 MTP=4/5 A/B recipes, official-weight SGLang compatibility plan, third-party artifact exclusions, and no live or promotion change |
| 2026-08-14 | [2026-08-14-qwen38-27b-split-promotion.md](2026-08-14-qwen38-27b-split-promotion.md) | Human-approved official Qwen3.8 27B split promotion: FP8 MTP=3 text Primary plus BF16 MTP=3 multimodal/OCR at matched 393K, routed 30/30 media, one 32-image request, relay thinking-control fix, and Hermes/OpenClaw client acceptance without fallback |
| 2026-08-14 | [2026-08-14-qwen38-27b-tp-mtp-context-matrix.md](2026-08-14-qwen38-27b-tp-mtp-context-matrix.md) | Official Qwen3.8 27B BF16/FP8 TP=1 versus TP=2 matrix on dual RTX PRO 6000: matched MTP=3 controls, 10-request 4K latency/decode, cold retrieval at 388,979, 598,729, and 985,107 actual prompt tokens, engine KV accounting, PCIe/P2P caveat, exact split restoration, and no-promotion boundary |
| 2026-08-14 | [2026-08-14-qwen38-27b-1m-context.md](2026-08-14-qwen38-27b-1m-context.md) | Official Qwen3.8 27B FP8 1M-context continuation on one RTX PRO 6000: repeated retrieval through 825,049 actual prompt tokens, steep cold-prefill latency, post-stress gate, exact 262K restoration, current official recipe comparison, and no-promotion boundary |
| 2026-08-14 | [2026-08-14-qwen38-27b-official-qualification.md](2026-08-14-qwen38-27b-official-qualification.md) | Official Qwen3.8 27B BF16 multimodal and FP8 text qualification on co-resident single-card RTX PRO 6000 lanes: artifact-safety hashes, full functional/reasoning/quality/context/capacity gates, BF16 media 30/30, FP8 c5 30/30, MTP=3, prefix-cache, and KV-precision A/Bs, retained warnings, and no-promotion boundary |
| 2026-08-11 | [2026-08-11-deepseek-v4-flash-0731-r33-393k-promotion.md](2026-08-11-deepseek-v4-flash-0731-r33-393k-promotion.md) | Human-approved r33 393K Primary promotion on dual RTX PRO 6000 TP=2: direct 359,900-token capacity, exact managed routing, OpenClaw and Hermes aligned to 393K context/32K output/high reasoning with client-path passes, retained routed-needle calibration failure, and unsubmitted SWE smoke due to missing wheel profiles |
| 2026-08-10 | [2026-08-10-deepseek-v4-flash-0731-r33-batch-token-ab.md](2026-08-10-deepseek-v4-flash-0731-r33-batch-token-ab.md) | Matched r33 batch-token A/B on dual RTX PRO 6000 TP=2: 8,192 to 4,096 reduced peak activation 34.1%, raised minimum-rank KV allocation 0.72 GiB, retained 6/6 functional and 119,503-token capacity passes, reproduced the 8,192 baseline, and confirmed the 4,096 candidate healthy/direct-only at campaign close with a reported-token accounting caveat |
| 2026-08-10 | [2026-08-10-deepseek-v4-flash-0731-r33-quality-control.md](2026-08-10-deepseek-v4-flash-0731-r33-quality-control.md) | Digest-pinned r33 target-only quality control on dual RTX PRO 6000 TP=2: complete functional and repeated high-reasoning gates, 119,503 actual prompt tokens at 73.86 decode tok/s, context-generator calibration caveat, measured 283,917-token GPU KV ceiling, and a translated-not-loaded 393K FP8-KV plus 16 GiB host-offload candidate |
| 2026-08-10 | [2026-08-10-deepseek-v4-flash-0731-community-config-refresh.md](2026-08-10-deepseek-v4-flash-0731-community-config-refresh.md) | Two-pass community configuration research for DeepSeek V4 Flash 0731: 11 pinned or gap-labeled dual-RTX-PRO and dual-DGX-Spark candidates, 28 sources, 13 Reddit channel groupings, a quality-first 393K FP8-KV arm, NVFP4 weight/cache separation, runtime and agent-protocol gates, and no-promotion scope |
| 2026-08-07 | [2026-08-07-deepseek-0731-vision-nvfp4-sglang-first-load.md](2026-08-07-deepseek-0731-vision-nvfp4-sglang-first-load.md) | WebBrain DeepSeek V4 Flash 0731 Vision (NVFP4) first GPU load on SGLang TP=2: marlin/marlin MoE JIT fix, grounded image conditioning, confabulated OCR/GUI quality failures, no chat template, and no-promotion fail-back to the 650K Primary |
| 2026-08-07 | [2026-08-07-deepseek-0731-vision-nvfp4-recipe-intake.md](2026-08-07-deepseek-0731-vision-nvfp4-recipe-intake.md) | WebBrain DeepSeek V4 Flash 0731 Vision (NVFP4) source preservation, B200-to-dual-PRO recipe translation, starting-state snapshot, field-report priors, and the bounded qualification decision bar that preceded the same-day first load |
| 2026-08-03 | [2026-08-03-deepseek-context-agentic-swe-smoke.md](2026-08-03-deepseek-context-agentic-swe-smoke.md) | Remote benchmark-worker qualification against DeepSeek 0731: 8K context pass, retained agentic final-answer failure after successful tool-error recovery, and one officially graded SWE-bench Verified resolution |
| 2026-08-02 | [2026-08-02-deepseek-v4-flash-0731-primary-promotion.md](2026-08-02-deepseek-v4-flash-0731-primary-promotion.md) | Human-approved DeepSeek 0731 650K Primary promotion: Dark/Mini Pi and Mini OpenClaw high-reasoning smokes, generic per-tier output clamp with warning, exclusive TP=2 safety, and retained 1M client-shaped B12X workspace failures |
| 2026-08-02 | [2026-08-02-deepseek-v4-flash-0731-650k-1m-pi-qualification.md](2026-08-02-deepseek-v4-flash-0731-650k-1m-pi-qualification.md) | DeepSeek 0731 GPU-only 650K/1M qualification after moving display output to the iGPU: 640K and 985K retrieval, matched 32K performance, maxseq1 B12X workspace crash, maxseq4 recovery, maxseq16 1M qualification, memory caveat, and no-promotion decision |
| 2026-08-02 | [2026-08-02-deepseek-v4-flash-0731-native-kv-offload-256k.md](2026-08-02-deepseek-v4-flash-0731-native-kv-offload-256k.md) | DeepSeek 0731 r16 native KV offload on WSL2: mmap-only pinning translation, 128K store/replay, 256K context through 249,573 prompt tokens, 16 GiB CPU-to-GPU reload, stale-tmpfs attribution, and ownership-aware Anvil lifecycle cleanup |
| 2026-08-01 | [2026-08-01-deepseek-v4-flash-0731-r16-dspark-qualification.md](2026-08-01-deepseek-v4-flash-0731-r16-dspark-qualification.md) | Official DeepSeek V4 Flash 0731 on the pinned r16 B12X runtime: DSpark K5 versus same-image no-spec A/B, low/high/max reasoning, 128K timing and per-card telemetry, 27/27 coding-agent attempts, durable WSL2 translation, and no-promotion reserve decision |
| 2026-08-01 | [2026-08-01-deepseek-v4-flash-0731-research-update.md](2026-08-01-deepseek-v4-flash-0731-research-update.md) | DeepSeek V4 Flash 0731 identity, intelligence evidence, reasoning/tool protocol, vLLM/SGLang and DSpark status, 0731 NVFP4/GGUF conversions, reconciliation with the local dual-PRO TP=2 run, and priority no-promotion qualification plan |
| 2026-08-01 | [2026-08-01-dual-pro-tp2-model-campaign.md](2026-08-01-dual-pro-tp2-model-campaign.md) | Five-model exclusive TP=2 qualification on two RTX PRO 6000 cards: DeepSeek V4 Flash 0731, Inkling Small, Qwen3.5, Nemotron 3 Super, and Laguna S; pinned recipes, reasoning-aware capacity, NVFP8 search, failures, and no-promotion decision |
| 2026-07-29 | [2026-07-29-agents-a1-primary-promotion.md](2026-07-29-agents-a1-primary-promotion.md) | Agents-A1 official FP8 passes the complete 262K protocol-v3 gate and becomes the thinking-disabled Primary; Qwen3.5 becomes the immediate managed rollback |
| 2026-07-29 | [2026-07-29-agents-a1-qwen-262k-head-to-head.md](2026-07-29-agents-a1-qwen-262k-head-to-head.md) | Same-GPU, same-context Agents-A1 official FP8 versus current Qwen3.5 122B NVFP4: matched 8K/240K telemetry, unchanged image/video corpus, runtime video failure, restoration, and no-promotion verdict |
| 2026-07-28 | [2026-07-28-agents-a1-multimodal-qualification.md](2026-07-28-agents-a1-multimodal-qualification.md) | Agents-A1 BF16, official FP8, and ProtoLabs NVFP4 qualification on the RTX PRO 6000: text/image/video gates, context/capacity, memory, kernel tuning, routed media admission, and no-promotion decision |
| 2026-07-28 | [2026-07-28-qwen35-122b-primary-qualification.md](2026-07-28-qwen35-122b-primary-qualification.md) | Official NVIDIA Qwen3.5 122B NVFP4 at its native 262,144-token window: pinned recipe, single-PRO-6000 gates, current loading research, caveats, and Laguna rollback |
| 2026-07-28 | [2026-07-28-nemotron35-asr-qualification.md](2026-07-28-nemotron35-asr-qualification.md) | Shared 30-case English STT qualification: Nemotron 3.5 ASR not qualified, Qwen3-ASR 0.6B qualified as an unpromoted replacement candidate, reusable corpus/evidence CLI, and restored protected services |
| 2026-07-27 | [2026-07-27-omni-voice-stack-qualification.md](2026-07-27-omni-voice-stack-qualification.md) | Co-resident Qwen2.5-Omni-3B, Parakeet STT, and Kokoro TTS on the RTX 5090; measured memory, multimodal gates, Gemma license blocker, and no-promotion caveat |
| 2026-07-27 | [2026-07-27-omni-stack-qualification.md](2026-07-27-omni-stack-qualification.md) | Exclusive RTX 5090 Omni tier for auxiliary text, image understanding, and OCR; managed lifecycle, capacity, routing, and caveats |
| 2026-07-27 | [2026-07-27-anvil-serving-release-readiness-sweep.md](2026-07-27-anvil-serving-release-readiness-sweep.md) | Full CLI/parser sweep, Agents-A1 and Laguna qualification, purpose-service, voice, ComfyUI, stack, cache, and resolved release fixes |
| 2026-07-26 | [2026-07-26-laguna-s-heavy-qualification.md](2026-07-26-laguna-s-heavy-qualification.md) | Laguna S 2.1 NVFP4 thinking-control diagnosis, repeated 240K quality gate, capacity evidence, and guarded Heavy promotion |
| 2026-07-22 | [2026-07-22-private-evidence-publication-audit.md](2026-07-22-private-evidence-publication-audit.md) | #175 inventory, sanitized public publication, offline rerun, and exact missing-mirror record |
| 2026-07-22 | [2026-07-22-adr-0008-evidence-gap.md](2026-07-22-adr-0008-evidence-gap.md) | Public provenance correction for ADR-0008 raw logs that were never committed and could not be found |
| 2026-07-18 | [2026-07-18-lifecycle-aware-wsl-cache-reclaim.md](2026-07-18-lifecycle-aware-wsl-cache-reclaim.md) | Primary Node managed Puzzle Heavy load: 49.9 GiB cache-growth attribution, page-cache-only reclaim, retained VRAM/health/identity/inference, and exact stopped-state restoration |
| 2026-07-18 | [2026-07-18-gpt-oss-puzzle-heavy-promotion.md](2026-07-18-gpt-oss-puzzle-heavy-promotion.md) | Pinned GPT-OSS Puzzle 88B Anvil vLLM fix, RTX PRO 6000 functional and benchmark evidence, default Heavy transition, and Gemma 4 rollback |
| 2026-07-17 | [2026-07-17-gemma4-31b-optimization.md](2026-07-17-gemma4-31b-optimization.md) | Current Google 31B QAT template, 128K baseline, native-MTP compatibility failure, and WSL2 implications |
| 2026-07-17 | [2026-07-17-gpt-oss-puzzle-qualification.md](2026-07-17-gpt-oss-puzzle-qualification.md) | GPT-OSS Puzzle 88B Anvil vLLM port and RTX PRO 6000 qualification evidence without promotion |
| 2026-07-16 | [2026-07-16-gemma4-vllm0251-wsl2-c128.md](2026-07-16-gemma4-vllm0251-wsl2-c128.md) | vLLM 0.25.1 WSL2 pinned-memory upgrade, V1/V2 Gemma 4 c1/c8/c128 retest, larger-model sweep, and corrected high-concurrency NVFP4 conclusion |
| 2026-07-16 | [2026-07-16-gemma4-unsloth-nvfp4-follow-up.md](2026-07-16-gemma4-unsloth-nvfp4-follow-up.md) | Unsloth Gemma 4 NVFP4 12B/26B-A4B/31B Fast/Heavy matrix, direct QAT speed A/B, template/tool regression, and no-promotion result |
| 2026-07-16 | [2026-07-16-gemma4-chat-template-bakeoff.md](2026-07-16-gemma4-chat-template-bakeoff.md) | July 15 Gemma 4 template matrix on RTX 5090 and PRO 6000, Fast hold, Heavy 12B W4A16 promotion, rollback proof, and raw evidence |
| 2026-07-13 | [2026-07-13-q36-pro6000-container-recipe.md](2026-07-13-q36-pro6000-container-recipe.md) | First physical RTX PRO 6000 build and characterization of the q36 engine: pinned container recipe, context matrix, MTP A/B, smoke, reasoning, and repeated MMLU-Pro evidence |
| 2026-07-13 | [2026-07-13-e4b-fast-router-promotion.md](2026-07-13-e4b-fast-router-promotion.md) | Gemma 4 E4B fast-tier router promotion, profile reseed (calibration pending), and OpenClaw harness lockstep (gpu-reservations:T007) |
| 2026-07-13 | [Gemma 4 E4B promotion evidence README](2026-07-13-gemma4-e4b-fast-promotion-evidence/README.md) | Live RTX 5090 preflight, reservation sizing, and promotion evidence inventory |
| 2026-07-13 | [2026-07-13-e4b-voice-consult-benchmark.md](2026-07-13-e4b-voice-consult-benchmark.md) | E4B-backed chat-fast voice-consult latency regression that blocked retiring the 35B baseline |
| 2026-07-13 | [2026-07-13-t011-ocr-rebalance.md](2026-07-13-t011-ocr-rebalance.md) | OCR bring-up and RTX 5090 resident-set rebalance with routed validation |
| 2026-07-13 | [2026-07-13-t013-vision.md](2026-07-13-t013-vision.md) | Vision serve/preset bring-up, first evictable reservation, routed proof, and eviction validation |
| 2026-07-13 | [2026-07-13-t015-resident-set.md](2026-07-13-t015-resident-set.md) | Live RTX 5090 full resident-set, ledger, health, and eviction-drain validation |
| 2026-07-12 | [2026-07-12-thinkingcap-heavy-promotion.md](2026-07-12-thinkingcap-heavy-promotion.md) | ThinkingCap FP8 model-aware functional/quality gates and guarded Heavy promotion with GPT-OSS rollback |
| 2026-07-12 | [2026-07-12-green-context-mps-capability.md](2026-07-12-green-context-mps-capability.md) | Read-only Green Context/MPS inspector, successful Docker Desktop prerequisite probe on the RTX 5090, and unexecuted creation plan |
| 2026-07-12 | [docker-desktop-rtx5090-prerequisite.json](2026-07-12-green-context-mps-capability-evidence/docker-desktop-rtx5090-prerequisite.json) | Raw Docker Desktop CUDA 13.1 prerequisite evidence for the UUID-selected RTX 5090; no context or workload created |
| 2026-07-12 | [2026-07-12-qwen36-protocol-v2-comparison.md](2026-07-12-qwen36-protocol-v2-comparison.md) | Repeated protocol-v2 Qwen3.6 comparison, budget audit, Unsloth NVFP4 v0.25 recipe, five-session validation, and selected resident Heavy quality challenger |
| 2026-07-12 | [2026-07-12-rtx-pro-6000-heavy-eval-v2.md](2026-07-12-rtx-pro-6000-heavy-eval-v2.md) | Repaired repeated ARC/MMLU-Pro Heavy comparison and Laguna NVFP4 vLLM/SGLang sm_120 rejection |
| 2026-07-12 | [2026-07-12-heavy-intelligence-challengers.md](2026-07-12-heavy-intelligence-challengers.md) | Mistral Small 4 and Nemotron 3 Super single-PRO-6000 Heavy gates, five-session comparison, and selected resident experiment |
| 2026-07-12 | [2026-07-12-qwen36-27b-heavy-variation-bakeoff.md](2026-07-12-qwen36-27b-heavy-variation-bakeoff.md) | Qwen3.6-27B NVFP4, official FP8, and ThinkingCap FP8 Heavy validation, five-session capacity, and selected resident candidate |
| 2026-07-12 | [2026-07-12-qwen36-27b-eval-baseline.md](2026-07-12-qwen36-27b-eval-baseline.md) | Qwen3.6-27B NVFP4+MTP current built-in eval baseline and invalid-for-ranking session-derived suite control |
| 2026-07-12 | [2026-07-12-gpt-oss-120b-deterministic-recheck.md](2026-07-12-gpt-oss-120b-deterministic-recheck.md) | GPT-OSS-120B conventional benchmark and deterministic-eval token-budget control |
| 2026-07-12 | [2026-07-12-nemotron-puzzle-recheck.md](2026-07-12-nemotron-puzzle-recheck.md) | Nemotron Puzzle 75B Heavy-candidate preflight, standard benchmark, and deterministic session-eval recheck |
| 2026-07-12 | [2026-07-12-qwen35-122b-mxfp4-benchmark.md](2026-07-12-qwen35-122b-mxfp4-benchmark.md) | Single-RTX-PRO-6000 Qwen3.5-122B MXFP4/Marlin throughput and deterministic session-eval result (do not promote) |
| 2026-07-11 | [2026-07-11-system-observability-overhead.md](2026-07-11-system-observability-overhead.md) | Strict observability overhead and benchmark-effect gate |
| 2026-07-11 | [2026-07-11-system-observability-artifact-contract.md](2026-07-11-system-observability-artifact-contract.md) | Synthetic contract validation for external raw telemetry and a sanitized manifest |
| 2026-07-10 | [2026-07-10-blackwell-local-model-bakeoff.md](2026-07-10-blackwell-local-model-bakeoff.md) | RTX PRO 6000 and RTX 5090 local-model bakeoff vs production baselines: Nemotron text/Omni, Gemma 4 31B, Ornith 35B, MiniMax M2.7 REAP, DeepSeek V4 Flash — plus the 2026-07-11 extension (Nemotron Puzzle 75B + Qwen3.6-27B with verified MTP speedups, Qwen3.5-35B and Gemma E4B on llama.cpp) |
| 2026-07-10 | [scorecard.csv](2026-07-10-blackwell-local-model-bakeoff-evidence/scorecard.csv) | Machine-readable bakeoff scorecard (per-candidate config, gates, throughput, verdict) |
| 2026-07-10 | [2026-07-10-qwen35-122b-heavy-candidate.md](2026-07-10-qwen35-122b-heavy-candidate.md) | Qwen3.5-122B-A10B-NVFP4 heavy-tier candidate (primary-node) |
| 2026-07-10 | [heavy-tier-bakeoff-evidence/qwen35-122b-a10b-vllm-nvfp4-131k.bakeoff.json](heavy-tier-bakeoff-evidence/qwen35-122b-a10b-vllm-nvfp4-131k.bakeoff.json) | Raw heavy-tier bakeoff evidence — Qwen3.5-122B-A10B-NVFP4 |
| 2026-07-08 | [2026-07-08-voice-latency-final-recommendation.md](2026-07-08-voice-latency-final-recommendation.md) | Voice latency final recommendation (voice-latency-model-ab:T007) |
| 2026-07-08 | [2026-07-08-fast-tier-llm-bakeoff.md](2026-07-08-fast-tier-llm-bakeoff.md) | RTX 5090 Fast-tier candidate registry, source-backed priors, scoring rubric, and local-gate plan |
| 2026-07-08 | [2026-07-08-fast-tier-promotion.md](2026-07-08-fast-tier-promotion.md) | Human-gated Qwen3.6-35B-A3B-NVFP4 Fast-tier promotion and validation record |
| 2026-07-08 | [2026-07-08-stt-model-benchmark.md](2026-07-08-stt-model-benchmark.md) | Dark-host STT benchmark: Parakeet, Qwen3-ASR, and Whisper Turbo |
| 2026-07-08 | [2026-07-08-voice-latency-ab-final-report.md](2026-07-08-voice-latency-ab-final-report.md) | OpenClaw Talk voice latency candidate A/B status report (evidence synthesis) |
| 2026-07-08 | [2026-07-08-voice-latency-candidate-matrix.md](2026-07-08-voice-latency-candidate-matrix.md) | Voice latency candidate benchmark matrix (T005) |
| 2026-07-08 | [2026-07-08-openclaw-talk-live-validation.md](2026-07-08-openclaw-talk-live-validation.md) | OpenClaw Talk live validation evidence (T006) |
| 2026-07-07 | [2026-07-07-voice-latency-model-shortlist.md](2026-07-07-voice-latency-model-shortlist.md) | Voice LLM candidate shortlist for OpenClaw Talk latency (T002) |
| 2026-07-07 | [2026-07-07-voice-latency-baseline.md](2026-07-07-voice-latency-baseline.md) | Anvil Voice latency baseline for OpenClaw Talk (T001) |
| 2026-07-07 | [2026-07-07-openclaw-colo-interaction-benchmark.md](2026-07-07-openclaw-colo-interaction-benchmark.md) | OpenClaw COLO interaction benchmark — live pass from the Companion Node gateway |
| 2026-07-07 | [2026-07-07-anvil-score-prd-scope-gap.md](2026-07-07-anvil-score-prd-scope-gap.md) | Anvil `score --prd` scope gap, confirmed in Anvil 0.4.2 |
| 2026-07-06 | [2026-07-06-openclaw-workbench-skill-smoke.md](2026-07-06-openclaw-workbench-skill-smoke.md) | Live Companion Node smoke check for the workbench skill |
| 2026-07-06 | [2026-07-openclaw-anvil-voice-option-live.md](2026-07-openclaw-anvil-voice-option-live.md) | OpenClaw Anvil Voice live validation |
| 2026-07-06 | [2026-07-openclaw-anvil-voice-option-live.json](2026-07-openclaw-anvil-voice-option-live.json) | Raw T008 live-validation result record (pass, Companion Node) |
| 2026-07-06 | [2026-07-openclaw-anvil-voice-option.md](2026-07-openclaw-anvil-voice-option.md) | OpenClaw Anvil Voice option discovery |
| 2026-07-06 | [2026-07-openclaw-anvil-voice-gateway-smoke.json](2026-07-openclaw-anvil-voice-gateway-smoke.json) | Sanitized T008 gateway smoke result |
| 2026-07-06 | [2026-07-openclaw-anvil-voice-gateway-status.json](2026-07-openclaw-anvil-voice-gateway-status.json) | OpenClaw gateway/service status snapshot (Companion Node) |
| 2026-07-06 | [2026-07-openclaw-anvil-voice-mini-validation.json](2026-07-openclaw-anvil-voice-mini-validation.json) | Companion Node host-identity validation snapshot |
| 2026-07-06 | [2026-07-openclaw-anvil-voice-plugin-inspect.json](2026-07-openclaw-anvil-voice-plugin-inspect.json) | Anvil Voice plugin runtime inspect output |
| 2026-07-06 | [2026-07-openclaw-anvil-voice-realtime-process.json](2026-07-openclaw-anvil-voice-realtime-process.json) | Mini realtime/audio server process listing |
| 2026-07-06 | [2026-07-openclaw-anvil-voice-talk-catalog.json](2026-07-openclaw-anvil-voice-talk-catalog.json) | OpenClaw Talk modes/transports/providers capability catalog |
| 2026-07-06 | [2026-07-openclaw-anvil-voice-talk-config.json](2026-07-openclaw-anvil-voice-talk-config.json) | OpenClaw Talk config snapshot (anvil realtime provider) |
| 2026-07-06 | [2026-07-voice-tts-ab.md](2026-07-voice-tts-ab.md) | Voice TTS candidate preflight: Kokoro-82M, Orpheus-3B, Qwen3-TTS (T009) |
| 2026-07-06 | [2026-07-voice-tts-ab.json](2026-07-voice-tts-ab.json) | Raw TTS A/B measurements |
| 2026-07-06 | [tts-ab-kokoro-5090-20260706.json](tts-ab-kokoro-5090-20260706.json) | Kokoro TTS benchmark run on the RTX 5090 |
| 2026-07-06 | [tts-ab-kokoro-current-20260706.json](tts-ab-kokoro-current-20260706.json) | Kokoro TTS benchmark run, current serve config |
| 2026-07-06 | [tts-ab-orpheus-current-20260706.json](tts-ab-orpheus-current-20260706.json) | Orpheus-3B TTS benchmark run |
| 2026-07-06 | [tts-ab-qwen3-current-20260706.json](tts-ab-qwen3-current-20260706.json) | Qwen3-TTS benchmark run |
| 2026-07-05 | [2026-07-voice-stt-ab.md](2026-07-voice-stt-ab.md) | Voice STT A/B: parakeet.cpp vs vLLM-served Whisper (primary-node) |
| 2026-07-05 | [stt-ab-live-20260705.json](stt-ab-live-20260705.json) | Raw STT A/B live run (cold) |
| 2026-07-05 | [stt-ab-live-warm-20260705.json](stt-ab-live-warm-20260705.json) | Raw STT A/B live run (warm) |
| 2026-07-04 | [2026-07-04-openclaw-keyless-failover.md](2026-07-04-openclaw-keyless-failover.md) | OpenClaw keyless failover: does the exhaustion-503 hand off to the native subscription? (T005) |
| 2026-07-04 | [2026-07-04-hf-speech-to-speech-review.md](2026-07-04-hf-speech-to-speech-review.md) | Architecture review of `huggingface/speech-to-speech` (voice-pipeline PRD input) |
| 2026-07-04 | [2026-07-04-voice-pipeline-v1-status.md](2026-07-04-voice-pipeline-v1-status.md) | voice-pipeline v1 build status and pre-bring-up punch list |
| 2026-07 | [2026-07-voice-independent-verification.md](2026-07-voice-independent-verification.md) | Voice pipeline independent verification gate (T017, passed) |
| 2026-07 | [2026-07-voice-local-loop-proof.md](2026-07-voice-local-loop-proof.md) | Voice local loop proof: mic → VAD → STT → anvil LLM → TTS → speakers (T010) |
| 2026-07 | [2026-07-voice-realtime-proof.md](2026-07-voice-realtime-proof.md) | Voice Realtime proof: official `openai` SDK client against the anvil Realtime server |
| 2026-07 | [2026-07-voice-16gb-mini.md](2026-07-voice-16gb-mini.md) | Voice on a 16 GB Mini: local STT+TTS with the LLM routed to primary-node (T016) |
| 2026-07 | [2026-07-voice-16gb-mini.json](2026-07-voice-16gb-mini.json) | Raw evidence for the 16 GB Mini proof |
| 2026-06-29 | [2026-06-29-harness-intent-routing.md](2026-06-29-harness-intent-routing.md) | Dated multi-harness feasibility research for model-name-as-intent routing, with version-dependent limits |
| 2026-06-28 | [2026-06-28-planning-capability-eval.md](2026-06-28-planning-capability-eval.md) | Historical Anvil PRD-to-tasks evaluation with complete bounded prompts, outputs, judge records, and reproducible offline aggregates |
| 2026-06-28 | [2026-06-28-anvil-integration-audit.md](2026-06-28-anvil-integration-audit.md) | Pinned Anvil integration audit: one planning endpoint, no fleet or two-endpoint router |
| (running) | [blackwell-sm120-lab-notebook.md](blackwell-sm120-lab-notebook.md) | Blackwell sm_120 lab notebook: which models serve (and how) on primary-node |

## 2026-09-19: Huihui 64K C1 promotion

The earlier Huihui NInfer MTP3 qualification used 65,536 context tokens at C1. Direct preflight passed 7/7, routed preflight 6/6, vision 12/12, and native Hermes 9/9 with the exact local alias. Descriptive, canary-free C1 short-input capacity passed 12/12 at 182.1 mean decode tokens/s; the long-input cell passed 6/6 at 167.1, with 60,769-60,776 actual prompt tokens. Post-workload GPU use was 24,224 MiB. The 32K results remain historical evidence. Endurance, interactive browser acceptance, and a matched 64K no-spec control remain unmeasured. See [the 64K finding](2026-09-19-qwen38-huihui-64k.md).
## 2026-10-16

- [GLM natural-output comparison baseline](2026-10-16-glm-natural-baseline.md) — closed observational baseline: timing retained, coding repeatability not established, no promotion.

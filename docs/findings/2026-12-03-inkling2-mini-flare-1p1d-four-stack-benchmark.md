# Inkling 2 Mini FLARE 1P1D versus 2x TP1, GLM-5.3-Flash, and Swift-1.5 27B Four-Stack Benchmark

- **Date:** 2026-12-03
- **Promoted primary target:** `JMNI-Labs/Inkling-2-Mini-FLARE` (`1P1D`, `1,048,576` tokens configured context, `65,536` max output tokens, `C16`)
- **Primary hardware:** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Workstation Edition`, `96 GiB` each; GPU0 Prefill + GPU1 Decode for `1P1D`, `TP2` for GLM-5.3, `2x TP1` replicas for stock Flare)
- **Secondary hardware (measured separately):** `Secondary Node` (`1x NVIDIA GeForce RTX 5090`, `32 GiB`)
- **Evidence bundle:** [`2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark-evidence/README.md`](2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark-evidence/README.md) ([`artifact-manifest.json`](2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark-evidence/artifact-manifest.json), [`summary.json`](2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark-evidence/summary.json))

<!-- benchmark-result-card/v1 -->
## Result card

> Across four stacks on dual RTX PRO 6000 and RTX 5090 hardware, `JMNI-Labs/Inkling-2-Mini-FLARE` `1P1D` (`1,048,576` context, `C16`) is promoted to `current` primary on `Primary Node` after hitting `1,516.6 tok/s` aggregate at `4K C16` and `200.8 tok/s` decode p50 (`5.85 ms` ITL p95) at `Mixed C8`, while `Secondary Node` (`Swift-1.5 27B`) is capped at `max_concurrency = 2`.

| Setup | Qualified value |
|---|---|
| Model | `JMNI-Labs/Inkling-2-Mini-FLARE` (`1P1D`, `2x TP1`), `AxonZeta/GLM-5.3-Flash-AZ-Focus-EXL3` (`TP2`), `qwen38-swift15-ninfer-dflash2-c4-262k` |
| Hardware | `Primary Node` (`2x RTX PRO 6000 Blackwell Workstation`, `96 GiB` each); `Secondary Node` (`1x RTX 5090`, `32 GiB`, separate view) |
| Runtime | Patched Flare `1P1D` (`736ed84`) + Selene (`16G+6G`) + Anvil Serving `prefill_offload` (`5d709c987`); vs Flare v0.5.3, TensorFold EXL3, NInfer |
| Recipe | [`configuration-reconstruction.json`](2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark-evidence/configuration-reconstruction.json) (`Primary Node` / `Secondary Node` reconstructed configs) |
| Measurement path | Online router-mediated concurrency/context sweeps plus routed Pi, Hermes, and OpenClaw client checks |
| Contract | Promoted `llm.primary`: `1,048,576` context, `65,536` max output, `C16`; `llm.secondary`: `262,144` context, `C2` cap |
| Evidence | `functional`, `capacity`, `quality`, `routed-client-acceptance`; 51 capacity runs + `context`/`aider`/`SWE` suites |
| Decision | User-authorized `current`, `promoted` (`Inkling-2-Mini-FLARE` `1P1D`); `GLM-5.3-Flash` `TP2` retained as rollback |

| Headline measurement | Local result | Conditions |
|---|---:|---|
| `Mixed C8` decode speed & tail (`1P1D`) | `200.8 tok/s` dec p50 (`5.85 ms` ITL p95) | `16/16`, `--ctx-tokens 0`, `n=16` (vs `157.6 tok/s` / `8.55 ms` `2x TP1` `15/16`, `137.6 tok/s` / `13.13 ms` GLM-5.3) |
| `4K C16` aggregate throughput (`1P1D`) | `1,516.6 tok/s` | `32/32`, `max_tokens=4096`, `response_words=80`, `n=32` |
| `C1` max safe context (`1P1D` & `2x TP1`) | `960,000` tokens (`2/2`) | Both Flare stacks `2/2` (`2x TP1` `1.97–1.98x` faster at `768K–960K` `C1` and `1.95x` faster `524K` needle); `6.74 GiB` vs `41.77 GiB` RSS |
| `Secondary Node` mixed saturation cap | `Mixed C2` `8/8` (`C4` `6/12` FAIL) | `282,112`-token KV pool exhausted at `C4`/`C8`, establishing `max_concurrency = 2` on `llm.secondary` |

**Why it matters:** Disaggregated `1P1D` with `prefill_offload` triples safe context (`960K` vs `310K` GLM-5.3) and cuts mixed-context `p95` inter-token tail latency from `8.55–13.13 ms` down to `5.85 ms` while post-promotion `pool_only()` bounds live RSS to `41.77 GiB`.

**Important caveat:** Capacity runs use small samples (`n=2..32`, nearest-rank `p50/p95`), `T1`/`T2` (`nothink`) used `--max-tokens 1024` vs `4096` for `T3`/`T4`, `SWE` `scout` hit the `60`-step limit on `4/5` `1P1D` tasks (`1/1` graded, `1/5` overall vs `3/3`, `3/5` on `2x TP1`), and RTX 5090 results must not be extrapolated to RTX PRO 6000.

Artifact manifest: [`artifact-manifest.json`](2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark-evidence/artifact-manifest.json) · Evidence index: [`README.md`](2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark-evidence/README.md) · Publication summary: [`publication-summary.md`](2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark-evidence/publication-summary.md)

![Four-Stack and Flare 1P1D vs 2x TP1 Benchmark Comparison](2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark-evidence/graphs/four-stack-comparison.svg)

## Executive summary

We evaluated **four distinct serving stacks** end to end across fixed `4K` concurrency sweeps (`C1..C16`), mixed-context saturation (`Mixed C2/C4/C8`), `C1` max-context ladders (`32K..960K`), deterministic context needle checks (`250K/262K/524K`), Aider Polyglot (`Go` `alphametics` and `Python` `affine-cipher`), and a 5-task offline `SWE-bench_Verified` `scout` (`60`-step agent cap):

| Stack | Model / Artifact | Hardware / Topology | Engine / Router Control | Advertised Context | Router Concurrency |
|---|---|---|---|---:|---:|
| **T1 GLM-5.3 TP2** | `AxonZeta/GLM-5.3-Flash-AZ-Focus-EXL3` | `Primary Node` (`2x RTX PRO 6000`, `TP2`) | TensorFold EXL3 + DFlash2 (`fp8` KV, `--parallel 4`) | `327,680` | `4` |
| **T2 Swift-1.5 27B** | `qwen38-swift15-ninfer-dflash2-c4-262k` | `Secondary Node` (`1x RTX 5090`, `32 GiB`) | NInfer + DFlash2 (`282,112` KV token budget) | `262,144` | `4 -> 2` *(capped)* |
| **T3 Flare 1P1D** | `JMNI-Labs/Inkling-2-Mini-FLARE` | `Primary Node` (`GPU0 Prefill + GPU1 Decode`) | Patched Flare `1P1D` (fork PR `#1/#2`) + Selene (`16G+6G`) + Anvil Serving `prefill_offload` (`min_body_bytes=8192`) | `1,048,576` | `16` |
| **T4 Flare 2x TP1** | `JMNI-Labs/Inkling-2-Mini-FLARE` | `Primary Node` (`2x TP1` replicas) | Stock Flare v0.5.3 + Anvil Serving `round_robin` (`model_identity=true`) | `1,048,576` | `32` (`16`/replica) |

Following user authorization, **`T3` (`Inkling-2-Mini-FLARE` `1P1D`) is promoted to `current` primary** (`llm.primary`, `llm.auxiliary`, `vision.general`, `vision.ocr`) with `1,048,576` context and `C16` concurrency, and **`T2` (`llm.secondary` on `Secondary Node`) is capped at `max_concurrency = 2`** after failing mixed long-context concurrent requests at `C4`/`C8`. Incumbent `T1` (`GLM-5.3-Flash-AZ-Focus-EXL3` `TP2`) remains retained as rollback.

## Fixed `4K` concurrency sweeps (`response_words=80`)

All `T1`/`T2` (`nothink`) capacity runs used `--max-tokens 1024`; `T3`/`T4` used `--max-tokens 4096` because Inkling 2 Mini emits `~300–1,300+` reasoning tokens before visible text (`completion_tokens p50 = 1,021–1,829` on `4K` and `Mixed` runs; `131K–960K` `C1` runs span `500–1,499`). Under `--max-tokens 1024`, `T2` default thinking exhausted reasoning tokens (`0/6..0/12`, `1/16`), so `T2` `4K`, mixed, and ladder capacity runs used `--thinking-mode disabled`. All `p50`/`p95` metrics use the harness's one-based nearest-rank estimator `ceil(p*n/100)`.

| Stack | Concurrency (`n`) | Completed | Wall (s) | TTFO p50 (s) | TTFT p50 / p95 (s) | Prefill p50 (tok/s) | Decode p50 (tok/s) | ITL p50 / p95 (ms) | Agg Output (tok/s) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **T1 GLM-5.3** | `C1` (`6`) | `6/6` | `12.1` | `0.60` | `0.73 / 0.85` | `4,924` | `506.2` | `1.96 / 2.35` | `360.4` |
| **T1 GLM-5.3** | `C2` (`8`) | `8/8` | `13.0` | `0.82` | `1.01 / 1.41` | `3,632` | `292.3` | `—` | `421.4` |
| **T1 GLM-5.3** | `C4` (`12`) | `12/12` | `16.0` | `1.32` | `1.72 / 5.37` | `2,075` | `140.3` | `6.65 / 10.14` | `447.9` |
| **T1 GLM-5.3** | `C8` (`16`) | `16/16` | `22.7` | `6.30` | `6.49 / 9.88` | `454` | `163.5` | `—` | `524.0` |
| **T1 GLM-5.3** | `C16` (`32`) | `32/32` | `50.1` | `19.32` | `19.66 / 23.15` | `153` | `170.2` | `5.85 / 8.02` | `549.4` |
| **T2 Swift-1.5 (`nothink`)** | `C1` (`6`) | `6/6` | `3.1` | `0.30` | `0.30 / 0.51` | `11,899` | `410.7` | `2.40 / 2.65` | `144.9` |
| **T2 Swift-1.5 (`nothink`)** | `C2` (`8`) | `8/8` | `3.4` | `0.36` | `0.36 / 0.67` | `9,886` | `158.6` | `—` | `181.0` |
| **T2 Swift-1.5 (`nothink`)** | `C4` (`12`) | `12/12` | `4.6` | `0.36` | `0.36 / 1.39` | `10,109` | `69.5` | `14.37 / 14.96` | `202.9` |
| **T2 Swift-1.5 (`nothink`)** | `C8` (`16`) | `16/16` | `6.1` | `1.82` | `1.82 / 2.85` | `1,994` | `69.3` | `—` | `205.5` |
| **T2 Swift-1.5 (`nothink`)** | `C16` (`32`) | `32/32` | `11.7` | `4.54` | `4.54 / 5.46` | `802` | `69.4` | `14.38 / 15.17` | `210.5` |
| **T3 Flare 1P1D (`4096`)** | `C1` (`6`) | `6/6` | `24.3` | `0.37` | `3.32 / 6.86` | `8,851` | `397.5` | `2.37 / 2.79` | `359.7` |
| **T3 Flare 1P1D (`4096`)** | `C2` (`8`) | `8/8` | `18.1` | `0.40` | `3.59 / 5.31` | `5,574` | `315.9` | `—` | `513.5` |
| **T3 Flare 1P1D (`4096`)** | `C4` (`12`) | `12/12` | `20.6` | `0.47` | `4.74 / 10.73` | `5,072` | `261.7` | `3.72 / 4.05` | `880.6` |
| **T3 Flare 1P1D (`4096`)** | `C8` (`16`) | `14/16` | `21.0` | `2.29` | `6.94 / 11.80` | `1,405` | `194.0` | `—` | `—` *(2 canary misses)* |
| **T3 Flare 1P1D (`4096`)** | `C16` (`32`) | `32/32` | `27.3` | `0.81` | `10.22 / 18.55` | `780` | `143.1` | `6.93 / 8.63` | **`1,516.6`** |
| **T4 Flare 2x TP1 (`4096`)** | `C1` (`6`) | `5/6` | `31.3` | `0.20` | `4.29 / 4.97` | `16,682` | `406.7` | `2.46 / 2.74` | `—` *(1 length@4096)* |
| **T4 Flare 2x TP1 (`4096`)** | `C2` (`8`) | `8/8` | `18.2` | `0.20` | `3.39 / 10.03` | `16,519` | `400.7` | `—` | `692.9` |
| **T4 Flare 2x TP1 (`4096`)** | `C4` (`12`) | `12/12` | `15.3` | `0.35` | `3.91 / 7.69` | `8,698` | `322.4` | `3.09 / 3.99` | **`1,060.0`** |
| **T4 Flare 2x TP1 (`4096`)** | `C8` (`16`) | `15/16` | `20.1` | `0.49` | `6.14 / 10.92` | `6,741` | `233.0` | `—` | `—` *(1 length@4096)* |
| **T4 Flare 2x TP1 (`4096`)** | `C16` (`32`) | `30/32` | `26.8` | `0.90` | `7.43 / 16.56` | `3,498` | `164.6` | `5.91 / 7.09` | `—` *(2 length@4096)* |

*(Note: Occasional `1–2` misses on T3 `C8` and T4 `C1`/`C8`/`C16` were all `4,096`-token length stops or `> 8,192`-character canary capture misses rather than engine errors; aggregate throughput is intentionally omitted by the harness when `completed != requests`.)*

## Mixed-context saturation (`--ctx-tokens 0`)

Under mixed prompt lengths sampling up to each deployment's configured context envelope, **`1P1D` (`T3`) isolated decode from prefill stalls**:

| Stack | Workload (`n`) | Completed | Wall (s) | TTFO p50 (s) | TTFT p50 / p95 (s) | Prefill p50 (tok/s) | Decode p50 (tok/s) | ITL p50 / p95 (ms) | Agg Output (tok/s) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **T1 GLM-5.3** | `Mixed C4` (`12`) | `12/12` | `85.5` | `8.75` | `9.23 / 62.29` | `2,486` | `129.3` | `6.47 / 10.70` | `85.7` |
| **T1 GLM-5.3** | `Mixed C8` (`16`) | `16/16` | `107.3` | `33.17` | `33.72 / 99.66` | `690` | `137.6` | `7.13 / 13.13` | `111.3` |
| **T2 Swift-1.5 (`nothink`)** | `Mixed C2` (`8`) | **`8/8`** | `75.2` | `8.96` | `8.96 / 25.43` | `5,146` | `13.1` | `72.90 / 90.96` | `9.3` |
| **T2 Swift-1.5 (`nothink`)** | `Mixed C4` (`12`) | **`6/12`** | `90.1` | `5.57` | `5.57 / 85.20` | `2,962` | `39.2` | `—` | FAIL (`SSE error`, KV full) |
| **T2 Swift-1.5 (`nothink`)** | `Mixed C8` (`16`) | **`12/16`** | `75.8` | `16.59` | `16.59 / 50.90` | `2,247` | `17.9` | `—` | FAIL (`SSE error`, KV full) |
| **T3 Flare 1P1D (`4096`)** | `Mixed C4` (`12`) | `12/12` | `33.5` | `4.48` | `8.81 / 16.81` | `5,188` | `265.6` | `3.73 / 4.99` | `437.2` |
| **T3 Flare 1P1D (`4096`)** | `Mixed C8` (`16`) | **`16/16`** | `51.8` | `11.34` | `16.30 / 37.01` | `2,026` | **`200.8`** | **`4.67 / 5.85`** | **`369.0`** |
| **T4 Flare 2x TP1 (`4096`)** | `Mixed C4` (`12`) | `12/12` | `28.6` | `2.68` | `7.47 / 16.45` | `9,921` | `237.4` | `4.17 / 6.53` | `483.3` |
| **T4 Flare 2x TP1 (`4096`)** | `Mixed C8` (`16`) | `15/16` | `45.4` | `5.77` | `14.56 / 27.30` | `4,790` | `157.6` | `6.34 / 8.55` | `—` *(1 length@4096)* |

Across Phase 2 `1P1D` validation, Selene recorded **`1,000` `ok` puts (`0` errors)**, **`1,647` `LookupOk` lookups**, and **`433` `Copied` KV pool claims**. On `Secondary Node`, `Mixed C2` completed `8/8`, whereas `Mixed C4` (`6/12`) and `Mixed C8` (`12/16`) exhausted its `282,112`-token KV pool, motivating `max_concurrency = 2` on `llm.secondary`.

## Max-context `C1` ladder (`32K` to `960K`)

| Context Rung | T1 GLM-5.3 (`327K`) TTFO / Decode | T2 Swift-1.5 (`262K`) TTFO / Decode | T3 Flare 1P1D (`1M`) TTFO / Decode | T4 Flare 2x TP1 (`1M`) TTFO / Decode |
|---:|---|---|---|---|
| **32,768** (`n=3`) | `4.80s / 482.2` (`3/3`) | `2.91s / 409.2` (`3/3`) | `1.56s / 386.0` (`3/3`) | `1.40s / 440.0` (`3/3`) |
| **131,072** (`n=2`) | `19.91s / 333.9` (`2/2`) | `23.83s / 364.7` (`2/2`) | `8.05s / 383.6` (`2/2`) | `7.67s / 351.7` (`2/2`) |
| **240,000 / 254,000** (`n=2`) | `—` | `68.40s / 323.3` (`2/2`) & `76.14s / 339.4` (`2/2`) | `—` | `—` |
| **262,144** (`n=2`) | `41.54s / 357.8` (`2/2`) | *(KV budget ceiling 282K)* | `20.94s / 333.3` (`2/2`) | `20.50s / 305.4` (`2/2`) |
| **310,000** (`n=2`) | `49.12s / 345.0` (`2/2`) | `—` | `27.07s / 304.6` (`2/2`) | `26.28s / 276.5` (`2/2`) |
| **524,288** (`n=2`) | *(exceeds 327K)* | *(exceeds 262K)* | `63.39s / 254.0` (`2/2`) | **`61.59s / 239.5`** (`2/2`) |
| **768,000** (`n=2`) | *(exceeds 327K)* | *(exceeds 262K)* | `232.34s / 227.2` (`2/2`) | **`117.62s / 227.8`** (`2/2`) |
| **960,000** (`n=2`) | *(exceeds 327K)* | *(exceeds 262K)* | `344.84s / 224.4` (`2/2`) | **`173.78s / 215.2`** (`2/2`) |

While `524K` `C1` was nearly matched (`61.59s` vs `63.39s`), stock `2x TP1` completed `768K` (`117.62s` vs `232.34s`) and `960K` (`173.78s` vs `344.84s`) **`1.97–1.98x` faster** because `1P1D` incurs Selene KV transfer overhead and keeps `d1` dedicated solely to decode.

## Software evaluation harnesses (`context`, `aider`, `SWE-bench_Verified`)

| Stack | `context` (`65K / 262K` or `250K`) | `context-524k` (`65K / 524K`) | `aider` Go (`alphametics`) | `aider` Py (`affine-cipher`) | `SWE-bench_Verified` (5-task `scout`, 60-step cap) |
|---|---|---|---|---|---|
| **T1 GLM-5.3** | `4/4` (`13.08s / 66.89s`) | `—` | `0/1` (`23.65s` model req) | `1/1` (`5.90s` model req) | `3/5` (`60.0%` graded & overall) |
| **T2 Swift-1.5 (`xhigh` SWE)** | `4/4` (`8.82s / 78.14s` at `250K`) | `—` | `1/1` (`14.63s` model req) | `1/1` (`9.67s` model req) | `2/3` graded (`66.7%`), `2/5` overall (`821.7s`; 2 `LimitsExceeded`) |
| **T3 Flare 1P1D** | `4/4` (`4.56s / 28.49s`) | `4/4` (`4.23s / 163.87s`) | `1/1` (`20.89s` model req) | `1/1` (`13.77s` model req) | `1/1` graded (`100%`), `1/5` overall (`841.3s`; 4 `LimitsExceeded`) |
| **T4 Flare 2x TP1** | `4/4` (`4.25s / 27.60s`) | **`4/4` (`4.39s / 84.04s`)** | `1/1` (`31.28s` model req) | `1/1` (`17.79s` model req) | **`3/3` graded (`100%`)**, **`3/5` (`60.0%`)** overall (`672.1s`; 2 `LimitsExceeded`) |

## Tradeoffs, host RAM, restoration, and promotion gate

- **`1P1D` (`T3`) vs `2x TP1` (`T4`):** `1P1D` delivers superior mixed-concurrency decode isolation (`Mixed C8`: `200.8 tok/s`, `5.85 ms` ITL p95 vs `157.6 tok/s`, `8.55 ms`) and `1,516.6 tok/s` aggregate throughput at `4K C16`, while `2x TP1` is `1.95x` faster on `524K` needle (`84.04s` vs `163.87s`), `1.97–1.98x` faster on `768K–960K` `C1` TTFO, and scored `3/5` vs `1/5` overall on the 60-step `SWE` scout using only `6.74 GiB` host RAM.
- **Post-promotion `pool_only()` hardening:** Phase 2 `1P1D` used `46.90 GiB` combined host RAM; initial live cutover measured `46.02 GiB` (`selene 22.06 + p0 13.73 + d1 10.23 GiB`, `28 GiB` host RAM free). Implementing `pool_only()` capture-buffer bounding and duplicate `X-Flare-Prefill-Only` HTTP `400` validation in fork commit `736ed84` reduced live RSS to **`41.77 GiB`** (`selene 22.06 + p0 12.14 + d1 7.569 GiB`, `37 GiB` host RAM available).
- **Restoration and client convergence:** Incumbent GLM-5.3 was restored cleanly after Phase 2 (`2026-12-03T21:51:37Z`, monitoring `active`, direct chat `"OK"`, router `RestartCount=0`), then promoted under user authorization to `Inkling-2-Mini-FLARE` `1P1D` (`2026-12-03T22:29:45Z`). Pi `models.json` replaced GLM-5.3 `chatTemplateKwargs` (`preserve_thinking`, which triggered Flare `HTTP 400`) with OpenAI `supportedReasoningEfforts` `["low", "medium", "high", "xhigh"]`; `Primary Node` and `Companion Node` Pi/Hermes live smokes passed, OpenClaw updated `llm.primary` to `1,048,576`, and post-`736ed84` routed Selene verification passed (`7,765` cached tokens, `0` puts errors).

## Key limitations

- Small capacity samples (`n=2..32`); nearest-rank `p50`/`p95` do not represent asymptotic tail distributions, and raw `p99` fields under `n < 100` are descriptive only.
- `T1`/`T2` (`nothink`) used `--max-tokens 1024`, whereas `T3`/`T4` used `--max-tokens 4096` to absorb thinking tokens.
- Hardware views stay separated: `Secondary Node` (`RTX 5090`) measurements must not be extrapolated to `Primary Node` (`RTX PRO 6000`).

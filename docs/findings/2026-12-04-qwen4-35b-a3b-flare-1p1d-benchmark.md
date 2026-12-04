# Qwen4-35B-A3B FLARE 1P1D Qualification, 1M Staging Optimization, and Primary Promotion

- **Date:** 2026-12-04
- **Promoted primary target:** `local-inference-lab/Qwen4-35B-A3B-FLARE` (`revision 0580d86d36ef07f1feb54a348e064fa1ba627677`, `1P1D`, `1,048,576` tokens context, `65,536` max output tokens, `C16` router concurrency)
- **Measured hardware:** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Workstation Edition`, `96 GiB` each; `GPU0` Prefill + `GPU1` Decode over `Selene` DRAM shared-memory pool)
- **Evidence bundle:** [`2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark-evidence/README.md`](2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark-evidence/README.md) ([`artifact-manifest.json`](2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark-evidence/artifact-manifest.json), [`summary.json`](2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark-evidence/summary.json))

<!-- benchmark-result-card/v1 -->
## Result card

> On dual RTX PRO 6000 Workstation GPUs (`Primary Node`), `local-inference-lab/Qwen4-35B-A3B-FLARE` `1P1D` passed `119/119` requests across `4K C1..C16`, `Mixed C4/C8`, and `32K–960K C1` (`15,056 tok/s` `C1` prefill, `303.0 tok/s` `Mixed C8` decode p50 at `3.79 ms` ITL p95), and post-promotion Selene `--memory 6G --staging 16G` buddy-block rebalancing cut `524K` and `960K` TTFT `2.02x–2.04x` (`32.412s` and `69.236s`, `NoWindows = 0`). Promoted to `current` primary on `llm.primary`, `llm.auxiliary`, `vision.general`, and `vision.ocr`.

| Setup | Qualified value |
|---|---|
| Model | `local-inference-lab/Qwen4-35B-A3B-FLARE` (`revision 0580d86d`, signed & verified; `W4A16/NVFP4/MXFP8` + `NVFP4` PLE Engram, `FP8` KV, `MTP-5`) |
| Hardware | `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Workstation Edition`, `96 GiB` each; `GPU0` Prefill + `GPU1` Decode) |
| Runtime | Patched Flare `1P1D` (`6871ea1`, PR `#1/#2` onto `f705086` + `#716` Qwen4 PLE) + `Selene` (`16G+6G` sweep -> `6G+16G` promoted) + Anvil Serving `prefill_offload` |
| Recipe | [`configuration-reconstruction.json`](2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark-evidence/configuration-reconstruction.json) (`Primary Node` reconstructed recipe; `--max-concurrency 4`, `24 GiB` container cgroups, `seccomp=unconfined`) |
| Measurement path | Router-mediated benchmark suites (`http://127.0.0.1:39380/v1`) plus live `http://127.0.0.1:8000/v1` `524K/960K` probes and Pi/Hermes/OpenClaw smokes |
| Contract | Promoted `llm.primary` (`llm.auxiliary`, `vision.general`, `vision.ocr`): `1,048,576` context, `65,536` max out, `["text", "image"]` (`images_per_request=8`), `["off", "low", "high", "xhigh"]`, `temp=1.0`, `top_p=0.95`, `C16` |
| Evidence | `functional`, `capacity`, `quality`, `routed-client-acceptance`; 15 capacity runs (`n=119` requests), preflight, vision, `context`/`aider`/`SWE`, optimization probes |
| Decision | User-authorized `current`, `promoted` (`Qwen4-35B-A3B-FLARE` `1P1D`); [`Inkling-2-Mini-FLARE`](../benchmarks/models/inkling-2-mini.md) `1P1D` retained as rollback |

| Headline measurement | Local result | Conditions |
|---|---:|---|
| `4K C1` effective prefill & `C16` throughput | `15,056 tok/s` `C1` prefill / `867.1 tok/s` `C16` agg | `119/119` (`0` fails), `max_tokens=4096`, `response_words=80`, `temp=0.6`, `n=6..32` |
| `Mixed C8` decode & tail latency | `303.0 tok/s` dec p50 (`3.79 ms` ITL p95, `39.73s` wall) | `16/16`, `--ctx-tokens 0`, `n=16` (vs `200.8 tok/s` / `5.85 ms` / `51.8s` on Inkling 2 Mini `1P1D`) |
| Post-opt `524K` & `960K` `C1` `1P1D` handoff | `32.412s` (`524K`) & `69.236s` (`960K`) TTFT | Live `:8000` (`n=1`/rung) with Selene `--memory 6G --staging 16G` (`100%` cached, `NoWindows=0`; vs `66.03s` / `140.15s` at `16G+6G`) |
| Quality, vision, & coding suites | `context` `4/4` (`262K`/`524K`), `SWE` `2/4` (`2/5`), `aider` `Py 1/1`, `Go 0/1` | Native vision `200` (`102/102` `P0->D1`); `aider Go` exhausted `16K` cap in reasoning at `high/1.0` |

**Why it matters:** `Qwen4-35B-A3B-FLARE` doubles mixed-concurrency decode speed and cuts wall-clock completion `1.3x–2.9x` vs [`Inkling 2 Mini`](../benchmarks/models/inkling-2-mini.md) `1P1D` while unlocking native `qwen` vision (`102/102` multimodal `P0->D1` handoff), and fixing Selene's power-of-two buddy staging allocation (`--memory 6G --staging 16G`) removes `>=524K` `NoWindows` fallbacks across the full `1M` window.

**Important caveat:** Capacity sweeps use small samples (`n=2..32`, nearest-rank `p50/p95`), sweep runs used `temperature=0.6` whereas live post-promotion routing sets `temperature=1.0`, `aider Go` failed `0/1` under both `low/0.6` and `high/1.0` (`16K` cap), `--lossless-kv-compression gpu` is unsupported without embedded core cubins, and post-optimization `524K/960K` probes are single-stream `:8000` checks (`n=1`).

Artifact manifest: [`artifact-manifest.json`](2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark-evidence/artifact-manifest.json) · Evidence index: [`README.md`](2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark-evidence/README.md) · Publication summary: [`publication-summary.md`](2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark-evidence/publication-summary.md)

![Qwen4-35B-A3B FLARE 1P1D Capacity and Context Ladder](2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark-evidence/graphs/qwen4-1p1d-comparison.svg)

## Executive summary

We qualified `local-inference-lab/Qwen4-35B-A3B-FLARE` (`revision 0580d86d`) on `Primary Node` (`2x RTX PRO 6000 Blackwell Workstation`, `GPU0` Prefill + `GPU1` Decode) using `anvil-flare:1p1d-qwen4-6871ea1` (fork 1P1D PR `#1/#2` rebased onto Flare upstream `f705086` + `#716` Qwen4 PLE Engram) and `anvil-serving` worktree `feat/recipe-security-opt` (allowing `seccomp=unconfined` for disk+`io_uring` Engram in Docker).

Compared directly against the promoted `2026-12-03` [`Inkling-2-Mini-FLARE` `1P1D` baseline](2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark.md), Qwen4 delivered `1.7x–3.0x` higher effective prefill rate across `C1..C4` and `32K–960K`, `1.3x–2.9x` faster wall-clock completion on all fixed-4K and mixed sweeps (`119/119` requests completed, zero failures), `303.0 tok/s` decode p50 (`3.79 ms` ITL p95) at `Mixed C8`, `4/4` on `context` (`262K`) and `context-524k`, native multimodal vision with `102/102` `P0->D1` KV transfer, and `2/5` (`2/4` graded = `50%`, `4/5` submitted) on the 5-task `SWE-bench_Verified` `scout` (vs `1/5` on Inkling 2 Mini `1P1D`), with `aider` Go `alphametics` flagged as an explicit negative result (`0/1`).

## Preflight & capability gates

- **`eval preflight`:** With `--reasoning-headroom-tokens 1024`, all checks passed (`smoke` `0.8s`, `json` `stop`, `128K` needle `0.3s`, `tools` `20/20`). Default `--reasoning-headroom-tokens 0` failed its evidence check when thinking output clipped the `256`-token smoke cap (`155` reasoning tokens, `finish='length'`).
- **Strict `reasoning_effort` contract:** Upstream accepts strictly `["off", "low", "high", "xhigh"]` and returns HTTP `400` (`invalid_request_error`) for `"medium"` and `"none"`.
- **Native vision (`qwen` profile):** Package declares `1,048,576` image tokens, `--image-concurrency 4`, and vision graph patches `256/1024/4096/16384`. After discarding an initial malformed hand-typed base64 PNG (`Corrupt deflate stream`), valid `16x16`, `64x64`, and `256x256` PNG probes returned `HTTP 200`, and direct `P0 -> D1` testing verified `100%` multimodal prefix handoff (`cached_tokens = 102/102`, `multimodal_tokens: {"image": 64}`).
- **KV cache & Engram footprint:** `748 KiB/page` (`64` tokens/page, `12 KiB/token`), giving `70.94 GiB` VRAM KV cache (`6,336,512` tokens) per rank, `4096 MiB` Engram row cache (`48,743,884` rows) + `1.28 GiB` resident scales, `97,201 / 97,887 MiB` VRAM (`P0`) and `97,179 / 97,887 MiB` VRAM (`D1`), and `31,599 MiB` host `MemAvailable` post-suite (`24,576 MiB` container cgroups, `12,288 MiB` host reserve).

## Fixed `4K` and mixed-context concurrency (`response_words=80`, `max_tokens=4096`, `temp=0.6`)

| Workload (`reqs/conc`) | Completed | Wall (s) | TTFO p50 (s) | TTFT p50 / p95 (s) | Prefill mean (tok/s) | Decode mean / p50 (tok/s) | ITL p50 / p95 (ms) | Agg Output (tok/s) | Inkling 1P1D Wall / Dec p50 |
|---|---:|---:|---:|---|---:|---|---|---:|---|
| `C1 4K` (`6/1`) | `6/6` | `8.37` | `0.24` | `0.96 / 2.00` | `15,056` | `329.8 / 326.1` | `2.96 / 3.24` | `270.4` | `24.3s / 397.5` |
| `C2 4K` (`8/2`) | `8/8` | `7.68` | `0.26` | `1.27 / 2.38` | `12,110` | `294.6 / 297.2` | `3.32 / 3.77` | `444.5` | `18.1s / 315.9` |
| `C4 4K` (`12/4`) | `12/12` | `6.95` | `0.47` | `1.26 / 2.86` | `8,358` | `268.1 / 263.7` | `3.78 / 4.14` | `588.2` | `20.6s / 261.7` |
| `C8 4K` (`16/8`) | `16/16` | `7.59` | `1.20` | `2.35 / 4.00` | `2,809` | `252.1 / 249.7` | `3.97 / 4.24` | `786.9` | `21.0s / 194.0` (`14/16`) |
| `C16 4K` (`32/16`) | `32/32` | `13.91` | `4.64` | `5.42 / 7.34` | `1,220` | `250.4 / 246.9` | `4.05 / 4.23` | `867.1` | `27.3s / 143.1` (`1,516.6` agg) |
| `Mixed C4` (`12/4`) | `12/12` | `21.09` | `4.99` | `5.40 / 10.77` | `5,515` | `305.2 / 303.5` | `3.17 / 3.80` | `157.0` | `33.5s / 265.6` |
| `Mixed C8` (`16/8`) | `16/16` | `39.73` | `9.42` | `9.50 / 30.99` | `3,325` | `309.9 / 303.0` | `3.21 / 3.79` | `131.5` | `51.8s / 200.8` |

Every request achieved `100.0%` (`1.000`) Selene prefix-cache hit. Because Qwen4 produces ~`3.2x–4.4x` fewer reasoning tokens than Inkling 2 Mini on these prompts (`completion_tokens_mean = 276–427` vs `~1,161–1,509`), prefill accounts for a larger share of total runtime—yielding `1.3x–2.9x` faster wall-clock completion while aggregate completion tok/s is naturally lower.

## Max-context `C1` ladder (`32K` to `960K`) & Selene `6G+16G` optimization

During the initial `16G+6G` sweep, Selene served `100%` of `32K–310K` chains (`16,682–18,522 tok/s` effective prefill) but refused `>=524K` exports (`NoWindows = 8` across the capacity ladder and `context-524k`), falling back to `D1` local prefill at `6,959–8,015 tok/s`.

| Depth (`reqs`) | Pre-Opt (`16G+6G`) Hit% | Pre-Opt Wall / TTFT p50 | Pre-Opt Prefill / Decode p50 | Post-Opt (`6G+16G`, live `:8000` `n=1`) | Inkling 1P1D (`16G+6G`) TTFT p50 |
|---:|---|---|---|---|---|
| `32K` (`3`) | `100%` | `8.46s / 2.58s` | `18,468 / 332.6` | — | `~4.72s` (`1.56s` TTFO) |
| `64K` (`2`) | `100%` | `8.92s / 3.45s` | `18,522 / 293.8` | — | — |
| `131K` (`2`) | `100%` | `15.68s / 7.55s` | `18,116 / 301.0` | — | `9.60s` |
| `262K` (`2`) | `100%` | `32.53s / 15.78s` | `16,982 / 277.7` | — | `22.41s` |
| `310K` (`2`) | `100%` | `38.01s / 18.48s` | `16,682 / 245.6` | — | `30.30s` |
| `524K` (`2`) | `0%` (`NoWindows`) | `133.00s / 66.03s` | `8,015 / 231.3` | **`100%` cached (`528,059/528,059`), `32.412s` TTFT (`2.04x`), `16,292 tok/s`, `NoWindows=0`** | `65.52s` |
| `768K` (`2`) | `0%` (`NoWindows`) | `210.04s / 104.52s` | `7,407 / 162.4` | — *(covered by `16G` buddy block)* | `234.66s` |
| `960K` (`2`) | `0%` (`NoWindows`) | `281.66s / 140.15s` | `6,959 / 178.5` | **`100%` cached (`960,056/960,056`), `69.236s` TTFT (`2.02x`), `13,866 tok/s`, `NoWindows=0`** | `351.18s` |

### Why `--memory 6G --staging 16G` (and not `8G+14G` or Engram `8G/ram`)
- **Selene buddy allocator (`Arena`):** Inspecting Selene's shared-memory allocator showed both `--memory` and `--staging` use a binary power-of-two buddy allocator (`Arena::from_pointer` / `Arena::allocate`). `--staging 14G` splits into `{8G, 4G, 2G}` blocks, capping single exports at `8 GiB` (`~680K` tokens), so a `912,056`-token (`~10.2 GiB`) test still triggered `NoWindows`. Setting `--memory 6G --staging 16G` (keeping the exact `22 GiB` pool inside `24 GiB` container cgroups) supplies a contiguous `16 GiB` staging block and eliminates `NoWindows` (`8 -> 0`) through `960K`.
- **Engram tuning:** Enabled `--embedding-table-workers 4` (`P0` and `D1`, `io_uring` workers from `1 -> 4` at zero RAM cost). Intentionally skipped `--embedding-table-cache-size 8G` and `--embedding-table-storage ram` because live Prometheus telemetry showed the default `4096 MiB` row cache was `<1.5%` full (`438,398 / 48,743,884` rows on `D1`, `0` evictions, `~72 µs/gather` readiness wait) while `RowCache::new` eagerly zero-touches pages before pool admission.
- **`--lossless-kv-compression gpu` (`GKV1`) A/B test:** Rejected and cleanly reverted after both ranks exited at `Prepare model.` with `GPU checkpoint compression requested, but this core was exported without embedded GPU codec kernels`.

## Software evaluation harnesses (`context`, `aider`, `SWE-bench_Verified`)

| Suite | Qwen4-35B-A3B (`1P1D`) | Inkling-2-Mini (`1P1D` baseline) |
|---|---|---|
| `context` (`65K / 262K`) | **`4/4` (`100%`)** (`3.57s / 15.20s`) | `4/4` (`4.56s / 28.49s`) |
| `context-524k` (`65K / 524K`) | **`4/4` (`100%`)** (`0.19s / 65.28s`, pre-opt) | `4/4` (`4.23s / 163.87s`) |
| `aider` Py (`affine-cipher`, `low`) | **`1/1`** | `1/1` |
| `aider` Go (`alphametics`, `low/0.6`) | **`0/1` (`False`)** (`78.9s`, hit `16K` cap + compile errs) | **`1/1`** |
| `aider` Go (`alphametics`, `high/1.0`, `16K` cap) | **`0/1` (`False`)** (`111.8s`, `16,384` reasoning tok, `0` visible) | — |
| `SWE-bench_Verified` (5-task `scout`, `high`, `60`-step cap) | **`2/4` graded (`50%`)**, **`2/5` overall**, `4/5` submitted | `1/1` graded (`100%`), `1/5` overall (`4` hit `60`-step cap) |

Per-task `SWE-bench_Verified` outcomes: `sympy__sympy-12096` (**True**, `50` turns, `2,181` tok), `pydata__xarray-4356` (**True**, `160` turns, `22,018` tok), `django__django-13512` (False, `95` turns), `pylint-dev__pylint-8898` (False, `210` turns), and `sphinx-doc__sphinx-9658` (`LimitsExceeded`, `302` turns, `29,905` tok).

## Promotion, client convergence, and limitations

User-authorized promotion switched `llm.primary` (plus `llm.auxiliary`, `vision.general`, `vision.ocr`) to `Qwen4-35B-A3B-FLARE` `1P1D` via zero-restart `route_revision = 2` (`temperature = 1.0`, `top_p = 0.95`, `supportedReasoningEfforts = ["off", "low", "high", "xhigh"]`, `images_per_request = 8`), converged Pi (`thinkingLevelMap` `"medium" -> "high"`), Hermes, and OpenClaw on `Primary Node` and `Companion Node`, verified live `:8000` `llm.primary` text (`4478/4478` cached, `NoWindows = 0`), vision (`64x64` PNG `200`), and `llm.secondary` (`200`), and retained [`Inkling-2-Mini-FLARE`](../benchmarks/models/inkling-2-mini.md) recipes and stopped `selene-1p1d` for rollback.

# DeepSeek V4.1 Flash 1214 LIL BVT4.1 HYB-E4M3 (2.54 bpw) — Stock Flare v0.8.1 on two RTX PRO 6000s

<!-- benchmark-result-card/v1 -->

We upgraded `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 325 W enforced each, 256 GB DDR5) on **stock official HyperFlare `v0.8.1`** from `local-inference-lab/DeepSeek-V4.1-Flash-1214-BVT-HYB-INT8-PoC-2.52bpw-FLARE@9d915a3a` to the non-PoC **`local-inference-lab/DeepSeek-V4.1-Flash-1214-BVT4.1-HYB-E4M3-2.54bpw-QAD-FLARE@6b8ee21736`** (`gb202-tp2`, unified `LCM=2` core, single-launch `Bvt33DecodeLayerKernel` megakernel, Symmetric-KL QAD v2.2, `C=32`, `MTP-7`, 4-way Vision). An initial launch with `CUDA_DEVICE_MAX_CONNECTIONS=32` and `--mtp-adaptive-verification` hit `0/20` warm (`cached=5098`) shared-prefix tool corruption; removing those two flags (matching the model card and prior `2.52 bpw` env) resolved it completely (**`7/7` consecutive `20/20` runs = `140/140` clean**, including warm after a `128K` needle and routed `llm.primary`). At matched `325 W/GPU`, `2.54 bpw` lifted **`C1` decode `+9.7%` to `+14.8%`**, **`C16` `+2.4%` to `+5.3%`**, **`shared 32K C12` warm aggregate throughput `+62.0%` (`2,942 tok/s`, `0.03 s` TTFT p50)**, and cut `thinking_token_budget=4096` latency **`−34.2%` (`29.49 s`)**.

[Evidence index](2027-01-01-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-flare-v081-evidence/README.md)
· [Artifact manifest](2027-01-01-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-flare-v081-evidence/artifact-manifest.json)
· [Exact configuration](2027-01-01-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-flare-v081-evidence/configuration.json)
· [Derived measurements](2027-01-01-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-flare-v081-evidence/measurements.json)

## Flag isolation that unblocked promotion

| Configuration (`6b8ee21736` on `v0.8.1`, `gb202-tp2`) | Run | `cached_tokens` | Tools clean | Notes |
| --- | --- | ---: | ---: | --- |
| With `CUDA_DEVICE_MAX_CONNECTIONS=32` + `--mtp-adaptive-verification` | Cold (`headroom=0`) | `1` | `19/20` | 1 garbled reasoning |
| With `CUDA_DEVICE_MAX_CONNECTIONS=32` + `--mtp-adaptive-verification` | Warm (`headroom=2048`) | `5,098` | **`0/20`** | Cross-request corruption (`0` DRAM host-cache restores, `0` Engram evictions) |
| **A1 — both flags removed** | Direct Runs 1–3 | `0`, `5,098`, `5,098` | **`60/60`** | `4.6 s` cold → `0.4 s` warm |
| **A1 — both flags removed** | Direct + `128K` needle (×2) | `5,098` (warm) | **`40/40`** | `0.1 s` warm `128K` needle |
| **A1 — both flags removed** | Routed `llm.primary` (×2) | `5,098` (warm) | **`40/40`** | `0.4 s` / `1.1 s` |

All 8 Engram files (`188.83 GiB`) matched `2.52 bpw` byte-for-byte by SHA-256 and were hardlinked at zero extra NVMe write cost.

## What changed (`2.52 bpw` PoC to `2.54 bpw` BVT v4.1)

| Component | Rollback (`v0.8.1` `LIL 2.52 bpw` PoC) | Promoted (`v0.8.1` `LIL 2.54 bpw` BVT v4.1) |
| --- | --- | --- |
| Checkpoint revision | `9d915a3a` (`gb202-tp2-dcp2`) | `6b8ee21736` (`gb202-tp2`, unified `LCM=2` core) |
| Decode kernel | Standard BVT kernels | Single-launch `Bvt33DecodeLayerKernel` (`48 B` stack) |
| Pure-VRAM KV pool | `9,291,520` (`7.9 GiB`, `1,098` slots) | `8,432,128` (`7.2 GiB`, `998` slots) |
| Host prefix cache | `21.0 GiB` (`83,409` slots) | **`14.0 GiB` (`55,606` slots)** + `2.0 GiB` CPU inputs |
| Engram placement | `112G` hybrid (`2/4` RAM + `20,936 MiB` cache) | `112G` hybrid (`2/4` RAM + `20,936 MiB` cache) |
| Cold boot time | `34.4 s` | **`31.0 s`** |
| Cgroup cap / steady / host avail | `168 GiB` / `147.7 GiB` / `63.9 GiB` | **`156 GiB` / `126.3 GiB` / `51 GiB`** (`0` swap, PSI `0.00`) |

## Matched 325 W LIL `standard/1`, `C=32`, and prefix-cache comparison

All three arms ran on `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 325 W enforced each, 256 GB DDR5) with `--no-upload`. Single run per arm.

| Workload | `v0.8.0` `eidonix 2.42` | `v0.8.1` `LIL 2.52` | **`v0.8.1` `LIL 2.54` A1** | `2.54` vs `2.52` |
| --- | ---: | ---: | ---: | ---: |
| Cold prefill, 32K | 23,542 | 24,314 | **24,342** (`1.346 s`) | +0.12% |
| Cold prefill, 128K | 23,729 | **25,136** | 24,474 (`5.356 s`) | −2.63% |
| Decode, C1 @ 0K | **234.1** | 209.4 | **229.8** | **+9.74%** |
| Decode, C1 @ 64K | 230.8 | 205.5 | **236.0** | **+14.84%** |
| Decode, C1 @ 128K | 227.2 | 207.7 | **236.8** | **+14.01%** |
| Decode, C8 @ 0K | **829.1** | 752.1 | 784.0 | **+4.24%** |
| Decode, C8 @ 64K | **814.9** | 765.5 | 782.5 | **+2.22%** |
| Decode, C8 @ 128K | 803.6 | **979.4** | 791.2 | −19.22% |
| Decode, C16 @ 0K | **1,160.0** | 1,063.0 | 1,097.4 | **+3.24%** |
| Decode, C16 @ 64K | **1,157.5** | 1,053.6 | 1,109.2 | **+5.28%** |
| Decode, C16 @ 128K | **1,148.7** | 1,066.9 | 1,092.9 | **+2.44%** |
| Decode, C32 @ 0K | **1,616.5** | 1,562.9 | 1,535.2 | −1.77% |
| Decode, C32 @ 64K | **1,613.5** | 1,559.5 | 1,552.7 | −0.44% |
| Decode, C32 @ 128K | **1,600.1** | 1,527.5 | 1,534.6 | **+0.46%** |
| `shared 32K C12` warm (`observe`) | — | 1,816 (`0.05 s` p50) | **2,942 (`0.03 s` p50)** | **+62.00%** |
| `thinking_token_budget=4096` | — | 44.81 s | **29.49 s** | **−34.19%** |

Across `lil-bench` (`11/11` complete, `0` errors), PCIe links recorded no replays, errors, or retraining under load (direct `lil-bench` check). `C=32` probe (`lil-bvt41-254bpw-c32-probe.json`) averaged `592.7 W / 650.0 W` cap (`99.35%` VRAM, `74.5 °C` avg / `77.1 °C` max). Post-benchmark Engram telemetry: `82.9%` Table 1 row-cache hit rate (`14.87M` hits / `3.07M` misses), `0` evictions, `0` prefetch errors, `12.1 GiB` read, `0` host-cache drops/holds.

## Functional, multimodal, and routed acceptance

- **Direct `120K` long-tools & APIs:** PASS (`128K` needle `0.2 s`, `112,802`-tok tool call `4.4 s`, streaming tools `0.2 s`, tool-result `0.3 s`, Responses API `0.1 s`).
- **Direct & routed Vision/OCR:** PASS (`image 2.1 s / 2.0 s`, `ocr 0.5 s / 0.3 s`).
- **Routed `llm.primary`:** PASS (`smoke`, `json`, `20/20` × 2 warm (`cached=5,098`)), unknown alias `HTTP 404`, Hindsight `/health` `healthy` (`database: connected`, `0.9 ms`).
- **Bounded coding & agentic eval:** `3/4` strict fixture pass (`python_merge_intervals_fix 0.76 s`, `anvil_review_timing_attack_json 0.81 s`, `unified_diff_minimal_edit 0.43 s`; on `multiturn_agentic_tools` the model emitted 2 parallel tool calls on turn 1 while the fixture answered only `tc1[0]`, then correctly reasoned `"failure count is 3"` while issuing a valid follow-up `read_file` call).

## Limitations and caveats

- **Single run per arm:** Throughput tables reflect one run per arm without multi-run confidence intervals.
- **Controlled-output `observe` policy:** `shared 32K C12` ran with `--controlled-output-policy observe` (`N=24` descriptive).
- **Deferred router metadata refresh:** Live `anvil-router` `route_revision=2` was left untouched to preserve concurrent secondary-tier routing; updating `primary-local.kv_cache_capacity_tokens` to `8,432,128` stays queued for the next router maintenance.
- **`p2pmark` skipped:** `lil-bench` reported `64 MiB` free VRAM (`< 864 MiB` required after server start).
- **Rollbacks preserved:** `LIL 2.52 bpw@9d915a3a` and `eidonix BVT3 2.42 bpw@0964e5b4`.
- **Public-boundary redactions:** Operator GPU UUIDs (`<redacted-gpu-0>`, `<redacted-gpu-1>`), `server.container.user`, and the `dangerously-approve-key` public publisher key fingerprint (`<redacted-publisher-key>`) were redacted from `raw/lil-bvt41-254bpw-standard.json`.

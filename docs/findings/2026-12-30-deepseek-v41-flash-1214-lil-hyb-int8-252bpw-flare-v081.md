# DeepSeek V4.1 Flash 1214 LIL BVT-HYB-INT8 (2.52 bpw) — Stock Flare v0.8.1 on two RTX PRO 6000s

<!-- benchmark-result-card/v1 -->

We upgraded `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 325 W enforced each, 256 GB host RAM) from stock HyperFlare `v0.8.0` serving `eidonix/DeepSeek-V4.1-Flash-1214-BVT3-2.42bpw-TP2-FLARE@0964e5b4` to **stock official HyperFlare `v0.8.1`** (closes upstream `#1594`) serving **`local-inference-lab/DeepSeek-V4.1-Flash-1214-BVT-HYB-INT8-PoC-2.52bpw-FLARE@9d915a3a`** (`gb202-tp2-dcp2`, `C=32`, 1,024-step QAD v2.1, INT8 fused-norm dense + BVT experts, `MTP-7`, 4-way Vision). Pairing `v0.8.1` with **`112G` hybrid Engram** (Table 0 `97.3 GiB` resident in RAM + `20,936 MiB` row cache for Table 1) **cut NVMe Engram reads by `~80%`** (`74.2 GiB` over `7h` ≈ `~254.6 GiB/day` vs `~1.26 TB/day` previously; **`91.86%`** Table 1 row-cache hit rate overnight, `0` evictions), while re-enabling **`24G` host prefix cache** (`21.0 GiB` / `83,409` slots) delivered **`100.0%` warm hit rate** at `32K` `C=12` (`0.05 s` TTFT p50, **`1,816` agg output tok/s**, `15.2×` faster than cold `27.3 s`).

[Evidence index](2026-12-30-deepseek-v41-flash-1214-lil-hyb-int8-252bpw-flare-v081-evidence/README.md)
· [Artifact manifest](2026-12-30-deepseek-v41-flash-1214-lil-hyb-int8-252bpw-flare-v081-evidence/artifact-manifest.json)
· [Exact configuration](2026-12-30-deepseek-v41-flash-1214-lil-hyb-int8-252bpw-flare-v081-evidence/configuration.json)
· [Derived measurements](2026-12-30-deepseek-v41-flash-1214-lil-hyb-int8-252bpw-flare-v081-evidence/measurements.json)

## What changed (v0.8.0 + eidonix 2.42 bpw to v0.8.1 + LIL 2.52 bpw)

| Component | Rollback (`v0.8.0` `eidonix` BVT3 `2.42 bpw`) | Promoted (`v0.8.1` `LIL` BVT-HYB-INT8 `2.52 bpw`) |
| --- | --- | --- |
| Checkpoint revision | `0964e5b4` (zero-QAD PTQ) | `9d915a3a` (1,024-step QAD v2.1, INT8 dense + BVT experts) |
| Flare image digest | `sha256:c76729b2...` (stock `v0.8.0`) | `sha256:edfc8d14...` (stock `v0.8.1`, `#1594` closed) |
| Concurrency / DCP | `C=32` / `DCP=2` | `C=32` / `DCP=2` |
| Pure-VRAM KV pool | `19,107,328` (`16.0 GiB`, `2,259` slots) | `9,291,520` (`7.9 GiB`, `1,098` slots) |
| Host prefix cache | `0 GiB` (disabled for `#1594`) | **`21.0 GiB` (`83,409` slots)** + `3.0 GiB` CPU inputs |
| Engram placement | `64G` disk row cache (`0` tables in RAM) | **`112G` hybrid** (`2/4` shards / Table 0 `97.3 GiB` in RAM + `20,936 MiB` row cache) |
| Cold boot time | `21.2 s` | `34.4 s` (populates `97.3 GiB` Table 0 into RAM) |
| Cgroup steady / host avail | `77.52 GiB` / `138.6 GiB` | `147.7 GiB` (`168.0 GiB` cap, `0` swap) / **`63.9 GiB`** |

All 8 Engram files (`188.8 GiB`) matched `eidonix/BVT3` byte-for-byte by SHA-256 and were hardlinked at zero extra NVMe cost. Full `--embedding-table-storage ram` (`189.0 GiB` + `24 GiB` prefix cache + runtime ≈ `221 GiB`) does not fit safely inside `246.6 GiB` usable host RAM; promoting Table 0 (`97.3 GiB`) into RAM plus a `20.4 GiB` row cache for Table 1 leaves `> 63 GiB` `MemAvailable` with `0.00` memory pressure.

## Matched 325 W LIL `standard/1` and `C=32` comparison

Both arms ran on `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 325 W enforced each, 256 GB host RAM) with `--no-upload`. Single run per arm.

| Workload | `v0.8.0` `eidonix` `2.42 bpw` tok/s | **`v0.8.1` `LIL` `2.52 bpw` tok/s** | Delta |
| --- | ---: | ---: | ---: |
| Cold prefill, 32K | 23,542 (`1.392 s`) | **24,314** (`1.348 s`) | **+3.28%** |
| Cold prefill, 128K | 23,729 (`5.524 s`) | **25,136** (`5.214 s`) | **+5.93%** |
| Decode, C1 @ 0K | 234.1 | 209.4 | −10.55% |
| Decode, C1 @ 64K | 230.8 | 205.5 | −10.96% |
| Decode, C1 @ 128K | 227.2 | 207.7 | −8.58% |
| Decode, C8 @ 0K | 829.1 | 752.1 | −9.29% |
| Decode, C8 @ 64K | 814.9 | 765.5 | −6.06% |
| Decode, C8 @ 128K | 803.6 | **979.4** | **+21.88%** |
| Decode, C16 @ 0K | 1,160.0 | 1,063.0 | −8.36% |
| Decode, C16 @ 64K | 1,157.5 | 1,053.6 | −8.98% |
| Decode, C16 @ 128K | 1,148.7 | 1,066.9 | −7.12% |
| Decode, C32 @ 0K | 1,616.5 | 1,562.9 (`353 ms` / `20 ms`) | −3.32% |
| Decode, C32 @ 64K | 1,613.5 | 1,559.5 (`467 ms` / `20 ms`) | −3.35% |
| Decode, C32 @ 128K | 1,600.1 | 1,527.5 (`518 ms` / `20 ms`) | −4.54% |

All `11/11` `standard/1` cells and `3/3` `C=32` cells completed with `0` errors, `0` loops, and `0` PCIe replays/AER errors.

## Prefix-cache, NVMe Engram, and use-case results

### `24G` host prefix cache (`observe` cells, `N<100` descriptive)

| Cell | Completed | Elapsed | TTFT p50 / p95 | Agg out tok/s | Avg cached prompt |
| --- | ---: | ---: | ---: | ---: | ---: |
| `unique 4K C16` (canaries) | 40/40 | 3.2 s | 0.22 s / 1.40 s | **1,784** | 85.0% |
| `shared 32K C12` cold | 24/24 | 27.3 s | 5.37 s / 26.88 s | 122 | 33.3% |
| `shared 32K C12` warm | 24/24 | **1.8 s** | **0.05 s / 0.58 s** | **1,816** | **100.0%** |

Across `7h` live operation plus the full overnight suite, `flare_host_cache_dropped_total = 0`, `flare_host_cache_held_total = 0`, and `flare_engram_row_cache_evictions_total = 0` (`11.38 GiB` of `21.0 GiB` warm cache populated; Table 1 row cache hit rate `91.86%` across `+21.54M` hits / `+1.91M` misses, only **`+8.46 GiB`** NVMe disk read across the entire overnight suite).

### Thinking-budget & loop-resistance matrix (complex concurrent WAL review prompt)

| Configuration | Elapsed | Finish | Reasoning tok | Content chars | Budget cuts |
| --- | ---: | --- | ---: | ---: | ---: |
| `effort=low`, unset | 39.02 s | `stop` | 3,807 | 23,723 | 0 |
| `effort=medium`, unset | 59.04 s | `stop` | 9,240 | 17,189 | 0 |
| **`effort=medium`, `budget=4096`** | **44.81 s** | `stop` | **4,096** | **26,652** | **1** |
| `effort=high`, `budget=8192` | 54.31 s | `stop` | 7,758 | 19,393 | 0 |

### Functional, long-context, multimodal, and coding/agentic gates

- **Direct core preflight:** PASS (`smoke 0.9 s`, JSON ok, `128K needle 0.2 s` warm, `20/20 tools 0.7 s`).
- **Long-context tools & APIs (`>=100K`):** PASS (`128K needle 0.3 s`, **`112,802`-token tool call `4.4 s`**, streaming tool call `0.2 s`, tool-result continuation `0.4 s`, Responses API `0.2 s`).
- **Vision/OCR:** PASS (`image 3.0 s`, `ocr 1.1 s`).
- **Repeated `32K` quality (`effort=low`):** **`9/9` PASS** (`0` truncations, `0` loops).
- **`v0.8.1` feature probes:** PASS (`cache_salt` cold `0/6254 0.306 s` → warm `6254/0 0.027 s` → isolated `0/6254 0.302 s`; Codex Remote Compaction V2; DSML `tool_choice`; `thinking_token_budget: 256` exact enforcement).
- **Bounded coding & agentic eval:** **`4/4` PASS** (`python_merge_intervals_fix 0.49 s`, `anvil_review_timing_attack_json 0.56 s`, `unified_diff_minimal_edit 0.85 s`, `multiturn_agentic_tools 2.83 s` 3 turns).
- **Router clamping fix:** Cleared `extra_body_defaults` (`temperature=0.6`, `top_p=0.95`) via hot update (`route_revision 0→1`, `RestartCount=0`); clamping delta across routed acceptance + no-sampling curl was **`temperature +0`, `top_p +0`**.

## Limitations and caveats

- **Single run per arm:** Throughput tables reflect one run per arm without multi-run confidence intervals.
- **Controlled-output `strict` vs `observe`:** Initial `strict` runs rejected `35/40` (`unique`) and `37/40` (`shared`) for exact word-count mismatch (`129–139` tokens vs exact `128` words); `observe` runs retain complete latency and throughput metrics.
- **Coding/agentic scope:** External Aider Polyglot / SWE-bench jobs were not prepared locally; the 4-task suite is a bounded direct-endpoint proxy for `pi` / `anvil-review` workflows.
- **Overnight router custody loop (`2026-12-31T11:58:43Z`):** An unrelated restart timed out draining 3 threads (`20.0 s`) and left `anvil-router` in `KeyStoreError: router container custody unavailable`. The Flare backend remained healthy throughout; cosmetic router metadata refresh and fleet harness convergence remain `harness_convergence_pending` until custody recovery.
- **Rollback preserved:** Dec 29 stock `v0.8.0` + `eidonix/DeepSeek-V4.1-Flash-1214-BVT3-2.42bpw-TP2-FLARE@0964e5b4`.

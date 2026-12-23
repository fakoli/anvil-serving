# DeepSeek V4.1 Flash 1214 BVT v3.1 (2.42 bpw) — Patched Flare v0.7.10 on two RTX PRO 6000s

<!-- benchmark-result-card/v1 -->

We evaluated two `BVT v3.1` (`2.42 bpw`) `DeepSeek-V4.1-Flash-1214` cores back-to-back on `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 300 W each, 256 GB host RAM) using HyperFlare `v0.7.10` (`94820e10a3`): **`eidonix/DeepSeek-V4.1-Flash-1214-BVT3-2.42bpw-TP2-FLARE`** (`0964e5b4`, `DCP=2`, `C=32`, Blackwell PDL barrier fix) and **`jcartu/WARMIND-1214-BVT31-DUO-v3.5-TP2-FLARE-gb202`** (`23445530`, `DCP=1`, `C=16`, live DUO steering). Against the December 20 `TrellisMX 2.35 bpw` QAD incumbent on Flare `v0.7.7`, **`eidonix` BVT3 raised `C=8`/`C=16` decode by `+34.7%` to `+40.1%`**, raised **`C=1` decode by `+9.0%` to `+12.3%`**, added **`C=32` sustained decode at `1,500–1,525 tok/s`** flat through `128K`, and **expanded pure-VRAM KV capacity by `+84.9%`** (`18,961,664` vs `10,252,672` tokens) while passing native vision/OCR and `9/9` repeated `32K` quality checks. Following owner approval, we rebased our 14-line `cache_gpu_n`/`cache_host_n` timing patch onto Flare `v0.7.10` (`22ca7b2d8b`) and promoted `eidonix` BVT3 to `primary-local`, retaining the December 20 `v0.7.7` QAD recipe for rollback.

[Evidence index](2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710-evidence/README.md)
· [Artifact manifest](2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710-evidence/artifact-manifest.json)
· [Exact configuration](2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710-evidence/configuration.json)
· [Derived measurements](2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710-evidence/measurements.json)

This December 23, 2026 finding follows the [December 20 Flare `v0.7.7` runtime upgrade](2026-12-20-deepseek-v41-flash-1214-qad-flare-v077.md). Evaluation arms addressed isolated loopback endpoints (`127.0.0.1`), followed by baseline restoration and then owner-authorized promotion with direct, cache-patch, and routed `llm.primary` + `vision.general` acceptance.

## What changed (v0.7.7 to v0.7.10 and 2.35 bpw QAD to BVT v3.1 2.42 bpw)

| Component | Rollback (`v0.7.7` `2.35 bpw` QAD) | Promoted (`v0.7.10` `eidonix` BVT3) | Challenger (`v0.7.10` `WARMIND` BVT3.1 DUO) |
| --- | --- | --- | --- |
| Checkpoint revision | `41a528b8` (`TrellisMX 2.35 bpw` QAD) | `0964e5b4` (`BVT v3.1 2.42 bpw`, PDL fix) | `23445530` (`BVT v3.1 2.42 bpw` + DUO v3.5) |
| Flare image digest | `sha256:23a76db8...` (`v0.7.7` + `ff8441ea`) | `sha256:449388c6...` (`v0.7.10` + `22ca7b2d8b`) | `sha256:e5072b3e...` (stock `v0.7.10` eval) |
| Concurrency / DCP | `C=16` / `DCP=1` | **`C=32` / `DCP=2`** | `C=16` / `DCP=1` |
| Pure-VRAM KV pool | `10,252,672` (`17.1 GiB`) | **`18,961,664`** (`15.9 GiB`, **`+84.9%`**) | `8,696,960` (`14.5 GiB`, `-15.2%`) |
| Routine boot time | `23.1s` | `23.5s` *(excl. one-time `--verify-weights`)* | `28.1s` *(excl. `71.9s` `--verify-weights`)* |
| Cgroup RAM steady / peak | `77.73 / 77.77 GiB` | `77.82 / 77.82 GiB` (`0` OOM, `0` swap) | `78.91 / 117.43 GiB`* (`0` OOM, `0` swap) |
| Live DUO `core_parameters` | None | None | `steering_scale`, `atlas_stir_scale`, `atlas_stir_tool` |

*\*Peak cgroup bytes on the staging evaluation arms include reclaimable page cache from `--verify-weights` reading ~364 GiB through the container; host `MemAvailable` stayed at `90.71–90.76 GiB` (matching the `92.24 GiB` baseline).*

Key HyperFlare `v0.7.8`–`v0.7.10` upgrades folded into the promoted runtime:

- **Closes upstream `#1277` caveat:** `v0.7.9` `#1299` (TCP dead-peer detection and HTTP write-stall handling) and `v0.7.10` `#1326` (bounded HTTP/WebSocket timeouts, image admission, and origin checks).
- **Serving & memory efficiency:** `#1117` overlapped two-tier VMM KV migration and shared host backing, `#1247` Selene split `io_uring` read lanes for disk Engram/prefix I/O, `#1272` glibc heap arena trimming, `#1264` `thinking_token_budget` enforcement, `#1295`/`#1323` Blackwell Mercury cubin dead-kernel pruning, `#1296` `IncrementalDecoder` ByteFallback fix, and `#1348` `flare plan`.
- **Production settings applied:** `--max-concurrency 32`, `--mtp-draft-tokens 7`, `--mtp-adaptive-verification`, `--scheduler-policy balanced`, `64G` disk Engram + resident RAM scales + `4` workers, `64G` host prefix cache (`56.0 GiB` usable), `--kv-cache-limit memory`, and **`--kv-cache-extend off`** (keeps KV strictly in VRAM inside the `144 GiB` zero-swap host cgroup). Weights were verified once (`363.3 GiB` in `60.6s`) during staging and `--verify-weights` is omitted on routine restarts for `23.5s` boots.

## Three-arm matched LIL `standard/1` comparison

All three runs used `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 300 W enforced each, 256 GB host RAM), `gb202-tp2`, balanced scheduling, adaptive MTP-7, `64G` disk Engram with resident RAM scales and 4 workers, and `64G` host prefix cache, without uploading to the public leaderboard. Single run per arm. Source extracts: [Dec 20 `v077-standard.json`](2026-12-20-deepseek-v41-flash-1214-qad-flare-v077-evidence/raw/v077-standard.json), [Eidonix `eidonix-bvt3-standard.json`](2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710-evidence/raw/eidonix-bvt3-standard.json), [WARMIND `warmind-bvt31-duo-standard.json`](2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710-evidence/raw/warmind-bvt31-duo-standard.json), and [Eidonix `eidonix-c32-probe.json`](2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710-evidence/raw/eidonix-c32-probe.json).

| Workload | `v0.7.7` `2.35 bpw` QAD tok/s | `eidonix` BVT3 (`v0.7.10`, `DCP=2`, `C=32`) | `eidonix` vs `v0.7.7` | `WARMIND` BVT3.1 DUO (`v0.7.10`, `DCP=1`, `C=16`) | `WARMIND` vs `v0.7.7` |
| --- | ---: | ---: | ---: | ---: | ---: |
| Cold prefill, 32K | 22,488.0 | 22,040.0 | −1.99% | 22,024.0 | −2.06% |
| Cold prefill, 128K | 22,605.0 | 22,828.0 | +0.99% | 22,947.0 | +1.51% |
| Decode, 1 stream, empty | 197.74 | **215.49** | **+8.98%** | 214.25 | +8.35% |
| Decode, 1 stream, 64K | 196.17 | **220.28** | **+12.29%** | 214.40 | +9.30% |
| Decode, 1 stream, 128K | 193.70 | **213.89** | **+10.42%** | 203.23 | +4.92% |
| Decode, 8 streams, empty | 563.11 | **768.04** | **+36.39%** | 764.53 | +35.77% |
| Decode, 8 streams, 64K | 553.70 | **764.11** | **+38.00%** | 761.95 | +37.61% |
| Decode, 8 streams, 128K | 547.52 | **767.21** | **+40.12%** | 760.97 | +38.99% |
| Decode, 16 streams, empty | 800.84 | 1,078.71 | +34.70% | **1,141.58** | **+42.55%** |
| Decode, 16 streams, 64K | 786.74 | 1,072.79 | +36.36% | **1,112.71** | **+41.43%** |
| Decode, 16 streams, 128K | 779.46 | 1,090.05 | +39.85% | **1,112.52** | **+42.73%** |
| Decode, 32 streams, empty / 64K / 128K | N/A | **1,525.3 / 1,502.0 / 1,500.2** | New (`C=32`) | N/A | N/A |

All `11/11` `standard/1` cells on both BVT3.1 arms completed with `capacity_limited=false`, zero errors, zero preemptions, zero PCIe replays, and `integrity=unmodified`. `WARMIND` BVT3.1 DUO led slightly at `C=16` (`+2.1%` to `+5.8%` vs `eidonix`) because `DCP=1` avoids DCP all-gather overhead, while `eidonix` BVT3 led at `C=1` (up to `+5.3%` at `128K`), added `C=32` (`1,500+ tok/s` flat to `128K`), and provided `2.18×` more pure-VRAM KV (`18.96M` vs `8.70M`).

## Functional, vision, quality, and cache-patch gates

- **Core preflight (`smoke`, `json`, `128K` needle, `20`-tool batch):** passed on both evaluation arms and on the promoted patched `v0.7.10` container (`smoke` `0.6 s`, `128K` needle `4.9 s`, `20/20` tool batch `1.5 s`).
- **Native vision and OCR (`image`, `ocr`):** passed on both evaluation arms and on the promoted container (`image` `2.6 s`, `ocr` `1.1 s`), confirming native multimodal support on `eidonix` BVT3.
- **Repeated quality (`intelligence`, `tool` × 3 at `32,768` cap, `reasoning_effort=low`):** `9/9` passed with `0` truncations and `0` repetition loops on both arms.
- **Patched `v0.7.10` `cache_salt` and `cache_gpu_n`/`cache_host_n` timing smoke ([raw JSON](2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710-evidence/raw/promoted-cache-patch-smoke.json)):** passed (`6,048`-token prompt) — cold salt A `0/0/0` (`0.468 s`), warm salt A `6046/6046/0` (`0.070 s`), isolated salt B `0/0/0` (`0.389 s`).
- **Routed acceptance:** `llm.primary` (`smoke`, `json`, `20/20` tools) passed, `vision.general` (`image` `2.9 s`, `ocr` `0.8 s`) passed, and unknown alias returned HTTP `404`.

## Limitations and caveats

- **Single run per arm:** Throughput tables reflect one LIL `standard/1` run per arm without multi-run confidence intervals.
- **Stock vs patched `v0.7.10` timing run:** LIL `standard/1`, `C=32`, and `3× 32K` quality ran on stock Flare `v0.7.10` immediately before promotion; the promoted image adds the audited 14-line `cache_gpu_n`/`cache_host_n` timing patch (`22ca7b2d8b`), validated via Helios unit tests, live preflight/vision, and `cache_salt` smoke.
- **Zero-QAD PTQ scope:** Broad coding/SWE suites were not re-run locally in this window; publisher `llm-tasks-v1` scores remain external priors.
- **Fleet provisioning:** Router aliases, context, output, reasoning, and vision limits did not change; automated fleet capture convergence remains `harness_convergence_pending`.

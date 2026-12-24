# DeepSeek V4.1 Flash 1214 QAD — Patched Flare v0.7.7 on two RTX PRO 6000s

<!-- benchmark-result-card/v1 -->

We upgraded `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 300 W each, 256 GB host RAM) from Flare `0.7.5-lil-dcp` (`8fee68f4`) to patched Flare `v0.7.7` (`7af4768127` + 14-line `cache_gpu_n`/`cache_host_n` timing patch `ff8441ea`) while holding the `DeepSeek-V4.1-Flash-1214-TrellisMX-2.35bpw-FLARE` QAD checkpoint (`41a528b85c6770efbc7ac4ad46d53ba7a280fc6c`), topology, slot count, and both `64 GiB` caches fixed. Across matched LIL `standard/1` runs, **throughput stayed between −1.9% and +3.0%** with zero errors or preemptions, all nine repeated `32K` quality attempts passed, and `cache_salt` isolation plus `cache_gpu_n`/`cache_host_n` timing counters passed. The GPU KV pool dropped **8.0%** (`10,252,672` vs `11,141,120` tokens) because upstream `v0.7.7` does not carry the out-of-tree `#1166` SharedPhysicalPool VMM patch.

[Evidence index](2026-12-20-deepseek-v41-flash-1214-qad-flare-v077-evidence/README.md)
· [Artifact manifest](2026-12-20-deepseek-v41-flash-1214-qad-flare-v077-evidence/artifact-manifest.json)
· [Exact configuration](2026-12-20-deepseek-v41-flash-1214-qad-flare-v077-evidence/configuration.json)
· [Derived measurements](2026-12-20-deepseek-v41-flash-1214-qad-flare-v077-evidence/measurements.json)

This December 20, 2026 finding follows the [December 17 QAD comparison](2026-12-17-deepseek-v41-flash-1214-qad.md) and was subsequently superseded as primary by the [December 23 BVT v3.1 and patched Flare `v0.7.10` evaluation](2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710.md), which retains this `v0.7.7` QAD recipe for rollback. Tests addressed the direct online endpoint (`127.0.0.1`), followed by routed `llm.primary` acceptance and an unknown-alias HTTP `404` check. The `0.7.5-lil-dcp` recipe remains retained for rollback.

## What changed

| Component | `0.7.5-lil-dcp` (Dec 17) | Patched `v0.7.7` (Dec 20) |
| --- | --- | --- |
| Checkpoint revision | `41a528b85c6770efbc7ac4ad46d53ba7a280fc6c` | `41a528b85c6770efbc7ac4ad46d53ba7a280fc6c` |
| Flare image digest | `sha256:ee4857382a787d81b6e8e21f258553b0a5de4b5c2bd52552bfaf0aac5bda21eb` | `sha256:23a76db867cb6a626d58ee79f611bd77929adacb233b1c28a37527f90a944c63` |
| Base / patch commit | `8fee68f4` | `7af4768127` + `ff8441ea` |
| Deployment | `gb202-tp2`, `C=16`, disk Engram `64G`, prefix cache `64G` | unchanged |
| Allocated GPU KV pool | `11,141,120` tokens | `10,252,672` tokens (`17.1 GiB`, `2,425` slots) |
| Cgroup RAM steady / peak | `77.47 GiB` (Dec 17) | `77.73 GiB` / `77.77 GiB` (`0` OOM, `0` swap limit) |

Two launch changes accompanied the runtime upgrade:

- Dropped removed `v0.7.5` flags `--mtp-max-verification-token-budget 64` and `--mtp-adaptive-verification-alpha 1.0`, which Flare `v0.7.7` replaced with bounded adaptive UCB verification (`#1241`).
- Omitted the explicit `CUDA_DEVICE_MAX_CONNECTIONS` environment override so Flare `#961` sets `32` internally on multi-GPU startup before `cuInit`.

## Matched LIL `standard/1` comparison

Both runs used `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 300 W each, 256 GB host RAM), `gb202-tp2`, `C=16`, balanced scheduling, adaptive MTP-7, `64G` disk-backed Engram row cache with resident RAM scales, and `64G` host prefix cache (`56.0 GiB` usable), without uploading to the public leaderboard. Single run per build; small deltas may reflect run-to-run variation. Source extracts: [Dec 17 `qad-standard.json`](2026-12-17-deepseek-v41-flash-1214-qad-evidence/raw/qad-standard.json) and [Dec 20 `v077-standard.json`](2026-12-20-deepseek-v41-flash-1214-qad-flare-v077-evidence/raw/v077-standard.json).

| Workload | `0.7.5-lil-dcp` tok/s | Patched `v0.7.7` tok/s | Delta |
| --- | ---: | ---: | ---: |
| Cold prefill, 32K (11 samples) | 22,337.0 | 22,488.0 | +0.68% |
| Cold prefill, 128K (4 samples) | 22,446.0 | 22,605.0 | +0.71% |
| Decode, 1 stream, empty | 191.90 | 197.74 | +3.04% |
| Decode, 1 stream, 64K | 191.93 | 196.17 | +2.20% |
| Decode, 1 stream, 128K | 194.49 | 193.70 | −0.41% |
| Decode, 8 streams, empty | 563.01 | 563.11 | +0.02% |
| Decode, 8 streams, 64K | 562.82 | 553.70 | −1.62% |
| Decode, 8 streams, 128K | 557.99 | 547.52 | −1.88% |
| Decode, 16 streams, empty | 795.17 | 800.84 | +0.71% |
| Decode, 16 streams, 64K | 773.30 | 786.74 | +1.74% |
| Decode, 16 streams, 128K | 783.73 | 779.46 | −0.55% |

All nine decode cells completed with `capacity_limited=false`, zero errors, zero preemptions, and `integrity=unmodified`.

## Functional, quality, and cache-patch gates

- **Core preflight (`smoke`, `json`, `128K` needle, `20`-tool batch):** passed.
- **Vision and OCR:** passed (`image`, `ocr`).
- **Repeated quality (`intelligence`, `tool` × 3 at `32,768` cap):** `9/9` passed with `0` truncations.
- **`cache_salt` and `cache_gpu_n`/`cache_host_n` timing smoke ([raw JSON](2026-12-20-deepseek-v41-flash-1214-qad-flare-v077-evidence/raw/v077-cache-patch-smoke.json)):** passed (`6,037`-token prompt) — cold salt A `0/0/0` (`0.415 s`), warm salt A `6035/6035/0` (`0.111 s`), isolated salt B `0/0/0` (`0.374 s`).
- **Routed acceptance:** `llm.primary` smoke, JSON, and `20/20` tool batch passed; unknown alias returned HTTP `404`.

## Limitations and caveats

- **KV pool −8.0%:** Upstream `v0.7.7` lacks out-of-tree `#1166` SharedPhysicalPool VMM (`10,252,672` vs `11,141,120` tokens; still `~9.8×` the `1M` single-request limit).
- **HTTP write/idle timeout (`#1277`):** Both `v0.7.5` and `v0.7.7` lack response-stream write/idle timeouts. Exposure on `Primary Node` is limited to loopback behind the router.
- **Single run per build:** Throughput comparisons reflect one LIL `standard/1` run per runtime build without repeatability intervals.
- **Fleet provisioning:** Router aliases, context, output, reasoning, and vision limits did not change. Full automated fleet provisioning remains `harness_convergence_pending` pending upstream capture tooling alignment.

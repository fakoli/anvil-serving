# DeepSeek V4.1 Flash 1214 BVT v3.1 (`2.42 bpw`) — Flare `v0.7.10` evidence

This December 23, 2026 bundle records a back-to-back evaluation of two `BVT v3.1` (`2.42 bpw`) `DeepSeek-V4.1-Flash-1214` cores — `eidonix/DeepSeek-V4.1-Flash-1214-BVT3-2.42bpw-TP2-FLARE` (`0964e5b4`, `DCP=2`, `C=32`) and `jcartu/WARMIND-1214-BVT31-DUO-v3.5-TP2-FLARE-gb202` (`23445530`, `DCP=1`, `C=16`) — on HyperFlare `v0.7.10` on `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 300 W each, 256 GB host RAM), followed by the owner-approved primary promotion of `eidonix` BVT3 on patched Flare `v0.7.10` (`94820e10a3` + 14-line `cache_gpu_n`/`cache_host_n` timing patch `22ca7b2d8b`). The [finding](../2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710.md) is the authoritative narrative.

- [Decision summary](summary.json), [measurements](measurements.json), and [coverage](coverage-and-gaps.md).
- [Configuration and pins](configuration.json), [run plan](run-plan.json), and [workloads](workloads.json).
- [Eidonix BVT3 standard/1 result](raw/eidonix-bvt3-standard.json), [Eidonix C=32 decode probe](raw/eidonix-c32-probe.json), [WARMIND BVT3.1 DUO standard/1 result](raw/warmind-bvt31-duo-standard.json), and [promoted cache-salt patch smoke](raw/promoted-cache-patch-smoke.json).
- [Restoration and promotion state](restoration.json) and [failures and friction](friction-log.md).
- [Sources](source-registry.json) and [hashed inventory](artifact-manifest.json).

## Export and reproducibility boundary

Native JSON hierarchy, timings, counters, and failures are preserved. Public exports replace host identifiers, paths, container names, and device UUIDs with synthetic values (`Primary Node`, `127.0.0.1`). The LIL exports omit environment, process, command-line, verbose log, and hardware-inventory fields while preserving benchmark inputs, results, summary, client identity, and runtime allocation. The artifact manifest binds this public inventory.

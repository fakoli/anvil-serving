# Flash 1214 QAD — Patched Flare v0.7.7 evidence

This December 20, 2026 bundle records an owner-approved runtime upgrade of
`DeepSeek V4.1 Flash 1214 QAD` from `0.7.5-lil-dcp` (`8fee68f4`) to patched
Flare `v0.7.7` (`7af4768127` + 14-line `cache_gpu_n`/`cache_host_n` timing
patch `ff8441ea`) on `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 300 W,
256 GB host RAM). The [finding](../2026-12-20-deepseek-v41-flash-1214-qad-flare-v077.md)
is the authoritative narrative.

- [Decision summary](summary.json), [measurements](measurements.json) and [coverage](coverage-and-gaps.md).
- [Configuration and pins](configuration.json), [run plan](run-plan.json), [workloads](workloads.json).
- [Flare v0.7.7 standard/1 result](raw/v077-standard.json) and [cache-salt patch smoke](raw/v077-cache-patch-smoke.json).
- [Restoration](restoration.json), [failures and friction](friction-log.md).
- [Sources](source-registry.json) and [hashed inventory](artifact-manifest.json).

## Export and reproducibility boundary

Native JSON hierarchy, timings, counters and failures are preserved. Public
exports replace host identifiers, paths and device identifiers with synthetic
values (`Primary Node`, `127.0.0.1`). The LIL export omits environment, process,
command-line, verbose log and hardware-inventory fields while preserving
benchmark inputs, results, summary, client identity and runtime allocation.
The artifact manifest binds this public inventory.

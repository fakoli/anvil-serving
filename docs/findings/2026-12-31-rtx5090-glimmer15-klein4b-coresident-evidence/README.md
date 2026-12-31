# Evidence index — RTX 5090 co-resident Muse-Glimmer-1.5-30B + FLUX.2 Klein 4B FP8 (2026-12-31)

This directory holds the sanitized public evidence bundle for the December 31, 2026 single-GPU co-residency evaluation on `Secondary Node` (`1× NVIDIA GeForce RTX 5090`, `32,607 MiB`, `sm_120`, Windows 11 / Docker Desktop WSL2, `93.67 GiB` host RAM, `72 GiB` WSL2 cap).

## Files

- [`artifact-manifest.json`](artifact-manifest.json) — canonical `anvil-serving.benchmark-artifact-set/v1` role ledger with exact SHA-256 digests and byte counts.
- [`summary.json`](summary.json) — `anvil-serving.benchmark-decision-summary/v1` structured decision summary and headline results.
- [`configuration.json`](configuration.json) — exact model revisions, file SHA-256 hashes, pinned Docker image digests, runtime flags, and memory containment parameters.
- [`measurements.json`](measurements.json) — consolidated comparison tables derived strictly from the retained raw JSON files under `raw/`.
- [`source-registry.json`](source-registry.json) — pinned upstream repositories, commits, and runtime revisions.
- [`workloads.json`](workloads.json) — declared functional, coding, long-context, vision/OCR, media-render, and simultaneous-overlap workloads.
- [`run-plan.json`](run-plan.json) — planned evaluation arms, hard gates, and selection criteria.
- [`coverage-and-gaps.md`](coverage-and-gaps.md) — comparison coverage inventory, exclusion reasons, and open follow-ups.
- [`friction-log.md`](friction-log.md) — observed runtime/tooling defects and durable fix-forward dispositions.
- [`restoration.json`](restoration.json) — live host state, rollback retention, and fleet convergence boundary.

## Raw sanitized extracts (`raw/`)

- [`raw/arm1b-q4kxl-dflash2-llm.json`](raw/arm1b-q4kxl-dflash2-llm.json) — Selected Arm 1B (`UD-Q4_K_XL` + `mmproj-Q4_K_M` + `DFlash2 n_max=15`): tools, 4K prose, OCR, 32K/64K/115K needles, and GPU telemetry.
- [`raw/arm1b-q4kxl-dflash2-preflight-9of9.json`](raw/arm1b-q4kxl-dflash2-preflight-9of9.json) — Selected Arm 1B official `anvil-serving eval preflight` (`9/9` passed, including `101,922`-token `long-tools`).
- [`raw/arm1b-q4kxl-dflash2-coding-summary.json`](raw/arm1b-q4kxl-dflash2-coding-summary.json) — Selected Arm 1B frozen coding suite (`123/123` behavioral checks, `21/21` whole solutions).
- [`raw/arm2-q4kxl-nospec-llm.json`](raw/arm2-q4kxl-nospec-llm.json) — Matched no-speculation control (`UD-Q4_K_XL` + `mmproj-Q4_K_M`, no DFlash2).
- [`raw/arm3-q3kxl-dflash2-llm.json`](raw/arm3-q3kxl-dflash2-llm.json) — Smaller-quant challenger (`UD-Q3_K_XL` + `mmproj-Q4_K_M` + `DFlash2 n_max=15`, including `123/123` coding).
- [`raw/arm3-q3kxl-dflash2-preflight-9of9.json`](raw/arm3-q3kxl-dflash2-preflight-9of9.json) — Arm 3 official `anvil-serving eval preflight` (`9/9` passed).
- [`raw/klein4b-standalone-cpu.json`](raw/klein4b-standalone-cpu.json) — Standalone `FLUX.2 Klein 4B FP8` (CPU text encoder, `draft`/`standard`/`high` PNG verification and GPU telemetry).
- [`raw/overlap-arm1b-cpuenc-clean.json`](raw/overlap-arm1b-cpuenc-clean.json) — Simultaneous Arm 1B + `FLUX.2 Klein 4B FP8` (CPU text encoder, clean cold ComfyUI start; `26,762 MiB` peak, `5,426 MiB` free).
- [`raw/overlap-arm1b-cpuenc-lru1.json`](raw/overlap-arm1b-cpuenc-lru1.json) — Simultaneous Arm 1B + `FLUX.2 Klein 4B FP8` (CPU text encoder, `--cache-lru 1`; `6.98s`/`7.68s` warm `768`/`1024` renders).
- [`raw/overlap-arm1b-fp4gpu.json`](raw/overlap-arm1b-fp4gpu.json) — Simultaneous Arm 1B + `FLUX.2 Klein 4B FP8` (FP4 GPU text encoder diagnostic; `30,346 MiB` peak, `1,842 MiB` free).
- [`raw/overlap-arm3-cpuenc-lru1.json`](raw/overlap-arm3-cpuenc-lru1.json) — Simultaneous Arm 3 (`UD-Q3_K_XL`) + `FLUX.2 Klein 4B FP8` (CPU text encoder, `--cache-lru 1`; `24,738 MiB` peak, `7,450 MiB` free).
- [`raw/overlap-arm3-fp4gpu-lru1.json`](raw/overlap-arm3-fp4gpu-lru1.json) — Simultaneous Arm 3 (`UD-Q3_K_XL`) + `FLUX.2 Klein 4B FP8` (FP4 GPU text encoder, `--cache-lru 1`; `29,430 MiB` peak, `0.98s`/`1.29s` warm renders).
- [`raw/opt1-dflash-n8-f16kv.json`](raw/opt1-dflash-n8-f16kv.json) — Optimization sweep `opt1` (`UD-Q4_K_XL` + `mmproj-Q4_K_M` + `DFlash2 n_max=8` + `F16` KV + `--ubatch-size 1024`).
- [`raw/opt2-dflash-n6-q8kv-mmq8.json`](raw/opt2-dflash-n6-q8kv-mmq8.json) — Optimization sweep `opt2` (`UD-Q4_K_XL` + `mmproj-Q8_0` + `DFlash2 n_max=6` + `Q8_0` KV + `--ubatch-size 1024`).
- [`raw/opt5-dflash-n15-f16kv-mmq8-ub1024.json`](raw/opt5-dflash-n15-f16kv-mmq8-ub1024.json) — Optimization sweep `opt5` (`UD-Q4_K_XL` + `mmproj-Q8_0` + `DFlash2 n_max=15` + `F16` KV + `--ubatch-size 1024`).

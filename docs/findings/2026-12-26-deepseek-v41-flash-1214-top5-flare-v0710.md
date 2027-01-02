# DeepSeek V4.1 Flash 1214 & NemoChonk-Nano-95B — 6-way 325 W qualification on patched Flare v0.7.10

<!-- benchmark-result-card/v1 -->

We ran a bounded 6-way matched `325 W/GPU` qualification campaign on `Primary Node` (`2× RTX PRO 6000 Blackwell Max-Q`, 256 GB DDR5) under patched HyperFlare `v0.7.10` (`anvil-flare-lab@sha256:449388c6...`) comparing the incumbent `eidonix` BVT v3.1 (`2.42 bpw`) against five challengers: `C1` (`TrellisMX v2` `2.445 bpw`), `C2` (`WARMIND v4.0` PAIR8K `2.60 bpw`), `C3` (`LIL Stock` PAIR8K `2.60 bpw`), `C4` (`NemoChonk-Nano-95B LocalSpark`, blocked at boot), and `C5` (`WARMIND NemoChonk-Nano-95B DUO v3.5.1`). **Decision: `no-promotion`** — the incumbent `eidonix` BVT3 `2.42 bpw` was restored with the largest `1214` KV pool (`19.05M` tokens), strongest `C=32` (`1,534–1,622 tok/s`), and best Gate 6B Tetris completeness (`2/3`). `C5` (`95B-A8B`) led pure-HBM KV (`25.20M`), host RAM (`2.32 GiB` steady), and decode speed (`C16 2,313.6 tok/s`) and was briefly used in a single-GPU TP1 split (`6.92M` KV) to free the second GPU before TP2 was restored on `2026-12-27`.

[Evidence index](2026-12-26-deepseek-v41-flash-1214-top5-flare-v0710-evidence/README.md)
· [Artifact manifest](2026-12-26-deepseek-v41-flash-1214-top5-flare-v0710-evidence/artifact-manifest.json)
· [Exact configuration](2026-12-26-deepseek-v41-flash-1214-top5-flare-v0710-evidence/configuration.json)
· [Derived measurements](2026-12-26-deepseek-v41-flash-1214-top5-flare-v0710-evidence/measurements.json)

## Arms tested (matched `325 W/GPU`, `0` PCIe replays)

| Arm | Model & Revision | Deployment / C | Boot time | Pure-VRAM KV | Host RAM steady | Gate 3 (`32K`) |
| --- | --- | --- | ---: | ---: | ---: | --- |
| **Incumbent** | `eidonix/DeepSeek-V4.1-Flash-1214-BVT3-2.42bpw-TP2-FLARE@0964e5b4` | `gb202-tp2` / `DCP=2` / `C=32` | `23.5 s` | **`19,048,960`** | `77.97 GiB` | `9/9` |
| **C1** | `brandonmusic/DeepSeek-V4.1-Flash-1214-TrellisMX-v2-Flare@84c65870` | `gb202-tp2` / `DCP=1` / `C=32` | `103.7 s` | `7,820,544` | `78.20 GiB` | `9/9` |
| **C2** | `jcartu/WARMIND-1214-BVT33-PAIR8K-DUO-v4.0-TP2-FLARE-gb202@7d0aa2f3` | `gb202-tp2-dcp2` / `DCP=2` / `C=16` | `87.1 s` | `5,068,032` | `78.07 GiB` | `9/9` |
| **C3** | `local-inference-lab/DeepSeek-V4.1-Flash-1214-BVT33-PAIR8K-2.60bpw-FLARE@9288ceff` | `gb202-tp2-dcp2` / `DCP=2` / `C=16` | `97.4 s` | `4,223,232` | `77.43 GiB` | `9/9` |
| **C4** | `brandonmusic/NemoChonk-Nano-95B-LocalSpark-FLARE@565cf7d9` | `gb202-tp2` / `DCP=1` / `C=16` | Blocked | — | — | `missing protobuf image profile` |
| **C5** | `jcartu/WARMIND-NemoChonk-Nano-95B-DUO-FLARE-gb202@7d8a4d3a` | `gb202-tp2` / `DCP=2` / `C=16` | **`20.7 s`** | **`25,197,568`** | **`2.32 GiB`** | `8/9` (regex miss) |

## Matched `325 W` `lil-bench 1.7.1 standard/1` comparison

| Workload | Incumbent (`Eidonix`) | C1 (`TrellisMX v2`, fixed) | C2 (`WARMIND v4.0`) | C3 (`LIL Stock`) | C5 (`NemoChonk 95B`) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Prefill 32K (tok/s) | 23,497 | **26,398** (+12.3%) | 24,399 (+3.8%) | 23,181 (−1.3%) | 24,784 (+5.5%) |
| Prefill 128K (tok/s) | 23,876 | **27,253** (+14.1%) | 24,483 (+2.5%) | 23,669 (−0.9%) | 24,015 (+0.6%) |
| Decode C1 @ 0K | 228.7 | 211.7* | 215.4 | 195.9 | **325.6** (+42.4%) |
| Decode C1 @ 64K | 226.9 | 225.1* | 216.8 | 201.4 | **320.6** (+41.3%) |
| Decode C1 @ 128K | 232.2 | 225.6* | 218.6 | 191.9 | **306.5** (+32.0%) |
| Decode C8 @ 0K | 722.1 | 729.9 | 703.2 | 734.6 | **1,517.7** (+110.2%) |
| Decode C8 @ 64K | 743.8 | 697.7 | 705.0 | 718.3 | **1,382.2** (+85.8%) |
| Decode C8 @ 128K | 818.5 | 767.9 | 702.8 | 713.8 | **1,318.2** (+61.1%) |
| Decode C16 @ 0K | 1,063.3 | 1,034.3 | 1,024.7 | 1,028.8 | **2,313.6** (+117.6%) |
| Decode C16 @ 64K | 1,094.6 | 1,041.4 | 1,023.5 | 1,011.2 | **2,107.9** (+92.6%) |
| Decode C16 @ 128K | 1,074.9 | 1,037.8 | 1,011.2 | 1,031.9 | **2,004.2** (+86.5%) |
| Decode C32 (0K / 64K / 128K) | **1,622.3 / 1,560.5 / 1,534.2** | 1,489.1 / 1,479.6 / 1,459.2 | N/A | N/A | N/A |

*\*With `--mtp-adaptive-verification`, C1 `C=1` reached `256.9 / 256.2 / 247.1 tok/s`, but Gate 6B Tetris completion dropped from `1/3` (fixed) to `0/3` (all hit `length`), confirming the README warning on Thinking-ON coding runs.*

## Key observations & restoration

- **C2 vs C3 (compressed vs uncompressed `MTP-7` on PAIR8K):** C2 delivered `+20.0%` more pure-VRAM KV (`5.07M` vs `4.22M`), `+5.3% / +3.4%` faster prefill, and `+7.6%..+13.9%` faster `C=1` decode with live DUO `steering_scale`.
- **C4 blocker:** Failed identically on both patched `v0.7.10` and `v0.7.7` with `Error: missing protobuf image profile`.
- **Temporary TP1 split (`NemoChonk-Nano-95B`):** On `2026-12-26`, `C5` also served briefly as a single-GPU `gb202-tp1` primary (`59.81 GiB` VRAM, `6,922,240` pure-HBM KV tokens, `17.5 s` boot) to free the second GPU before restoring TP2 on `2026-12-27` (`raw/nemochonk-tp1-cutover-summary.json`).
- **Restoration:** Mandatory restoration returned `eidonix` BVT3 `2.42 bpw` live (`llm.primary` `ALL PASS`, `20/20` tools, `vision.general` `ALL PASS`, unknown alias HTTP `404`).

## Redactions and provenance

All five `raw/*-standard.json` files redact publisher signing key fingerprints to `<redacted-publisher-key>`, replace physical GPU UUIDs with `<redacted-gpu-0>` and `<redacted-gpu-1>`, remove `server.container.user`, normalize local host/path strings, and remove container IDs. Exact byte counts and SHA-256 digests are sealed in [artifact-manifest.json](2026-12-26-deepseek-v41-flash-1214-top5-flare-v0710-evidence/artifact-manifest.json).

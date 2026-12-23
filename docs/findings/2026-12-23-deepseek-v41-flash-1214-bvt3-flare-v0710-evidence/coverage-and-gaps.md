# Coverage and gaps

## Covered in this bundle

- **Matched `lil-bench standard/1` (`--no-upload`) across three arms on identical `Primary Node` hardware (`2× RTX PRO 6000 Blackwell Max-Q @ 300 W`, `256 GB` RAM):**
  - Incumbent baseline: Dec 20 `DeepSeek-V4.1-Flash-1214-TrellisMX-2.35bpw-FLARE` (`41a528b8`) on patched Flare `v0.7.7` (`11/11` cells).
  - Arm 1 (promoted): `eidonix/DeepSeek-V4.1-Flash-1214-BVT3-2.42bpw-TP2-FLARE` (`0964e5b4`, `DCP=2`, `C=32`) on Flare `v0.7.10` (`11/11` cells).
  - Arm 2 (challenger): `jcartu/WARMIND-1214-BVT31-DUO-v3.5-TP2-FLARE-gb202` (`23445530`, `DCP=1`, `C=16`) on Flare `v0.7.10` (`11/11` cells).
- **Eidonix `C=32` sustained decode probe:** `3/3` cells (`0K`, `64K`, `128K`) with exact-loop guard enabled (`0` errors, `0` loops).
- **Direct functional, vision/OCR, and repeated quality (`3× @ 32K`) gates:** Passed on both BVT3.1 arms and on the promoted patched `v0.7.10` container.
- **Patched `v0.7.10` `cache_gpu_n`/`cache_host_n` + `cache_salt` verification:** Helios unit tests passed and live promoted HTTP smoke passed (`cold 0/0/0`, `warm 6046/6046/0`, `isolated 0/0/0`).
- **Routed acceptance:** `llm.primary` (`smoke`, `json`, `20/20` tools), `vision.general` (`image`, `ocr`), and unknown-alias HTTP `404` passed.

## Comparison-picker exclusions and recorded gaps

- **Interactive comparison picker (`docs/benchmarks/comparison-sources.json`):** Excluded because `lil-bench standard/1` uses a timed-stream protocol rather than Anvil's fixed-word-count `capacity-v3` schema; full three-arm tables and native sanitized JSON extracts are published in this bundle.
- **Single run per arm:** Each LIL `standard/1` measurement represents one run without repeatability confidence intervals.
- **Stock vs patched `v0.7.10` timing run:** LIL `standard/1` and `3× 32K` quality ran on stock Flare `v0.7.10` (`sha256:e5072b3e81b8f068475045ea73ca7a4eab9cfe00c775d7468f153a05c1a1293e`, verified `/usr/local/bin/flare --version` = `flare 0.7.10` and `anvil.flare.binary.sha256 = 2628cc7e77837033da5b43762c8bf6ed745614519918e04fc84764cb1c5b8091`) immediately prior to promotion; the promoted image (`sha256:449388c6...`) adds the audited 14-line `cache_gpu_n`/`cache_host_n` timing patch (`22ca7b2d8b`), which does not alter kernel execution or scheduling and was validated via Helios unit tests, live preflight/vision, and `cache_salt` timing smoke.
- **Inherited OCI revision label in raw LIL captures:** Both raw `standard/1` JSON files record `"revision": "8fee68f4"` because `lil-bench` reads the base image's un-overridden `org.opencontainers.image.revision` OCI label from `sha256:e5072b3e...` (even though `org.opencontainers.image.version` is `"0.7.10"` and the binary is verified `flare 0.7.10`, `sha256:2628cc7e...`). The raw exports are preserved unedited; the promoted patched image explicitly sets `org.opencontainers.image.revision=94820e10a32ce33f981276e3a321e67b62901800`.
- **Broad coding/SWE benchmarks:** Not re-run locally in this window; publisher `llm-tasks-v1` scores are treated as external priors only.
- **Fleet provisioning:** Router aliases, context, output, reasoning, and vision limits did not change; automated fleet capture convergence remains `harness_convergence_pending`.

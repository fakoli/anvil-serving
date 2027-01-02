# DeepSeek V4.1 Flash

<!-- benchmark-dossier/v2 -->

## Current status and review date

!!! info "Decision snapshot · 2027-01-02"

    - **Product role** — `local-inference-lab/DeepSeek-V4.1-Flash-1214-BVT4.1-HYB-E4M3-2.54bpw-QAD-FLARE@7101e1599a` (`gb202-tp1+tp2-202701020447`, kernel/graph stability refresh, `0` weight shard changes vs `6b8ee21736`) on stock HyperFlare `v0.8.1` replaced `6b8ee21736` on the primary deployment.
    - **Selected configuration** — Stock HyperFlare `v0.8.1` (`sha256:edfc8d14...`), `--deployment gb202-tp2`, `MTP-7` (without `CUDA_DEVICE_MAX_CONNECTIONS=32` or `--mtp-adaptive-verification`), `112G` hybrid Engram (`2/4` RAM + `20,936 MiB` row cache, `83.8%` hit, `0` evictions), `16G` host prefix cache (`14.0 GiB` / `55,606` slots), `8,475,904` pure-VRAM KV (`+43,776`), `156 GiB` zero-swap cgroup cap (`75.2 GiB` `MemAvailable`), `325 W/GPU`.
    - **Evidence and bounded result** — `2×` direct `20/20` + routed `20/20` clean tools, `120K` long-tools/streaming/Responses, Vision/OCR, `v0.8.1` feature probes (`all_ok: true`), `shared 32K C12` warm `2,452` tok/s (`0.03 s` p50, `100.0%` hit); matched `325 W` `standard/1` + `C=32`: prefill `24,318 / 24,465`, `C1` `232.1 / 238.9 / 229.3`, `C8` `790.4 / 792.1 / 776.8`, `C16` `1,099.7 / 1,096.7 / 1,072.4`, `C32` `1,541.0 / 1,547.7 / 1,543.4` (`−3.2%` to `+1.2%` vs `6b8ee21736`), `0` PCIe replays/OOM/swap.
    - **Decision** — `current`, `promoted`; superseded `6b8ee21736` files cleaned up; `LIL 2.52 bpw@9d915a3a` and `eidonix 2.42 bpw@0964e5b4` retained as `rollback`.
    - **Important limitation** — Single `standard/1` run per revision; multi-repetition `32K` quality matrix not re-run because weight shards are unchanged vs `6b8ee21736`.
    - **Evidence cutoff and review date** — 2027-01-02.

[Flare v0.8.1 `7101e1599a` refresh](../../findings/2027-01-02-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-7101e159-flare-v081.md) · [Flare v0.8.1 LIL 2.54 bpw comparison](../../findings/2027-01-01-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-flare-v081.md) · [Flare v0.8.1 LIL 2.52 bpw comparison](../../findings/2026-12-30-deepseek-v41-flash-1214-lil-hyb-int8-252bpw-flare-v081.md) · [Flare v0.8.0 upgrade](../../findings/2026-12-29-deepseek-v41-flash-1214-bvt3-flare-v080.md) · [6-way v0.7.10 eval](../../findings/2026-12-26-deepseek-v41-flash-1214-top5-flare-v0710.md) · [Flare v0.7.10 BVT3 comparison](../../findings/2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710.md) · [Flare v0.7.7 upgrade](../../findings/2026-12-20-deepseek-v41-flash-1214-qad-flare-v077.md) · [QAD comparison](../../findings/2026-12-17-deepseek-v41-flash-1214-qad.md) · [Earlier 1214 campaign](../../findings/2026-12-15-deepseek-v41-flash-1214.md)

<!-- benchmark-records:metrics:2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710 -->

<!-- benchmark-records:metrics:2026-12-20-deepseek-v41-flash-1214-qad-flare-v077 -->

[Public LIL comparison](../../findings/2026-12-17-deepseek-v41-flash-1214-qad.md#public-local-inference-lab-comparison) · [Pre-QAD](https://docker.local-inference-lab.ai/bench/runs/3cNUXRz8Lh_p) · [QAD](https://docker.local-inference-lab.ai/bench/runs/qPg-Mlm-bgnK). Single-stream decode gained 4.6–6.1% across the three contexts. At 16 streams, throughput stayed within 0.8% of pre-QAD.

The [QAD output budget test](../../findings/2026-12-17-deepseek-v41-flash-1214-qad.md#qad-output-budgets) recorded five truncations at 8K and none at 32K or 64K across five prompts repeated three times per budget.

<!-- benchmark-records:metrics:2026-12-17-deepseek-v41-flash-1214-qad -->

### Review narrative

This dossier is distinct from the historical [DeepSeek V4 Flash 0731](deepseek-v4-flash.md) dossier. It tracks these trials on `Primary Node`'s dual RTX PRO 6000 Blackwell Max-Q pair:

1. **2027-01-02 LIL BVT4.1 `2.54 bpw` (`7101e1599a`) kernel/graph refresh on stock Flare `v0.8.1`.** Refreshed kernels/graphs (`0` weight shard changes vs `6b8ee21736`), adding `flashinfer#1006`, `flashinfer#1014`, and `hyperflare-blackwell-recipes#959`; passed all direct/feature/routed checks (`20/20` tools, `8,475,904` KV, `C1` `229.3–238.9`, `C32` `1,541.0–1,547.7`). [See the results](../../findings/2027-01-02-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-7101e159-flare-v081.md).
2. **2026-12-29 Stock Flare `v0.8.0` upgrade on `eidonix` BVT3 (`2.42 bpw`).** Retired custom timing patch; lifted `C8` `+9.6%..+14.8%` (`0K`/`64K`), `C16` `+5.7%..+9.1%`, `C32` `+3.4%..+4.3%` (`64K`/`128K`); hardened to `--prefix-cache-memory 0` against `#1594` until `v0.8.1`. [See the results](../../findings/2026-12-29-deepseek-v41-flash-1214-bvt3-flare-v080.md).
3. **2026-12-26 6-way `325 W` qualification campaign on patched Flare `v0.7.10`.** Compared incumbent `eidonix` BVT3 against `TrellisMX v2`, `WARMIND v4.0` PAIR8K, `LIL Stock` PAIR8K, blocked `NemoChonk LocalSpark`, and `WARMIND NemoChonk-Nano-95B` (`no-promotion`; incumbent restored). [See the results](../../findings/2026-12-26-deepseek-v41-flash-1214-top5-flare-v0710.md).
4. **2026-12-23 BVT v3.1 (`2.42 bpw`) & patched Flare `v0.7.10` upgrade.** Evaluated `eidonix` BVT3 (`0964e5b4`, `DCP=2`, `C=32`) and `WARMIND` BVT3.1 DUO v3.5 (`23445530`, `DCP=1`, `C=16`) back-to-back on Flare `v0.7.10`. `eidonix` raised `C=8`/`C=16` decode `+34.7%` to `+40.1%`, added `C=32` (`1,500–1,525 tok/s`), and expanded pure-VRAM KV `+84.9%` (`18.96M` tokens), passing vision/OCR, `9/9` `32K` quality, and `cache_salt` timing smoke on patched `v0.7.10` (`22ca7b2d8b`). Promoted `eidonix` with Dec 20 `v0.7.7` QAD retained for rollback; `WARMIND` remains a qualified `C=16` challenger. [See the results](../../findings/2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710.md).
5. **2026-12-20 Patched Flare `v0.7.7` runtime upgrade.** Held checkpoint `41a528b8` fixed while moving from `0.7.5-lil-dcp` to `v0.7.7` (`7af4768127` + `ff8441ea`). Matched LIL `standard/1` stayed within −1.9% to +3.0%, `9/9` `32K` quality passed, `cache_salt` isolation passed, and `0.7.5-lil-dcp` remained retained for rollback. [See the results](../../findings/2026-12-20-deepseek-v41-flash-1214-qad-flare-v077.md).
6. **2026-12-15 Flash 1214.** After testing both Engram storage modes and two slot limits, we kept the larger prefix cache and disk-backed tables. [See the results](../../findings/2026-12-15-deepseek-v41-flash-1214.md).
7. **2026-12-05 FLARE TrellisMX 2.35 bpw TP2 (promoted):** Solved the 128 GB host-RAM constraint cleanly via NVMe `O_DIRECT+io_uring` Engram with resident RAM scales (`5.72 GiB`) and a bounded row cache (`1 GiB` in Phase 1 validation, `32 GiB` in Phase 2 qualification and promotion), eliminating Selene shared-memory staging and leaving `47.36–50.11 GiB` free host RAM while qualifying `1,035,640` actual context tokens and `C=16` native concurrency. See [the 2026-12-05 finding](../../findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark.md).
8. **2026-10-15 EXL3 2.7 bpw diagnostics (historical, rejected/unqualified):** Earlier EXL3 diagnostics (`sudoingx/DeepSeek-V4.1-Flash-EXL3-2.7bpw@f7451e96`) retained compatibility-only Stage 2, bounded Stage 3 dummy-path (`r12`), Stage 4 checksum/basic diagnostics (`r7/r8`), full-role `r2/r3` resource-policy failures, and `r4` first-round Oracle8 failure. See [the 2026-10-15 replacement evaluation](../../findings/2026-10-15-replacement-evaluation.md).

## Immutable identity

**2026-12-23** · `eidonix/DeepSeek-V4.1-Flash-1214-BVT3-2.42bpw-TP2-FLARE` (`@gb202`, revision `0964e5b4d8fcbe3d648a5b34a80aaf27cc3e2fdb`), patched Flare `v0.7.10` (`94820e10a3` + `22ca7b2d8b`, `sha256:449388c69037f4673e18af0ba6d7b8fed07d02aa9fe35acc01c221cd88d579e1`); challenger `jcartu/WARMIND-1214-BVT31-DUO-v3.5-TP2-FLARE-gb202` (`23445530`, stock `v0.7.10` `sha256:e5072b3e81b8f068475045ea73ca7a4eab9cfe00c775d7468f153a05c1a1293e`). [Full digests and flag deltas](../../findings/2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710-evidence/configuration.json).

**2026-12-20** · Flash 1214 QAD revision `41a528b85c6770efbc7ac4ad46d53ba7a280fc6c`, patched Flare `v0.7.7` (`7af4768127` + `ff8441ea`, `sha256:23a76db867cb6a626d58ee79f611bd77929adacb233b1c28a37527f90a944c63`). [Full digests and flag deltas](../../findings/2026-12-20-deepseek-v41-flash-1214-qad-flare-v077-evidence/configuration.json).

**2026-12-17** · Flash 1214 QAD revision `41a528b85c6770efbc7ac4ad46d53ba7a280fc6c`, Flare `8fee68f4`. [Both immutable image digests and flags](../../findings/2026-12-17-deepseek-v41-flash-1214-qad-evidence/configuration.json).

**2026-12-15** · `local-inference-lab/DeepSeek-V4.1-Flash-1214-TrellisMX-2.35bpw-FLARE` at `434250a58613881b610df760cc76e141bfb7fb9e` (pre-QAD `gb202`). [Full image and package identity](../../findings/2026-12-15-deepseek-v41-flash-1214-evidence/configuration.json).

### 2026-12-05 promoted FLARE TrellisMX 2.35 bpw (`gb202`)
- **Model artifact:** `local-inference-lab/DeepSeek-V4.1-Flash-1017-TrellisMX-2.35bpw-FLARE` (`revision 441d66d52659eba55714d981988161af0327adb8`, `model.safetensors` LFS SHA-256 `6fbca703944263dc4f1f15ca005f6e085b596268aba92d78af54a1663b3e4afe`, `364 GiB` on disk).
- **Publisher signature:** `local-inference-lab` (`4` signatures verified; key SHA-256 `937c0143f6856d3ee8ad164f62e3d804bd825d7a8750d0accb9a5849f703a8c1`).
- **Quantization & architecture:** `TrellisMX 2.35 bpw` (`E2M1`/`E4M3` + inline CSF), `MXFP8` dense, `FP8` KV (`11.1 GiB` / `6,626,304` KV tokens across `51,768` pages at `C=16`), DSpark `MTP-7` adaptive verification, NVMe `O_DIRECT+io_uring` disk Engram (`32 GiB` row cache + `5.72 GiB` resident RAM scales), native text+image input (`1,048,576` context).
- **Runtime image:** `ghcr.io/local-inference-lab/flare@sha256:562819fe86fbd1db4c3c753b754a6e94ff257ed6f81904b3bed542f3a3aeb6d5` (`release-6de4d16-main-20261205`, OCI index `sha256:57fb9b4991f22a527a9a24d8ea5c62669fd0ae0d9f1e94f1f7dd055a79e5fdfd`), managed by `Anvil Serving` `3.4.0` (`9d186e420`).
- **Sanitized recipe reconstruction:** [`configuration-reconstruction.json`](../../findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/configuration-reconstruction.json).

### 2026-10-15 historical EXL3 2.7 bpw (superseded / unqualified)
- Candidate artifact: `sudoingx/DeepSeek-V4.1-Flash-EXL3-2.7bpw@f7451e9617f675087881b5016fb210a526c7f99c`
- Official Engram source: `deepseek-ai/DeepSeek-V4.1-Flash@2cba9e42aa026125f3ed06c6d98c1db82f7ca027`
- Runtime image: `sha256:b6db406afb24809ed7b27c7312556487cb7099baf73fd7423183e9d6f7061e4b`

## Tested hardware and topology

Flash 1214 used two 96 GB Max-Q GPUs in TP2 with 256 GB of host RAM. See the [RTX PRO 6000 measurements](../hardware/rtx-pro-6000.md).

- **2026-12-05 promoted TP2 topology:** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition`, `96 GiB` / `97,887 MiB` each, `300 W` TDP; `128 GB` / `122.70 GiB` OS-usable system RAM; PCIe Gen5 NVMe XFS). Single-instance `TP=2` across both GPUs (`176.4 GiB` allocated GPU memory + `11.1 GiB` GPU KV pool) with NVMe-backed Engram and zero Selene shared-memory pool.
- **2026-10-15 historical EXL3 diagnostics:** Stage 2 used one RTX PRO 6000 Max-Q GPU; Stages 3–4 and full-role `r2/r3/r4` used the dual-GPU TP2 pair.

## Engine, quantization, KV, context, and concurrency recipe

**LIL BVT4.1 HYB-E4M3 (`2.54 bpw`, `7101e1599a`), January 2 (current)** · Stock HyperFlare `v0.8.1` (`sha256:edfc8d14...`), `--deployment gb202-tp2` (`gb202-tp1+tp2-202701020447`, `Bvt33DecodeLayerKernel`, `48 B` stack), `C=32`, `MTP-7` (without `CUDA_DEVICE_MAX_CONNECTIONS=32` or `--mtp-adaptive-verification`), balanced scheduling, `--kv-cache-limit memory --kv-cache-extend off` (`8,475,904` pure-VRAM KV tokens / `7.2 GiB`), `112G` hybrid Engram (`2/4` tables RAM + `20,936 MiB` row cache, `4` workers, resident scales), `16G` host prefix cache (`14.0 GiB` / `55,606` slots), `1,048,576` context, `156 GiB` zero-swap cgroup cap (`24 GiB` host reserve). See the [configuration](../../findings/2027-01-02-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-7101e159-flare-v081-evidence/configuration.json).

**BVT v3.1 (`2.42 bpw`), December 23 (rollback)** · Patched Flare `v0.7.10` (`94820e10a3` + `22ca7b2d8b`), `eidonix` BVT3 (`0964e5b4`, `DCP=2` TP2), `C=32`, adaptive MTP-7, balanced scheduling, `--kv-cache-limit memory --kv-cache-extend off` (`18,961,664` pure-VRAM KV tokens / `15.9 GiB`), `64 GiB` disk Engram row cache (`4` workers, resident scales), `64 GiB` host prefix cache (`56.0 GiB` usable), `1,048,576` context, `144 GiB` zero-swap cgroup cap (`24 GiB` host reserve). Weights verified once during staging (`--verify-weights` omitted on routine restarts for `23.5s` boot). See the [configuration](../../findings/2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710-evidence/configuration.json).

**QAD on patched Flare `v0.7.7`, December 20 (rollback)** · Patched Flare `v0.7.7` (`7af4768127` + `ff8441ea`), non-DCP TP2, `C=16`, adaptive MTP-7, balanced scheduling, `10,252,672` KV tokens (`17.1 GiB`), `64 GiB` disk Engram + `64 GiB` host prefix cache. See the [configuration](../../findings/2026-12-20-deepseek-v41-flash-1214-qad-flare-v077-evidence/configuration.json).

**QAD, December 17** · Flare 0.7.5-lil-dcp `8fee68f4`, non-DCP TP2, adaptive MTP-7, alpha 1.0, verification budget 64, balanced scheduling, C16. Context stays 1,048,576. Disk Engram row cache and host prefix budget remain 64 GiB each. See the [configuration](../../findings/2026-12-17-deepseek-v41-flash-1214-qad-evidence/configuration.json).

**Pre-QAD Flash 1214, December 15** · Flare 0.7.4 build `1204b6d1`, TrellisMX 2.35 bpw, adaptive MTP-7, 1,048,576 tokens per request, 16 slots and memory-limited FP8 KV. Disk Engram used four workers, resident scales and a 64 GiB row cache. The host prefix budget was another 64 GiB.

### Promoted FLARE TP2 recipe (`2026-12-05`)
- **Router contract (`llm.primary`, `llm.auxiliary`, `vision.general`, `vision.ocr`):** `served_model_name = "DeepSeek-V4.1-Flash"`, `1,048,576` context, `65,536` max output tokens, `C16` concurrency, `kv_cache_capacity_tokens = 6,626,304`, `modalities = ["text", "image"]` (`images_per_request = 8`), `supportedReasoningEfforts = ["minimal", "low", "medium", "high", "xhigh", "max"]` (direct API also accepts `"none"`), `extra_body_defaults = { temperature = 0.6, top_p = 0.95 }`.
- **Container & engine settings:** `--gpus 0,1`, `--max-concurrency 16`, `--mtp-draft-tokens 7`, `--mtp-adaptive-verification`, `--mtp-max-verification-token-budget 64`, `--mtp-adaptive-verification-alpha 1.0`, `--scheduler-policy balanced`, `--embedding-table-storage disk`, `--embedding-table-cache-size 32G`, `--embedding-table-resident-scales`, `--embedding-table-workers 4`, `--prefix-cache-memory 0`, `--kv-cache-limit memory`, `--bypass-performance-check`; container cgroup `56 GiB` RAM cap / `0` swap (`memory.swap.max = 0`), `12 GiB` host reserve, `ulimits = ["memlock=-1:-1"]`, `security_opt = ["no-new-privileges:true", "seccomp=unconfined"]`, `--restart unless-stopped`.
- **Phase 1 128 GB validation recipe:** Identical image/weights with `--max-concurrency 1`, `--embedding-table-cache-size 1G`, `--embedding-table-workers 1`, `64 GiB` cgroup cap / `0` swap (`11.5 GiB` / `6,932,224` KV tokens).

### Historical EXL3 recipe (`2026-10-15`, unqualified)
- Stage 3/4 configured EXL3 2.7 bpw, TP2, C1, 64K context, text-only, 512 MiB KV, `FULL_DECODE_ONLY`. Full-role `r2/r3/r4` configured 327680/C4, 8 images, 2 GiB/1.5 GiB KV override, and 2048 batch tokens; see [2026-10-15 configuration reconstruction](../../findings/2026-10-15-replacement-evaluation/configuration-reconstruction.json).

## Evidence by measurement class

### 2026-12-23 BVT v3.1 (`2.42 bpw`) & patched Flare `v0.7.10`

Bounded `functional`, `capacity`, and `quality` evidence is retained in the [finding](../../findings/2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710.md) and [artifact index](../../findings/2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710-evidence/README.md): matched three-arm LIL `standard/1` (`11/11` per arm, `0` errors), `eidonix` `C=32` decode probe (`1,525.3 / 1,502.0 / 1,500.2 tok/s`), `9/9` `32K` quality per arm, native vision/OCR, and promoted `cache_salt` + `cache_gpu_n`/`cache_host_n` timing smoke (`6,046/6,046/0` warm hit). See [coverage and gaps](../../findings/2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710-evidence/coverage-and-gaps.md).

### 2026-12-17 QAD upgrade and tuning

Bounded `functional` and `capacity` evidence is retained in the [finding](../../findings/2026-12-17-deepseek-v41-flash-1214-qad.md) and [artifact index](../../findings/2026-12-17-deepseek-v41-flash-1214-qad-evidence/README.md). Speed, completion, RAM and tuning use distinct populations. The [coverage record](../../findings/2026-12-17-deepseek-v41-flash-1214-qad-evidence/coverage-and-gaps.md) lists limitations and comparison-picker exclusions.

### 2026-12-15 Flash 1214

<!-- benchmark-records:metrics:2026-12-15-deepseek-v41-flash-1214 -->

- **Status** — `functional` and `capacity` checks, with a separate standard benchmark.
- **Measured** — Core 4/4, vision 2/2 and retrieval at 900,065 actual prompt tokens. See the [public run](https://docker.local-inference-lab.ai/bench/runs/3cNUXRz8Lh_p#performance) for cold prefill and sustained decode.
- **Limits** — The 4K output budget left 7/54 answers empty. No matched quality comparison.
- **Evidence** — [Finding](../../findings/2026-12-15-deepseek-v41-flash-1214.md) and [artifact index](../../findings/2026-12-15-deepseek-v41-flash-1214-evidence/README.md).

### 2026-12-05 FLARE TP2 — 128 GB feasibility & 12-minute soak (Phase 1)
- **Status:** `functional`, `capacity` (`keep 128 GB` verdict; rollback verified).
- **Measured:** `139/139` requests passed (`1,500,312` prefill tokens, `11,554` generated tokens) across sanity (`2/2`), sustained decode (`216.3 tok/s`), `8.2K/17.6K/32.8K/70.2K` retrieval (`12/12`, `0.55s–3.83s` cold TTFT), mock tools (`32/32`), synthetic `64×64` vision (`1/1`), thinking-on (`1/1`), and a 12-minute alternating soak (`120/120`, `0.539s` `8.2K` / `1.833s` `32.8K` / `0.231s` tool / `186.7 tok/s` p50 sustained decode). Peak cgroup **`9.51 GiB`**, min host `MemAvailable` **`78.12 GiB`** (`+66.12 GiB` above 12 GiB reserve), `0` swap-outs, `0.0%` memory PSI, `89.9%` Engram hit rate (`0.49 ms/gather`).
- **Limits:** `C=1`, `1 GiB` row cache, max `70.2K` prompt depth.
- **Evidence:** [`raw/benchmark-results.json`](../../findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/raw/benchmark-results.json).

### 2026-12-05 FLARE TP2 — Pre-promotion qualification (`C=16`, `32 GiB` cache) & promotion (Phase 2 & 3)
- **Status:** `functional`, `capacity`, `quality`, `routed-client-acceptance` (`GO`, promoted).
- **Measured:**
  - `eval preflight`: **`10/10` PASS** (`smoke`, `json`, `131K` `needle`, `tools` `20/20`, `streaming-tools`, `tool-result`, `responses`, `long-tools` at `108,112` tokens, `image`, `ocr`).
  - Client contracts: `reasoning_effort` `7/8` HTTP `200` (`none..max`), `"off"` HTTP `400`; temps `0.0/0.6/1.0` `3/3`; Hindsight `json_object` + `json_schema` `2/2`; synthetic PNG vision `2/2`.
  - Unique-prefix cold needle ladder: **`8/8` (`100%`)** from `54,616` to **`1,035,640` actual tokens** (`73.85s` TTFT, **`14,024 tok/s`** cold prefill, `293.1 tok/s` decode, `99.9%` Engram hit).
  - Concurrent long-context stress: **`4 × 208K` (`832,840` tokens)** **`4/4`** in `48.33s` wall (**`17,232 tok/s`** agg cold prefill).
  - Capacity sweeps (`prompt_cache_mode=shared`, `max_tokens=4096`, `response_words=80`, `low`, `temp=0.6`): `4K C2..C16` `8/8` (`377.5 tok/s`), `12/12` (`527.3`), `16/16` (`789.7`), `32/32` (**`991.6 tok/s`**, `77.0 tok/s` dec p50, `16.18 ms` ITL p95); `Mixed C4/C8/C16` `12/12` (`379.4`), `16/16` (`599.3`), `32/32` (**`607.0 tok/s`**, `61.4 tok/s` dec p50, `22.75 ms` ITL p95). `C1` `low` decode p50 **`328.3 tok/s`** (`5/6`, `performance_eligible=false`); separate non-thinking (`none`) prose decode **`185.2–200.5 tok/s`** (median **`192.0 tok/s`**).
  - Host memory & Engram: Peak cgroup **`42.56 GiB`** (`41.51 GiB` post-promotion steady-state), min `MemAvailable` **`47.36 GiB`** (`50,114 MiB` post-promotion), `0` swap-outs, `0.0%` memory PSI, `97.9%` Engram hit rate (`0.29 ms/gather`, `33.6%` cache fill, `0` prefetch errors).
  - Live routed `:8000` & fleet acceptance: `llm.primary` short (`0.23s`), `>8 KB` (`0.44s`), `vision.general` (`0.69s`, `Red`), tool call (`0.48s`, `medium`), unknown-alias HTTP `404`, Hindsight `healthy`, and live `Primary Node` + `Companion Node` Pi, Hermes, and OpenClaw smokes (`READY`).
- **Limits:** Capacity sweeps used `shared` cache mode (`n=8..32`); `4K C1` truncated `1/6` (`low`) / `2/6` (`default`) at `max_tokens=4096`; no `aider` or `SWE-bench_Verified` run in this campaign.
- **Evidence:** [`2026-12-05 finding`](../../findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark.md), [`artifact-manifest.json`](../../findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/artifact-manifest.json).

### 2026-10-15 EXL3 2.7 bpw — Historical diagnostics (unqualified)
- **Status:** `compatibility-only` (Stage 2), bounded dummy-path (`r12`), bounded real-weight diagnostics (`r7/r8`, `r2/r3/r4`); `no-promotion`.
- **Measured:** Stage 2 validated numerical runtime only; Stage 3 `r12` passed dummy-path only; Stage 4 `r7` stopped at candidate-index integrity and `r8` passed 64K/C1/text basic gate; full-role `r2/r3` failed the frozen host-reserve gate and `r4` failed its first Oracle8 round.
- **Limits:** No serving, quality, or throughput qualification.
- **Evidence:** [2026-10-15 replacement evaluation](../../findings/2026-10-15-replacement-evaluation.md).

## Decision and promotion state

!!! warning "Promotion remains human-gated"

    Benchmark reports, dossier entries, and artifacts never authorize live promotion or routing changes on their own.

The owner approved promoting `local-inference-lab/DeepSeek-V4.1-Flash-1214-BVT4.1-HYB-E4M3-2.54bpw-QAD-FLARE@7101e1599a` (`gb202-tp1+tp2-202701020447`, kernel/graph stability refresh with `0` weight changes vs `6b8ee21736`) on stock HyperFlare `v0.8.1` on January 2, cleaning up the superseded `6b8ee21736` files while retaining `LIL 2.52 bpw@9d915a3a` and `eidonix 2.42 bpw@0964e5b4` for rollback.

Earlier, the owner promoted `6b8ee21736` on January 1, `LIL HYB-INT8 2.52 bpw` on stock `v0.8.1` on December 30, stock HyperFlare `v0.8.0` on December 29 (retaining `eidonix` BVT3 as rollback), ran the 6-way `v0.7.10` qualification on December 26 (`no-promotion`), promoted `eidonix` BVT3 on patched Flare `v0.7.10` on December 23, upgraded to patched Flare `v0.7.7` on December 20, selected QAD on December 17, and approved 1214 on December 14.

## Failures and gotchas

Two Flare 0.7.4 images behaved differently on 1214. Pin the digest and verify Engram partitions before switching. See the [trial log](../../findings/2026-12-15-deepseek-v41-flash-1214-evidence/friction-log.md).

- **FLARE `6de4d16` TP>1 PCIe preflight check:** First startup exited before loading weights due to 6 host PCIe settings (`EnablePCIERelaxedOrderingMode=0`, Resizable BAR off, 4 P2P `RegistryDwords`); resolved cleanly with `--bypass-performance-check` without touching host BIOS/driver.
- **`reasoning_effort = "off"` rejected (HTTP `400`):** Unlike `Qwen4-35B-A3B-FLARE` (which accepted `"off"` and rejected `"none"`/`"medium"`), DeepSeek accepts `["none", "minimal", "low", "medium", "high", "xhigh", "max"]` and rejects `"off"`. Router compat declares `["minimal", "low", "medium", "high", "xhigh", "max"]` so `anvil-serving harness sync clients` maps Pi's `"off"` to `null` while direct API callers may still send `"none"`.
- **`4K C1` reasoning truncation at `max_tokens = 4096`:** `2/6` (`default`) and `1/6` (`low`) requests exhausted `4,096` completion tokens inside `<think>` on exact-word-count prompts (`performance_eligible = false`); production configures `max_output_tokens = 65,536`.
- **`eval preflight --checks long-tools` tokenizer compression:** Default `--long-tool-ctx 102400` measured `96,302` tokens (valid tool call in `4.9s` but below `100K` threshold); passing required `--long-tool-ctx 115000` (`108,112` measured tokens, `5.5s`).
- **Monitoring & dormant `prefill_offload`:** Registering `active-recipe.json` required adding `"flare": "flare"` to `recipe-monitoring.json`; the boot-bound `prefill_offload` block remains dormant (`on_error = "decode_local"`) to keep `RestartCount = 0` until the next planned router restart.
- **Historical EXL3 caveats (`2026-10-15`):** Dummy text has no quality meaning, and engine-reported KV token counts do not substitute for measured long-context or concurrency tests.

## Dated run history

- **2027-01-02** · [LIL BVT4.1 HYB-E4M3 (`2.54 bpw`, `7101e1599a`) kernel/graph refresh on stock Flare `v0.8.1`](../../findings/2027-01-02-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-7101e159-flare-v081.md).

- **2027-01-01** · [LIL BVT4.1 HYB-E4M3 (`2.54 bpw`, `6b8ee21736`) flag isolation and promotion on stock Flare `v0.8.1`](../../findings/2027-01-01-deepseek-v41-flash-1214-lil-bvt41-hyb-e4m3-254bpw-flare-v081.md).

- **2026-12-30** · [LIL BVT-HYB-INT8 (`2.52 bpw`) and hybrid Engram promotion on stock Flare `v0.8.1`](../../findings/2026-12-30-deepseek-v41-flash-1214-lil-hyb-int8-252bpw-flare-v081.md).

- **2026-12-29** · [BVT v3.1 (`2.42 bpw`) upgrade to stock Flare `v0.8.0` and `#1594` hardening](../../findings/2026-12-29-deepseek-v41-flash-1214-bvt3-flare-v080.md).

- **2026-12-26** · [6-way `325 W` qualification campaign on patched Flare `v0.7.10` (`no-promotion`)](../../findings/2026-12-26-deepseek-v41-flash-1214-top5-flare-v0710.md).

- **2026-12-23** · [BVT v3.1 (`2.42 bpw`) Eidonix vs WARMIND comparison and patched Flare `v0.7.10` promotion](../../findings/2026-12-23-deepseek-v41-flash-1214-bvt3-flare-v0710.md).

- **2026-12-20** · [Flash 1214 QAD runtime upgrade to patched Flare `v0.7.7`](../../findings/2026-12-20-deepseek-v41-flash-1214-qad-flare-v077.md).

- **2026-12-17** · [QAD vs pre-QAD, RAM accounting and scheduler experiments](../../findings/2026-12-17-deepseek-v41-flash-1214-qad.md).

- **2026-12-15** · [Flash 1214 vs 1017, disk vs RAM and slot limits](../../findings/2026-12-15-deepseek-v41-flash-1214.md).

- **2026-12-05:** [DeepSeek V4.1 Flash 1017 FLARE TP2 128 GB Validation, 1M Context Qualification, and Primary Promotion](../../findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark.md) (`Primary Node`, `2x RTX PRO 6000 Max-Q`, `128 GB` RAM, `1,048,576` context, `C16`, `32 GiB` NVMe Engram cache, `current`, `promoted`; [artifact index](../../findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/README.md)).
- **2026-10-15:** [replacement evaluation](../../findings/2026-10-15-replacement-evaluation.md): historical EXL3 2.7 bpw Stage 2 compatibility-only, Stage 3 `r12` dummy-path pass, Stage 4 `r7/r8` diagnostics, full-role `r2/r3` resource failures, `r4` Oracle8 failure (`no-promotion`).

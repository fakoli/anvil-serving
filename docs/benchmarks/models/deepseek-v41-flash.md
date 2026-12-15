# DeepSeek V4.1 Flash

<!-- benchmark-dossier/v2 -->

## Current status and review date

!!! info "Decision snapshot (2026-12-05 Primary Node 128 GB validation, 1M qualification, & promotion)"

    - **Product role:** User-authorized `current`, `promoted` primary deployment (`llm.primary`, `llm.auxiliary`, `vision.general`, `vision.ocr`).
    - **Selected configuration:** `local-inference-lab/DeepSeek-V4.1-Flash-1017-TrellisMX-2.35bpw-FLARE` (`revision 441d66d52659eba55714d981988161af0327adb8`, `gb202`, signed & verified) in single-instance `TP=2` mode on `ghcr.io/local-inference-lab/flare@sha256:562819fe86fbd1db4c3c753b754a6e94ff257ed6f81904b3bed542f3a3aeb6d5` (`release-6de4d16-main-20261205`), `--gpus 0,1`, `--max-concurrency 16`, DSpark `MTP-7` adaptive verification, NVMe disk+`io_uring` Engram (`32 GiB` row cache + `5.72 GiB` resident RAM scales, `4` disk workers), `--prefix-cache-memory 0`, `--kv-cache-limit memory` (`11.1 GiB` / `6,626,304` KV tokens), `--bypass-performance-check`, `1,048,576` context, `65,536` max output, `["text", "image"]` (`images_per_request=8`), `temperature=0.6`, `top_p=0.95`, `supportedReasoningEfforts=["minimal", "low", "medium", "high", "xhigh", "max"]` (direct API also accepts `"none"`).
    - **Measured hardware:** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition`, `96 GiB` each; `128 GB` / `122.7 GiB` host RAM; PCIe Gen5 NVMe).
    - **Evidence and bounded result:** `functional`, `capacity`, `quality`, `routed-client-acceptance`; **`keep 128 GB`** (`139/139` Phase 1 soak at `9.51 GiB` peak cgroup / `78.12 GiB` min `MemAvailable`; `200/200` Phase 2 `C=16` `32 GiB` cache at `42.56 GiB` peak cgroup / `47.36 GiB` min `MemAvailable`, `0` swap-outs, `0.0%` memory PSI), `10/10` `eval preflight` (`20/20` tools, `108K` `long-tools`, `image`, `ocr`), **`8/8` unique-prefix needle retrieval through `1,035,640` actual tokens** (`73.85s` cold TTFT, `14,024 tok/s` prefill, `99.9%` Engram hit), **`4/4` concurrent `4×208K`** (`832,840` tokens in `48.33s`, `17,232 tok/s` agg), `328.3 tok/s` `C=1` decode p50 (`192.0 tok/s` non-thinking prose), **`991.6 tok/s`** `4K C16` agg (`32/32`), and **`607.0 tok/s`** `Mixed C16` agg (`32/32`).
    - **Decision:** `current`, `promoted` on `Primary Node`; [`local-inference-lab/Qwen4-35B-A3B-FLARE`](qwen4-35b-a3b.md) `1P1D` retained as rollback.
    - **Important limitation:** Phase 2 capacity sweeps (`4K C2..C16`, `Mixed C4/C8/C16`) used `prompt_cache_mode=shared` and small samples (`n=8..32`); `4K C1` under `max_tokens=4096` truncated `1/6` (`low`) and `2/6` (`default`) inside `<think>` (`performance_eligible=false`); no `aider` Polyglot or `SWE-bench_Verified` run in this window; upstream rejects `reasoning_effort="off"` (HTTP `400`); `--bypass-performance-check` used on unmodified host PCIe settings.
    - **Evidence cutoff:** 2026-12-05.
    - **Review dates:** 2026-12-05 (FLARE TP2 promotion); 2026-10-15 (historical EXL3 2.7 bpw diagnostics).

### Review narrative

This dossier is distinct from the historical [DeepSeek V4 Flash 0731](deepseek-v4-flash.md) dossier. It tracks two separate lineages on `Primary Node`'s dual RTX PRO 6000 Blackwell Max-Q pair:

1. **2026-12-05 FLARE TrellisMX 2.35 bpw TP2 (promoted):** Solved the 128 GB host-RAM constraint cleanly via NVMe `O_DIRECT+io_uring` Engram with resident RAM scales (`5.72 GiB`) and a bounded row cache (`1 GiB` in Phase 1 validation, `32 GiB` in Phase 2 qualification and promotion), eliminating Selene shared-memory staging and leaving `47.36–50.11 GiB` free host RAM while qualifying `1,035,640` actual context tokens and `C=16` native concurrency. See [the 2026-12-05 finding](../../findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark.md).
2. **2026-10-15 EXL3 2.7 bpw diagnostics (historical, rejected/unqualified):** Earlier EXL3 diagnostics (`sudoingx/DeepSeek-V4.1-Flash-EXL3-2.7bpw@f7451e96`) retained compatibility-only Stage 2, bounded Stage 3 dummy-path (`r12`), Stage 4 checksum/basic diagnostics (`r7/r8`), full-role `r2/r3` resource-policy failures, and `r4` first-round Oracle8 failure. See [the 2026-10-15 replacement evaluation](../../findings/2026-10-15-replacement-evaluation.md).

## Immutable identity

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

- **2026-12-05 promoted TP2 topology:** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition`, `96 GiB` / `97,887 MiB` each, `300 W` TDP; `128 GB` / `122.70 GiB` OS-usable system RAM; PCIe Gen5 NVMe XFS). Single-instance `TP=2` across both GPUs (`176.4 GiB` allocated GPU memory + `11.1 GiB` GPU KV pool) with NVMe-backed Engram and zero Selene shared-memory pool.
- **2026-10-15 historical EXL3 diagnostics:** Stage 2 used one RTX PRO 6000 Max-Q GPU; Stages 3–4 and full-role `r2/r3/r4` used the dual-GPU TP2 pair.

## Engine, quantization, KV, context, and concurrency recipe

### Promoted FLARE TP2 recipe (`2026-12-05`)
- **Router contract (`llm.primary`, `llm.auxiliary`, `vision.general`, `vision.ocr`):** `served_model_name = "DeepSeek-V4.1-Flash"`, `1,048,576` context, `65,536` max output tokens, `C16` concurrency, `kv_cache_capacity_tokens = 6,626,304`, `modalities = ["text", "image"]` (`images_per_request = 8`), `supportedReasoningEfforts = ["minimal", "low", "medium", "high", "xhigh", "max"]` (direct API also accepts `"none"`), `extra_body_defaults = { temperature = 0.6, top_p = 0.95 }`.
- **Container & engine settings:** `--gpus 0,1`, `--max-concurrency 16`, `--mtp-draft-tokens 7`, `--mtp-adaptive-verification`, `--mtp-max-verification-token-budget 64`, `--mtp-adaptive-verification-alpha 1.0`, `--scheduler-policy balanced`, `--embedding-table-storage disk`, `--embedding-table-cache-size 32G`, `--embedding-table-resident-scales`, `--embedding-table-workers 4`, `--prefix-cache-memory 0`, `--kv-cache-limit memory`, `--bypass-performance-check`; container cgroup `56 GiB` RAM cap / `0` swap (`memory.swap.max = 0`), `12 GiB` host reserve, `ulimits = ["memlock=-1:-1"]`, `security_opt = ["no-new-privileges:true", "seccomp=unconfined"]`, `--restart unless-stopped`.
- **Phase 1 128 GB validation recipe:** Identical image/weights with `--max-concurrency 1`, `--embedding-table-cache-size 1G`, `--embedding-table-workers 1`, `64 GiB` cgroup cap / `0` swap (`11.5 GiB` / `6,932,224` KV tokens).

### Historical EXL3 recipe (`2026-10-15`, unqualified)
- Stage 3/4 configured EXL3 2.7 bpw, TP2, C1, 64K context, text-only, 512 MiB KV, `FULL_DECODE_ONLY`. Full-role `r2/r3/r4` configured 327680/C4, 8 images, 2 GiB/1.5 GiB KV override, and 2048 batch tokens; see [2026-10-15 configuration reconstruction](../../findings/2026-10-15-replacement-evaluation/configuration-reconstruction.json).

## Evidence by measurement class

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

After explicit user authorization (`2026-12-05`), `local-inference-lab/DeepSeek-V4.1-Flash-1017-TrellisMX-2.35bpw-FLARE` `TP=2` is **`current`, `promoted`** on `Primary Node` (`llm.primary`, `llm.auxiliary`, `vision.general`, `vision.ocr`) via zero-restart `route_revision = 4` (`RestartCount = 0`), with [`local-inference-lab/Qwen4-35B-A3B-FLARE`](qwen4-35b-a3b.md) `1P1D` retained for rollback.

## Failures and gotchas

- **FLARE `6de4d16` TP>1 PCIe preflight check:** First startup exited before loading weights due to 6 host PCIe settings (`EnablePCIERelaxedOrderingMode=0`, Resizable BAR off, 4 P2P `RegistryDwords`); resolved cleanly with `--bypass-performance-check` without touching host BIOS/driver.
- **`reasoning_effort = "off"` rejected (HTTP `400`):** Unlike `Qwen4-35B-A3B-FLARE` (which accepted `"off"` and rejected `"none"`/`"medium"`), DeepSeek accepts `["none", "minimal", "low", "medium", "high", "xhigh", "max"]` and rejects `"off"`. Router compat declares `["minimal", "low", "medium", "high", "xhigh", "max"]` so `anvil-serving harness sync clients` maps Pi's `"off"` to `null` while direct API callers may still send `"none"`.
- **`4K C1` reasoning truncation at `max_tokens = 4096`:** `2/6` (`default`) and `1/6` (`low`) requests exhausted `4,096` completion tokens inside `<think>` on exact-word-count prompts (`performance_eligible = false`); production configures `max_output_tokens = 65,536`.
- **`eval preflight --checks long-tools` tokenizer compression:** Default `--long-tool-ctx 102400` measured `96,302` tokens (valid tool call in `4.9s` but below `100K` threshold); passing required `--long-tool-ctx 115000` (`108,112` measured tokens, `5.5s`).
- **Monitoring & dormant `prefill_offload`:** Registering `active-recipe.json` required adding `"flare": "flare"` to `recipe-monitoring.json`; the boot-bound `prefill_offload` block remains dormant (`on_error = "decode_local"`) to keep `RestartCount = 0` until the next planned router restart.
- **Historical EXL3 caveats (`2026-10-15`):** Dummy text has no quality meaning, and engine-reported KV token counts do not substitute for measured long-context or concurrency tests.

## Dated run history

- **2026-12-05:** [DeepSeek V4.1 Flash 1017 FLARE TP2 128 GB Validation, 1M Context Qualification, and Primary Promotion](../../findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark.md) (`Primary Node`, `2x RTX PRO 6000 Max-Q`, `128 GB` RAM, `1,048,576` context, `C16`, `32 GiB` NVMe Engram cache, `current`, `promoted`; [artifact index](../../findings/2026-12-05-deepseek-v41-flash-1017-flare-tp2-benchmark-evidence/README.md)).
- **2026-10-15:** [replacement evaluation](../../findings/2026-10-15-replacement-evaluation.md): historical EXL3 2.7 bpw Stage 2 compatibility-only, Stage 3 `r12` dummy-path pass, Stage 4 `r7/r8` diagnostics, full-role `r2/r3` resource failures, `r4` Oracle8 failure (`no-promotion`).

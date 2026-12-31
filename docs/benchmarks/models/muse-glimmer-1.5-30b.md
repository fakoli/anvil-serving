# Muse-Glimmer-1.5-30B (Abliterated GGUF + Vision + DFlash2)

<!-- benchmark-dossier/v2 -->

## Current status and review date

!!! info "Decision snapshot"

    - **Product role:** Selected co-resident `llm.secondary` model on `Secondary Node` alongside image-only `FLUX.2 Klein 4B FP8`.
    - **Selected or best-qualified configuration:** `Kujirachan/Muse-Glimmer-1.5-30B-CHiPS-Abliterated-V2-GGUF` (`UD-Q4_K_XL`, V3 weights) + Unsloth `mmproj-Q8_0` (`1.914 GiB`, promoted after follow-up tuning; Arm 1B qualification baseline used `mmproj-Q4_K_M`, `1.550 GiB`) + Unsloth `dflash-Q4_K_M` (`--spec-type draft-dflash2 --spec-draft-n-max 15`), `llama.cpp` `1.2.0-dev` build `13849` (`43f93ee8f`), `131,072` unified `Q8_0` KV, `C=2`, `--ubatch-size 1024 --threads 12 --threads-batch 16`, single RTX 5090.
    - **Measured hardware:** `1× NVIDIA GeForce RTX 5090` (`32,607 MiB`, `sm_120`, Windows 11 / Docker Desktop WSL2, `93.67 GiB` RAM / `72 GiB` WSL2 cap). No other GPU was measured.
    - **Evidence:** `functional`, `quality` — Arm 1B (`mmproj-Q4_K_M`, `ubatch 512`) passed `9/9` official `eval preflight` (`101,922`-token `long-tools`, `image`, `ocr`), `123/123` frozen coding (`21/21` whole solutions), `150.93 tok/s` warm 4K prose (`+80.7%` vs `83.51 tok/s` no-spec control), and zero-error simultaneous `FLUX.2 Klein 4B FP8` overlap at `26,762 MiB` clean peak (`5,426 MiB` free VRAM). Follow-up 3-arm tuning (`opt1`/`opt2`/`opt5`) verified `+4.0%` 32K/64K prefill (`4,021`/`3,740 tok/s`) from `--ubatch-size 1024 --threads-batch 16` and `21,129 MiB` solo steady VRAM (`11,059 MiB` free) with `mmproj-Q8_0` + `Q8_0` KV; final live co-resident MCP acceptance completed `768×768` in `6.77s` warm at `26,146 MiB` combined (`6,042 MiB` free).
    - **Decision:** `current`, `promoted` on `Secondary Node` (human-authorized co-resident secondary profile); Arm 2 (`no-spec`) retained as matched control, Arm 3 (`UD-Q3_K_XL`) retained as VRAM-tight challenger, and prior `Swift-1.5` manifests retained for rollback.
    - **Important limitation:** Warm 4K speed cells are small natural-output runs (`n=5` solo, `n=3` overlap) rather than a `capacity-v3` `n=100` p99 study, and simultaneous two-slot 131K saturation was not run.
    - **Review dates:** evidence included through 2026-12-31; dossier reviewed 2026-12-31.

Portable recipes live in `configs/muse-glimmer-1.5-30b-abliterated-llamacpp-rtx5090-recipes.toml` (see [all recipes](../../recipes/index.md)). Jump to [decision](#decision-and-promotion-state), [known limitations](#failures-and-gotchas), or [dated evidence](#dated-run-history).

<!-- benchmark-records:metrics:2026-12-31-rtx5090-glimmer15-klein4b-coresident -->

### Review narrative

#### 2026-12-31 — Co-resident RTX 5090 qualification and selection

Evaluated three matched `llama.cpp` build `13849` configurations of `Muse-Glimmer-1.5-30B-CHiPS-Abliterated-V2` (V3 weights) with native vision (`mmproj-Q4_K_M`) on one RTX 5090, both solo and running concurrently with `FLUX.2 Klein 4B FP8` image generation, followed by a 3-arm recipe tuning sweep (`opt1`/`opt2`/`opt5`) testing `--ubatch-size 1024 --threads-batch 16`, `DFlash2 n_max` (`6`/`8`/`15`), KV precision (`F16` vs `Q8_0`), and 8-bit vision (`mmproj-Q8_0`, `1.914 GiB`). Because 39 of the model's 52 layers are `SWA-2048` and only 13 are full-attention with 2 KV heads, a 131K unified `Q8_0` KV pool consumes only `~0.85 GiB`, leaving `11,325 MiB` free solo on Arm 1B (`mmproj-Q4_K_M`), `11,059 MiB` free solo on the promoted `mmproj-Q8_0` + `ubatch 1024` profile (`21,129 MiB` steady), and `5,426–6,042 MiB` free during simultaneous `FLUX.2 Klein 4B FP8` renders. **Outcome:** Arm 1B (`UD-Q4_K_XL` + `DFlash2 n_max=15`) tuned with `--ubatch-size 1024 --threads-batch 16` and `mmproj-Q8_0` was selected over Arm 2 (no-spec) for its `+80.7%` prose and `4×–6×` structured-decode speedup at `+2.22 GiB` VRAM, and over Arm 3 (`UD-Q3_K_XL`) because 3-bit quantization inflated short-prompt reasoning past `max_tokens=512`.

## Immutable identity

### Kujirachan V3 GGUF + Unsloth auxiliary artifacts on llama.cpp b13849

- **Model:** `Kujirachan/Muse-Glimmer-1.5-30B-CHiPS-Abliterated-V2-GGUF@9c0bbd09f5a4d2d5baca2af7220283a78ba0f01f` — `UD-Q4_K_XL` (`14.609 GiB`, SHA-256 `4dedf13368f3486c4d59d6130f627ed265e86f38dc4c468618f63f823d239ce9`), served as `muse-glimmer-1.5-30b-abliterated-ud-q4kxl-dflash2`; `UD-Q3_K_XL` (`13.146 GiB`, SHA-256 `3fb62f5ffdc41bafa5a6674fc6ff3825f44f005dc46c89fc859dc7e58e83914c`), served as `muse-glimmer-1.5-30b-abliterated-ud-q3kxl-dflash2`.
- **Runtime:** `llama.cpp` `1.2.0-dev` build `13849` (commit `43f93ee8f`), immutable image `ghcr.io/ggml-org/llama.cpp@sha256:da5e0495c64d7cf7c6ddded775d7c69c68c48c0ae1b2f6ced6235aa3446ad85e`.
- **Artifacts:** `unsloth/Muse-Glimmer-1.5-30B-GGUF@3fd47b689ebdc2e160b537717cae869a85e1811a` — `mmproj-Muse-Glimmer-1.5-30B-Q4_K_M.gguf` (`1.550 GiB`, Arm 1B/2/3 qualification baseline), `mmproj-Muse-Glimmer-1.5-30B-Q8_0.gguf` (`1.914 GiB`, follow-up sweep and promoted live recipe), and `dflash-Muse-Glimmer-1.5-30B-Q4_K_M.gguf` (`1.755 GiB`).
- **License:** Upstream community GGUF derivative; verify upstream base license before redistribution.

## Tested hardware and topology

- **Measured:** `1× NVIDIA GeForce RTX 5090` (`32,607 MiB`, `sm_120`, driver `621.47`) on `Secondary Node` (`AMD Ryzen 9 9950X3D2`, `93.67 GiB` DDR5, Windows 11 + Docker Desktop WSL2 with `72 GiB` VM cap).
- **Protected or co-resident:** Co-resident `ComfyUI v0.35.2` image worker (`FLUX.2 Klein 4B FP8`, `8,192 MiB` reservation) sharing the same RTX 5090 in split mode.
- **Execution mode:** Direct loopback endpoints (`127.0.0.1`) during solo and simultaneous-overlap evaluation; split-mode co-residency in production.
- **Comparability boundary:** Single-GPU RTX 5090 measurements are not directly comparable to multi-GPU or other-accelerator tiers.

## Engine, quantization, KV, context, and concurrency recipe

Portable recipes: `configs/muse-glimmer-1.5-30b-abliterated-llamacpp-rtx5090-recipes.toml` ([recipes index](../../recipes/index.md)).

### Arm 1B (promoted tuning) — Selected co-resident profile (`UD-Q4_K_XL` + vision + `DFlash2`)

- **Engine and image:** `llamacpp` `1.2.0-dev` b13849 (`43f93ee8f`), `sha256:da5e0495c64d7cf7c6ddded775d7c69c68c48c0ae1b2f6ced6235aa3446ad85e`.
- **Weights and KV:** `UD-Q4_K_XL` (`14.609 GiB`) + `mmproj-Q8_0` (`1.914 GiB`, promoted live recipe; Arm 1B qualification baseline used `mmproj-Q4_K_M`, `1.550 GiB`) + `dflash-Q4_K_M` (`1.755 GiB`), unified `Q8_0` KV (`--kv-unified --cache-type-k q8_0 --cache-type-v q8_0`).
- **Topology:** Single GPU (`--n-gpu-layers 999`), co-resident with `FLUX.2 Klein 4B FP8` (`CPU` `qwen_3_4b.safetensors` encoder, `--cache-lru 1`).
- **Contract:** `131,072` context, `16,384` max output, `max_concurrency = 2` (`--parallel 2`), `["text", "image"]` (`images_per_request = 4`), thinking enabled (`low`/`medium`/`high`/`xhigh`).
- **Runtime controls:** `--spec-draft-model /models/dflash-Muse-Glimmer-1.5-30B-Q4_K_M.gguf --spec-type draft-dflash2 --spec-draft-n-max 15 --batch-size 2048 --ubatch-size 1024 --threads 12 --threads-batch 16 --flash-attn on --jinja --metrics` (Arm 1B baseline used `--ubatch-size 512 --threads-batch 12`).
- **Recipe:** `configs/muse-glimmer-1.5-30b-abliterated-llamacpp-rtx5090-recipes.toml` (Arm 1B, promoted tuning).

### Arm 2 — Matched no-speculation control (`UD-Q4_K_XL` + vision)

- **Engine and image:** Identical to Arm 1B.
- **Weights and KV:** Identical target and `mmproj-Q4_K_M`, omitting `--spec-draft-model`, `--spec-type`, and `--spec-draft-n-max`.
- **Topology:** Single GPU solo (`18,413 / 18,593 MiB` steady/peak, `13,595 MiB` free).
- **Contract:** `131,072` context, `C=2`, `["text", "image"]`.
- **Runtime controls:** Identical to Arm 1B minus speculative flags.
- **Recipe:** `configs/muse-glimmer-1.5-30b-abliterated-llamacpp-rtx5090-recipes.toml` (Arm 2 control).

### Arm 3 — Smaller-quant challenger (`UD-Q3_K_XL` + vision + `DFlash2`)

- **Engine and image:** Identical to Arm 1B.
- **Weights and KV:** `UD-Q3_K_XL` (`13.146 GiB`) + `mmproj-Q4_K_M` + `dflash-Q4_K_M`, unified `Q8_0` KV (`19,053 / 19,323 MiB` steady/peak, `12,865 MiB` free).
- **Topology:** Single GPU, co-resident with `FLUX.2 Klein 4B FP8`.
- **Contract:** `131,072` context, `C=2`, `["text", "image"]`.
- **Runtime controls:** Identical to Arm 1B.
- **Recipe:** `configs/muse-glimmer-1.5-30b-abliterated-llamacpp-rtx5090-recipes.toml` (Arm 3 challenger).

## Evidence by measurement class

### Functional, long-context, and vision gates (Arm 1B & Arm 3)

- **Status:** `functional` — complete (`9/9` official `eval preflight`, `3/3` strict ZIP tools, `3/3` OCR, `3/3` needles through `115,185` tokens, `4/4` `/metrics`).
- **Measured:** Arm 1B passed `9/9` `eval preflight` (`smoke`, `json`, `65K` needle, `20/20` tools, `101,922`-token `long-tools`, `streaming-tools`, `tool-result`, `image`, `ocr`); warm tools ran at `437.0–517.2 tok/s` (`0.088s` TTFT), OCR at `313.1 tok/s`, and needles at `458.9` (`32K`), `390.8` (`64K`), and `411.1 tok/s` (`115,185` actual tokens).
- **Limits:** `long-tools` required `--long-tool-ctx 120000` because the 200K BPE tokenizer compresses nominal 102.4K prompts to 87K tokens; simultaneous 2-slot 131K saturation was not run.
- **Evidence:** [2026-12-31 finding](../../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident.md) · [Arm 1B preflight JSON](../../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/arm1b-q4kxl-dflash2-preflight-9of9.json) · [Arm 1B LLM JSON](../../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/arm1b-q4kxl-dflash2-llm.json).

### Quality — frozen coding suite (Arm 1B & Arm 3)

- **Status:** `quality` — complete (`123/123` behavioral cases, `21/21` whole solutions on both Arm 1B and Arm 3).
- **Measured:** Graded independently with `grade.py --reviewed --expected-repetitions 3`; `100%` pass rate across all 7 coding tasks × 3 repetitions (`20,817 MiB` peak VRAM on Arm 1B).
- **Limits:** Bounded 7-task suite; SWE-bench and Aider were not executed in this window. On short 4K prose (`max_tokens=512`), Arm 3 (`UD-Q3_K_XL`) hit `finish_reason=length` due to 3-bit reasoning inflation while Arm 1B (`UD-Q4_K_XL`) completed cleanly in `218` tokens (`finish_reason=stop`).
- **Evidence:** [Arm 1B coding summary](../../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/arm1b-q4kxl-dflash2-coding-summary.json) · [Arm 3 LLM JSON](../../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/arm3-q3kxl-dflash2-llm.json).

### Speed and simultaneous media co-residency (Arm 1B vs Arm 2 vs Arm 3)

- **Status:** `functional` (matched scout and overlap telemetry; not a `capacity-v3` `n=100` population).
- **Measured:** Warm 4K prose (`n=5`, Arm 1B `mmproj-Q4_K_M` + `ubatch 512`): Arm 1B `150.93 tok/s` (`1.583s` E2E) vs Arm 2 no-spec `83.51 tok/s` (`2.761s` E2E, `+80.7%`). Simultaneous overlap with `FLUX.2 Klein 4B FP8` (`512`/`768`/`1024`): `0` errors across all runs; Arm 1B + CPU-encoder Klein 4B peaked at `26,762 MiB` (`5,426 MiB` free) on clean start and rendered warm `768`/`1024` images in `6.98s`/`7.68s` under `--cache-lru 1` while sustaining `149.63 tok/s` concurrent LLM decode. Follow-up 3-arm tuning (`opt1`/`opt2`/`opt5`) showed `--ubatch-size 1024 --threads-batch 16` boosted 32K/64K prefill `+4.0%` (`4,021`/`3,740 tok/s`), `n_max=15` led tools (`458.7–546.4 tok/s`), OCR (`448.5 tok/s`), and 64K needles (`470.1 tok/s`), and `mmproj-Q8_0` + `Q8_0` KV held `21,129 MiB` solo steady (`11,059 MiB` free), passing final live MCP co-resident acceptance (`6.77s` warm `768×768` at `26,146 MiB` combined / `6,042 MiB` free).
- **Limits:** Small `n=3..5` natural-output populations; no p99 claim.
- **Evidence:** [Arm 2 control](../../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/arm2-q4kxl-nospec-llm.json) · [Clean CPU-enc overlap](../../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/overlap-arm1b-cpuenc-clean.json) · [LRU-1 CPU-enc overlap](../../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/overlap-arm1b-cpuenc-lru1.json) · [opt1](../../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/opt1-dflash-n8-f16kv.json) · [opt2](../../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/opt2-dflash-n6-q8kv-mmq8.json) · [opt5](../../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/opt5-dflash-n15-f16kv-mmq8-ub1024.json).

## Decision and promotion state

!!! warning "Promotion remains human-gated"

    A configuration, load, health check, benchmark, qualification, or
    documentation update does not authorize a serve, route, or client-catalog
    change.

### Retained or selected

- **Arm 1B promoted tuning (`UD-Q4_K_XL` + `mmproj-Q8_0` + `DFlash2 n_max=15` + `--ubatch-size 1024 --threads-batch 16` + `Q8_0` KV):** `current`, `promoted` (owner-authorized co-resident RTX 5090 secondary profile paired with image-only `FLUX.2 Klein 4B FP8`; full qualification baseline used `mmproj-Q4_K_M` + `--ubatch-size 512`).
- **Arm 2 (`UD-Q4_K_XL` + `mmproj-Q4_K_M`, no-spec):** Matched speed/VRAM control (`no-promotion`).
- **Arm 3 (`UD-Q3_K_XL` + `mmproj-Q4_K_M` + `DFlash2 n_max=15`):** `challenger`, `no-promotion` — retained for VRAM-tighter fallback envelopes (`+1.50 GiB` additional free VRAM).

### Rejected, superseded, or incomplete

- **Arm 3 (`UD-Q3_K_XL`) as default:** Rejected as default due to 3-bit reasoning inflation hitting `max_tokens=512` on short 4K prose (`finish_reason=length`).
- **FP4 GPU text encoder for Klein 4B with Arm 1B:** Diagnostic only (`30,346 MiB` peak, only `1,842 MiB` free VRAM); CPU `qwen_3_4b.safetensors` with `--cache-lru 1` selected instead for `5.30 GiB` free headroom.

## Failures and gotchas

### Evidence and interpretation limits

- **Natural-output speed cells:** Warm 4K speed numbers are `n=5` solo / `n=3` overlap scouts; run `capacity-v3` (`n=100`, strict output) if p99 SLAs are required.
- **Tokenizer compression on long-tools:** The 200K BPE vocabulary compresses nominal 102.4K `eval preflight` tool prompts to 87K actual tokens; pass `--long-tool-ctx 120000` to cross 100K measured tokens.

### Runtime, topology, or integration limits

- **`llama.cpp` flag rename:** Build `13849` replaced `--draft-max` with `--spec-draft-n-max`.
- **ComfyUI `v0.35.2` flags & Triton FP4:** `--offline` was removed (use `--disable-api-nodes` + `HF_HUB_OFFLINE=1`); FP4 GPU text encoding requires `gcc`/`libc6-dev` in the container.

## Dated run history

- 2026-12-31 — [Muse-Glimmer-1.5-30B + FLUX.2 Klein 4B FP8 co-resident RTX 5090 evaluation](../../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident.md) ([evidence index](../../findings/2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/README.md)).

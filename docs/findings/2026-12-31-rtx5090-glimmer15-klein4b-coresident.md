# Muse-Glimmer-1.5-30B (Abliterated GGUF + Vision + DFlash2) co-resident with FLUX.2 Klein 4B FP8 on one RTX 5090

<!-- benchmark-result-card/v1 -->

We evaluated three pinned `Kujirachan/Muse-Glimmer-1.5-30B-CHiPS-Abliterated-V2-GGUF` (`9c0bbd09`, V3 weights) configurations on `Secondary Node` (`1× NVIDIA GeForce RTX 5090`, `32,607 MiB`, `sm_120`, Windows 11 / Docker Desktop WSL2, `93.67 GiB` host RAM, `72 GiB` WSL2 cap) using `llama.cpp` build `13849` (`43f93ee8f`, `sha256:da5e0495...`) paired simultaneously with **`FLUX.2 Klein 4B FP8`** (`5b4408e5`) on `ComfyUI v0.35.2` (`85eecc61`). **Arm 1B (`UD-Q4_K_XL` + `mmproj-Q4_K_M` + `DFlash2 n_max=15`, `131,072` unified Q8_0 KV, `C=2`)** passed **`9/9` official `eval preflight`** (including `101,922`-token `long-tools`, native `image`, and `ocr`), scored **`123/123` behavioral cases (`21/21` whole solutions)** on the frozen coding suite, lifted warm 4K prose decode by **`+80.7%`** (`150.93` vs `83.51 tok/s` no-spec control) and structured tools/OCR/needles by **`4×–6×`** (`313–517 tok/s`), and ran simultaneously with `FLUX.2 Klein 4B FP8` (`512`/`768`/`1024`) with **zero errors** at **`26,762 MiB` clean combined peak (`5,426 MiB` free VRAM)** and **`6.98s` / `7.68s`** warm `768`/`1024` renders under `--cache-lru 1`. Following owner authorization and a 3-arm follow-up tuning sweep that promoted `--ubatch-size 1024 --threads-batch 16` (`+4.0%` 32K/64K prefill) and 8-bit `mmproj-Q8_0` (`1.914 GiB`) with `Q8_0` KV (`21,129 MiB` solo steady / `11,059 MiB` free; final live MCP acceptance `6.77s` warm `768×768` at `26,146 MiB` combined / `6,042 MiB` free), the tuned Arm 1B profile and image-only `FLUX.2 Klein 4B FP8` were selected for permanent split-mode co-residency on `Secondary Node`, retaining prior `Swift-1.5` and legacy media manifests for rollback.

[Evidence index](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/README.md)
· [Artifact manifest](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/artifact-manifest.json)
· [Exact configuration](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/configuration.json)
· [Derived measurements](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/measurements.json)
· [Model dossier](../benchmarks/models/muse-glimmer-1.5-30b.md)
· [Recipes index](../recipes/index.md) (`configs/muse-glimmer-1.5-30b-abliterated-llamacpp-rtx5090-recipes.toml`)

## Why this architecture fits simultaneously on one 32 GiB RTX 5090

`Muse-Glimmer-1.5-30B` uses 52 layers consisting of **39 sliding-window attention (`SWA-2048`) layers and only 13 full-attention layers** with `num_key_value_heads = 2` and `head_dim = 128`. A unified `131,072`-token `Q8_0` KV cache takes only **`~0.85 GiB`** of VRAM (`1.70 GiB` in BF16). Combined with `UD-Q4_K_XL` (`14.609 GiB`), `mmproj-Q4_K_M` (`1.550 GiB`), and `dflash-Q4_K_M` (`1.755 GiB`), steady LLM footprint sits at **`20,551 MiB`** (`20,863 MiB` peak, **`11,325 MiB` / `11.06 GiB` free**), leaving ample room for `FLUX.2 Klein 4B FP8` (`3.791 GiB` diffusion weights + `0.313 GiB` VAE, `5,737 MiB` standalone total peak with CPU `qwen_3_4b.safetensors` text encoding).

## Three-arm LLM comparison (solo on RTX 5090)

All three arms shared the same `llama.cpp` image (`sha256:da5e0495...`), `mmproj-Q4_K_M` (`3fd47b68`), `--ctx-size 131072 --parallel 2 --kv-unified --cache-type-k q8_0 --cache-type-v q8_0 --metrics`, and direct loopback evaluation on `Secondary Node`. Sources: [Arm 1B](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/arm1b-q4kxl-dflash2-llm.json), [Arm 2 control](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/arm2-q4kxl-nospec-llm.json), [Arm 3](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/arm3-q3kxl-dflash2-llm.json), [Arm 1B preflight](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/arm1b-q4kxl-dflash2-preflight-9of9.json), and [Arm 1B coding](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/arm1b-q4kxl-dflash2-coding-summary.json).

| Metric | Arm 1B (`UD-Q4_K_XL` + `DFlash2 n=15`, **selected**) | Arm 2 (`UD-Q4_K_XL`, no-spec control) | Arm 3 (`UD-Q3_K_XL` + `DFlash2 n=15`, challenger) |
| --- | ---: | ---: | ---: |
| Steady / peak VRAM (free) | `20,551 / 20,863 MiB` (`11,325 MiB` free) | `18,413 / 18,593 MiB` (`13,595 MiB` free) | `19,053 / 19,323 MiB` (`12,865 MiB` free) |
| Official `eval preflight` | **`9/9 PASS`** (`101,922`-tok `long-tools`) | Not re-run (control) | **`9/9 PASS`** (`101,922`-tok `long-tools`) |
| Frozen coding (`grade.py`) | **`123/123`** (`21/21` whole) | Not re-run (control) | **`123/123`** (`21/21` whole) |
| Warm 4K prose p50 (`n=5`) | **`150.93 tok/s`** (`0.185s` TTFT, `1.583s` E2E, `218` tok, `stop`) | `83.51 tok/s` (`0.144s` TTFT, `2.761s` E2E, `221` tok, `stop`) | `234.53 tok/s` (`0.283s` TTFT, `2.338s` E2E, `512` tok, **`length`**) |
| Strict ZIP-string tools (`3/3`) | `437.0–517.2 tok/s` (`0.088s` warm TTFT) | `85.8–86.1 tok/s` (`0.109s` warm TTFT) | `414.1–446.1 tok/s` (`0.076s` warm TTFT) |
| Vision OCR (`3/3` verbatim) | `313.1 tok/s` (`4.80s` E2E) | `78.3 tok/s` (`5.45s` E2E) | `279.8 tok/s` (`4.88s` E2E) |
| Needles (`32K` / `64K` / `115,185` tok) | **`3/3 PASS`** (`458.9` / `390.8` / `411.1 tok/s`) | `2/2 PASS` (`75.6` / `68.7 tok/s`; `115K` omitted) | **`3/3 PASS`** (`501.0` / `325.2` / `356.2 tok/s`) |
| Prometheus `/metrics` (`llamacpp:*`) | `4/4 PASS` | `4/4 PASS` | `4/4 PASS` |

**Why Arm 1B (`UD-Q4_K_XL`) beat Arm 3 (`UD-Q3_K_XL`) and Arm 2 (no-spec):**

- **vs Arm 2 (no-spec):** DFlash2 adds only `+2.22 GiB` VRAM (`20,863` vs `18,593 MiB`) while delivering **`+80.7%` faster 4K prose decode** (`1.58s` vs `2.76s` E2E) and **`4×–6×` faster tool, OCR, and needle completions**.
- **vs Arm 3 (`UD-Q3_K_XL`):** Although `UD-Q3_K_XL` freed `1.50 GiB` additional VRAM and passed `9/9` preflight and `123/123` coding, its 3-bit quantization triggered reasoning-token inflation on short 4K prose (exhausting `max_tokens=512` with `finish_reason=length` and higher `2.34s` E2E latency), whereas `UD-Q4_K_XL` finished cleanly in `218` tokens (`finish_reason=stop`, `1.58s` E2E).

## Simultaneous LLM + FLUX.2 Klein 4B FP8 co-residency matrix

Each overlap run executed the live LLM suite (`3×` ZIP tools, `3×` 4K prose, `1×` vision OCR) concurrently with `draft` (`512×512`), `standard` (`768×768`), and `high` (`1024×1024`) 4-step `FLUX.2 Klein 4B FP8` renders on the same RTX 5090 under `0.25s` `nvidia-smi` sampling. All generated PNGs passed validity and visual inspection with **zero errors**.

| Configuration | Errors | Combined peak VRAM | Min free VRAM | `512×512` / `768×768` / `1024×1024` E2E | Concurrent 4K LLM p50 | Evidence |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Klein 4B standalone (CPU enc, no LRU) | `0` | `5,737 MiB` | `26,451 MiB` | `32.43s` / `29.19s` / `29.26s` | N/A | [JSON](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/klein4b-standalone-cpu.json) |
| **Arm 1B + Klein 4B CPU enc (clean start)** | **`0`** | **`26,762 MiB`** | **`5,426 MiB`** | `33.20s` / `32.97s` / `33.33s` | `141.01 tok/s` | [JSON](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/overlap-arm1b-cpuenc-clean.json) |
| **Arm 1B + Klein 4B CPU enc (`--cache-lru 1`, selected)** | **`0`** | `29,006 MiB`* | `3,182 MiB`* | `23.23s` / **`6.98s`** / **`7.68s`** | **`149.63 tok/s`** | [JSON](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/overlap-arm1b-cpuenc-lru1.json) |
| Arm 1B + Klein 4B FP4 GPU enc (diagnostic) | `0` | `30,346 MiB` | `1,842 MiB` | `33.60s` / `14.56s` / `14.82s` | `141.83 tok/s` | [JSON](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/overlap-arm1b-fp4gpu.json) |
| Arm 3 + Klein 4B CPU enc (`--cache-lru 1`) | `0` | `24,738 MiB` | `7,450 MiB` | `46.83s` / `6.88s` / `7.21s` | `224.52 tok/s` | [JSON](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/overlap-arm3-cpuenc-lru1.json) |
| Arm 3 + Klein 4B FP4 GPU enc (`--cache-lru 1`) | `0` | `29,430 MiB` | `2,758 MiB` | `9.77s` / **`0.98s`** / **`1.29s`** | `189.38 tok/s` | [JSON](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/overlap-arm3-fp4gpu-lru1.json) |

*\*The `29,006 MiB` peak in `overlap-arm1b-cpuenc-lru1` reflects an in-place ComfyUI run where the preceding FP4 encoder remained in LRU cache until evicted; a clean CPU-encoder startup peaks at `26,762 MiB` (`5,426 MiB` / `5.30 GiB` free). Selecting CPU `qwen_3_4b.safetensors` with `--cache-lru 1` keeps warm `768`/`1024` renders at `7.0–7.7s` while preserving `~5.3 GiB` free VRAM headroom.*

## Follow-up `llama.cpp` recipe optimization sweep and live MCP acceptance

We tested three additional `UD-Q4_K_XL` tuning arms with `--ubatch-size 1024 --threads 12 --threads-batch 16`, varying `DFlash2 n_max`, KV precision (`F16` vs `Q8_0`), and the 8-bit vision projector (`mmproj-Q8_0`, `1.914 GiB`):

| Tuning arm | Steady / peak VRAM (free) | Warm 4K prose p50 | Warm ZIP tools | OCR | 32K / 64K prefill | 32K / 64K decode | Evidence |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `opt1` (`n=8`, `F16` KV, `mmproj-Q4_K_M`) | `21,613 / 22,069` (`10,119` free) | `145.57 tok/s` | `362.7–443.6` | `382.5` | `4,016 / 3,732` | `353.1 / 337.5` | [JSON](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/opt1-dflash-n8-f16kv.json) |
| `opt2` (`n=6`, `Q8_0` KV, `mmproj-Q8_0`) | `21,129 / 21,529` (`10,659` free) | **`155.14 tok/s`** | `323.5–376.6` | `332.8` | `4,006 / 3,729` | `298.1 / 286.1` | [JSON](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/opt2-dflash-n6-q8kv-mmq8.json) |
| `opt5` (`n=15`, `F16` KV, `mmproj-Q8_0`) | `21,987 / 22,395` (`9,793` free) | `147.49 tok/s` | **`458.7–546.4`** | **`448.5`** | **`4,021 / 3,740`** | **`442.0 / 470.1`** | [JSON](2026-12-31-rtx5090-glimmer15-klein4b-coresident-evidence/raw/opt5-dflash-n15-f16kv-mmq8-ub1024.json) |

`--ubatch-size 1024 --threads-batch 16` lifted 32K/64K prefill by `+4.0%` across all three arms (`4,021`/`3,740` vs `3,868`/`3,595 tok/s`), `n_max=15` remained dominant on structured tools, OCR, and long-context needles, and `mmproj-Q8_0` paired with `Q8_0` unified KV kept solo steady VRAM at **`21,129 MiB` (`11,059 MiB` free)**. In final live co-resident MCP acceptance on that optimized profile, `image.flux2-klein-4b-fp8-v1` (`768×768`) completed in `44.56s` cold and **`6.77s` warm** while `glimmer15-secondary` answered live chat concurrently at **`26,146 MiB` combined VRAM (`6,042 MiB` / `5.90 GiB` free)**.

## Limitations and caveats

- **Small natural-output speed populations:** Warm 4K prose metrics reflect `n=5` solo and `n=3` overlap turns at `max_tokens=512`, not a `capacity-v3` `n=100` controlled-output p99 study.
- **Unified KV concurrency bound:** `--parallel 2 --kv-unified --ctx-size 131072` shares a 131K KV pool across two slots; simultaneous two-slot 128K saturation was not run.
- **Workload-dependent speculation:** DFlash2 acceptance was `11.8%` on open prose (`+80.7%` speedup) and much higher on structured tool calls, OCR, and needle retrieval (`4×–6×`).
- **Single-GPU scope:** Only `Secondary Node` (`1× RTX 5090`) was measured; SWE-bench and Aider were not run in this window.

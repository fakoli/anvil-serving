# Coverage and gaps — 2026-12-31 RTX 5090 co-resident campaign

## Evaluated arms and coverage

| Arm | Functional & Preflight | Frozen Coding (`123` cases) | Speed & Needles | Simultaneous Klein 4B Overlap | Comparison Picker Status |
| --- | --- | --- | --- | --- | --- |
| **Arm 1B (`UD-Q4_K_XL` + `mmproj-Q4_K_M` + `DFlash2 n_max=15`)** | `9/9` `eval preflight`, `3/3` ZIP tools, `3/3` OCR, `4/4` `/metrics` | `123/123` (`21/21` whole) | 4K prose (`n=5`), 32K/64K/115K needles | Clean CPU-enc (`26,762 MiB`), LRU-1 CPU-enc (`6.98s`/`7.68s`), FP4-GPU (`30,346 MiB`) | Excluded from `comparison-sources.json` (no `capacity-v3` controlled-output `n=100` population) |
| **Arm 2 (`UD-Q4_K_XL` + `mmproj-Q4_K_M`, no-spec control)** | `3/3` ZIP tools, `3/3` OCR, `4/4` `/metrics` | Not re-run (control isolates DFlash2 speed/VRAM delta on identical weights) | 4K prose (`n=5`), 32K/64K needles | Not run (control arm) | Excluded from `comparison-sources.json` (matched speed/VRAM control only) |
| **Arm 3 (`UD-Q3_K_XL` + `mmproj-Q4_K_M` + `DFlash2 n_max=15`)** | `9/9` `eval preflight`, `3/3` ZIP tools, `3/3` OCR, `4/4` `/metrics` | `123/123` (`21/21` whole) | 4K prose (`n=5`, hit `512`-tok cap), 32K/64K/115K needles | LRU-1 CPU-enc (`24,738 MiB`), LRU-1 FP4-GPU (`29,430 MiB`, `0.98s`/`1.29s`) | Excluded from `comparison-sources.json` (no `capacity-v3` `n=100` run; rejected for 3-bit reasoning inflation) |
| **FLUX.2 Klein 4B FP8 (CPU encoder / FP4 GPU encoder)** | Standalone `512`/`768`/`1024` PNG validity + visual review | Not applicable (image diffusion) | Warm LRU-1 `6.98s`/`7.68s` (CPU enc), `0.98s`/`1.29s` (FP4 GPU enc) | Covered above with Arm 1B and Arm 3 | Excluded from LLM picker (media workload) |

## Explicit gaps and limitations

1. **No `capacity-v3` `n=100` controlled-output population:** Warm 4K prose measurements use `n=5` (solo) and `n=3` (overlap) natural-output turns at `max_tokens=512`, so p99 is not claimed and entries are not added to the `capacity-v3` model picker.
2. **Concurrent 2-slot full-window soak untested:** `--parallel 2 --kv-unified --ctx-size 131072` shares a unified 131,072-token KV pool across 2 slots; simultaneous two-stream 128K saturation was not exercised.
3. **SWE-bench / Aider not run on Secondary Node:** Quality evidence is bounded to the official 9-check `eval preflight`, 3-turn strict tool checks, synthetic OCR, needle retrieval to 115,185 tokens, and the 123-case frozen coding suite.
4. **DFlash2 acceptance varies by workload:** Acceptance was `11.8%` on open-ended 4K prose (`150.9 tok/s`, `+80.7%` vs `83.5 tok/s` no-spec) and substantially higher on structured tools (`437–517 tok/s`), OCR (`313.1 tok/s`), and needles (`390.8–458.9 tok/s`).
5. **Hardware scope:** Only `Secondary Node` (`1× NVIDIA GeForce RTX 5090`) was measured. `Primary Node` was not measured and remained untouched.

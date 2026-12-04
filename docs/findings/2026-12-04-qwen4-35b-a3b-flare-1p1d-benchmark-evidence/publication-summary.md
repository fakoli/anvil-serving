# Publication summary: Qwen4-35B-A3B FLARE 1P1D Benchmark, 1M Staging Optimization, and Primary Promotion

<!-- benchmark-publication-summary/v1 -->

This file is derivative publishing copy. The linked dated finding and raw artifacts are authoritative.

## Canonical facts

- **Model identity:** `local-inference-lab/Qwen4-35B-A3B-FLARE` (`revision 0580d86d36ef07f1feb54a348e064fa1ba627677`, W4A16/NVFP4/MXFP8 + NVFP4 PLE engram, FP8 KV, MTP-5, native `qwen` vision profile)
- **Runtime identity:** Patched Flare `1P1D` (`6871ea1`, fork PR `#1/#2` rebased onto upstream `f705086` + `#716` Qwen4 PLE engram) + Selene (`16G+6G` during capacity sweep, rebalanced post-promotion to `--memory 6G --staging 16G`) + Anvil Serving `prefill_offload` (`ed8aff306` router, `feat/recipe-security-opt` worktree)
- **Local setup:** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Workstation Edition`, `96 GiB` each; `GPU0` Prefill + `GPU1` Decode)
- **Recipe:** Sanitized configuration in [`configuration-reconstruction.json`](configuration-reconstruction.json); real paths, container IDs, and private endpoints remain in private operator storage
- **Measurement path:** Online router-mediated benchmarks (`http://127.0.0.1:39380/v1` sweep and post-promotion live `http://127.0.0.1:8000/v1`) plus routed `Primary Node` and `Companion Node` Pi/Hermes/OpenClaw smokes
- **Headline result:** Zero failures (`119/119`) across `4K C1..C16` (`15,056 tok/s` `C1` prefill, `867.1 tok/s` `C16` agg in `13.91s`), `Mixed C8` (`303.0 tok/s` dec p50, `3.79 ms` ITL p95 in `39.73s`), `960K C1` (`2/2`), and after Selene `6G+16G` buddy-block rebalancing: **`32.412s` TTFT at `524K`** (`2.04x` faster) and **`69.236s` TTFT at `960K`** (`2.02x` faster) with `100%` `cached_tokens` and `NoWindows = 0`
- **Capability result:** `context` `4/4` (`262K`), `context-524k` `4/4` (`524K`), native vision + `P0->D1` multimodal handoff (`102/102` cached), `aider` Py `1/1`, `aider` Go `0/1` (thinking budget exhaustion at 16K cap), and 5-task `SWE-bench_Verified` `scout` (`2/4` graded = `50%`, `2/5` overall)
- **Important caveat:** Small sweep samples (`n=2..32`), nearest-rank `p50/p95`, post-optimization `524K/960K` checks are `n=1` live routed probes, `--lossless-kv-compression gpu` unsupported without embedded core cubin, and `feat/recipe-security-opt` remains unmerged pending release
- **Decision:** User-authorized `current`, `promoted` primary (`llm.primary`, `llm.auxiliary`, `vision.general`, `vision.ocr`) on `Primary Node`; `JMNI-Labs/Inkling-2-Mini-FLARE` `1P1D` retained as rollback
- **Canonical evidence:** `https://anvilserving.com/findings/2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark/`
- **Artifact set:** [`artifact-manifest.json`](artifact-manifest.json) and [`README.md`](README.md)

## X / short post

```text
Qwen4-35B-A3B FLARE 1P1D on 2x RTX PRO 6000: 15,056 tok/s prefill, 303 tok/s @ Mixed C8 (3.79ms p95 ITL), 2x faster 524K/960K TTFT (32.4s/69.2s): https://anvilserving.com/findings/2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark/
```

## Reddit

- **Title:** `Qwen4-35B-A3B FLARE 1P1D on 2x RTX PRO 6000: full benchmark + Selene buddy-allocator tuning cuts 524K/960K TTFT 2x`
- **Post:**

```markdown
We qualified and promoted `local-inference-lab/Qwen4-35B-A3B-FLARE` in disaggregated **1P1D** mode (GPU0 Prefill + GPU1 Decode via Selene shared-memory pool) on dual RTX PRO 6000 Blackwell Workstation GPUs (`Primary Node`).

Headline measurements:
- **4K & Mixed concurrency:** `119/119` (zero failures) across `C1..C16` and `Mixed C4/C8`; `15,056 tok/s` `C1` prefill, `303.0 tok/s` decode p50 and `3.79 ms` ITL p95 at `Mixed C8` (`1.3x–2.9x` faster wall-clock completion than Inkling 2 Mini 1P1D).
- **1M staging optimization (`--memory 6G --staging 16G` + `--embedding-table-workers 4`):** Selene uses a power-of-two buddy allocator (`Arena`), so `--staging 6G` and `--staging 14G` both capped exports at `<= 8 GiB` (`NoWindows`). Moving to a contiguous `16G` staging block eliminated `NoWindows` (`8 -> 0`) and delivered `100%` `cached_tokens` across `P0->D1`, cutting `524K` TTFT from `66.03s` to `32.412s` (`2.04x`) and `960K` TTFT from `140.15s` to `69.236s` (`2.02x`).
- **Software & vision:** `context` `4/4` (`262K`), `context-524k` `4/4`, native PNG vision (`102/102` `P0->D1` multimodal KV handoff), `aider` Py `1/1`, `SWE-bench_Verified` 5-task `scout` `2/4` graded (`2/5` overall), while `aider` Go (`alphametics`) scored `0/1` due to reasoning-token budget exhaustion at a `16K` cap.

Full tables, negative runs, friction log, and artifacts: https://anvilserving.com/findings/2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark/
```

## Screenshot alt text

Four-panel SVG benchmark chart for Qwen4-35B-A3B FLARE 1P1D on dual RTX PRO 6000 GPUs showing 4K C1–C16 decode tok/s p50 (`326.1` to `246.9 tok/s`), 4K and Mixed C4/C8 p95 ITL (`3.24–4.24 ms` on 4K and `3.79–3.80 ms` on Mixed), C1 max-context TTFO ladder from 32K to 960K (under pre-optimization 16G+6G Selene staging), and C1 decode speed across 32K–960K (`332.6` to `178.5 tok/s`).

## Claim ledger

| Public claim | Conditions | Evidence |
|---|---|---|
| `119/119` across `4K C1..C16`, `Mixed C4/C8`, and `32K–960K` `C1` | `max_tokens=4096`, `response_words=80`, `temp=0.6`, `n=2..32` | [`2026-12-04 finding`](../2026-12-04-qwen4-35b-a3b-flare-1p1d-benchmark.md); [`raw/benchmark-results.json`](raw/benchmark-results.json) |
| `Mixed C8` hit `303.0 tok/s` dec p50 and `3.79 ms` ITL p95 | `16/16`, `--ctx-tokens 0`, `n=16`, nearest-rank `p50/p95` | [`qwen4-1p1d-mixed-c8.json`](raw/qwen4-1p1d-mixed-c8.json) |
| Selene `6G+16G` cut `524K` TTFT `2.04x` (`32.412s`) and `960K` TTFT `2.02x` (`69.236s`) with `NoWindows = 0` | Single-stream live `:8000` verification (`n=1` per rung) vs `16G+6G` capacity ladder (`n=2`) | [`raw/benchmark-results.json`](raw/benchmark-results.json); [`qwen4-1p1d-c1-524k.json`](raw/qwen4-1p1d-c1-524k.json); [`qwen4-1p1d-c1-960k.json`](raw/qwen4-1p1d-c1-960k.json) |
| `SWE-bench_Verified` 5-task `scout` resolved `2/4` graded (`2/5` overall) and `aider` Go failed `0/1` | `high` reasoning, 60-step cap (`SWE`); `low/0.6` and `high/1.0` `16K` cap (`aider Go`) | [`raw/benchmark-results.json`](raw/benchmark-results.json); [`friction-log.md`](friction-log.md) |

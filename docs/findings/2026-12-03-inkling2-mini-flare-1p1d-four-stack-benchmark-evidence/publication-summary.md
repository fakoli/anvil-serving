# Publication summary: Inkling 2 Mini FLARE 1P1D vs 2x TP1, GLM-5.3-Flash, and Swift-1.5 27B

<!-- benchmark-publication-summary/v1 -->

This file is derivative publishing copy. The linked dated finding and raw artifacts are authoritative.

## Canonical facts

- **Model identity:** `JMNI-Labs/Inkling-2-Mini-FLARE` (`1P1D` and `2x TP1`), `AxonZeta/GLM-5.3-Flash-AZ-Focus-EXL3` (`TP2`), and `qwen38-swift15-ninfer-dflash2-c4-262k` (`RTX 5090`)
- **Runtime identity:** Patched Flare `1P1D` (fork commit `736ed84`, PR `#1/#2`) + Selene (`16G+6G`) + Anvil Serving `5d709c987` (`prefill_offload`, `PR #858`), compared against Flare v0.5.3 `2x TP1`, TensorFold EXL3 + DFlash2, and NInfer + DFlash2
- **Local setup:** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Workstation Edition`, `96 GiB` each) and `Secondary Node` (`1x NVIDIA GeForce RTX 5090`, `32 GiB`), separated by hardware view
- **Recipe:** Sanitized configuration in [`configuration-reconstruction.json`](configuration-reconstruction.json); checkpoint SHAs and image digests omitted from the public summary packet (`source-registry.json`)
- **Measurement path:** Online router-mediated benchmarks (`http://127.0.0.1:30000/v1` and `http://100.64.0.10:30000/v1`) plus routed Pi/Hermes/OpenClaw live smokes
- **Headline result:** `Inkling-2-Mini-FLARE` `1P1D` reached `1,516.6 tok/s` aggregate (`32/32`) at `4K C16`, `200.8 tok/s` decode p50 and `5.85 ms` ITL p95 (`16/16`) at `Mixed C8`, `960K C1` (`2/2`), and `41.77 GiB` combined RSS after `pool_only()` (`736ed84`)
- **Capability result:** `context` `4/4` (`262K`/`250K`), `context-524k` `4/4` (Flare targets), `aider` `2/2` (`1/2` on `T1`), and 5-task `SWE-bench_Verified` scout (`60`-step cap): `T1` `3/5`, `T2` `2/3` graded (`2/5`), `T3` `1/1` graded (`1/5`), `T4` `3/3` graded (`3/5`)
- **Important caveat:** Small sample counts (`n=2..32`), nearest-rank `p50`/`p95`, `--max-tokens 1024` vs `4096` thinking reserve, `T2` `Mixed C4/C8` KV exhaustion (`282,112` tokens), and `2x TP1` remaining `1.95x–1.98x` faster on `524K` needle / `768K–960K C1` at `6.74 GiB` RAM
- **Decision:** User-authorized `current`, `promoted` primary (`1,048,576` context, `C16`) on `Primary Node` plus `max_concurrency = 2` cap on `Secondary Node` (`llm.secondary`); `GLM-5.3-Flash-AZ-Focus-EXL3` retained as rollback
- **Canonical evidence:** `https://anvilserving.com/findings/2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark/`
- **Artifact set:** [`artifact-manifest.json`](artifact-manifest.json) and [`README.md`](README.md)

## X / short post

```text
Inkling-2-Mini FLARE 1P1D on 2x RTX PRO 6000: 1,516.6 tok/s @ C16, 200.8 tok/s & 5.85ms p95 ITL @ Mixed C8 (960K C1 2/2; 41.77 GiB RSS). Promoted 1M primary: https://anvilserving.com/findings/2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark/
```

## Reddit

- **Title:** `4-stack local inference benchmark (960K context, Mixed C8, SWE-bench): Flare 1P1D vs 2x TP1 replicas vs EXL3 vs NInfer`
- **Post:**

```markdown
We benchmarked four local inference stacks on Primary Node (2x RTX PRO 6000) and Secondary Node (1x RTX 5090): GLM-5.3-Flash EXL3 TP2, Swift-1.5 27B NVFP4 (capped at C2 after Mixed C4/C8 KV exhaustion), Inkling-2-Mini FLARE 1P1D + Selene SHM KV offload, and stock Flare 2x TP1 replicas.

Headline measurements:
- Flare 1P1D: 1,516.6 tok/s aggregate at 4K C16 (32/32), 200.8 tok/s decode p50 & 5.85 ms ITL p95 at Mixed C8 (16/16), 960K C1 2/2, 41.77 GiB host RSS post-pool_only().
- Flare 2x TP1: 1,060.0 tok/s at 4K C4 (12/12), 1.95x faster 524K needle (84.04s vs 163.87s), 3/5 SWE-bench (vs 1/5 on 1P1D under the 60-step cap), 6.74 GiB RSS.

Caveats: small samples (n=2..32), nearest-rank p50/p95, --max-tokens 1024 vs 4096 thinking reserve, and hardware views remain separate.

Full methodology, failures, and raw artifacts: https://anvilserving.com/findings/2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark/
```

## Screenshot alt text

Four-panel SVG benchmark chart comparing GLM-5.3 TP2, Swift-1.5 27B nothink, Flare 1P1D, and Flare 2x TP1 across 4K C1/C4/C16 decode speed, Mixed C4/C8 decode speed, Mixed C4/C8 p95 ITL tail latency (showing 5.85 ms on Flare 1P1D vs 8.55 ms on 2x TP1 and 13.13 ms on GLM-5.3 at Mixed C8), and 524K–960K C1 TTFO on dual RTX PRO 6000 (`n=2..32`, Secondary Node excluded from mixed charts after KV exhaustion).

## Claim ledger

| Public claim | Conditions | Evidence |
|---|---|---|
| `1P1D` reached `1,516.6 tok/s` aggregate at `4K C16` | `32/32`, `max_tokens=4096`, `response_words=80`, `n=32` | [`2026-12-03 finding`](../2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark.md#fixed-4k-concurrency-sweeps-response_words80); [`t3-flare-1p1d-c16-4k.json`](raw/t3-flare-1p1d-c16-4k.json) |
| `1P1D` held `200.8 tok/s` decode p50 and `5.85 ms` ITL p95 at `Mixed C8` | `16/16`, `--ctx-tokens 0`, `n=16`, nearest-rank `p50/p95` | [`2026-12-03 finding`](../2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark.md#mixed-context-saturation-ctx-tokens-0); [`t3-flare-1p1d-mixed-c8.json`](raw/t3-flare-1p1d-mixed-c8.json) |
| `Secondary Node` failed `Mixed C4/C8` and was capped at `C2` | `Mixed C2` `8/8`, `Mixed C4` `6/12`, `Mixed C8` `12/16`, `282,112` KV cap | [`2026-12-03 finding`](../2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark.md#mixed-context-saturation-ctx-tokens-0); [`t2-swift15-nothink-mixed-c4.json`](raw/t2-swift15-nothink-mixed-c4.json) |
| `2x TP1` ran `524K` needle `1.95x` faster (`84.04s` vs `163.87s`) and `6.74 GiB` RSS vs `41.77 GiB` | `pool_only()` (`736ed84`) reduced `1P1D` RSS from `46.02 GiB` to `41.77 GiB` | [`2026-12-03 finding`](../2026-12-03-inkling2-mini-flare-1p1d-four-stack-benchmark.md#tradeoffs-host-ram-restoration-and-promotion-gate); [`benchmark-results.json`](raw/benchmark-results.json) |

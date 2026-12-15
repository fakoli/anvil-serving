# Qwen4-35B-A3B-FP8 single-GPU limited benchmark

<!-- benchmark-result-card/v1 -->

| Field | Result |
| --- | --- |
| Local setup | `Qwen/Qwen4-35B-A3B-FP8` at `96ea0a8503cae69ab63ba4710bce595e50d2998e`; vLLM `f247de72ba79b767ef778ec3b8ae042f77f56c13`; one RTX PRO 6000 Blackwell Max-Q; FP8 weights and NVFP4 KV. |
| Functional result | Direct preflight passed smoke, JSON, tools, streaming tools, tool-result continuation, needle, and image gates; four synthetic eight-image cases passed. |
| Context result | `1,048,448` input tokens plus a `128`-token reserve passed marker retrieval. `1,048,577` input tokens was rejected at the configured `1,048,576` limit. |
| Capacity result | Warm shared-cache C4 (`n=4`, 3,623 input tokens/request, natural output) measured `417.54` aggregate output tok/s, `10,528.04` effective-prefill tok/s p50, `176.74` decode tok/s p50, and `880.00 ms` time to first visible text p50. |
| Serial C1 | Warm shared 4K C1 (`n=4`) measured `229.39` decode tok/s p50 and `511.18 ms` time to first visible text p50. Unique 8K C1 (`n=4`) measured `221.54` decode tok/s p50 and `694.28 ms` time to first visible text p50. |
| Quality control | A bounded 128-item multiple-choice control recorded `107/128` (`83.59%`) for FP8 and an unattested BF16 arm; three items changed in each direction. Because the BF16 identity and subset seed were not retained publicly, this is not an auditable comparison. |
| Decision / boundary | `no-promotion`. This incomplete direct-endpoint benchmark record is not a qualification, fleet-convergence, sustained-load, or broad performance comparison claim. |

Evidence: [human index](2026-12-09-qwen4-35b-a3b-fp8-single-gpu-evidence/README.md) · [artifact manifest](2026-12-09-qwen4-35b-a3b-fp8-single-gpu-evidence/artifact-manifest.json) · [decision summary](2026-12-09-qwen4-35b-a3b-fp8-single-gpu-evidence/summary.json).

## Method and evidence boundaries

The functional and capacity checks used a direct online endpoint. The context test was a
single boundary probe; the capacity cell deliberately reused a shared warm prefix and has
only four natural-output requests. Its p95 values are descriptive, not service-tail
estimates. The quality control is a local BF16/FP8 check, not a general benchmark.

The unique 8K C1 cell has no retained matched comparison. Its raw evidence separately records
an older Swift measurement for historical continuity only. Model, engine, tokenizer, and date
differ, so it is not a matched comparison or a general ranking.

The sanitized artifact set retains identities, declared limits, and derived numeric
summaries while keeping operator paths, endpoints, routing aliases, client state, and raw
request traces private. See [coverage and gaps](2026-12-09-qwen4-35b-a3b-fp8-single-gpu-evidence/coverage-and-gaps.md).

## Decision and promotion boundary

The evidence supports the bounded statement that this exact FP8 configuration functioned
on one GPU through the configured context boundary. The equal-count BF16 observation is
not an auditable comparison because its identity was not retained publicly. The record does
not establish a qualification, fleet-client convergence, a cold performance result, or a
matched speedup. Serving changes remain separately human-gated.

# Swift Qwen4-35B-A3B FP8 on one RTX PRO 6000 Max-Q

**2026-12-12 · No promotion.** Keep stock Qwen4 FP8. Swift cut reasoning tokens by 13% across the short agent tests, but the savings varied by task and it lost some answers the control got right. Both handled the full context boundary, tools and images. This is a bounded direct comparison. Diffbot was excluded from live testing.

<!-- benchmark-result-card/v1 -->

| Field | Local result |
| --- | --- |
| Managed direct test | One RTX PRO 6000 Blackwell Max-Q. Warm stock FP8 `96ea0a85` followed by freshly loaded Swift FP8 `c9ab7645`, each preflighted before capacity testing. [Recipe settings and full pins](2026-12-12-qwen4-swift-fp8-evidence/configuration-reconstruction.json) for vLLM `f247de72b`, TP1, NVFP4 KV, MTP-3, 1,048,576 context, C1/C4. |
| Agent checks | 20/20 each at xhigh. Swift used 3,108 reasoning tokens versus 3,572 for stock. |
| Quality | Swift matched 11/12 exact repairs and 105/128 choices, stock 12/12 and 107/128. |
| Context and images | Both retrieved the marker at 1,048,448 input tokens with 128 reserved and passed four eight-image attempts. |
| Decision | `no-promotion`. The small sample and lost solves do not establish a reliable improvement. |

[Artifact manifest](2026-12-12-qwen4-swift-fp8-evidence/artifact-manifest.json) · [Decision data](2026-12-12-qwen4-swift-fp8-evidence/summary.json) · [Evidence index](2026-12-12-qwen4-swift-fp8-evidence/README.md) · [Configuration](2026-12-12-qwen4-swift-fp8-evidence/configuration-reconstruction.json) · [Restoration checks](2026-12-12-qwen4-swift-fp8-evidence/restoration.json)

## What the publishers measured

[UkisAI](https://huggingface.co/ukisai/Swift-Qwen4-35B-A3B/blob/b4be5d497ee6c2ac6312aa32f88fdfead364422e/README.md) describes training Swift on its own reasoning trajectories. It targets uncertain tokens associated with unproductive reasoning, puts more pressure on the mixture-of-experts blocks and keeps attention close to the base model. The goal is to reduce wasted reasoning without rewarding every short answer.

| Publisher test, xhigh effort | Qwen4 BF16 | Swift BF16 | Change in mean thinking tokens |
| --- | ---: | ---: | ---: |
| Terminal-Bench 2.1 | 70.11% | ~77.12% | −48.2% |
| DeepSWE v1.1 | 52.21% | 53.39% | −25.5% |
| LiveCodeBench | 65.03% | 72.16% | −40.5% |
| AIME 2026 | 94.00% | 95.33% | −30.6% |
| MMLU-Pro | 84.91% | 84.48% | −32.9% |

The [protocols](https://github.com/UkisAI/Benchmark_configs) and card describe five attempts per Terminal-Bench task and three per DeepSWE task at 262,144 context. Terminal-Bench had a 200,000-token trial budget. The advertised 54.2% saving is the **median** for that benchmark. LiveCodeBench used three paired runs. The [native FP8 release](https://huggingface.co/ukisai/Swift-Qwen4-35B-A3B-FP8/blob/c9ab7645f3b6189146df38466aa398f662292976/README.md) keeps the base FP8 routed experts and uses Swift BF16 attention. Its own five-seed table gives 85.25% on GPQA Diamond and 94.00% on AIME 2026. The paired coding results above belong to BF16.

[Diffbot](https://huggingface.co/diffbot/Qwen4-35B-A3B/blob/1879ce99db9cab5871f8b2d4d20c96d53813ce07/README.md) changed the serving stack. Its 300 W Max-Q replay used 104 recorded agent requests with greedy decoding and two pairs of boots per concurrency, reversing order. The requests were fixed, so this measures replay time without testing whether an agent solves more tasks.

| Diffbot publisher measurements on Max-Q | Publisher stock | Diffbot |
| --- | ---: | ---: |
| Single-stream replay | 285 s | 155 s (1.84×) |
| Four-stream replay, relative rate | 1× | 1.62× |
| Single-stream decode after 2K / 32K | 223 / 220 tok/s | 464 / 418 tok/s |
| GSM8K | 197/200 | 198/200 |
| HumanEval | 157/164 | 154/164 |
| Vision | 47/48 | 46/48 and 48/48 |

At one stream, Diffbot computed 2.51M prompt tokens versus 3.64M for stock after cache hits. Both caching and faster decoding contributed. These publisher controls differ from each other and from the local FP8 control. Their gains cannot be combined.

## Why test Swift FP8 first

The GPU reports 97,887 MiB (95.59 GiB). Swift BF16 tensors alone need 105.84 GiB at full residency. Offloading or splitting weights would change the one-card GPU-resident requirement. The [stock FP8](https://huggingface.co/Qwen/Qwen4-35B-A3B-FP8/blob/96ea0a8503cae69ab63ba4710bce595e50d2998e/README.md) and Swift FP8 indexes each list 60,156,564,986 tensor bytes (56.03 GiB). Five of 33 weight shards differ. Their tokenizer and processor matched. This allowed a weight change with the serving settings held fixed.

One RTX PRO 6000 Blackwell Max-Q ran `qwen4-35b-a3b-fp8` and `swift-qwen4-35b-a3b-fp8` sequentially. Both used vLLM `f247de72b`, TP1, FP8 weights, NVFP4 KV, FP8 indexer, three speculative tokens, a four-sequence limit and a 1,048,576-token context. CPU embedding offload was disabled. Swift startup showed the embedding on CUDA, a 56.57 GiB load and 36.23 GiB available for KV. The engine estimated 4,935,782 KV slots. We did not exercise four concurrent million-token requests.

Diffbot uses another base revision (`4d35041f`), a tuned speculative head, INT6 routed experts, custom kernels and frontend changes. The [launcher](https://huggingface.co/diffbot/Qwen4-35B-A3B/blob/1879ce99db9cab5871f8b2d4d20c96d53813ce07/recipe/rtx-pro-6000/stack/serve/serve.sh) defaults to 0.78 memory utilization and does not explicitly pin GPU-only embedding placement. The exact embedding location, KV headroom, compatibility and quality remain open. No Diffbot code ran here.

### Precision and modality decisions

| Candidate | Text and coding | Images | Disposition |
| --- | --- | --- | --- |
| Stock FP8 | Direct control | Directly checked | Keep as control |
| Swift FP8 | Directly checked, some lost solves | Directly checked | Hold |
| Swift BF16 | Publisher data only | Unmeasured locally | Exceeds single-card capacity at full residency |
| Diffbot modified FP8 | Publisher replay with INT6 routed experts | Publisher probe only | Excluded from live testing |

## Local results

| Direct check | Stock FP8 | Swift FP8 |
| --- | ---: | ---: |
| Ten agent scenarios, twice each | 20/20 | 20/20 |
| Reasoning tokens across 54 calls | 3,572 | 3,108 |
| Total completion tokens | 5,212 | 4,616 |
| Sum of client call durations | 23.014 s | 21.187 s |
| Exact one-line repairs at high / xhigh | 6/6 and 6/6 | 5/6 and 6/6 |
| CommonsenseQA constrained choices | 107/128 | 105/128 |
| Shared-prefix tool calls | 20/20 | 20/20 |
| JSON object and strict schema across three efforts | 6/6 | 6/6 |
| Eight-image attempts | 4/4 | 4/4 |

Two [agent scenarios](2026-12-12-qwen4-swift-fp8-evidence/raw/agentic.json) accounted for 392 of the 464 net reasoning tokens saved. Long sessions saved 226 and structured edits saved 166. Parallel tools cost 98 extra. The summed durations fell 7.9% in this small sequential sample. Repeating deterministic prompts does not double the number of independent cases.

In the [repair diagnostic](2026-12-12-qwen4-swift-fp8-evidence/raw/edits.json), Swift at high effort trimmed the expected string as well as the supplied value. That would accept a supplied `Rome` against an expected ` Rome ` where the reference rejects it. The score measures exact syntax-tree agreement. Generated code was never executed. In the [choice test](2026-12-12-qwen4-swift-fp8-evidence/raw/choices.json), 104 answers were correct on both, three only on stock, one only on Swift and 20 on neither. Four disagreements give little evidence of a general quality difference (exact two-sided paired test, p = 0.625). They do prevent a claim that all stock solves survived.

Both passed [streaming, tool continuation, Responses, vision and a tool call after 110,771 input tokens](2026-12-12-qwen4-swift-fp8-evidence/raw/controls.json). Both retrieved a marker with 983,040 input tokens plus a 65,536-token reserve and again with 1,048,448 plus 128. Both rejected 1,048,577 input tokens. These [boundary checks](2026-12-12-qwen4-swift-fp8-evidence/raw/boundary.json) used short answers and repeated filler. They establish input acceptance and retrieval, with no measurement of sustained long generation.

## Latency at one and four streams

Each cell used unique prompts with natural-length answers. The table shows nearest-rank p50 for [all 52 completed requests](2026-12-12-qwen4-swift-fp8-evidence/raw/capacity.json). Each pair lists stock first and Swift second.

| Nominal prompt | Streams | n per model | Actual input tokens | Output tokens | End-to-end ms | Decode tok/s per request |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 4K | 1 | 6 | 3,632 | 177 / 139 | 992 / 766 | 235.71 / 225.67 |
| 4K | 4 | 8 | 3,632 | 147 / 119 | 1,468 / 1,603 | 115.44 / 119.41 |
| 32K | 1 | 4 | 30,407 | 109 / 95 | 1,732 / 1,773 | 237.86 / 215.15 |
| 32K | 4 | 8 | 30,410 | 104 / 88 | 6,054 / 6,470 | 44.64 / 65.89 |

Swift produced shorter answers in every cell. Only the short single-stream cell had a lower elapsed p50. The engine reached each requested concurrency. Peak sampled device usage was 96,469 MiB for stock and 96,197 MiB for Swift, with no observed out-of-memory event. Differences in output length, batching and the small samples prevent a controlled speed ranking.

### Did Swift preserve performance?

**No regression-free result was demonstrated.** For the synthetic summaries, both arms used the same workload revision, seed per cell, sampling, request indices and input lengths. Swift decoded more slowly in all ten single-stream observations when aligned by request index. At 32K, the stock range was 237.6–242.3 tok/s and Swift was 214.3–219.0 tok/s. The shorter 4K responses still finished 22.7% sooner at p50.

With four streams, Swift end-to-end p50 rose 9.2% at 4K and 6.9% at 32K. The whole batch finished 1.3% sooner at 4K and 2.5% later at 32K. Individual latency and batch time answer different questions. These are descriptive comparisons within one run order, with variable output and no repeated crossover. They provide insufficient support for a no-regression decision. [Per-cell changes and seeds](2026-12-12-qwen4-swift-fp8-evidence/summary.json)

## Decision

**Keep stock.** The predeclared goal required more useful work with no quality loss. This comparison did not clear that bar. We stopped before sustained load, broader repository tasks and routed candidate testing. The original recipe was restored and passed direct and routed checks. No promotion was applied.

Reconsider Swift only with preserved task quality, repeatable single-stream decode and comparable four-stream latency under a controlled workload. [Coverage limits](2026-12-12-qwen4-swift-fp8-evidence/coverage-and-gaps.md) and [measurement issues](2026-12-12-qwen4-swift-fp8-evidence/friction-log.md) describe what remains.

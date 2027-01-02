# Coverage and gaps

Two managed direct services ran sequentially on one Max-Q. The control ran first. After the candidate was unloaded, the original recipe was reloaded for its additional repair, Responses and long-tool checks. The stock control was warm at the start. There was no randomized crossover.

The pre-run criteria required deterministic checks to pass, no infrastructure or memory failures and a useful-work gain without lost quality. The additional repair and multiple-choice diagnostics inform that last decision. They are separate from the capacity plan.

| Test | Controls and independent scoring | Scope |
| --- | --- | --- |
| Direct preflight | Thinking disabled for smoke and JSON, enabled for seven checks including 20 shared-prefix tool requests, tool streaming, tool result, needle and image | Separate Responses subset and one long-context tool call |
| Structured output | JSON object and strict schema at low, high and xhigh, temperature zero | Six arithmetic checks per arm |
| Vision | Eight synthetic images in forward and reverse order, repeated twice | Four attempts per arm |
| Context | Thinking disabled, temperature zero, exact marker, exact token count or expected 400 | One observation per target per arm after correction |
| Agent | Ten scenarios, two repetitions, xhigh, temperature zero, top-p 1, 4,096 output cap per call, seven steps maximum | Anvil scenario checks at revision 8 and debug-loop-v2 at revision 9 |
| Code | Six known one-line mutations in the pinned checkout, each at high and xhigh with temperature zero | Original functions passed targeted checks and static mutants failed. Repaired syntax trees compared with source. No generated code execution. |
| MCQ | Same 128 CommonsenseQA items, matching tokenized prompts, one allowed answer token A–E, greedy completion | Correctness against fixed answer keys. Two-sided exact McNemar test conditions on four discordant pairs. No population estimate or equivalence claim. |
| Capacity | Unique prefixes, thinking enabled, temperature zero, top-p 1, 4,096 output cap, natural stopping | Nominal 4K C1/C4 at 6/8 requests and 32K C1/C4 at 4/8 requests per arm |

Capacity records use nearest-rank percentiles. Time to first output can include reasoning. TTFT measures first visible text. Decode rate is per request. Aggregate throughput uses cell wall time. MTP acceptance is accepted draft tokens divided by draft tokens from counter deltas. Engine occupancy met the requested concurrency and counters reconciled in all eight cells. Sampled peaks can miss transients.

No fixed-length canaries, speculation-disabled arm, repeated crossover, sustained memory window, reliable tail percentile, deep repository suite, routed Swift checks, fleet acceptance or restart test. Context probes reused a prefix and reserved output space. No timing claim uses those probes. The subset seed is unavailable in this extract. Public files omit native journals and the private execution plan. Diffbot and BF16 results are publisher evidence only.

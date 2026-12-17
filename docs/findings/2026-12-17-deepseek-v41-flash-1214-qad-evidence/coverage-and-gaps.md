# Coverage and remaining gaps

This is a retrospective record of a bounded deployment comparison and a
scheduler scout. No full serving-comparison completion claim is made.

| Request or profile | Retained evidence | Outcome and boundary |
| --- | --- | --- |
| Pre-QAD vs QAD sustained speed | [old](raw/old-standard.json), [QAD](raw/qad-standard.json) | One standard/1 run per build, nine decode and two cold-prefill cells each. Weights and runtime changed together. No repeatability estimate. |
| Functional and vision checks | [old core](raw/old-core.json), [QAD core](raw/qad-core.json), [old vision](raw/old-vision.json), [QAD vision](raw/qad-vision.json) | Code, JSON, retrieval, twenty tool calls, image and OCR passed. This is bounded correctness. |
| Quality comparison | [old](raw/old-quality.json), [QAD](raw/qad-quality.json) | Two repetitions, below the three-repetition comparability minimum. No full SWE or broad intelligence claim. |
| QAD output budgets | [Numeric prompts](raw/budget-suite.json), [45 attempts](raw/budget-attempts.json) | Three repetitions per prompt at each cap. Five truncations at 8K, none at 32K or 64K. No pre-QAD control or speed ranking. |
| Answer completion | [old C1](raw/old-single.json), [old C8](raw/old-multi.json), [old long](raw/old-long.json), [QAD C1](raw/qad-single.json), [QAD C8](raw/qad-multi.json), [QAD long](raw/qad-long.json) | 25 attempts per build. Include old failures as well as successful timings. Output was observed rather than strictly controlled. |
| RAM usage | [snapshots](raw/ram-attribution.json) | Container and host accounting differ. Pinned-pool reuse is an explanation supported by counters, not physical-page tracing. |
| Adaptive alpha | [plan](run-plan.json), [base](raw/scout/base.0.1.json), [long](raw/scout/long.0.1.json), [short](raw/scout/short.0.1.json) | Three blocks at C1/C8/C16 for each arm. No durable improvement established. |
| Scheduler | [interactive](raw/scout/interactive.0.1.json), [throughput](raw/scout/throughput.0.1.json), [restore](raw/scout/restore.0.1.json) | Same three-block matrix. Throughput lost all matched C16 blocks to both baselines. |
| No speculation | [startup failure](raw/scout/no-draft-failure.txt) | Blocked before allocation. Export lacks an init graph for this geometry. No speculative speedup claim. |
| Restoration | [receipt](restoration.json), [routed check](raw/scout/routed.json) | Original QAD recipe restored and routed checks passed. No tuning promotion. |
| Upgrade routes | [primary](raw/llm.primary.json), [auxiliary](raw/llm.auxiliary.json), [vision](raw/vision.general.json), [OCR](raw/vision.ocr.json), [final](raw/final-routed.json) | Acceptance at the recorded time, not a live status guarantee. |
| Feasibility skill | [friction record](friction-log.md) | Proposed revision remains staged outside this publication. Independent evaluation pending. |

## Metric coverage

For all six tuning profiles, each of the nine cells retains request-level
first output, visible TTFT, decode, TPOT proxy, end-to-end time, actual input
and output tokens, aggregate output throughput and observed concurrency.
Telemetry retains GPU, host and cgroup memory plus active-request and failure
counters. Samples and ordinary medians are in `measurements.json`. Native
report percentiles use nearest rank. Small p95/p99 populations are descriptive,
not stable service-level tail estimates. Engine KV capacity is allocated slots,
not measured full-context concurrency. Weight bytes and physical-page
attribution were not collected. Request context and limits are configured,
while actual token counts are measured. Effective cold prefill is not isolated
in these mixed-cache scout cells. No long-context scheduler matrix was run.

For standard/1, cold prefill and timed warmed decode are measured separately.
This protocol does not supply the full request-shaped serving contract or a
matched quality population. The completion diagnostics retain TTFO, visible
TTFT, decode, TPOT proxy, E2E and token counts for successful streams, plus
explicit failures. They do not establish exact controlled output.

## Comparison-picker dispositions

| Profiles | Disposition | Reason |
| --- | --- | --- |
| old-standard, qad-standard | Excluded | LIL timed-stream native protocol is not a supported request-capacity picker source. Keep its paired table separate. |
| old-single/multi/long, qad-single/multi/long | Excluded | Observe-only output, cap truncations, no canaries. Old failures remain in denominators. |
| base, long, short, interactive, throughput, restore | Excluded | Natural output, no request canaries, seeds reused across cells and mixed cold/warm prefixes. Native eligible flags do not establish finalist comparability. |
| no-draft | Excluded | Startup failure, no measured requests. |

The public comparison catalog therefore gains no new ranked rows. Independent
cold and warm controlled-output finalists, sufficient quality repetitions and
marginal verifier profiling remain deferred.

The generated card and record list contexts from the Anvil request-shaped
artifacts only. LIL timed-stream contexts are separately declared under
`summary.json` → `timed_stream_workload` and fully enumerated in the finding.
The public configuration snapshot does not include a complete portable launch
contract. Independent deployment reconstruction remains a documented gap.

The generated capacity explorer also excludes all 60 Anvil diagnostic reports
through `capacity_plot_exclusion_reason` in the decision summary. Their native
eligibility flags, failure counts and retained-artifact counts are unchanged.
The finding uses explicitly separated profile tables and chart series.

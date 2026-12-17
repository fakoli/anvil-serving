# Qualification evidence contract

## Required identity

- Repository branch, commit, worktree, and dirty-state note.
- Model repository and exact 40-character revision.
- Runtime image tag/digest and engine revision.
- Served model name, engine/quantization, serve flags, environment controls,
  context, KV dtype, maximum sequences, GPU UUID/name/memory, and topology.
- Corpus schema/path/hash plus every media path, MIME, byte count, and SHA-256.

## Quality output budget

Default to **32,768 total output tokens per attempt** for new
`anvil-serving eval benchmark quality` checks without a specified budget.
The CLI's own defaults differ. The runner combines visible and reasoning
allowances into one cap, so visible answers can exceed the visible allocation.

- When every check uses the default, pass
  `--visible-answer-tokens 256 --reasoning-headroom-tokens 32512`.
  These flags also affect quality context probes. Run probes with a different
  budget separately.
- Preserve user, suite and per-item budgets, including legacy `max_tokens`.
  For a mixed suite file, omit both global flags because they override item
  settings. Before freezing the plan, set `visible_answer_tokens` to 256 and
  `reasoning_headroom_tokens` to 32512 only on items without a budget.
- Leave fixed protocols, speed tests, preflight and serving limits unchanged.

Check endpoint output limits, available context after input and margin, and
the aggregate evaluation budget before requests. Record any smaller supported
cap and keep compared runs matched. Verify each attempt's
`budget.max_completion_tokens`, usage and finish reason. Report truncations
separately from incorrect answers.

In the [Flash 1214 QAD diagnostic](https://anvilserving.com/findings/2026-12-17-deepseek-v41-flash-1214-qad/#qad-output-budgets),
five of 15 attempts exhausted 8K on reasoning. All 15 passed at each of 32K
and 64K. Revisit the default if the workload still hits the cap.

## Required attempt evidence

- Case/check ID, modality, repetition, sampling controls, concurrency and token
  budgets.
- Request start/order, client clock, TTFT, effective prefill, generation
  duration, decode rate, mean inter-token latency, E2E, token usage, output,
  reasoning presence, finish reason, tool calls, validation results, and
  sanitized failure. Label effective prefill as queueing/scheduling-inclusive,
  not kernel-only.
- For failure diagnosis, retain bounded, sanitized effective requests and raw
  response/SSE content, including available reasoning and tool arguments, in
  protected operator evidence. Record capture limits and missing content.
  Preserve diagnostic detail privately; publish only safe excerpts and hashes.
- Never retain authorization values or media bytes in evidence/logs.
- Preserve the lowest actionable startup/request error and chronological
  friction, including harness timeouts that leave a child container running.

## Hard gates

Pass requires 100 percent deterministic assertions, exact endpoint identity,
visible answers, allowed finish reasons, valid tool calls, matching hashes, and
no OOM, malformed response, parser corruption, or unexplained request loss.

Multimodal router work begins only after direct `video_url` and image gates
pass. Unsupported cross-dialect video translation fails closed.

A failed gate disqualifies that configuration/run from acceptance, not all
supported configurations of the model. Follow `configuration-search.md` before
candidate rejection. Keep coding correctness, strict formatting, budget stops,
and runtime failures distinct in the decision record.

## Comparison and publication

Every model validation or test campaign declares whether it is a serving
comparison, focused quality check, or smoke before requests. A serving
comparison retains a content-bound `frozen_plan` with
`frozen_before_requests: true`, pinned source revision/file hashes, at least two
model/revision/image/runtime/hardware arms, and required cells mapping arm,
workload, context, concurrency, and request count. `metrics_coverage.required_cells`
exactly matches the plan. Each cell declares the required families:
effective prefill; TTFO and visible TTFT when separately observable; decode,
TPOT, E2E, and aggregate output throughput; actual input/output counts and
distributions; weights, memory, and KV capacity (KV bytes and runtime token
pool separately); context; requested and observed concurrency/occupancy; GPU,
host, and cgroup memory; OOM/admission failures; sample count, p50/p95,
workload identity, and recipe identity. Record each metric as `measured`,
`configured`, `estimated`, `blocked`, or `not_collected`. Only retained native
observations are measured. Engine-reported `kv_cache_tokens` are allocated slots; a full-context
concurrency calculation from them is a separately labeled estimate, not
simultaneous-capacity proof. Configured concurrency is not measured occupancy.

Record native, configured, and measured context separately, including input
size, output/reasoning reserve, and simultaneous requests. An untested larger
window remains unknown even if advertised or configured. A focused smoke or
quality-only check may scope performance out and explain why it was not
remeasured; it is not a full serving comparison.

Performance measurement, quality, and promotion are independent. Preserve an
ordinary quality miss and complete separately planned safe diagnostic timing
cells when authorized; infrastructure, identity, resource, OOM, or admission
failure stops unsafe work. A run may finish with failed or blocked cells, but
no full-comparison claim is allowed while any required metric is non-measured.

Report logical checkpoint bytes separately from runtime GPU allocation, KV
capacity, throughput, and latency. A quant is Pareto-preferred only after every
hard gate passes and it clears the campaign’s explicit memory/throughput delta.

Publish:

- the common files and all ten roles from
  `../../anvil-serving-benchmark-docs/references/artifact-set-contract.md`;
- before/after cache and serve state as configuration and restoration evidence;
- source registry with observed dates and evidence classes;
- corpus and checksums as the workload manifest;
- native raw text, image, video, capacity, and router artifacts without schema
  conversion;
- failures and the live friction log; and
- final precision/modality decision table in the decision summary.

Complete publication through `skills/anvil-serving-benchmark-docs/SKILL.md`,
including its `anvil-serving.benchmark-artifact-set/v1` manifest,
publication-ready result card and artifact-consistency checks. Add a
publication summary only when compact public communication is requested;
otherwise mark the role `not-applicable` with a reason. A format-only migration uses complete retained artifacts and does not
authorize a model load or benchmark rerun.

Evidence publication does not authorize production promotion.

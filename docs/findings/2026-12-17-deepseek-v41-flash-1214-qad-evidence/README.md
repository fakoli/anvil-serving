# Flash 1214 QAD evidence

This December 17, 2026 bundle records an owner-selected checkpoint upgrade and a
subsequent diagnostic tuning screen. It is not a complete serving comparison.
The [finding](../2026-12-17-deepseek-v41-flash-1214-qad.md) is the authoritative narrative.

- [Decision summary](summary.json), [measurements](measurements.json) and [coverage](coverage-and-gaps.md).
- [Configuration and pins](configuration.json), [run plan](run-plan.json), [workloads](workloads.json).
- [Pretrial forecast](forecast.md), [feasibility](feasibility.json), [pretrial counters](raw/pretrial-counters.prom).
- [Pre-QAD standard result](raw/old-standard.json) and [QAD standard result](raw/qad-standard.json).
- [RAM attribution](raw/ram-attribution.json), [restoration](restoration.json), [failures and friction](friction-log.md).
- [Sources](source-registry.json), [provenance](provenance.json), [hashed inventory](artifact-manifest.json).
- [Graph inputs](graph-manifest.json), [graph data](graphs/schedulers.json), [chart](graphs/schedulers.svg).

## QAD output budgets

[Attempt records](raw/budget-attempts.json) list all six runs in execution order.
These extracts retain grades, finish reasons, token counts, source hashes and
the three numeric tasks’ visible answers. They omit private environment data,
reasoning excerpts and free-form answers. The [numeric suite](raw/budget-suite.json)
adds one final newline to the original file. The other two prompts use the
Anvil Serving built-in intelligence suite. This follow-up is separate from
the paired upgrade results in measurements.json.

## Raw artifact naming

`raw/{old,qad}-{core,vision,quality,single,multi,long}.json` retains native
functional, quality and answer-completion results. Final routed checks are
`raw/{llm.primary,llm.auxiliary,vision.general,vision.ocr,final-routed}.json`.
The coverage table links these explicitly.

`raw/scout/{base,long,short,interactive,throughput,restore}.{0,1,2}.{1,8,16}.json`
contains 54 native capacity reports. Each has a companion `.telemetry.json`
with sampled GPU, host, cgroup and engine counters. Profile-specific identity
and preflight files are alongside them. All six profiles completed 81 requests.
The separate no-draft startup failure produced no performance result.

## Export and reproducibility boundary

Native JSON hierarchy, timings, counters and failures are preserved. Public
exports replace host identifiers, paths, endpoints and device identifiers with
synthetic values. LIL exports omit environment, process, hardware-inventory
and verbose log fields while preserving benchmark inputs, results, summary,
client identity and runtime allocation. Original and exported digests are in
`provenance.json`. Hashes in the old plan identify the private originals,
including its runner and forecast. They do not attest sanitized bytes. The
artifact manifest binds this public inventory instead.

The original campaign did not freeze a full `serving-comparison/v1` contract.
This retrospective export does not invent one. Workload and coverage records
were assembled for publication. Native performance eligibility flags remain
unchanged, but the coverage table excludes these diagnostics from the shared
comparison picker because its stricter controls were not met.

From the repository root, recompute measurements with
`python docs/findings/2026-12-17-deepseek-v41-flash-1214-qad-evidence/derive.py`.
The repository's benchmark graph and artifact-set helpers accept the retained
`graph-manifest.json` and `artifact-manifest-source.json`, respectively.
This reproduces derived evidence without issuing inference requests.

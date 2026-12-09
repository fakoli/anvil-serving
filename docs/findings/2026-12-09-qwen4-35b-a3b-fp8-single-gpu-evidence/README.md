# Qwen4 FP8 single-GPU limited benchmark evidence

Sanitized, public-safe evidence for the 2026-12-09 limited direct-endpoint benchmark.
It intentionally excludes operator paths, endpoints, routing aliases, client assignments,
and unredacted request traces.

- **Campaign:** `2026-12-09-qwen4-35b-a3b-fp8-single-gpu`
- **Scope:** one RTX PRO 6000 Blackwell Max-Q GPU; direct endpoint only.
- **Labels:** `functional`, `capacity`, `quality`
- **Decision:** `no-promotion`; this incomplete direct benchmark record carries no public
  promotion authorization or live-serving claim.

| Role | Retained artifact | Boundary |
| --- | --- | --- |
| Configuration and identity | [configuration reconstruction](configuration-reconstruction.json) | Sanitized runtime identity and declared limits. |
| Workload and plan | [coverage and gaps](coverage-and-gaps.md) | Bounded checks, not a matched comparison. |
| Raw-result summaries | [C4 capacity](raw/capacity-summary.json), [C1 shared](raw/capacity-c1-shared-summary.json), [C1 historical-shape](raw/historical-shape-c1-8192-summary.json), [context](raw/context-boundary.json), [functional](raw/functional-summary.json), [quality](raw/fp8-mcq-summary.json) | Derived summaries only; native operator artifacts remain private. |
| Decision | [summary](summary.json) | Machine-readable result and limits. |
| Restoration | not retained | Missing campaign-level restoration receipt; this blocks qualification or completion claims. |

See the [dated finding](../2026-12-09-qwen4-35b-a3b-fp8-single-gpu.md) and
[artifact manifest](artifact-manifest.json).

# ADR-0053 — Admit historical repository tasks before evaluation

- **Status:** Proposed
- **Date:** 2026-12-19
- **Relates to:** [ADR-0022](0022-evaluation-evidence-protocol.md), [ADR-0052](0052-opt-in-repository-context.md), [evaluation design](../design/repository-context-evaluation.md)

## Context

A retrieval comparison can reward access to a later fix, a more powerful
baseline tool or a grader that never ran. A Git revision alone cannot establish
which files a participant saw or whether hidden checks distinguished a
plausible mistake from a correct submission.

## Considered options

1. Give participants the checkout and run its test command. This preserves
   familiar tooling but exposes unrelated history and leaves the runtime and
   file permissions outside the comparison.
2. Use only synthetic cases. They are easy to audit but cannot establish
   usefulness on historical work.
3. Review each historical projection, participant interface and grading
   control before use. This costs more preparation time and excludes projects
   whose checks cannot run in the approved environment.

## Decision

Use option 3 for historical comparisons. Keep synthetic cases for regression
tests. Bind permission and history reviews to each case and verify the
approved source, evidence ranges, split boundaries and control artifacts
under `context-study-inventory/v1`. Keep protected checks and controls out of
participant inputs. Require a separate `context-ordinary-tools/v1` contract
for projected tasks so every participant can search and read the same
authorized bytes and submit through the registered interface.

Grade trusted executable controls in a bounded, isolated Linux environment.
Require a matching completion receipt and exit status. For transactions,
`named-actions/v2` restricts submissions to reviewed actions and checks each
effect as well as the final state. Reject missing prerequisites instead of
changing graders. Keep the CLI preview separate from control execution.

## Consequences

Changing a bound component requires fresh verification. Incompatible tool
or grading semantics require a new contract version and a new comparison.
Keep the inventory, reviews and receipts private. Exact byte checks cannot
rule out related fixes or semantic leakage. Independent review remains
necessary. This verifier supports trusted offline controls only. Admission
does not freeze a study, authorize model calls or change gateway behavior.

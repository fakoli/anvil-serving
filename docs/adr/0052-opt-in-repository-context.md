# ADR-0052 — Explicit repository evidence for local chat

- **Status:** Accepted (Option 2 client-only; Option 3 shared gateway on HOLD)
- **Date:** 2026-12-18
- **Relates to:** [ADR-0028](0028-serving-benchmarks-and-thin-capability-gateway.md), [ADR-0039](0039-capability-meta-router.md), [ADR-0046](0046-scoped-live-route-reconfiguration.md), [design](../design/repository-context.md)

## Context

A model can spend thousands of tokens guessing a convention stated in one repository file. A test author can supply the correct facts by hand. This leaves open whether automatic search beats existing coding tools. A shared service could standardize grants and evidence across clients, but it would process source in the inference trust boundary. The gateway currently resolves a caller-selected alias and does not infer intent.

## Considered options

1. Use the existing client tools. Lowest operational cost and the required control for evaluation.
2. Share a deterministic retrieval library and pack evidence in a trusted local client. This can demonstrate utility before any router changes and is the first delivery target.
3. Offer a dedicated opt-in gateway operation backed by a workspace owner. This can enforce one export policy for multiple clients at the cost of new authorization, token accounting and lifecycle requirements.
4. Intercept ordinary chat or run verification inside inference. This changes caller semantics, risks exporting data and can replay side effects or buffer streamed output.

## Decision

Propose option 2 first. Advance to option 3 only if automatic retrieval beats ordinary search, at least two authorized clients need a shared control, an operator explicitly authorizes the next phase and the design prerequisites are met. Keep option 1 available. Reject option 4. A client that opts in must receive context or a typed error. No automatic fallback. Neither evidence selection nor retry can select another model.

The proposed endpoint is separate from existing chat. A context-specific grant binds a caller, export, revision and one allowed destination. An immutable export is created by the workspace owner. A trusted adapter validates the final upstream body after all transformations, proves token fit and prevents later mutation. The agent owns isolated verification. See the design for evidence gates, unsupported inputs, lifecycle and rollback.

## Consequences

No client or deployment needs to migrate. No implicit repository access follows from inference access. Callers must integrate explicitly and preserve their own ordinary chat path. An unsupported route or deployment can remain client-only. Grant issuance, revocation and exact input accounting must be demonstrated before a gateway pilot. Accepting this record would authorize a design direction only. Deployment and model promotion remain independent decisions.

## Integration lab baseline

The 19 December 2026 [baseline](../design/repository-context.md#integration-lab-baseline-19-december-2026)
pins the experimental and measured revisions and records the offline fixture's
limits. It does not change this proposed decision or authorize a shared route.

## Client-only decision and gateway hold (20 December 2026)

Option 2 (local deterministic `v5`/`rrf-v5` retrieval library plus opt-in
client-side turn-1 packing) is accepted and shipped on `main`:

- Retrieval implementation (`v5` and `rrf-v5`): PR #953 (`d9e7707e3`).
- Feature documentation: [context-v5-retrieval.md](../context-v5-retrieval.md),
  PR #955 (`7337d17dd`).
- Offline T014 development replay lifted before-packing required-range recall
  23× (`1/31` to `23/31`, `74.2%`, `6.57 ms` warm p95, `0 B` duplication;
  `17/31` at 4 B/tok proxy) while preserving frozen `v1`, `v4`, `rrf`, and
  `rrf-hop` outputs byte-identically.
- Directional live `C=4` warm evaluation against a local DeepSeek V4.1 Flash
  endpoint (patched Flare `v0.7.7`, six calibration tasks, independent
  bubblewrap graders, per-attempt `cache_salt`) showed Option 2 turn-1 packing
  with ordinary tools (`B`: `9/18` solved, `3/6` majority, `18,128` output
  tokens/solve, `63.3%` device prefix-cache reuse in the 3-rep confirmation)
  outperformed ordinary tools alone (`A`: `7/18`, `2/6`, `23,790` output
  tokens/solve) and strict opaque-handle tools (`I`: `1/6` in the 1-rep
  screen), with zero task regressions.

**Scope limits.** The six-task calibration runs (`18` + `36` attempts) are
directional engineering evidence for an opt-in client integration, not a
statistically powered held-out decision study (`T016`). The operator waived the
full `144`-attempt (`T015`) and `3,024`-trajectory (`T016`) campaigns.

**Shared gateway decision.** Option 3 (shared router gateway, `T018`–`T020` /
`G1`–`G6`) is formally placed on **`HOLD`**. No second client requires
centralized router enforcement, ordinary chat and router admission remain
unchanged, and gateway implementation stays unstarted unless a future operator
decision separately authorizes it.

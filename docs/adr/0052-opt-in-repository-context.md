# ADR-0052 — Explicit repository evidence for local chat

- **Status:** Proposed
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

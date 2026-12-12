# ADR-0051 — Require a trusted Serve identity alongside a device key

- **Status:** Proposed
- **Date:** 2026-12-12
- **Relates to:** [ADR-0028](0028-serving-benchmarks-and-thin-capability-gateway.md),
  [ADR-0048](0048-anvil-scribe-record-first-dictation.md) and
  [ADR-0049](0049-anvil-agent-glasses-bridge.md)

## Context

A bot needs a fixed memory bank. A device key limits which bank it can use,
but the operator also wants to restrict where the key works. Several devices
can share one Tailscale login. Connect already handles human accounts and
their bank grants.

## Considered options

Login alone covers every device of the same user. Trusting headers on the
existing TCP listener would let clients assert their own identity. Enrolling
a bot as a human would couple its authorization to Connect account lifecycle.

## Decision

Keep application authentication mandatory. For a distinct class of device
keys, the Linux router checks a configured login, app capability or both on
every request. Only a dedicated Unix socket accepts these keys. It requires
a UID 0 peer and a protected parent directory. The operator must make
Tailscale Serve the sole proxy to it. Peer credentials establish the local
UID, not the identity of an executable. Host root is trusted.

This narrows the bearer-only description in ADR-0048 and the header trust
discussion in ADR-0049. The router still authenticates a key and enforces
its existing grants. Headers can only restrict that key. They never select
a bank, grant a model, establish a Connect account or authorize a request
on their own. Scribe and Agent keep their existing responsibilities.

## Consequences

The existing TCP listener continues to serve ordinary keys and Connect.
Deployments opting in operate a second listener, maintain a dedicated
capability for device restrictions and verify its source when nodes change.
Each request uses local policy and the existing key store. No tailnet lookup
or new identity database enters the request path. A missing binding denies
access. A distinct credential digest prevents older router images from
accepting the key as an ordinary bearer credential.

See the [installation and verification steps](../TAILSCALE-NETWORKING.md#tailscale-bound-router-keys).

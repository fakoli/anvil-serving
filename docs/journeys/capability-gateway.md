# Capability Gateway

The Capability Gateway gives every client one authenticated endpoint. Callers
ask for a capability alias such as `llm.primary`; your configuration maps each
alias to exactly one local tier. The gateway speaks Anthropic Messages, OpenAI
Chat Completions, and a stateless Responses subset, and streams responses
straight through.

It never guesses. An unknown alias returns 404, and a tier that cannot serve
returns an error instead of quietly switching to a different model. The only
switch is one you declare: an
[unavailable redirect](../CONFIGURATION.md#unavailable-redirects) names one
other alias for one alias, and the response says which alias answered.

## Keep the same model name in different tools

Suppose you use one editor for a quick fix and a terminal assistant for a
longer refactor. Both can ask for `llm.primary` even if they speak different
API formats. Give each client its own scoped credential so you can retire
one without interrupting the other.

When you replace the model, [start the new endpoint](model-serving.md)
and [test it](evaluation-evidence.md) first. Then change the mapping in
one place. If a client gets an unexpected answer, check which alias
served the request before editing either client's settings.

[Explore all journeys](index.md)

<!-- product-journey:capability-gateway -->

## When to use it

- Several agents or apps should share local models through one front door.
- You want to swap the model behind `llm.primary` without editing every client.
- You need admission control, readiness, and an audit trail of routing decisions.

## Go deeper

- [Gateway overview](../META-ROUTER.md) — the authority model and invariants
- [Request path](../THIN-CAPABILITY-GATEWAY.md) — what happens to one request
- [Configuration](../CONFIGURATION.md) — aliases, tiers, and qualified replicas
- [Embeddings and reranking](../PURPOSE-MODELS.md)
- [Reliability controls](../ROUTER-RELIABILITY.md)
- [Diagnose a request](../ROUTER-DIAGNOSTICS.md)
- [Remote tailnet endpoints](../REMOTE-TAILNET-ENDPOINTS.md)
- Command reference: [router](../cli/router.md), [routed evaluation](../cli/eval.md#routed-client-evaluation)

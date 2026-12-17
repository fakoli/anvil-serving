# Anvil Media

Anvil Media runs image and video generation as named, versioned workflows.
Callers pick a workflow and its parameters; they never send a raw backend
graph, a file path, or a placement choice. Each run is a durable job that
survives disconnects and ends with an opaque, inspectable artifact.

## Come back to a render after closing the chat

You ask an assistant for a short video to illustrate a tutorial. Rendering
takes longer than the conversation, and your laptop goes to sleep. With
the job ID you can check the original run when you return and retrieve
its result. Starting over could use the GPU twice for the same clip.

A named workflow lets another client request the same kind of output
without knowing where the model files live. If a job is waiting, check
[which workloads are active](control-plane-fleet.md) before deciding
whether to cancel it or let it finish.

[Explore all journeys](index.md)

<!-- product-journey:anvil-media -->

## When to use it

- Agents or apps need image or video generation with predictable inputs.
- You want generation to fail closed when a pinned model asset is missing.
- Long jobs must keep running, and stay cancellable, after the caller leaves.

## Go deeper

- [Operator video workflows](../VIDEO-MCP-WORKFLOWS.md)
- [ComfyUI migration runbook](../COMFYUI-MIGRATION-RUNBOOK.md)
- Command reference: [media](../cli/media.md)

# Anvil Forge

Anvil Forge helps you change how a local model performs a task. It prepares
examples from approved project material, trains a LoRA adapter and packages
the result as a candidate for comparison with the original model.

## Teach a repeated task or look up a fact?

Imagine a model that consistently misses the verification step when it
writes a change report. If you have permission to use examples of good
reports, Forge can turn them into a training set. A small set of learned
weights, called an adapter, lets you test the behavior separately from
the original model.

Hold back examples for [evaluation](evaluation-evidence.md) and compare
the adapted model with the original before you [serve it](model-serving.md).
If the missing information is which version shipped yesterday, keep that
fact in [Anvil Memory](anvil-memory.md) where you can update it directly.

[Explore all journeys](index.md)

<!-- product-journey:anvil-forge -->

## When to use it

- You want to curate ToS-clean local session trajectories (`pi`, `hermes`,
  `claude`, `codex`, `jsonl`, `anvil_docs`, `anvil_state`) into deterministic
  training splits without calling an external LLM during extraction.
- You need to train, merge, or benchmark LoRA adapters on GPUs shared with live
  promoted serves and guarantee deterministic restoration afterward.
- You want full SHA-256 lineage from dataset manifest to LoRA adapter, A/B
  comparison scorecard, and isolated `status = "candidate"` serve recipe.

## Go deeper

- [Anvil Forge architecture and standalone design](../forge/DESIGN.md) — module boundaries, repository extraction seam, CLI contract, and versioned schemas
- Command reference: [datasets](../cli/datasets.md) and [forge](../cli/forge.md)

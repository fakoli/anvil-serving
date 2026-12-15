# Anvil Forge

Anvil Forge turns local coding-agent trajectories, project documentation, and
Anvil State task histories into curated FLARE SFT datasets, reproducible LoRA
adapters, 3-arm A/B scorecards, and isolated candidate serve packages while
preserving live serving custody and human promotion gates.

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

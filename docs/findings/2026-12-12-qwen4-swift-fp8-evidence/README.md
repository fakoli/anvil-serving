# Swift Qwen4 FP8 comparison evidence

Read the [finding](../2026-12-12-qwen4-swift-fp8.md) and [decision summary](summary.json) together. This bounded comparison ended without promotion.

- [Publisher sources](source-registry.json) and [tested identities and configuration](configuration-reconstruction.json)
- [Workloads, controls and gaps](coverage-and-gaps.md) and [friction log](friction-log.md)
- [Direct checks](raw/controls.json), [context boundary](raw/boundary.json) and [capacity request measurements](raw/capacity.json)
- [Agent turns](raw/agentic.json), [paired answer labels](raw/choices.json) and [one-line repairs](raw/edits.json)
- [Restoration](restoration.json) and [file checksums](artifact-manifest.json)

The files under `raw/` are field extracts. Native reports, prompts, internal reasoning, service identities, endpoints, host paths and telemetry with machine identifiers stay in protected storage. The model and runtime pins are public. The manifest covers these extracts only.

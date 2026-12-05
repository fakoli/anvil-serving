# Evidence Index: 2026-12-05 Anvil Forge v2 Qwen4-35B-A3B LoRA & 3-Arm A/B Evaluation

- **Dated finding:** [`2026-12-05-anvil-forge-qwen4-lora-v2.md`](../2026-12-05-anvil-forge-qwen4-lora-v2.md)
- **Campaign manifest:** [`artifact-manifest.json`](artifact-manifest.json) (generated from [`artifact-manifest-source.json`](artifact-manifest-source.json))
- **Decision summary:** [`summary.json`](summary.json)
- **Publication summary:** [`publication-summary.md`](publication-summary.md)

## Retained Roles (`anvil-serving.benchmark-artifact-set/v1`)

1. `evidence-index`: [`README.md`](README.md)
2. `source-registry`: [`source-registry.json`](source-registry.json)
3. `workload-manifest`: `not-applicable` (offline LoRA fine-tuning and deterministic 8-task A/B evaluation campaign; no throughput capacity sweep chart emitted)
4. `run-plan`: [`coverage-and-gaps.md`](coverage-and-gaps.md)
5. `configuration-and-identity`: [`configuration-reconstruction.json`](configuration-reconstruction.json)
6. `raw-run-evidence`: [`raw/dataset-manifest.json`](raw/dataset-manifest.json), [`raw/tokenization-summary.json`](raw/tokenization-summary.json), [`raw/training-metrics.json`](raw/training-metrics.json), [`raw/post-lora-eval.json`](raw/post-lora-eval.json), [`raw/adapter-registry.json`](raw/adapter-registry.json), [`raw/ab-comparison-summary.json`](raw/ab-comparison-summary.json), [`raw/ab-comparison-report.md`](raw/ab-comparison-report.md), [`raw/preflight-p0.json`](raw/preflight-p0.json), [`raw/preflight-d1.json`](raw/preflight-d1.json)
7. `failures-and-friction`: [`friction-log.md`](friction-log.md)
8. `restoration`: [`restoration.json`](restoration.json)
9. `decision-summary`: [`summary.json`](summary.json)
10. `publication-summary`: [`publication-summary.md`](publication-summary.md)

# Publication summary: Anvil Forge v2 Qwen4-35B-A3B LoRA & 3-Arm A/B Evaluation

<!-- benchmark-publication-summary/v1 -->

This file is derivative publishing copy. The linked dated finding and retained raw artifacts are authoritative.

## Canonical facts

- **Pipeline:** `Anvil Forge` (`datasets run` -> `forge train run` -> `forge adapters register` -> `forge eval run` inside managed GPU maintenance)
- **Local setup:** `Primary Node` (`2x NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition`, `97,887 MiB` VRAM each, `125,645 MiB` host RAM)
- **Co-resident promoted serve restored:** `local-inference-lab/Qwen4-35B-A3B-FLARE` (`revision 0580d86d36ef07f1feb54a348e064fa1ba627677`, `1P1D` `:39361` Prefill + `:39362` Decode)
- **Headline result:** Curated `4,203` ToS-clean records (`3,720` train / `483` val), reduced BF16 LoRA (`r=16`, `max_seq_len=4096`, `930` steps, `4,028.6s`) validation perplexity by **`-26.27%`** (`6.9847 -> 5.1500`), and evaluated all 3 arms on the non-saturated 8-task `examples/forge/tasks-anvil-core.json` pack (`1/8 = 12.5%` on `live_serve`, `base_bf16`, and `adapter_bf16`; `0` leakage; `0` A/B repetition loops; `213.82s` vs `245.19s` elapsed).
- **Decision:** `challenger`, `no-promotion` (`lifecycle_state = "candidate"`, `promotion_applied = false`).
- **Canonical evidence:** [Dated finding](../2026-12-05-anvil-forge-qwen4-lora-v2.md) · [Artifact manifest](artifact-manifest.json) · [Decision summary](summary.json)

## Claim ledger

| Public claim | Conditions | Evidence |
| --- | --- | --- |
| `4,203` ToS-clean SFT records (`3,720` train / `483` val) across `anvil_docs`, `anvil_state`, `hermes`, `pi` | `rust` engine (`2,793 ms`), `harness_balance(anvil_docs=1800)`, `claude`/`codex` omitted for ToS hygiene | [`raw/dataset-manifest.json`](raw/dataset-manifest.json) |
| Validation perplexity reduced `-26.27%` (`6.9847 -> 5.1500`) at `max_seq_len=4096` | `1` epoch, `r=16`, `grad_accum=4`, `483` val examples (`198,853` trainable tokens) | [`raw/training-metrics.json`](raw/training-metrics.json) |
| All 3 arms tied at `1/8` (`12.5%`) on `examples/forge/tasks-anvil-core.json` with `0` leakage and `0` A/B loops | `direct_openai`, `reasoning_effort="low"`, `max_output_cap=1536` | [`raw/ab-comparison-summary.json`](raw/ab-comparison-summary.json); [`raw/ab-comparison-report.md`](raw/ab-comparison-report.md) |
| Live `1P1D` FLARE ranks restored and preflight-verified (`1.073s` / `1.032s`) | `eval preflight --checks smoke --reasoning-headroom-tokens 1024` | [`restoration.json`](restoration.json); [`raw/preflight-p0.json`](raw/preflight-p0.json); [`raw/preflight-d1.json`](raw/preflight-d1.json) |

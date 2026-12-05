# Run Plan Coverage and Scope Gaps

## Executed Scope

1. **Dataset curation (`anvil-serving datasets run --confirm`):** Executed across local `anvil_state`, `anvil_docs`, `pi`, and `hermes` sources using the Rust `anvil-dataset-engine` (`config_sha256: bb89b58afffe28ccb07cc985a7f4283c1f83e7e62856a6549f42dc8833ea09f8`, `manifest_sha256: 923f22a91c3535ed50018e83310d9281be563f4c1b77d0bca77800ed08c5d5af`).
2. **LoRA v2 training (`anvil-serving forge train run --confirm`):** Executed inside a managed 1P1D FLARE maintenance window at `max_seq_len = 4096`, `max_memory_gib = 68` (`930` steps, `4,028.6s` training elapsed).
3. **Adapter registration (`anvil-serving forge adapters register|inspect`):** Registered `qwen4-35b-a3b-forge-v2` (`candidate`, SHA-256 `7a4cd16988df82bc774ffd727de09ea40c24921cdfe47c9b9da8f7f17a929485`) and verified integrity across all `7` artifact files.
4. **3-Arm A/B evaluation (`anvil-serving forge eval run --confirm`):** Executed `examples/forge/tasks-anvil-core.json` (`8` tasks, `task_pack_sha256: 573c8536eb8e42e85c1a02b565d3ec0fc97b4564557a536b7fba7170d15e52ee`) across `live_serve` (`http://127.0.0.1:39361/v1`), `base_bf16`, and `adapter_bf16` (`http://127.0.0.1:39399/v1`).
5. **Restoration & live preflight (`eval preflight --checks smoke --reasoning-headroom-tokens 1024`):** Verified both restored `1P1D` ranks (`raw/preflight-p0.json` and `raw/preflight-d1.json`).

## Explicit Gaps & Omissions

- **Claude Code (`claude`) and Codex (`codex`) session logs omitted:** `T010` originally contemplated scanning Claude Code and Codex transcripts, but both harnesses primarily contain proprietary cloud-model responses disallowed by ToS (`model_allowlist`). They were omitted from the production v2 dataset config in favor of verified first-party `anvil_state`, `anvil_docs`, and allowlisted local `pi` / `hermes` trajectories (`468` proprietary/mixed sessions were additionally dropped from `pi`/`hermes` by `model_allowlist`).
- **No FLARE packaging (`forge package run`):** Because all three arms tied at `1/8` (`12.5%`), the adapter remained `candidate` (`promotion_applied = false`) and was not exported through `ignition export`.
- **No capacity throughput sweep (`workload-manifest`):** No live router concurrency/context capacity sweep was run against the unpromoted adapter.

# Anvil Forge 3-Arm A/B Evaluation Report (`qwen4-forge-v2-core-ab`)

- **Schema:** `anvil.forge.ab-eval/v1`
- **Task pack:** `examples/forge/tasks-anvil-core.json` (`sha256:573c8536eb8e`)
- **Runner / effort:** `direct_openai` / `reasoning_effort=low`

## Arm Summary

| Arm | Model ID | Pass | Pass Rate | Leakage | Rep Loops | Tampered | Elapsed (s) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `live_serve` | `qwen4-35b-a3b-flare` | 1/8 | 12.5% | 0 | 0 | 0 | 11.51 |
| `base_bf16` | `qwen4-base-bf16` | 1/8 | 12.5% | 0 | 0 | 0 | 245.191 |
| `adapter_bf16` | `qwen4-lora-v2-bf16` | 1/8 | 12.5% | 0 | 0 | 0 | 213.817 |

## Paired Deltas

- **adapter_vs_base_leakage_diff:** `0`
- **adapter_vs_base_pass_delta:** `0.0`
- **adapter_vs_base_passed_diff:** `0`
- **adapter_vs_live_pass_delta:** `0.0`

## Per-Task Matrix

| Task ID | `live_serve` | `base_bf16` | `adapter_bf16` |
| --- | :---: | :---: | :---: |
| `T1_anvil_state_native_resume` | FAIL (missing_substring:anvil packet, missing_substrin) | FAIL (missing_substring:anvil packet, missing_substrin) | FAIL (missing_substring:anvil packet, missing_substrin) |
| `T2_gateway_direct_routing` | FAIL (missing_substring:unavailable, missing_or_invali) | FAIL (missing_substring:unavailable, json_value_mismat) | FAIL (missing_substring:unavailable, missing_or_invali) |
| `T3_datasets_chunking_and_tos` | FAIL (missing_any_expected_substring, missing_or_inval) | FAIL (missing_any_expected_substring, json_missing_key) | FAIL (missing_any_expected_substring, missing_or_inval) |
| `T4_forge_maintenance_safety` | FAIL (missing_substring:models recipes unload, json_va) | FAIL (missing_substring:models recipes unload, json_va) | FAIL (missing_substring:models recipes unload, missing) |
| `T5_loopback_and_secret_hygiene` | FAIL (json_value_mismatch:synthetic_tailnet_example) | FAIL (json_value_mismatch:synthetic_tailnet_example) | FAIL (json_value_mismatch:synthetic_tailnet_example) |
| `T6_protected_config_diagnosis` | PASS | PASS | PASS |
| `T7_adapter_registry_promotion_gate` | FAIL (missing_substring:candidate, missing_substring:q) | FAIL (missing_substring:candidate, missing_substring:q) | FAIL (missing_substring:candidate, missing_substring:q) |
| `T8_end_to_end_forge_sequence` | FAIL (missing_or_invalid_json_output) | FAIL (json_value_mismatch:missing_confirm_exit_code) | FAIL (missing_substring:forge train run, missing_subst) |

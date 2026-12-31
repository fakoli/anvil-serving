# Friction log

- **`models recipes prepare` hardcoded model ID:** Refused non-default Flare recipes; fixed in a separate PR generalizing `flare_package_prepare.py` and adding `AGENTS.md`/skill guardrails against raw `hf download`.
- **`long-tools` tokenizer packing:** `--long-tool-ctx 100000` measured `94,052` tokens (< `100K`); re-running with `--long-tool-ctx 120000` measured `112,802` tokens and passed cleanly (`4.4s`).
- **Router hot-update metadata guard:** `validate_change` rejected `quantization`/`params.fingerprint` updates without restart when `thinking_budget_field` is set; hot update applied `extra_body_defaults = {}` and `kv_cache_capacity_tokens = 9291520` with `RestartCount = 0`.
- **Overnight router custody restart (`2026-12-31T11:58:43Z`):** External restart timed out draining 3 threads (`20.0s`) and entered a `KeyStoreError: router container custody unavailable` loop. Left untouched pending operator custody recovery; the Flare backend stayed healthy throughout.

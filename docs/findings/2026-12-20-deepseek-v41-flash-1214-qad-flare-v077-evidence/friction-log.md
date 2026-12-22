# Friction log

1. **Removed v0.7.5 MTP flags:** Flare `v0.7.7` removed `--mtp-max-verification-token-budget` and `--mtp-adaptive-verification-alpha` in favor of bounded adaptive UCB verification (`#1241`). Disposition: dropped both flags in the promoted `v0.7.7` recipe.
2. **Removed explicit `CUDA_DEVICE_MAX_CONNECTIONS` override:** Flare `#961` sets `CUDA_DEVICE_MAX_CONNECTIONS=32` internally on multi-GPU startup before `cuInit`. Disposition: omitted the explicit env override from the promoted recipe.
3. **Interactive `--confirm` required on `eval preflight`:** Running without `--confirm` waited for confirmation. Disposition: re-ran non-interactively with `--confirm`.
4. **Public `v077-standard.json` sanitization:** Raw `lil-bench` archive contained local hostname, `uname`, and command-line paths. Disposition: omitted `bench_command`, `bench_log_tail`, `flare.log`, and `image.created` and replaced `startup_diagnostics.{hostname,uname}` with synthetic labels (`Primary Node`, `redacted-linux`); verified zero private substrings before publication.

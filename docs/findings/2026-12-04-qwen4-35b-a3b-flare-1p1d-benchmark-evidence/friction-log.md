# Friction Log

1. **Docker seccomp `EPERM` on disk-backed Engram `io_uring`:**
   - **Symptom:** Loading `Qwen4-35B-A3B-FLARE` inside a standard Docker container failed with `Error: Engram io_uring: Operation not permitted (os error 1)`.
   - **Fix-forward:** Added tightly allowlisted `recipe.serve.security_opt` (`no-new-privileges:true`, `seccomp=unconfined`) in isolated worktree `feat/recipe-security-opt` (`74 passed, 29 subtests passed`); merge and PyPI release remain tracked follow-ups.
2. **Default `eval preflight` (`--reasoning-headroom-tokens 0`) clipped thinking output:**
   - **Symptom:** Default `256`-token smoke limit truncated mid-reasoning (`155` reasoning tokens, `finish='length'`).
   - **Disposition:** Re-ran `eval preflight --reasoning-headroom-tokens 1024`, passing `ALL PASS` (`smoke 0.8s`, `json stop`, `128K needle 0.3s`, `tools 20/20`).
3. **Strict `reasoning_effort` set (`HTTP 400` on `"medium"`/`"none"`):**
   - **Symptom:** Upstream Qwen4 rejects `"medium"` and `"none"` with HTTP `400` (`invalid_request_error`), accepting strictly `["off", "low", "high", "xhigh"]`.
   - **Disposition:** Converged router capabilities plus Pi (`thinkingLevelMap` mapping `"medium" -> "high"`), Hermes profiles, and OpenClaw on `Primary Node` and `Companion Node`.
4. **D1 `24 GiB` cgroup admission and stale `/tmp` tmpfs build caches:**
   - **Symptom:** `Wait for prefix cache pool` initially failed on `D1` (`16 GiB` cgroup limit and `11.1 GiB` leftover Rust build caches in `/tmp`).
   - **Disposition:** Removed build caches and sized `P0`/`D1` containers to `memory_limit_mib = 24576`, `host_memory_reserve_mib = 12288`.
5. **Initial vision probe malformed PNG (`HTTP 400`):**
   - **Symptom:** First hand-typed base64 PNG failed decode (`invalid PNG: Corrupt deflate stream. DistanceTooFarBack`).
   - **Disposition:** Re-probed with valid `16x16`, `64x64`, and `256x256` PNGs cleanly passing direct, routed `:8000`, and `P0->D1` multimodal 1P1D KV handoff (`cached_tokens = 102/102`).
6. **Selene binary-buddy allocator `NoWindows` on `>=524K` (`16G+6G`) and `912K` (`8G+14G`):**
   - **Symptom:** Both `--staging 6G` and `--staging 14G` (`8G+4G+2G` buddy split) capped single exports at `<= 8 GiB`, causing `>=524K` / `912K` chains to fail with `NoWindows`. Also recreating Selene without `--user 10001:10001` triggered `Permission denied (os error 13)` on `pool.sock`.
   - **Fix-forward:** Recreated `selene-1p1d-qwen4` with `--user 10001:10001 --memory 6G --staging 16G` (contiguous `16 GiB` staging block), eliminating `NoWindows` (`8 -> 0`) through `960K`.
7. **`--lossless-kv-compression gpu` (`GKV1`) unsupported on published core:**
   - **Symptom:** `Prepare model.` exited on both ranks with `GPU checkpoint compression requested, but this core was exported without embedded GPU codec kernels; use --lossless-kv-compression cpu or re-export the core`.
   - **Disposition:** Reverted cleanly and verified live stack post-revert.
8. **Split-rank `models recipes load` exit-1 on D1 monitoring registration:**
   - **Symptom:** `models recipes load` for `D1` (`:39362`) exited `1` on split-rank monitoring sync despite starting cleanly and passing `/health` (`200`).
   - **Disposition:** Tracked as an Anvil Serving tooling follow-up matching Inkling 2 Mini split-rank behavior.

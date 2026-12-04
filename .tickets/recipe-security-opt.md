# Allowlisted `recipe.serve.security_opt` for Engram `io_uring` workloads

Status: fixed in `feat/recipe-security-opt`; verified by `tests/test_serve_recipes.py`, `tests/test_recipe_memory.py`, and `tests/test_recipe_catalog.py`.

## Problem

Models using Flare's default disk-backed Engram embedding table storage (`--embedding-table-storage disk`, e.g. `Qwen4-35B-A3B`) initialize `io_uring` via `IoUring::new` in `helios/src/engram/reader.rs`. Under Docker's default seccomp profile, `io_uring_setup` fails with `EPERM` (`Error: Engram io_uring: Operation not permitted (os error 1)`), causing managed `anvil-serving models recipes load` containers to exit 1 during `Prepare embedding tables`.

`anvil_serving.serve_recipes` already supported `ipc`, `shm_size`, and `ulimits`, but had no `security_opt` field, forcing either raw `docker run` (disallowed for candidate operations) or switching every rank to RAM-resident tables (which duplicates the ~10.7 GiB table in host RAM across disaggregated 1P1D ranks).

## Change

- Added tightly allowlisted `recipe.serve.security_opt` validation in `anvil_serving/serve_recipes.py` (`validate_recipe`), permitting only unique entries from:
  - `no-new-privileges:true`
  - `no-new-privileges=true`
  - `seccomp=unconfined`
  - `seccomp:unconfined`
- Arbitrary host-path seccomp files, `label=disable`, `apparmor=...`, non-list values, non-strings, and duplicates fail closed with `RecipeError`.
- Emitted `--security-opt <opt>` before the container image in `docker_run_argv`.
- Added round-trip TOML, `docker_run_argv`, and rejection tests in `tests/test_serve_recipes.py`.

## Verification

```bash
PYTHONPATH=/data/workspaces/anvil-serving/.worktrees/recipe-security-opt \
  /data/workspaces/anvil-serving/.venv/bin/pytest -q \
  /data/workspaces/anvil-serving/.worktrees/recipe-security-opt/tests/test_serve_recipes.py \
  /data/workspaces/anvil-serving/.worktrees/recipe-security-opt/tests/test_recipe_memory.py \
  /data/workspaces/anvil-serving/.worktrees/recipe-security-opt/tests/test_recipe_catalog.py
```

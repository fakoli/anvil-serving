# Friction Log — 2026-12-05 DeepSeek V4.1 Flash 1017 FLARE TP2

## 1. FLARE `6de4d16` TP>1 PCIe performance preflight check
- **Symptom:** First candidate startup exited before loading weights with `Error: PCIe TP>1 performance checks failed (6 issues)` (`EnablePCIERelaxedOrderingMode=0`, `EnableResizableBar=0`, and four P2P `RegistryDwords` unset on the unmodified host driver/BIOS).
- **Disposition:** Preserved host driver/BIOS untouched per campaign scope and added FLARE's documented `--bypass-performance-check` flag to the pinned recipe (`configuration-reconstruction.json`). Subsequent boots succeeded in `27–43 s` across both Phase 1, Phase 2, and live promotion.

## 2. Selene `/dev/shm` retention across clean container stops
- **Symptom:** Stopping `selene-1p1d-qwen4` left its `22 GiB` `/dev/shm/selene/1p1d-qwen4-*` shared-memory arena allocated on `tmpfs` (intentional crash-recovery behavior in `selene-manager`).
- **Disposition:** Codified explicit cleanup of `/dev/shm/selene/1p1d-qwen4-*` after stopping `D1`, `P0`, and `selene-1p1d-qwen4` (never touching `/tmp` or other `/dev/shm` entries) and verified across two rollbacks that `docker start selene-1p1d-qwen4` recreates fresh arenas cleanly.

## 3. Tighter DeepSeek tokenizer on `eval preflight --checks long-tools`
- **Symptom:** The default `--long-tool-ctx 102400` run returned a valid `get_weather` tool call in `4.9 s`, but DeepSeek's tokenizer compressed the synthetic prompt to `96,302` tokens, below preflight's `>=100,000` measured-token assertion.
- **Disposition:** Retained the `96,302`-token receipt (`raw/preflight-longtools-vision.json`) and re-ran `long-tools` with `--long-tool-ctx 115000` (`raw/preflight-longtools-115k.json`), passing at `108,112` measured prompt tokens in `5.5 s`.

## 4. `4K C1` exact-word-count reasoning truncation under `max_tokens=4096`
- **Symptom:** In `eval benchmark capacity` (`response_words=80`, `max_tokens=4096`), `2/6` requests under default `high` reasoning and `1/6` under `low` reasoning spent all `4,096` completion tokens inside `<think>`, marking both `C1` runs `performance_eligible=false`.
- **Disposition:** Retained both raw artifacts (`cap4096-rw80-c1-4k.json`, `cap4096-low-rw80-c1-4k.json`) honestly without inflating aggregate throughput, configured production `max_output_tokens = 65,536` on `llm.primary`, and verified separate non-thinking (`reasoning_effort="none"`) `C=1` prose decode (`raw/c1-32g-decode.json`).

## 5. `reasoning_effort` contract delta vs Qwen4 and `harness sync clients`
- **Symptom:** DeepSeek rejects `"off"` with HTTP `400` (accepting `"none"`, `"minimal"`, `"low"`, `"medium"`, `"high"`, `"xhigh"`, `"max"`), whereas `anvil-serving` `client_catalog_sync.py` validates router `supportedReasoningEfforts` against `_PI_REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")` (rejecting `"none"`).
- **Disposition:** Hot-applied `route_revision = 4` declaring `supportedReasoningEfforts = ["minimal", "low", "medium", "high", "xhigh", "max"]` (so `harness sync clients` maps Pi's `"off"` to `null` and passes all 6 native levels 1:1 while direct API callers can still send `"none"`), and verified idempotent `changed = []` repeat sync.

## 6. `recipe-monitoring.json` missing generic `"flare"` engine contract
- **Symptom:** `anvil-serving models recipes load` started `dsv41-flash-1017-tp2-primary` cleanly but left `active-recipe.json` in `state = "pending"` because the local `recipe-monitoring.json` listed versioned keys (`flare-1p1d-qwen4`, etc.) without `"flare": "flare"`.
- **Disposition:** Backed up and added `"flare": "flare"` to `recipe-monitoring.json`, ran `anvil-serving models recipes monitor-sync --confirm`, and verified `active-recipe.json` transitioned to `state = "active"` (`metrics_contract = "flare"`).

## 7. `prefill_offload` is restart-only in live route updates
- **Symptom:** Removing `[router.tiers.prefill_offload]` during `router routes preview` returned `route_field_restart_required`.
- **Disposition:** Retained the boot-bound `prefill_offload` block (`on_error = "decode_local"`) to keep zero-restart cutover (`RestartCount = 0`), verified `>8 KB` routed requests fall through cleanly on loopback `ECONNREFUSED` directly to `:39362` (`0.44 s`), and logged stripping it on the next planned router restart.

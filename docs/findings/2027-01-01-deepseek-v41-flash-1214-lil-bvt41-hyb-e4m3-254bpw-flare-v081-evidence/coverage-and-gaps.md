# Coverage and gaps

- **Covered:** Flag isolation (`0/20` → `7/7` clean `20/20` runs = `140/140`), `lil-bench standard/1` (`11/11`), `C=32` (`0K/64K/128K`), `shared 32K C12` cold/warm (`observe`), `128K` needle (`0.1s` warm), `112,802`-tok long-tools (`4.4s`), streaming/tool-result/Responses API, vision/OCR (`2.0s`/`0.3s`), `thinking_token_budget=4096`, `4`-task coding/agentic eval, routed `llm.primary`/`vision.general`/`404`/Hindsight.
- **Gaps:**
  - Single `standard/1` run per arm; no multi-run confidence intervals.
  - `p2pmark` skipped by `lil-bench` (`64 MiB` free VRAM < `864 MiB` required after server start).
  - `multiturn_agentic_tools` fixture answered only 1 of 2 parallel tool calls on turn 1 (`3/4` strict harness score, zero corruption).
  - Live router `route_revision=2` metadata refresh (`kv_cache_capacity_tokens -> 8432128`) deferred to avoid overwriting concurrent secondary-tier edits.

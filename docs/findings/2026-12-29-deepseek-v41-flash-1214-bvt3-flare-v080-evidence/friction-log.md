# Friction log

- Retired the out-of-tree `cache_gpu_n`/`cache_host_n` timing patch upon moving to stock HyperFlare `v0.8.0` (zero production consumers).
- Switched live `--prefix-cache-memory` from `16G` to `0` after promotion to eliminate upstream `#1594` `deferred_stores` risk under heavy multi-agent load until `v0.8.1`.
- Redactions applied to `raw/lil-v080-bvt3-standard.json`: publisher key fingerprint replaced with `<redacted-publisher-key>`, physical GPU UUIDs replaced with `<redacted-gpu-0>` / `<redacted-gpu-1>`, `server.container.user` removed, and host/local paths normalized.

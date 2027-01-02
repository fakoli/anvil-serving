# Friction log

- Initial `flare inspect` invocation passed runtime-only flags (`--dangerously-accept-publisher`, `--dangerously-approve-key`) not accepted by `flare inspect`; reran with `--publisher-keys /models/publisher.json` and passed (`signatures_verified: true`).
- Initial `router drain` command included `--confirm`; reran without `--confirm` and drained cleanly (`active_requests: 0`).
- Redactions applied to `raw/lil-bvt41-254bpw-7101e159-standard.json`: publisher key fingerprint replaced with `<redacted-publisher-key>`, physical GPU UUIDs replaced with `<redacted-gpu-0>` / `<redacted-gpu-1>`, `server.container.user` removed, and host/local paths normalized.

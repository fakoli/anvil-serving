# Context lab

The lab and comparison commands require a POSIX host with protected file access (Linux or macOS). The context lab is an experimental local foreground gateway for comparing context strategies alongside the existing router. Give it a protected JSON configuration file:

```sh
anvil-serving router context-lab --config /path/to/lab.json
anvil-serving router context-lab --config /path/to/lab.json --confirm
```

The first command previews the configuration; the second runs the gateway in the foreground. Stop it with Ctrl-C. Use the lab's configured bearer access token for requests. Keep the configuration and token in protected local storage.

The gateway exposes `GET /healthz`, ordinary `POST /v1/chat/completions`, and `POST /v1/context/chat/completions`. The context endpoint accepts a collection, revision, strategy (`v1`, `v3` or `v4`), and chat request. For example, using a synthetic collection and model alias:

```json
{
  "collection": "example",
  "revision": "0123456789abcdef0123456789abcdef01234567",
  "strategy": "v1",
  "chat": {
    "model": "example-alias",
    "messages": [{"role": "user", "content": "Summarize the relevant notes."}],
    "max_tokens": 128,
    "temperature": 0
  }
}
```

The experiment accepts plain text messages only, uses the pinned alias and requires temperature zero. Streaming and tools are unsupported. Do not supply paid provider credentials.

The protected JSON configuration contains:

- `listen_port`, `router_port`, `counter_port`: local listener, router, and token counter ports.
- `alias`, `served_model`, `model_revision`, `route_revision`: the pinned route and model identity. `route_revision` is a string.
- `limit`: the integer context limit.
- `access_file`: path to a private file containing the single lab bearer token. Removing this file disarms the listener.
- `router_env_file`: path to a protected file containing `ANVIL_ROUTER_TOKEN`.
- `expires`: expiration as Unix seconds, no more than 24 hours ahead.
- `collections`: an object mapping each collection slug to its declaration. Each declaration contains `root` (absolute Git worktree path), `revision` (full pinned commit SHA), `epoch` (positive integer), `reviewed` (object mapping paths to SHA-256 content hashes), and `manifest` (the exact SHA-256 of the preview Snapshot with destination `context-lab`).

For example, a synthetic full revision has the form `0123456789abcdef0123456789abcdef01234567`. Replace all example identities and hashes with values from the actual reviewed snapshot. Requests must use the configured alias and `max_tokens` from 1 to 32768.

Use synthetic collections only. A single lab credential can access every collection in that configuration. The route pin combines the current complete route revision number and effective route SHA-256 separated by a colon. The gateway verifies the counter's reported served name and context size. The operator separately attests the managed model revision. A route check and subsequent chat admission are separate operations. An intervening route publication or configured unavailable redirect cannot be ruled out by the gateway alone. Do not use this listener for confidential material or as a shared authorization boundary.

The lab records all approved epochs together once every index is built, the upstream checks pass and the listener binds. A failure before this point leaves the previous approvals intact. After activation, prepare a higher epoch and matching manifest for each collection before restarting. Keep a separate protected directory for each experiment. The ordinary path still uses the existing router's authentication, readiness and admission controls. No automatic retrieval is performed on ordinary chat. An error from an explicit context request does not cause a second request.

## Compare context strategies

With the lab already running, preview a comparison and then explicitly run it:

```sh
anvil-serving router context-compare --config /path/to/lab.json --collection example --question 'What do the notes say?'
anvil-serving router context-compare --config /path/to/lab.json --collection example --question 'What do the notes say?' --confirm
```

The confirmed command sends the same text question to the configured router, then to the lab's `v1` and `v3` strategies. It shows bounded visible answers, token usage, and elapsed time. Quality is not graded. The preview sends no requests. Credentials remain in the protected files named by the lab configuration.

Pass `--candidate v4` to compare the incumbent and v1 with section-aware retrieval.
V4 shares the v3 field index. It prefers distinct sources, includes short files
whole and looks for complete INI, TOML, top-level YAML and Markdown sections
that fit the excerpt limit. Larger blocks use a line window. It gives example
and historical paths less weight unless requested, and can spend up to two
of six slots following explicit file references within the grant. This is
lexical evidence selection. Source labels cannot establish deployment status.

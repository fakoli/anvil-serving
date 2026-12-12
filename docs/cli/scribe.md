# Scribe

[CLI overview](../CLI.md) · [Product families](../PRODUCT-FAMILIES.md#anvil-scribe) · [ADR-0048](../adr/0048-anvil-scribe-record-first-dictation.md)

Anvil Scribe is record-first dictation serving both the MemoMind glasses/phone
plugin and the standalone cross-platform Anvil Scribe desktop app (Rust + GPUI).
A client records Ogg Opus or native 16 kHz mono PCM16 WAV audio, or posts typed text; Scribe saves the raw
transcript, then rewrites it only when the caller asks, with a saved profile on
an allowlisted target. Raw text and every rewrite stay in a private history.
Scribe consumes Anvil Voice speech-to-text and the Capability Gateway's chat
aliases through one route-bound device key; it never calls a model serve
directly.

## Command map

| Command | Purpose |
| --- | --- |
| `scribe validate` | Check `scribe.toml` and its key and login references offline; prints presence only. |
| `scribe run` | Run the loopback Scribe service in the foreground. |

Both read `$ANVIL_SERVING_HOME/scribe.toml` unless `--config PATH` is given;
the reference file is `examples/primary-node/scribe.toml`.

## Client API

| Request | Result |
| --- | --- |
| `POST /v1/memos` (multipart `audio`, `durationMs`, optional `origin`, `droppedFrames`) | Stores `<id>.ogg` or `<id>.wav` and `<id>.json` (`origin` defaults to `glasses` → `trainingPolicy: "excluded_device_terms"`); returns `{id, origin, trainingPolicy, createdAt, durationMs, rawTranscript, transcript, transcriptRevision, outputs: []}`. |
| `POST /v1/memos` (`application/json` `{transcript, origin?}`) | Creates a text-only memo (`origin`: `desktop_typed` default, or `web`; `durationMs: 0`, no audio file) and returns `201` with the full memo record. |
| `POST /v1/memos/preview` (multipart disjoint `audio`, `profile`, optional `target`, `steering`, `priorDraft`, required positive `clientRevision`) | With `profile`, returns ephemeral `{transcript, draft, model, profile, target, elapsedMs, clientRevision}`. `priorDraft` is capped at 4,096 UTF-8 bytes. The client renders only the latest echoed revision. Without `profile`, returns the legacy `{transcript}`. Preview stores nothing. |
| `POST /v1/memos/{id}/live-draft` (`{profile, target, steering?, draft, expectedRevision, clientRevision}` and one `Idempotency-Key`) | Persists a final client-submitted live draft after the raw memo upload. `profile`, `steering`, `target`, and `draft` are client-submitted context: `target` must be the concrete configured target returned by preview, while a custom profile's saved label is its submitted ID rather than mutable profile metadata. The output is explicitly marked `mode` and `source: "client_submitted_live_draft"`, never represented as a model recomputation of the final transcript. Revision or idempotency conflicts return `409`. |
| `PATCH /v1/memos/{id}/transcript` (`{transcript, expectedRevision}`) | Optimistically updates working `transcript` and increments `transcriptRevision` while preserving `rawTranscript`, `origin`, and `trainingPolicy` (`409` on revision mismatch, `403` on provenance mutation). |
| `POST /v1/memos/{id}/process` (`{profile, target?, steering?, expectedRevision?}`, optional `Idempotency-Key` header) | Rewrites the current working transcript (built-in, custom, or `"freeform"` with non-empty `steering`) and appends `{id, profile, profileLabel, steering, target, mode, model, transcriptRevision, text, createdAt, ms, idempotencyKey?}` to `outputs`; identical `Idempotency-Key` retries return the committed output (`200`) without re-calling the gateway, conflicting bodies return `409`, and 502/504 append nothing. |
| `GET /v1/memos/{id}/jobs/{idempotencyKey}` | Metadata-only idempotency receipt (`pending \| succeeded \| failed \| not_found`, plus `outputId` or `errorStatus`) for unknown-outcome reconciliation. |
| `GET /v1/memos?limit=&before=` | History, newest first, with a `next` cursor. |
| `GET` / `DELETE /v1/memos/{id}` | One memo with all outputs; delete removes its audio, transcript, job receipts and outputs. |
| `DELETE /v1/memos/{id}/outputs/{outputId}` | Removes a single output from `outputs` without deleting the memo, its audio, or its `rawTranscript`/`transcript`, cleaning up any matching job receipt; returns `200` with the updated memo record (`404` if memo or output not found). |
| `GET /v1/memos/profiles` | Built-in (read-only prompt/label/description, with optional preferred `target`) and custom profiles, prompts included. |
| `POST` / `PUT` / `DELETE /v1/memos/profiles[/{id}]` | Create, edit or delete custom profiles; built-ins answer 403. |
| `PATCH /v1/memos/profiles/{id}/target` (`{target: "<id>" \| null}`) | Sets or clears the preferred default target on a built-in or custom profile (stored under `builtinTargets` in `profiles.json` for built-ins while keeping built-in label, description, and prompt read-only). |
| `GET /v1/memos/targets` | Rewrite targets: `id`, `label`, `detail`, `default`; never the alias. |
| `OPTIONS` on any `/v1/memos` path | CORS preflight (`GET, POST, PUT, PATCH, DELETE`; `Content-Type, Idempotency-Key`) for an allowlisted `Origin`. |
| `GET /healthz` | Token-free liveness. |

Ogg recordings are decoded with ffmpeg. Native WAV must already be 16 kHz mono PCM16 and is canonically validated before transcription. Each recording is transcribed in
segments through the gateway's `POST /v1/audio/transcriptions`, so the gateway
applies its admission, accounting and decision log. A failed transcription
keeps the audio and leaves a visible record whose transcript is `null`.
Every memo carries provenance (`origin` in `glasses`, `desktop_mic`,
`desktop_import`, `desktop_typed`, `web`) and an immutable server-assigned
`trainingPolicy`: `glasses` (and any legacy record lacking `origin`) fails
closed to `excluded_device_terms`, while desktop and web origins receive
`non_training_default`. The API returns `403` on any attempt to mutate
`origin`, `trainingPolicy`, or `rawTranscript` on an existing memo, or to
supply `trainingPolicy` on memo creation.

The listener admits at most 16 connections and 4 buffered uploads at once,
drops idle sockets after 30 seconds, and refuses a body that takes longer than
60 seconds to arrive. Two more limits bound decoding. `max_recording_seconds` (900 by default) refuses
longer recordings while decoding, and `max_concurrent_transcriptions` (2 by
default) caps decodes in flight. A preview that finds no free slot gets 503 at
once and retries on its next tick. A final upload waits up to 30 seconds, then
keeps the audio and answers 503 with the memo id.

Rewriting is a separate, optional step: the client picks a **profile** (a saved
prompt, or `"freeform"` with required `steering`), optional per-rewrite
`steering` (up to 2,048 UTF-8 bytes appended after profile instructions without
overriding meaning-preservation rules), an optional `expectedRevision` guard,
and a **target** (an allowlisted gateway chat alias from
`[scribe.targets.<id>]`), and the service sends the current working transcript
to `POST /v1/chat/completions` with the same device key. Target selection
resolves in exact precedence: an explicit `target` in the request body, then
the profile's configured `target` (when still declared in
`[scribe.targets.*]`), then the server's default target. Each result is appended
to the memo's `outputs` with `mode` (`"base"`) and `transcriptRevision`, so one
memo can carry several rewrites beside its immutable `rawTranscript` and edited
working `transcript`, and individual outputs can be removed with
`DELETE /v1/memos/{id}/outputs/{outputId}` without touching the memo or its
audio. When an `Idempotency-Key` header (up to 128 characters,
`[A-Za-z0-9._:-]`) is sent, Scribe keeps a metadata-only per-memo receipt ledger
(`<id>.jobs.json`, owner-only `0600`) mapping the key to the request's SHA-256
fingerprint and status (`pending`, `succeeded`, or `failed`), so retries return
the committed output without re-calling the gateway and callers can reconcile
unknown outcomes through `GET /v1/memos/{id}/jobs/{idempotencyKey}`. A rewrite
that fails returns 502, one that exceeds `conversion_timeout_seconds` (45 by
default) returns 504, and neither appends anything. Eight built-in profiles
(email, technical-doc, note, message, minutes, tasks, clarify, summary) have
read-only labels, descriptions, and prompts, while their preferred default
target overrides (`builtinTargets`) and custom profiles live in `profiles.json`
inside `data_dir`, so every device sees the same set. A formatted live preview uses the same selected profile and optional steering with only the compact prior draft plus the newly transcribed disjoint segment. A failed, timed-out, empty, or length-truncated completion leaves the prior draft unchanged at the client. Preview requests never persist a rewrite.

## Access

The device key is the protected file written by `router keys create --out`
(`router_key_file`; a relative path sits beside `scribe.toml`), or an
environment reference (`router_key_env`). The login allowlist is an environment
reference resolved like every other one: the shell first, then
`$ANVIL_SERVING_HOME/.env`, then `~/.env`. The service refuses to start when
either is empty or when `listen_host` is not loopback. The store directory is
made private (0700) and must be owned by the service user, and every file in it
is written owner-only (0600). Only requests whose
`Tailscale-User-Login` header names an allowlisted login are accepted, so
publish the listener through `tailscale serve` and nothing else.

Issue a key bound to the STT route, the transcription path, and the chat path
plus every target alias:

```bash
anvil-serving router keys create --name scribe --model STT_ROUTE_ID --model llm.voice --model llm.primary --path /v1/audio/transcriptions --path /v1/chat/completions --rpm 120 --out ~/.anvil-serving/scribe.key
```

Then add the allowed logins to `~/.anvil-serving/.env`
(`ANVIL_SCRIBE_LOGINS=you@example.test`; `init` scaffolds the empty entry in
`.env.example`).

## Deploy

Build the `scribe` image target, which adds ffmpeg to the shared runtime, then
manage the container through the generic serve lifecycle:

```bash
docker build --target scribe -t anvil-serving-scribe:3.4.0 .
anvil-serving scribe validate
anvil-serving serves up scribe --manifest serves.scribe.toml --dry-run
anvil-serving serves up scribe --manifest serves.scribe.toml --confirm
```

## Privacy

The store carries an `EVALUATION-EXCLUDED.txt` marker. Recordings, transcripts,
outputs and saved prompts are user content, never evidence: `voice corpus
validate` refuses any case audio under a marked directory. Logs record method,
path, status, byte counts, latency and allow decisions, never audio,
transcripts, steering, prompts, outputs or identity values.

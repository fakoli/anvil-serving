# AGENTS.md — anvil-serving

> See `CLAUDE.md` for the full product context, architecture diagram, gotchas, and design
> decisions. This file covers the agent-specific bits: how an agent should orient to this
> repo and what the working conventions are.

## What you're working in

Anvil Serving is one umbrella product for Model Serving, Capability Gateway,
Evaluation & Evidence, Anvil Forge, Anvil Voice, Anvil Media, Anvil Scribe, Anvil Agent,
Anvil Memory, Anvil Connect, and Control Plane & Fleet.
The capability meta-router is the thin gateway in `anvil_serving/router/`; it
is one product family, not the whole product.
(`eval usage`, `models sync`, `serves render`, `eval preflight`, `eval benchmark run`,
`serves multiplex`, plus `init`, `doctor`, and `host gpus`). The router is shipped: token-authed
containerized service, cross-dialect tool translation, true upstream SSE streaming,
readiness, admission, and metadata-only decisions. All routing surfaces are
serving-engine agnostic: routes select declared capabilities, models, endpoints,
and dialects, never a runtime brand or weight format. The canonical product
description is `README.md`; do not contradict it.

## Read before you write

1. **`README.md`** — source of truth for current product framing.
2. **`CLAUDE.md`** — architecture module map, gotchas, design decisions.
3. **The file(s) you're about to change** — read them fully before editing. The
   gateway is direct-only: extend its explicit route, protocol, readiness, or
   admission seams; do not reintroduce inferred routing or any fallback beyond
   the one operator-declared unavailable redirect in `CLAUDE.md`.

## Public product and private operator-state policy

When a user designates a model selection private, keep its identity, variant,
asset fingerprints and censorship status out of public reports, examples,
history, pull requests and build artifacts. Keep deployment-specific workflow
registries and qualification records in private operator storage; publish only
model-neutral contracts or independently authorized public research.

Treat **every tracked file as public**, including `AGENTS.md`, `CLAUDE.md`,
examples, tests, tickets, and raw evidence under `docs/findings/`.

- The generic tailnet placeholder address is `100.64.0.10`; the reserved
  `100.64.0.0/24` range may be used for distinct synthetic test fixtures. Never
  commit a real tailnet/private address, MagicDNS name, personal home path, or
  other network identity of an operator machine. If evidence contains one,
  sanitize it before committing and record the redaction in the finding.
- Real topology values, active/promoted assignments, GPU UUIDs, local paths,
  and unsanitized working evidence belong in the private operator repository or
  the operator home selected by `ANVIL_SERVING_HOME`. Credentials remain
  environment- or file-backed secrets and are never committed, even privately.
- Files under `examples/` and the packaged scaffold are public templates. They
  must remain generic and byte-synchronized; `anvil-serving init` may detect
  real values only while writing to the private operator home.
- Person and machine identifiers are scrubbed from every public record,
  retroactively across history (2026-09-12 directive): real operator names,
  account emails, identity-provider subjects, home paths, tailnet names, and
  host names are replaced with synthetic names (`Primary Node`,
  `Companion Node`, `example.ts.net`, `example.test`), and values an
  installer must supply are declared as environment references. Display
  labels never carry real names; secrets never enter the repo at all
  (enforced by the pre-submit secret gate).

## Code conventions

- **Stdlib-only** in `anvil_serving/` — no new Python runtime dependencies
  without explicit sign-off. The packaged Mini-side MCP bridge is the approved
  exception: `mcp_bridge/` pins and bundles the official TypeScript MCP SDK,
  and remote MCP proxy mode requires Node.js 20+. Keep that dependency out of
  the router and Dark controller runtime.
- **`127.0.0.1`, never `localhost`** in any URL (config, test fixture, example, docstring).
- **Loopback is host-relative, and Mini is model-free by default.** In the
  reference OpenClaw voice topology, Companion Node's 16 GB RAM is reserved for
  OpenClaw Gateway, Anvil Voice Realtime/proxy, Claude Code, and Codex. Do not
  run STT, TTS, or LLM model serves on Mini for reference testing. Primary Node
  owns the router, candidate LLM serves, and
  STT/TTS model endpoints or bridge ports. `mini-dark-audio-proxy` means
  Mini-local proxy ports `127.0.0.1:30110` and `127.0.0.1:30111` forwarding to
  Dark, not local models and not the operator machine. `mini-audio` is an
  explicit optional same-host/local-audio mode only; it is not the normal
  OpenClaw Talk or benchmark topology.
- **Operational utilities live in anvil-serving.** If a utility manages lifecycle,
  ports, host operations, harness config, voice/audio routing, router/serve state,
  or any repeatable operator action, integrate it as an `anvil-serving` CLI verb
  and, where appropriate, an MCP/controller tool. Do not create random one-off
  scripts as the operational path.
- **Discover the command surface before improvising shell.** `anvil-serving
  --help` lists verbs; `anvil-serving --command-manifest` prints the
  machine-readable registry (per-command mutation class, confirmation gates,
  docs anchors). Verify exact gates in the command's focused `--help` —
  registry confirmation metadata may lag flag-gated mutations. Use managed
  verbs for service lifecycle; never improvise
  `kill`/`pkill`/`nohup`/`systemctl` for managed services.
- **Make user workflows short commands.** If routine execution needs more than
  a couple of lines, implement a supported command instead of handing the user
  a script or heredoc. Put repeated options and non-secret settings in a
  conventional config file that the command loads automatically. Keep secrets
  in protected storage with references in configuration. Installation owns
  initial setup; documentation leads with the tested command, without a long
  environment-variable preamble. Treat violations as product usability gaps.
- **Keep routing serving-engine agnostic.** Chat aliases, purpose-model names,
  and audio routes resolve through declared endpoint, dialect, capability,
  readiness, and admission contracts. Do not branch route selection on
  `engine`, runtime image, quantization, launch mechanism, or vendor-specific
  behavior. llama.cpp, NInfer, SGLang, vLLM, TensorRT-LLM, or another engine may
  back a route when its adapter satisfies the declared contract. This includes
  running Unsloth or an Unsloth-provided serving stack: whether Unsloth supplies
  quantized artifacts, launch tooling, or the upstream server, routing still
  sees only the declared endpoint contract. Keep
  engine-specific flags, lifecycle, health/metrics parsing, and tuning in serve
  manifests, recipes, or bounded adapters; metadata may inform observability
  but never hidden selection, fallback, or substitution.
- **Operate model candidates through recipes and Anvil Serving, not raw Docker or raw `hf download`.**
  Record every reproducible candidate in a serve-recipe registry; download and
  verify artifacts with `anvil-serving models recipes prepare` (or
  `anvil-serving models pull`), never raw `hf download` or `huggingface-cli`.
  Start candidates with `models recipes load`, then use `models recipes status`,
  `models recipes logs`, and `models recipes unload` for their lifecycle. Use
  `serves` verbs for manifest-owned deployments. Raw Docker is limited to the
  narrowest read-only diagnosis when the product surface itself is broken; treat
  any missing download or lifecycle support as an immediate product gap, create
  or update a `.tickets/` record, fix the Anvil surface, and return to the
  managed command before continuing.
- **Prune infeasible recipes before expensive qualification.** Use
  `skills/anvil-serving-recipe-feasibility/SKILL.md` when model, draft, KV,
  context, concurrency, VRAM/RAM, quality-loss, or speed constraints can rule
  out candidates. Keep every load-bearing value as a sourced exact value,
  interval, or explicit unknown. Only optimistic-bound physical failures are
  unconditional mathematical rejections; label safe-envelope failures as
  policy-infeasible and paper-feasible candidates as benchmark survivors.
- **Benchmark research must be date-aware.** When choosing or comparing Fast/Heavy
  model candidates, prefer current official sources and recent hardware-matched
  community data. Record the source URL, published/observed date, age class, evidence
  type, hardware/engine relevance, and decision impact. Treat old Reddit/forum posts
  as historical recipe leads only unless local benchmarks or current official sources
  corroborate them.
- **Publish user-relevant benchmark outcomes.** In the same change that records a model
  benchmark, add a dated narrative and raw artifact links under `docs/findings/`, update its
  index, and update `docs/BENCHMARKS.md` when the current recommendation, reference
  deployment, or comparison table changes. State the model/served name, host and topology,
  hardware, engine/quant/context/concurrency, gate status, metrics, failures, and caveats.
  Link evidence rather than copying raw JSON; label external priors and incomplete or failed
  runs accurately. Publishing evidence never bypasses the human gate for promotion.
- **Apply the benchmark publication matrix.** Follow
  `skills/anvil-serving-benchmark-docs/SKILL.md`: update the dated finding and
  index, run catalog, model dossier, and measured hardware page. Update the
  chronological archive only when guidance/comparisons change and methodology
  only when its contract changes. Separate measured hardware from
  protected/co-resident or topology-only mentions.
  During active scouts, retain public-safe identity, configuration, raw run
  evidence, failures, and restoration
  evidence while deferring narrative and matrix updates until campaign closure.
  At closure, publish the complete matrix and use one authoritative summary or
  existing benchmark report for repeated metrics; mark configured values apart
  from measured results.
- **Kernel tunes are explicit, pinned artifacts.** Use
  `skills/anvil-serving-kernel-tuning/SKILL.md` for missing MoE/GEMM config
  warnings, kernel bottlenecks, and retuning after runtime or GPU changes.
  Store tunes under
  `configs/kernel-tunes/<engine>/<engine-revision>/<gpu-slug>/` with a
  `kernel-tune-manifest/v1`; use a short Windows-portable repository filename,
  record the exact engine-required filename in the manifest, and keep raw
  default/tuned evidence under the dated finding. A stored tune is inert until
  an exact managed recipe supplies it under that engine-required filename
  through a read-only mount preparation step or pinned derived image layer,
  selects it through the engine-supported control, and startup logs prove it
  loaded. Never reuse a tune across a different GPU product,
  engine/Triton/CUDA build, dtype, TP size, or model geometry without
  requalification. A missing-config warning is a tuning candidate, not proof
  that tuning will improve end-to-end performance.
- **Coordinated releases require deployment readiness.** Use
  `skills/anvil-serving-release-readiness/SKILL.md` when work includes a merge,
  package release, controller/router rebuild, or live Mini-to-Dark deployment.
  Prove manifest-derived file mounts, exact endpoint version parity, rollback,
  and real Pi/OpenClaw client smokes; do not close while an in-scope outage
  remains.
- **Return dicts, not print-side-effects** in library code. CLI wrappers print; modules return.
- **Keep changes economical.** Start from one observable outcome; search callers and shared seams,
  make the smallest stdlib-first implementation, and delay abstractions until repeated real use.
  Measure CPU, RAM, I/O, subprocess, and elapsed-time cost before optimizing; bound each resource
  while preserving security, data-loss, ownership, recovery, and protocol guards. Follow the
  representative-test and 120-second offline-suite policy in [CONTRIBUTING.md](CONTRIBUTING.md#tests).
- **Never self-verify.** Don't write a check that uses the same model to validate its own
  output. Preflight and benchmark gates must be independent.
- **Credentials through secret references.** Use declared environment references
  or protected, untracked secret files. Never put a literal key in a settings
  file, a tracked test fixture, a decision record, or a log line.
- New Claude calls MUST use the **Claude Agent SDK** (not the raw `anthropic` SDK or a
  direct `api.anthropic.com` call). An explicitly configured local model route may use the
  harness's supported registered model client and credential resolver; it must preserve the
  selected alias with no substitution, fallback, promotion, provider, or configuration change.

## Verification workflow

```bash
pip install -e ".[dev]"
python scripts/run_tests.py --shards auto -x -q  # full suite, one balanced shard per CPU (up to 8)
anvil-serving eval preflight --base-url http://127.0.0.1:30000/v1 --model <name> --confirm  # live gate
```

The wrapper prevents concurrent Windows worktrees from sharing pytest's
`pytest-current` cleanup link. CI may continue to invoke pytest directly in an
isolated runner.

For router changes, the unit tests in `tests/router/` are the primary gate. Integration
tests against a live local tier require `preflight`.

## Failure investigation

- Treat a failed health check, router response, or benchmark request as a
  symptom, not a root cause. Inspect the authoritative logs for the component
  that actually failed before changing models, images, routes, or recipes.
- For managed containers, use the product's bounded lifecycle/status/log verbs
  first. Capture the earliest actionable startup or request error from the
  owning container, plus relevant exit state and health detail. If the product
  cannot retrieve those logs, use the narrowest read-only Docker inspection
  needed and record that missing product capability as a tooling gap.
- Follow failures down the stack: caller response, router decision/upstream
  error, serving-container logs, then engine/runtime/model-download details.
  Do not stop at a higher-level 4xx/5xx when lower-level evidence is available.
- Distinguish authentication, authorization/license, missing dependency,
  incompatible engine/model, resource exhaustion, and application-quality
  failures. Preserve the exact error and attempted identity in the dated
  finding or ticket so later benchmarks can compare causes rather than just
  pass/fail outcomes.
- When the fix is in scope, make it durable in the managed image, manifest,
  recipe, CLI, or controller surface, then rerun the failing probe and the
  relevant regression gate. Do not silently work around the defect with an
  unrecorded one-off command.

## Agent model strategy

This section describes the maintainers' development workflow, not a product requirement for users.

Use model depth at decision boundaries, then reduce it for bounded execution:

- Use **GPT-6 Astra with high reasoning** as the lead development agent for
  behavior-first PRDs, architecture, difficult debugging, and cross-cutting changes.
- Use **GPT-5.6 Terra with medium reasoning** for focused implementation with
  explicit acceptance criteria. Raise Terra to high for parser, router, migration,
  or edge-case-heavy work; use low or medium for mechanical changes and inventory.
- Review Terra work with Astra in a separate review session. Review Astra work
  with **GPT-5.6 Sol with high reasoning** or a human. A reviewer must also be
  independent from the model being evaluated and the author of its evidence.
- The trusted project defaults live in `.codex/config.toml`; named Codex roles
  live in `.codex/agents/*.toml`. Explicit task-level model selections take
  precedence. Keep Claude Code's provider configuration separate.
- Complete authorized work within the assigned scope. Reuse established user
  authorization; ask only when a missing decision materially changes the result
  or the requested action needs additional authorization. Preserve operational
  preview, confirmation, and human promotion gates.
- Delegate only concrete independent tasks when requested or when applicable
  instructions call for delegation. Keep concurrency bounded and do not create
  competing writers. Prefer PR-sized tasks and the lowest reasoning effort that
  passes independent verification; reserve higher efforts for demonstrated need.
- Report outcomes, relevant evidence, and remaining limitations in concise prose.
  Run the checks required by the affected surfaces once; broaden or repeat them
  only after changes, failures, or unresolved concerns justify it. Never use the
  model's own assessment as the acceptance gate.

See `docs/OPERATOR-SKILLS-AND-SUBAGENTS.md` for role discovery, overrides,
validation, and rollback.

## Working with the router

Chat aliases in `[router.model_routes]` map to exactly one local tier. Unknown aliases
are 404s; unavailable selected tiers are errors. Keep auth, dialect translation, streaming,
readiness, admission, and `DecisionLog` intact. Route resolution must remain independent of
the selected tier's serving engine and quantization; those are deployment and evidence
attributes, not routing inputs. The OpenClaw adapter contract is documented in
`docs/OPENCLAW-INTEGRATION-SPEC.md`.

## What NOT to do

- Don't add an `anthropic` SDK import or a direct `api.anthropic.com` call. Flag it instead.
- Don't bind to `localhost` — use `127.0.0.1`.
- Don't add FastAPI, uvicorn, or any async framework to the router or substrate.
- Don't auto-promote a model config without a human gate and recorded preflight/benchmark evidence.
- Don't make ad hoc lifecycle or operations scripts the way to run the product.
  Scripts may be demos, fixtures, or validation harnesses, but durable operations
  belong behind the `anvil-serving` utility surface.

## Review for owner-authorized delivery

When the owner authorizes a change for publication in this repository, independent
Anvil Review can approve the outgoing patch and serve as the code review for
merge. Stage the exact PR text and attachments, check them against the public
boundary, and validate the case with `anvil-review validate`. Verify the case's
repository, full head SHA and latest completed verdict of `Approve`. Record
the case ID and reviewed SHA. A change to the head requires fresh review.
Required CI, repository protections and any specifically requested human review
still apply. Publication and model promotion each require their own authority.

## Upstream contributions

Read and pin the target project's contributor/agent/PR and coordination rules.
Check active upstream work, authorship, notices and semantic dependencies before
porting local patches. Keep one focused behavior per contribution; preserve
others' authorship and distinguish prerequisites from mere file overlap.

Before publishing, stage the exact message/title/body, diff or commit range,
base/head, stack, attribution, attachments and validation/coverage gaps for user
review. Keep private deployment material and unrelated patches out. Obtain review
of that concrete payload before external comments, issues, PRs, remote pushes,
uploads or coordination commands that publish claims/presence, unless the exact
scope is already approved. A request to investigate or stage is not approval to
publish. Project instructions carry this policy across Codex accounts; shared
memory is supplemental and must use an existing authorized connection.

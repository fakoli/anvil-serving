# CLI Reference

`anvil-serving` is the operator interface for all product families. This
landing page maps user goals to focused references; the executable source of
truth is `anvil-serving product`, and the exhaustive command surface comes
from the validated manifest.

The cross-family grammar, safety, output, and portability rules are recorded in
[ADR-0021](adr/0021-cli-interaction-contract.md). The modular registry and its
compact manifest contract are recorded in
[ADR-0029](adr/0029-modular-command-registry.md).

## Command areas

Product discovery is the CLI's cross-family entry point; the remaining rows
map to the product families.

| Area | Top-level verbs | Reference |
| --- | --- | --- |
| Product discovery | `product` | [Product discovery](cli/product.md) |
| Model Serving | `init`, `models`, `serves` | [Models & recipes](cli/models.md) · [Model serves](cli/serves.md) |
| Capability Gateway | `router` | [Router](cli/router.md) |
| Evaluation & Evidence | `eval` | [Evaluation & benchmarks](cli/eval.md) |
| Anvil Forge | `datasets`, `forge` | [Datasets](cli/datasets.md) · [Forge](cli/forge.md) |
| Anvil Voice | `voice` | [Voice](cli/voice.md) |
| Anvil Media | `media` | [Media](cli/media.md) |
| Anvil Scribe | `scribe` | [Scribe](cli/scribe.md) |
| Anvil Agent | `agent` | [Agent](cli/agent.md) |
| Anvil Memory | `memory` | [Bank health and scoped access](HINDSIGHT.md#owner-commands) |
| Anvil Connect | `connect` | [Anvil Connect](cli/connect.md) |
| Control Plane & Fleet | `fleet`, `harness`, `mcp`, `controller`, `host`, `doctor`, `upgrade`, `topology`, `collectors`, `dashboard`, `edge`, `workbench` | [Control Plane & Fleet](cli/control-plane.md) · [Fleet](cli/fleet.md) · [Host & setup](cli/host.md) |

The canonical promises, boundaries, and cross-family handoffs are in
[Product families and user journeys](PRODUCT-FAMILIES.md).

If you are looking for serve recipes, start with
[Models & recipes: Recipes](cli/models.md#recipes). It covers listing, inspecting,
creating, updating, deleting, and loading recipes.

## Invocation and help

Run the installed entry point or the equivalent module form:

```bash
anvil-serving --help
anvil-serving product families
python -m anvil_serving.cli --help
```

Help is contextual. Add `--help` after any command path to see only its children,
options, safety requirements, and documentation link:

```bash
anvil-serving models --help
anvil-serving models recipes --help
anvil-serving models recipes load --help
```

Each leaf's real parser is authoritative for operands, choices, defaults, and
argument descriptions. The registry adds the canonical path, summary, global
options, safety policy, and documentation link without copying parser prose.

## Global options

Global options describe where a command runs and how its result is rendered.
They may appear before or after the command path, but must precede a literal `--`
separator.

| Option | Purpose |
| --- | --- |
| `--topology PATH` | Use a deployment topology document for target resolution (default after target resolution is requested: `$ANVIL_SERVING_HOME/operator-topology.toml`). |
| `--topology-overlay PATH` | Apply a deployment overlay to the topology. |
| `--command-host host:ID` | Declare the host issuing the command. |
| `--command-runtime runtime:ID` | Declare the runtime issuing the command. |
| `--target host:ID\|host-role:ROLE` | Select the resource owner explicitly. |
| `--transport auto\|local\|controller\|ssh` | Choose execution transport. |
| `--allow-ssh-fallback` | Permit verified SSH recovery after a proven pre-dispatch controller failure. |
| `--experimental-model-workload` | Allow a topology-permitted experimental model workload on a model-free host. |
| `--json` | Emit the machine-readable result envelope. |
| `--quiet` | Suppress nonessential human output. |
| `--verbose` | Include diagnostic human output. |
| `-h`, `--help` | Show focused help and exit. |

## Output and safety conventions

- Read commands are bounded by default. Long-running commands such as `router run`
  and `mcp serve` remain in the foreground until stopped.
- Mutating commands expose `--dry-run` where a preview is meaningful and use one
  consent spelling: `--confirm`.
- `--json` is the stable automation surface. Human-readable output may improve over
  time without changing the result envelope.
- Resource-owner commands resolve through the declared topology. SSH is a recovery
  transport, not an implicit first choice.
- Omitting `--topology` does not enable target resolution by itself. Once a target,
  command host/runtime, transport, or another resolution option opts into it, the
  dispatcher uses the operator config-home topology.
- Examples use `127.0.0.1`, because loopback is host-relative.

## Anvil Media

`anvil-serving media` is the first-class bounded path for the same named
workflow, durable job, cancellation, qualification, and opaque artifact
records exposed by gateway protocols. Callers select an exact workflow ID and
version; the CLI never accepts raw ComfyUI graphs or private backend output
paths.

```bash
anvil-serving media capabilities --json
anvil-serving media workflow show image.flux2-klein-4b-fp8-v1 --version v1 --json
anvil-serving media workflow validate image.flux2-klein-4b-fp8-v1 --version v1 \
  --backend-url http://127.0.0.1:8188 --target host-role:media-worker --json
anvil-serving media job status JOB_ID --principal CALLER_ID --json
anvil-serving media artifact inspect ARTIFACT_ID --principal CALLER_ID --json
```

Workflow runs and cancellation are guarded mutations. Target selection resolves
one declared `media-worker` or `media-gateway` resource owner; lifecycle changes
remain behind the managed serve preview and confirmation contract.

Continue with the dedicated [Anvil Media command reference](cli/media.md) for
bundle preparation, qualification, job reconciliation, artifact delivery, and
the caller/operator authority boundary.

## Complete command index

This generated index is the exhaustive public surface. The family
pages above are organized for reading; this table is optimized for lookup and is
checked against the canonical command registry in CI. Its option column records dispatcher
policy; focused `--help` remains authoritative for each leaf's complete workload flags,
required operands, choices, and defaults.

<!-- BEGIN GENERATED CLI MANIFEST INDEX -->
| Command path | Purpose | Class / output | Declared command options |
|---|---|---|---|
| `product` | Discover product families, boundaries, and ordered user journeys. | `read` / `bounded` | - |
| `product families` | List the product families and their boundaries. | `read` / `bounded` | - |
| `product journey` | Show the ordered journey for one product family. | `read` / `bounded` | - |
| `init` | Scaffold the operational config home (or a single-model bring-up with --single-model). | `mutate` / `bounded` | - |
| `models` | Manage model catalog, artifacts, and recipes. | `read` / `bounded` | - |
| `models sync` | Sync the model catalog. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `models pull` | Pull a model artifact. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--native-stage`<br>`--cache-dir`<br>`--hf-executable`<br>`--evidence-out`<br>`--revision`<br>`--include`<br>`--exclude`<br>`--token-env`<br>`--token-file`<br>`--no-token`<br>`--headroom-gib`<br>`--xet`<br>`--archive`<br>`--volume`<br>`--image`<br>`--expected-bytes`<br>`--memory-mib`<br>`--memory-swap-mib` |
| `models score` | Rank models from benchmark evidence. | `read` / `bounded` | - |
| `models recipes` | Manage recorded serve recipes. | `read` / `bounded` | - |
| `models recipes monitor-sync` | Register one verified running recipe with the local observer. MODEL is a required positional recipe selector. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--container`<br>`--registry` |
| `models recipes trace-artifacts` | Inspect or export a stopped recipe's diagnostic traces. | `read` / `bounded` | `--container`<br>`--retained-volume`<br>`--registry`<br>`--output` |
| `models recipes list` | List recorded serve recipes. | `read` / `bounded` | - |
| `models recipes show` | Show one recorded serve recipe. | `read` / `bounded` | - |
| `models recipes running` | Discover Anvil recipe-loaded containers. | `read` / `bounded` | - |
| `models recipes create` | Create one recipe in an operator registry. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `models recipes update` | Update one selected recipe. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `models recipes delete` | Delete one selected recipe. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `models recipes prepare` | Download and verify the pinned Flare package without starting a serve. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--registry`<br>`--publisher-keys` |
| `models recipes load` | Load one recipe into a named local container. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `models recipes status` | Inspect one recipe-loaded candidate container. | `read` / `bounded` | - |
| `models recipes logs` | Read bounded logs from one recipe-loaded candidate container. | `read` / `bounded` | `--tail`<br>`--since`<br>`--contains` |
| `models recipes unload` | Remove one exact recipe-loaded candidate container. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `models cache` | Manage model cache storage. | `read` / `bounded` | - |
| `models cache discard` | Preview or discard one entirely retired model cache. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--cache-dir`<br>`--volume`<br>`--config-home`<br>`--expected-fingerprint`<br>`--non-model-root-view`<br>`--writers-quiesced`<br>`--inventory-reviewed` |
| `models cache inventory` | Inspect Docker or native Hugging Face model-cache storage. | `read` / `bounded` | - |
| `models cache prune` | Plan or prune the model cache. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--execute` |
| `models cache remove` | Preview Docker revisions or remove a guarded native-cache revision or dedicated volume. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--discard-volume`<br>`--expected-volume-fingerprint`<br>`--writers-quiesced`<br>`--auxiliary-caches-reviewed`<br>`--non-model-root-view` |
| `datasets` | Extract, filter, and export local session logs for FLARE fine-tuning. | `read` / `bounded` | - |
| `datasets plugins` | List built-in and configured dataset pipeline plugins. | `read` / `bounded` | `--config` |
| `datasets validate` | Validate dataset pipeline configuration offline. | `read` / `bounded` | `--config`<br>`--sources`<br>`--pi-dir`<br>`--hermes-db`<br>`--claude-dir`<br>`--codex-dir`<br>`--jsonl-path`<br>`--anvil-docs-dir`<br>`--anvil-state-path`<br>`--out-dir` |
| `datasets run` | Run deterministic extraction, filtering, and FLARE SFT export. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config`<br>`--sources`<br>`--pi-dir`<br>`--hermes-db`<br>`--claude-dir`<br>`--codex-dir`<br>`--jsonl-path`<br>`--anvil-docs-dir`<br>`--anvil-state-path`<br>`--out-dir`<br>`--limit`<br>`--val-percent`<br>`--engine`<br>`--exec-plugin` |
| `datasets inspect` | Inspect a generated dataset manifest.json artifact. | `read` / `bounded` | `--manifest` |
| `forge` | Manage GPU maintenance windows, LoRA training, and promotion workflows. | `read` / `bounded` | - |
| `forge maintenance` | Unload promoted serves cleanly via managed verbs, run bounded work, and guarantee restoration. | `read` / `bounded` | - |
| `forge maintenance snapshot` | Capture GPU VRAM, host RAM, and running recipe state. | `read` / `bounded` | - |
| `forge maintenance validate` | Validate a maintenance-window configuration offline. | `read` / `bounded` | `--config`<br>`--recipe`<br>`--container`<br>`--registry`<br>`--workload-cmd`<br>`--workload-cwd`<br>`--workload-timeout`<br>`--health-timeout`<br>`--preflight-timeout`<br>`--preflight-base-url`<br>`--preflight-model`<br>`--preflight-checks`<br>`--no-preflight`<br>`--receipt` |
| `forge maintenance run` | Run bounded GPU work inside a maintenance window with guaranteed restoration. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config`<br>`--recipe`<br>`--container`<br>`--registry`<br>`--workload-cmd`<br>`--workload-cwd`<br>`--workload-timeout`<br>`--health-timeout`<br>`--preflight-timeout`<br>`--preflight-base-url`<br>`--preflight-model`<br>`--preflight-checks`<br>`--no-preflight`<br>`--receipt` |
| `forge train` | Validate declarative LoRA configs, verify dataset digests, and run isolated training. | `read` / `bounded` | - |
| `forge train validate` | Validate a LoRA training config and verify pinned dataset manifest digests. | `read` / `bounded` | `--config`<br>`--dataset-manifest`<br>`--expected-manifest-sha256`<br>`--base-model`<br>`--output-dir`<br>`--trainer-python`<br>`--maintenance-config`<br>`--max-seq-len`<br>`--epochs`<br>`--dry-run-tokenize` |
| `forge train run` | Run declarative LoRA training in an isolated trainer Python environment. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config`<br>`--dataset-manifest`<br>`--expected-manifest-sha256`<br>`--base-model`<br>`--output-dir`<br>`--trainer-python`<br>`--maintenance-config`<br>`--max-seq-len`<br>`--epochs`<br>`--dry-run-tokenize` |
| `forge adapters` | Track, verify, and retire LoRA adapters and their dataset/training lineage. | `read` / `bounded` | - |
| `forge adapters list` | List registered LoRA adapters. | `read` / `bounded` | `--registry`<br>`--state`<br>`--base-model` |
| `forge adapters inspect` | Inspect a registered adapter and verify SHA-256 artifact integrity. | `read` / `bounded` | `--registry`<br>`--no-verify` |
| `forge adapters register` | Register a LoRA adapter with verified SHA-256 digests and lineage. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--id`<br>`--adapter-dir`<br>`--base-model`<br>`--base-model-revision`<br>`--family-preset`<br>`--dataset-manifest`<br>`--dataset-manifest-sha256`<br>`--training-receipt`<br>`--state`<br>`--notes`<br>`--overwrite`<br>`--registry` |
| `forge adapters retire` | Mark a registered LoRA adapter as retired. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--reason`<br>`--registry` |
| `forge eval` | Validate and run 3-arm A/B evaluations with tamper-resistant grading. | `read` / `bounded` | - |
| `forge eval validate` | Validate an A/B eval config, task pack, and optional adapter lineage. | `read` / `bounded` | `--config`<br>`--arms`<br>`--task-pack`<br>`--output-dir`<br>`--adapter-id`<br>`--registry`<br>`--maintenance-config`<br>`--live-base-url`<br>`--live-model`<br>`--reasoning-effort` |
| `forge eval run` | Run a 3-arm A/B evaluation across live_serve, base_bf16, and adapter_bf16. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config`<br>`--arms`<br>`--task-pack`<br>`--output-dir`<br>`--adapter-id`<br>`--registry`<br>`--maintenance-config`<br>`--live-base-url`<br>`--live-model`<br>`--reasoning-effort` |
| `forge eval report` | Render a Markdown scorecard from comparison-summary.json. | `read` / `bounded` | `--summary` |
| `forge package` | Merge LoRA weights, export candidate FLARE packages, and emit candidate serve recipes. | `read` / `bounded` | - |
| `forge package validate` | Validate a FLARE packaging config, adapter digests, and promotion guards. | `read` / `bounded` | `--config`<br>`--output-dir`<br>`--adapter-id`<br>`--registry`<br>`--candidate-recipe`<br>`--export-format`<br>`--maintenance-config`<br>`--run-preflight`<br>`--overwrite-candidate` |
| `forge package run` | Execute offline weight merge, optional ignition export, and candidate recipe generation. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config`<br>`--output-dir`<br>`--adapter-id`<br>`--registry`<br>`--candidate-recipe`<br>`--export-format`<br>`--maintenance-config`<br>`--run-preflight`<br>`--overwrite-candidate` |
| `serves` | Manage local model serve lifecycle. | `read` / `bounded` | - |
| `serves render` | Render a model serve definition. | `mutate` / `bounded` | - |
| `serves up` | Start manifest-owned model serves. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--no-deps` |
| `serves up-for` | Resolve a chat alias to its backing serve and start it. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config` |
| `serves down` | Stop and remove manifest-owned model serves. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--keep-container` |
| `serves rm` | Remove a model serve. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `serves adopt` | Adopt an existing model serve. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `serves switch` | Switch a deployment role to an activation-ready recipe. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--manifest`<br>`--registry`<br>`--recipe` |
| `serves promote` | Promote a staged model recipe with preflight and full rollback. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--skip-preflight-checks`<br>`--recover-prepared`<br>`--derive`<br>`--router-config`<br>`--rollback-router-config`<br>`--out` |
| `serves mode` | Preview or transact split and exclusive TP=2 operating modes. | `read` / `bounded` | - |
| `serves mode restore-retained` | Restore an exact stopped exclusive owner without router changes or replacement models. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--expected-container-id`<br>`--expected-image`<br>`--manifest-sha256`<br>`--registry-sha256` |
| `serves mode status` | Show the active split or exclusive TP=2 mode. | `read` / `bounded` | - |
| `serves mode preview` | Preview exclusive entry without mutating GPU workloads. | `read` / `bounded` | `--config`<br>`--restore-group` |
| `serves mode enter` | Enter exclusive TP=2 mode transactionally. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config`<br>`--restore-group`<br>`--drain-timeout`<br>`--router-url`<br>`--skip-preflight-checks` |
| `serves mode leave` | Leave exclusive TP=2 mode transactionally. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config`<br>`--restore-group`<br>`--drain-timeout`<br>`--router-url` |
| `serves profile` | List, preview, or apply a declared serving topology profile. | `read` / `bounded` | - |
| `serves profile list` | List declared serving topology profiles. | `read` / `bounded` | - |
| `serves profile preview` | Preview a declared serving profile without mutation. | `read` / `bounded` | `--config` |
| `serves profile apply` | Apply a declared serving profile transactionally. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config` |
| `serves status` | Show model serve status. | `read` / `bounded` | - |
| `serves probe` | Run an engine-aware functional serve probe. | `read` / `bounded` | - |
| `serves groups` | List serve groups across the manifest set and their members. | `read` / `bounded` | - |
| `serves lint` | Report manifest defects that no other surface makes visible. | `read` / `bounded` | - |
| `serves rollback-check` | Prove every declared rollback is actually usable. | `read` / `bounded` | - |
| `serves logs` | Read bounded model serve logs. | `read` / `bounded` | `--follow` |
| `serves multiplex` | Run the single-resident model multiplexer. | `process` / `foreground` | - |
| `router` | Manage the deployed router and its lifecycle. | `read` / `bounded` | - |
| `router context-owner` | Manage one experimental local context owner (Linux only). | `read` / `bounded` | - |
| `router context-owner preview` | Preview the reviewed view. | `read` / `bounded` | `--config`<br>`--directory` |
| `router context-owner start` | Start the local owner. | `mutate` / `bounded` | `--config`<br>`--directory`<br>`--confirm` |
| `router context-owner inspect` | Inspect owner state. | `read` / `bounded` | `--config`<br>`--directory` |
| `router context-owner refresh` | Approve and publish the declared view. | `mutate` / `bounded` | `--config`<br>`--directory`<br>`--confirm` |
| `router context-owner suspend` | Suspend the owner. | `mutate` / `bounded` | `--config`<br>`--directory`<br>`--confirm` |
| `router context-owner revoke` | Revoke the active view. | `mutate` / `bounded` | `--config`<br>`--directory`<br>`--confirm` |
| `router context-owner cleanup` | Stop and reclaim owner resources. | `mutate` / `bounded` | `--config`<br>`--directory`<br>`--confirm` |
| `router context-local` | Prepare or test owner-local scoped context retrieval (POSIX only). | `read` / `foreground` | `--spec`<br>`--question`<br>`--strategy` |
| `router context-compare` | Compare local context strategies against the selected router (POSIX only). | `mutate` / `foreground` | `--config`<br>`--collection`<br>`--question`<br>`--candidate`<br>`--confirm` |
| `router context-lab` | Preview or run the local experimental context gateway (POSIX only). | `mutate` / `foreground` | `--config`<br>`--confirm` |
| `router enroll-bot` | Verify a protected Hindsight bank before enabling its bot key. | `mutate` / `bounded` | `--bank`<br>`--provisioner`<br>`--prepared-tailscale`<br>`--confirm` |
| `router startup-abort` | Abort one never-admitted failed startup while preserving retained accounting. | `mutate` / `bounded` | `--config`<br>`--preview-out`<br>`--confirm` |
| `router recovery-status` | Inspect protected custody sidecars without authorizing recovery. | `read` / `bounded` | `--container`<br>`--ledger` |
| `router export-config` | Export the verified, secret-free configuration mounted by the running router. | `read` / `bounded` | `--container`<br>`--expected-sha256`<br>`--out` |
| `router clients` | Preview, enroll and read back managed caller bindings without changing providers. | `read` / `bounded` | - |
| `router clients preview` | Preview declared recipients and owner changes. | `read` / `bounded` | `--config`<br>`--compose` |
| `router clients install` | Enroll owned keys and install protected feature bindings. | `mutate` / `bounded` | `--config`<br>`--compose`<br>`--dry-run`<br>`--confirm` |
| `router clients readback` | Independently read installed feature bindings and current key owners. | `read` / `bounded` | `--config`<br>`--compose` |
| `router maintenance-console` | Acknowledge current stop and successor reopening locally in a terminal. | `mutate` / `foreground` | `--config`<br>`--assume-yes` |
| `router maintenance` | Preview or execute one protected acknowledged router maintenance operation. | `mutate` / `bounded` | `--config`<br>`--preview-out`<br>`--confirm` |
| `router keys` | Manage local device API keys and inspect bounded access history. | `read` / `bounded` | - |
| `router keys init` | Initialize protected device-key storage without changing the master key. | `mutate` / `bounded` | `--config`<br>`--container` |
| `router keys migrate` | Migrate first-bootstrap accounting offline with an absent protected backup. | `mutate` / `bounded` | `--config`<br>`--container`<br>`--backup-out`<br>`--offline`<br>`--confirm`<br>`--compose`<br>`--env-file`<br>`--journal-mode`<br>`--maintenance-receipt` |
| `router keys prepare-tailscale` | Prepare a Tailscale device key without granting access. | `mutate` / `bounded` | `--out` |
| `router keys create` | Create a scoped device key or enroll a prepared Tailscale key. | `mutate` / `bounded` | `--config`<br>`--container`<br>`--compose`<br>`--offline`<br>`--confirm`<br>`--name`<br>`--model`<br>`--path`<br>`--rpm`<br>`--prepared-tailscale`<br>`--expires-days`<br>`--out` |
| `router keys list` | List key IDs, grants, and lifecycle state without secrets. | `read` / `bounded` | `--config`<br>`--container` |
| `router keys revoke` | Revoke a device key for subsequent requests. | `mutate` / `bounded` | `--config`<br>`--container`<br>`--key-id` |
| `router keys bind` | Bind an ordinary key to an operator-controlled owner with revision CAS. | `mutate` / `bounded` | `--config`<br>`--container`<br>`--key-id`<br>`--kind`<br>`--owner-id`<br>`--expected-revision`<br>`--dry-run` |
| `router keys grant` | Add model grants to one live ordinary key with full-list CAS. | `mutate` / `bounded` | `--config`<br>`--container`<br>`--key-id`<br>`--model`<br>`--expected-model`<br>`--dry-run` |
| `router keys backup` | Take a consistent protected key/accounting snapshot. | `mutate` / `bounded` | `--config`<br>`--container`<br>`--out` |
| `router keys restore` | Restore a protected snapshot to an absent destination without activation. | `mutate` / `bounded` | `--config`<br>`--container`<br>`--snapshot`<br>`--out` |
| `router keys usage` | Read bounded key access history. | `read` / `bounded` | `--config`<br>`--container`<br>`--key-id`<br>`--limit` |
| `router usage` | Read protected exact retained or active caller accounting. | `read` / `bounded` | - |
| `router usage active` | Read owned active samples. | `read` / `bounded` | `--config`<br>`--router-url`<br>`--auth-env`<br>`--timeout`<br>`--filters`<br>`--limit` |
| `router usage recent` | Read last24h retained detail. | `read` / `bounded` | `--config`<br>`--router-url`<br>`--auth-env`<br>`--timeout`<br>`--filters`<br>`--limit`<br>`--granularity`<br>`--from-utc`<br>`--to-utc`<br>`--group-by`<br>`--cursor`<br>`--require-complete` |
| `router usage query` | Read exact supported retained history. | `read` / `bounded` | `--config`<br>`--router-url`<br>`--auth-env`<br>`--timeout`<br>`--filters`<br>`--limit`<br>`--granularity`<br>`--from-utc`<br>`--to-utc`<br>`--group-by`<br>`--cursor`<br>`--require-complete` |
| `router workloads` | Read a bounded canonical workload snapshot from one router. | `read` / `bounded` | `--router-url`<br>`--auth-env`<br>`--expected-node`<br>`--owner`<br>`--kind`<br>`--state`<br>`--host`<br>`--active-only`<br>`--recent-seconds`<br>`--limit` |
| `router diagnose` | Inspect active requests or retained request/session evidence without replaying it. | `read` / `bounded` | `--request-id`<br>`--session-id`<br>`--active`<br>`--config`<br>`--router-url`<br>`--auth-env`<br>`--timeout` |
| `router run` | Run the router in the foreground. | `process` / `foreground` | `--config`<br>`--host`<br>`--port`<br>`--allow-unauthenticated-public-bind` |
| `router up` | Start the deployed router. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--compose`<br>`--service`<br>`--env-file`<br>`--recreate`<br>`--startup-abort-config`<br>`--current-stop-receipt`<br>`--rollback-current-stop` |
| `router down` | Stop the deployed router. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--compose`<br>`--service` |
| `router restart` | Restart the deployed router. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--container`<br>`--no-verify` |
| `router reload` | Reload router configuration. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--container`<br>`--no-verify` |
| `router install-config` | Validate and atomically install a router config, including tier-set migrations. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config`<br>`--router-url`<br>`--drain-timeout` |
| `router routes` | Preview and apply scoped live route updates without restarting the router. | `read` / `bounded` | - |
| `router routes init` | Initialize the protected live route authority during managed installation. | `mutate` / `bounded` | `--config`<br>`--compose`<br>`--env-file`<br>`--container`<br>`--current-stop-receipt`<br>`--native`<br>`--confirm` |
| `router routes preview` | Validate a bounded candidate route configuration. | `read` / `bounded` | `--config`<br>`--router-url`<br>`--drain-timeout` |
| `router routes apply` | Apply one content-bound live route preview. | `mutate` / `bounded` | `--preview-id`<br>`--router-url`<br>`--confirm` |
| `router routes status` | Show durable live route transaction state. | `read` / `bounded` | `--router-url` |
| `router routes rollback` | Preview rollback to one retained route revision. | `read` / `bounded` | `--revision`<br>`--router-url` |
| `router routes resume` | Preview recovery of a held route transaction. | `read` / `bounded` | `--transaction-id`<br>`--router-url` |
| `router routes rebase` | Rebase stopped route authority for a scoped memory, realtime, audio, or prefill-removal migration. | `mutate` / `bounded` | `--old-config`<br>`--new-config`<br>`--compose`<br>`--env-file`<br>`--startup-abort-config`<br>`--current-stop-receipt`<br>`--helper-image-id`<br>`--expected-state-sha256`<br>`--expected-plan-sha256`<br>`--reverse-current-stop`<br>`--dry-run`<br>`--confirm` |
| `router endpoint` | Show the router listen address and this node's Tailscale DNS name. | `read` / `bounded` | - |
| `router status` | Show router status. | `read` / `bounded` | - |
| `router fleet-status` | Report which configured capabilities have a reachable backing serve. | `read` / `bounded` | `--config`<br>`--live`<br>`--container`<br>`--installed-config`<br>`--probe-perspective`<br>`--timeout` |
| `router transition-status` | Show router tier transition state. | `read` / `bounded` | `--scope`<br>`--barrier-token`<br>`--tier`<br>`--member`<br>`--router-url` |
| `router quiesce` | Quiesce one router tier or declared member. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--scope`<br>`--barrier-token`<br>`--tier`<br>`--member`<br>`--router-url` |
| `router drain` | Wait for a quiesced tier or declared member to drain. | `read` / `bounded` | `--scope`<br>`--barrier-token`<br>`--tier`<br>`--member`<br>`--router-url`<br>`--timeout` |
| `router readmit` | Safely readmit one router tier or declared member. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--scope`<br>`--barrier-token`<br>`--tier`<br>`--member`<br>`--router-url` |
| `router logs` | Read bounded router logs. | `read` / `bounded` | `--follow` |
| `router token` | Inspect the router token state. | `read` / `bounded` | `--reveal`<br>`--confirm` |
| `eval` | Run quality evaluation workflows. | `read` / `bounded` | - |
| `eval reasoning-limit-probe` | Preview or execute an isolated, bounded reasoning-boundary diagnostic. | `mutate` / `bounded` | `--router-config`<br>`--plan`<br>`--boundary-config`<br>`--output`<br>`--confirm` |
| `eval reasoning-limit-inspect` | Read pinned GLM runtime hashes and tokenizer markers without inference. | `read` / `bounded` | `--registry`<br>`--container`<br>`--plan` |
| `eval usage` | Write usage and role summaries from recorded sessions. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `eval preflight` | Preflight an endpoint. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `eval routed` | Run fail-closed router and real-client acceptance for one alias. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--base-url`<br>`--model`<br>`--api-key-env`<br>`--expected-served-model`<br>`--expected-config-fingerprint`<br>`--expected-router-config-sha256`<br>`--min-context-tokens`<br>`--clients`<br>`--openclaw-provider`<br>`--hermes-provider`<br>`--hermes-expected-provider`<br>`--no-harness-sync`<br>`--openclaw-config`<br>`--pi-models`<br>`--pi-settings`<br>`--client-state-path`<br>`--client-backup-root`<br>`--timeout-seconds`<br>`--run-id`<br>`--output` |
| `eval benchmark` | Run or import benchmark evidence. | `read` / `bounded` | - |
| `eval benchmark campaign` | Prepare and execute frozen batches over durable benchmark jobs. | `read` / `bounded` | - |
| `eval benchmark campaign plan` | Validate explicit campaign cells without writes or traffic. | `read` / `bounded` | `--spec` |
| `eval benchmark campaign prepare` | Prepare actual assets and freeze child specifications. | `mutate` / `bounded` | `--spec`<br>`--offline`<br>`--confirm` |
| `eval benchmark campaign run` | Run one frozen arm with bounded C1 or C4 batches. | `mutate` / `bounded` | `--ownership-id`<br>`--arm`<br>`--confirm` |
| `eval benchmark campaign report` | Report independent scores and matched populations. | `read` / `bounded` | `--ownership-id` |
| `eval benchmark campaign cancel` | Persist cancellation and stop only campaign-owned children. | `mutate` / `bounded` | `--ownership-id`<br>`--confirm` |
| `eval benchmark context-study` | Preview a frozen repository evidence study offline. | `read` / `bounded` | `--manifest`<br>`--stage` |
| `eval benchmark speed` | Plan realistic SPEED-Bench workloads offline. | `read` / `bounded` | - |
| `eval benchmark speed plan` | Validate prepared JSONL and print a deterministic offline plan. | `read` / `bounded` | `--manifest`<br>`--categories`<br>`--samples-per-category`<br>`--seed` |
| `eval benchmark jev` | Replay selected evidence through a shadow Jev pilot. | `read` / `bounded` | `--config`<br>`--allow-export`<br>`--no-jev` |
| `eval benchmark stability` | Replay bounded mixed-load scenarios and retain coverage and failure evidence. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--scenario`<br>`--output` |
| `eval benchmark context` | Measure retrieval and reasoning degradation by context depth. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context` |
| `eval benchmark context prepare` | Prepare digest-pinned context harness assets on the benchmark worker. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--confirm`<br>`--run-id`<br>`--ownership-id`<br>`--offline`<br>`--max-download-bytes` |
| `eval benchmark context assets` | Inspect prepared context harness assets. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--ownership-id` |
| `eval benchmark context cleanup` | Clean only the owned work directory for a context benchmark run. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--confirm`<br>`--ownership-id` |
| `eval benchmark context preflight` | Validate the endpoint and worker for a context benchmark job. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--spec`<br>`--spec-json`<br>`--requirements-json` |
| `eval benchmark context submit` | Submit a durable context benchmark job. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--confirm`<br>`--spec`<br>`--spec-json`<br>`--follow`<br>`--detach` |
| `eval benchmark context status` | Read durable context benchmark job status. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id` |
| `eval benchmark context logs` | Read bounded cursor logs for a context benchmark job. | `read` / `follow` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--cursor`<br>`--limit`<br>`--follow` |
| `eval benchmark context cancel` | Cancel a context benchmark job after recording partial evidence. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--confirm` |
| `eval benchmark context artifact` | Read the terminal or partial context benchmark artifact. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--path` |
| `eval benchmark agentic` | Run deterministic tool-use and software-solving scenarios. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context` |
| `eval benchmark agentic prepare` | Prepare digest-pinned agentic harness assets on the benchmark worker. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--confirm`<br>`--run-id`<br>`--ownership-id`<br>`--offline`<br>`--max-download-bytes` |
| `eval benchmark agentic assets` | Inspect prepared agentic harness assets. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--ownership-id` |
| `eval benchmark agentic cleanup` | Clean only the owned work directory for a agentic benchmark run. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--confirm`<br>`--ownership-id` |
| `eval benchmark agentic preflight` | Validate the endpoint and worker for a agentic benchmark job. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--spec`<br>`--spec-json`<br>`--requirements-json` |
| `eval benchmark agentic submit` | Submit a durable agentic benchmark job. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--confirm`<br>`--spec`<br>`--spec-json`<br>`--follow`<br>`--detach` |
| `eval benchmark agentic status` | Read durable agentic benchmark job status. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id` |
| `eval benchmark agentic logs` | Read bounded cursor logs for a agentic benchmark job. | `read` / `follow` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--cursor`<br>`--limit`<br>`--follow` |
| `eval benchmark agentic cancel` | Cancel a agentic benchmark job after recording partial evidence. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--confirm` |
| `eval benchmark agentic artifact` | Read the terminal or partial agentic benchmark artifact. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--path` |
| `eval benchmark swe` | Run pinned repository problem-solving benchmarks. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context` |
| `eval benchmark swe prepare` | Prepare digest-pinned swe harness assets on the benchmark worker. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--confirm`<br>`--run-id`<br>`--ownership-id`<br>`--offline`<br>`--max-download-bytes` |
| `eval benchmark swe assets` | Inspect prepared swe harness assets. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--ownership-id` |
| `eval benchmark swe images` | Preview or prepare only the frozen SWE task images from one job specification. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--confirm`<br>`--spec`<br>`--worker`<br>`--min-free-bytes` |
| `eval benchmark swe cleanup` | Clean only the owned work directory for a swe benchmark run. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--confirm`<br>`--ownership-id` |
| `eval benchmark swe preflight` | Validate the endpoint and worker for a swe benchmark job. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--spec`<br>`--spec-json`<br>`--requirements-json` |
| `eval benchmark swe submit` | Submit a durable swe benchmark job. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--confirm`<br>`--spec`<br>`--spec-json`<br>`--follow`<br>`--detach` |
| `eval benchmark swe status` | Read durable swe benchmark job status. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id` |
| `eval benchmark swe logs` | Read bounded cursor logs for a swe benchmark job. | `read` / `follow` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--cursor`<br>`--limit`<br>`--follow` |
| `eval benchmark swe cancel` | Cancel a swe benchmark job after recording partial evidence. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--confirm` |
| `eval benchmark swe artifact` | Read the terminal or partial swe benchmark artifact. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--path` |
| `eval benchmark aider` | Run pinned Aider Polyglot edits with contained tests. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context` |
| `eval benchmark aider prepare` | Prepare digest-pinned aider harness assets on the benchmark worker. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--confirm`<br>`--run-id`<br>`--ownership-id`<br>`--offline`<br>`--max-download-bytes` |
| `eval benchmark aider assets` | Inspect prepared aider harness assets. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--ownership-id` |
| `eval benchmark aider cleanup` | Clean only the owned work directory for a aider benchmark run. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--confirm`<br>`--ownership-id` |
| `eval benchmark aider preflight` | Validate the endpoint and worker for a aider benchmark job. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--spec`<br>`--spec-json`<br>`--requirements-json` |
| `eval benchmark aider submit` | Submit a durable aider benchmark job. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--confirm`<br>`--spec`<br>`--spec-json`<br>`--follow`<br>`--detach` |
| `eval benchmark aider status` | Read durable aider benchmark job status. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id` |
| `eval benchmark aider logs` | Read bounded cursor logs for a aider benchmark job. | `read` / `follow` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--cursor`<br>`--limit`<br>`--follow` |
| `eval benchmark aider cancel` | Cancel a aider benchmark job after recording partial evidence. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--confirm` |
| `eval benchmark aider artifact` | Read the terminal or partial aider benchmark artifact. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--path` |
| `eval benchmark performance` | Run pinned LIL or AIPerf performance measurements. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context` |
| `eval benchmark performance prepare` | Prepare digest-pinned performance harness assets on the benchmark worker. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--confirm`<br>`--run-id`<br>`--ownership-id`<br>`--offline`<br>`--max-download-bytes` |
| `eval benchmark performance assets` | Inspect prepared performance harness assets. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--ownership-id` |
| `eval benchmark performance cleanup` | Clean only the owned work directory for a performance benchmark run. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--confirm`<br>`--ownership-id` |
| `eval benchmark performance preflight` | Validate the endpoint and worker for a performance benchmark job. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--spec`<br>`--spec-json`<br>`--requirements-json` |
| `eval benchmark performance submit` | Submit a durable performance benchmark job. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--confirm`<br>`--spec`<br>`--spec-json`<br>`--follow`<br>`--detach` |
| `eval benchmark performance status` | Read durable performance benchmark job status. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id` |
| `eval benchmark performance logs` | Read bounded cursor logs for a performance benchmark job. | `read` / `follow` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--cursor`<br>`--limit`<br>`--follow` |
| `eval benchmark performance cancel` | Cancel a performance benchmark job after recording partial evidence. | `mutate` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--confirm` |
| `eval benchmark performance artifact` | Read the terminal or partial performance benchmark artifact. | `read` / `bounded` | `--dry-run`<br>`--profile`<br>`--observed-context`<br>`--run-id`<br>`--path` |
| `eval benchmark capacity` | Measure endpoint latency, throughput, context, and cache behavior. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `eval benchmark quality` | Run repeated quality suites and retain comparison evidence. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `eval benchmark multimodal` | Run a hashed deterministic image/video corpus. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `eval benchmark evidence` | Inspect retained local benchmark evidence. | `read` / `bounded` | - |
| `eval benchmark evidence list` | List retained local benchmark artifacts. | `read` / `bounded` | - |
| `eval benchmark evidence show` | Show a normalized benchmark artifact summary. | `read` / `bounded` | - |
| `eval benchmark evidence compare` | Compare artifacts and flag workload mismatches. | `read` / `bounded` | - |
| `eval benchmark report` | Generate or check an offline recipe report from retained artifacts. | `read` / `bounded` | `--format`<br>`--root`<br>`--output`<br>`--check`<br>`--confirm` |
| `eval benchmark records` | List published benchmark records derived from retained findings evidence. | `read` / `bounded` | `--root`<br>`--record`<br>`--format` |
| `eval benchmark external` | Manage external benchmark evidence. | `read` / `bounded` | - |
| `eval benchmark external init` | Initialize benchmark evidence storage. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `eval benchmark external sources` | List benchmark sources. | `read` / `bounded` | - |
| `eval benchmark external fetch` | Fetch and import benchmark evidence. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `eval benchmark external import` | Import saved benchmark evidence. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `eval benchmark external list` | List normalized benchmark evidence. | `read` / `bounded` | - |
| `eval benchmark external report` | Render a benchmark report. | `read` / `bounded` | - |
| `eval benchmark external export` | Export benchmark evidence. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `eval benchmark external compare` | Compare local benchmark evidence. | `read` / `bounded` | - |
| `eval benchmark external notebook` | Record, list, or render model-bakeoff notebook runs. | `read` / `bounded` | - |
| `eval benchmark external notebook add` | Record a bakeoff evidence run. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `eval benchmark external notebook list` | List recorded bakeoff runs. | `read` / `bounded` | - |
| `eval benchmark external notebook render` | Render the bakeoff comparison. | `read` / `bounded` | - |
| `voice` | Manage audio and realtime proxy operations. | `read` / `bounded` | - |
| `voice up` | Start the co-located managed voice stack. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `voice down` | Stop the co-located managed voice stack. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `voice audio` | Manage topology-owned STT/TTS lifecycle. | `read` / `bounded` | - |
| `voice audio up` | Start audio serves. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `voice audio down` | Stop audio serves. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `voice audio status` | Show bounded audio serve status. | `read` / `bounded` | - |
| `voice audio logs` | Show bounded audio serve logs. | `read` / `bounded` | - |
| `voice proxy` | Manage the realtime proxy process. | `read` / `bounded` | - |
| `voice proxy run` | Run the realtime proxy. | `process` / `foreground` | - |
| `voice proxy up` | Start the realtime proxy. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `voice proxy down` | Stop the realtime proxy. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `voice proxy restart` | Restart the realtime proxy. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `voice proxy status` | Show realtime proxy status. | `read` / `bounded` | - |
| `voice proxy logs` | Show bounded realtime proxy logs. | `read` / `bounded` | - |
| `voice proxy bridge` | Run the Mini-to-Dark audio bridge. | `process` / `foreground` | `--dry-run` |
| `voice benchmark` | Benchmark a voice session or multi-sample STT corpus. | `read` / `bounded` | - |
| `voice corpus` | Prepare or validate an STT benchmark corpus. | `read` / `bounded` | - |
| `voice corpus prepare` | Build the deterministic English STT corpus. | `read` / `bounded` | - |
| `voice corpus validate` | Validate STT corpus JSONL, audio, and hashes. | `read` / `bounded` | - |
| `voice profiles` | Inspect voice profiles. | `read` / `bounded` | - |
| `voice profiles list` | List voice profiles. | `read` / `bounded` | - |
| `voice profiles validate` | Validate the profile selected by --profile. | `read` / `bounded` | - |
| `voice sidecar` | Manage the speech-to-speech sidecar. | `read` / `bounded` | - |
| `voice sidecar validate` | Validate a sidecar manifest. | `read` / `bounded` | - |
| `voice sidecar command` | Render a sidecar command. | `read` / `bounded` | - |
| `voice sidecar compose` | Render sidecar compose configuration. | `read` / `bounded` | - |
| `media` | Inspect and run bounded managed media workflows. | `read` / `bounded` | - |
| `media worker-pool` | Run isolated children inside one supervised media GPU owner. | `read` / `bounded` | - |
| `media worker-pool serve` | Serve the internal bounded worker-pool endpoint. | `mutate` / `foreground` | `--dry-run`<br>`--confirm`<br>`--config`<br>`--bind`<br>`--port` |
| `media memory-guard` | Publish Windows memory safety signals and supervise one worker. | `read` / `bounded` | - |
| `media memory-guard sample` | Read native Windows available RAM and commit headroom. | `read` / `bounded` | `--config` |
| `media memory-guard status` | Check the configured host memory signal. | `read` / `bounded` | `--config` |
| `media memory-guard install` | Register and start the private Windows login memory guard. | `mutate` / `bounded` | `--config`<br>`--dry-run`<br>`--confirm` |
| `media memory-guard uninstall` | Remove this guard's login entry and request its stop. | `mutate` / `bounded` | `--config`<br>`--dry-run`<br>`--confirm` |
| `media memory-guard run` | Publish memory safety signals until explicitly stopped. | `mutate` / `foreground` | `--config`<br>`--dry-run`<br>`--confirm` |
| `media memory-guard supervise` | Run one worker child only while its host signal is safe and fresh. | `mutate` / `foreground` | `--config`<br>`--lease`<br>`--dry-run`<br>`--confirm` |
| `media capabilities` | List deterministic media capabilities. | `read` / `bounded` | `--registry`<br>`--state-db`<br>`--artifact-root` |
| `media asset` | Upload owned reference media. | `read` / `bounded` | - |
| `media asset upload` | Decode and retain one bounded local reference file. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--file`<br>`--client-config` |
| `media bundle` | Inventory and stage exact pinned workflow assets. | `read` / `bounded` | - |
| `media bundle inventory` | Verify exact model assets for one workflow. | `read` / `bounded` | `--version`<br>`--bundle-lock`<br>`--models-volume`<br>`--models-root` |
| `media bundle stage` | Add missing exact model assets without replacing existing files. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--version`<br>`--bundle-lock`<br>`--models-volume`<br>`--user-volume`<br>`--runtime-uid`<br>`--runtime-gid` |
| `media qualify` | Qualify an unavailable pinned workflow without promoting it. | `read` / `bounded` | - |
| `media qualify run` | Run functional and capacity qualification on the selected worker. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--registry`<br>`--state-db`<br>`--artifact-root`<br>`--principal`<br>`--version`<br>`--bundle-lock`<br>`--models-volume`<br>`--models-root`<br>`--parameters`<br>`--quality-profile`<br>`--backend-url`<br>`--gpu-index`<br>`--poll-seconds`<br>`--ffprobe` |
| `media workflow` | Inspect, validate, and run named workflows. | `read` / `bounded` | - |
| `media workflow select` | Select an approved recipe from an interpreted media request and prepare its exact plan. | `read` / `bounded` | `--registry`<br>`--state-db`<br>`--artifact-root`<br>`--principal`<br>`--task`<br>`--recipe-id`<br>`--quality-profile`<br>`--duration-seconds`<br>`--parameters`<br>`--brief`<br>`--idempotency-key` |
| `media workflow list` | List named workflows. | `read` / `bounded` | `--registry`<br>`--state-db`<br>`--artifact-root` |
| `media workflow show` | Show one named workflow. | `read` / `bounded` | `--registry`<br>`--state-db`<br>`--artifact-root`<br>`--version` |
| `media workflow validate` | Validate one workflow against its selected worker. | `read` / `bounded` | `--registry`<br>`--state-db`<br>`--artifact-root`<br>`--version`<br>`--backend-url` |
| `media workflow prepare` | Compile a shot brief and return an exact bounded run request. | `read` / `bounded` | `--registry`<br>`--state-db`<br>`--artifact-root`<br>`--principal`<br>`--version`<br>`--parameters`<br>`--brief`<br>`--quality-profile`<br>`--idempotency-key` |
| `media workflow run` | Submit one bounded named media workflow. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--registry`<br>`--state-db`<br>`--artifact-root`<br>`--principal`<br>`--version`<br>`--parameters`<br>`--quality-profile`<br>`--idempotency-key`<br>`--plan-digest`<br>`--wait-seconds`<br>`--backend-url` |
| `media job` | Inspect and cancel durable media jobs. | `read` / `bounded` | - |
| `media job watch` | Wait for an owned MCP job and return its completed artifacts. | `read` / `foreground` | `--job-id`<br>`--client-config`<br>`--timeout-seconds`<br>`--poll-seconds` |
| `media job status` | Inspect one durable media job. | `read` / `bounded` | `--registry`<br>`--state-db`<br>`--artifact-root`<br>`--principal`<br>`--wait-seconds`<br>`--backend-url` |
| `media job cancel` | Cancel one caller-owned media job. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--registry`<br>`--state-db`<br>`--artifact-root`<br>`--principal`<br>`--backend-url` |
| `media artifact` | Inspect authenticated media artifacts. | `read` / `bounded` | - |
| `media artifact inspect` | Inspect opaque artifact metadata. | `read` / `bounded` | `--registry`<br>`--state-db`<br>`--artifact-root`<br>`--principal` |
| `scribe` | Record-first dictation: raw transcripts, saved rewrite profiles, history. | `read` / `bounded` | - |
| `scribe run` | Run the loopback Scribe service in the foreground. | `process` / `foreground` | `--config` |
| `scribe validate` | Check the Scribe config and its references offline. | `read` / `bounded` | `--config` |
| `agent` | Glasses turns to your own agents, and the memomind_glasses MCP tool. | `read` / `bounded` | - |
| `agent run` | Run the loopback Anvil Agent service in the foreground. | `process` / `foreground` | `--config` |
| `agent validate` | Check the Anvil Agent config and its references offline. | `read` / `bounded` | `--config` |
| `memory` | Inspect banks and manage scoped memory access. | `read` / `bounded` | - |
| `memory outbox` | Inspect and reconcile uncertain router receipts on the owner. | `read` / `bounded` | - |
| `memory outbox show` | List unresolved send receipts without their content. | `read` / `bounded` | `--queue` |
| `memory outbox settle` | Preview or confirm one reviewed outcome without sending. | `mutate` / `bounded` | `--queue`<br>`--receipt`<br>`--proof`<br>`--proof-sha256`<br>`--confirm` |
| `memory bank` | Inspect and create memory banks and inspect operation receipts. | `read` / `bounded` | - |
| `memory bank show` | Show bank status or an operation receipt. | `read` / `bounded` | `--bank`<br>`--receipt` |
| `memory bank check` | Check a named set through a governed client. | `read` / `bounded` | `--set` |
| `memory bank create` | Create a bank or run an isolated rehearsal. | `mutate` / `bounded` | `--principal`<br>`--template`<br>`--rehearsal`<br>`--receipt`<br>`--confirm` |
| `memory access` | Inspect or change scoped memory access. | `read` / `bounded` | - |
| `memory access show` | Show access or explain effective access. | `read` / `bounded` | `--bank`<br>`--principal` |
| `memory access grant` | Preview or confirm a scoped grant. | `mutate` / `bounded` | `--bank`<br>`--principal`<br>`--for`<br>`--permanent`<br>`--operation`<br>`--receipt`<br>`--confirm` |
| `memory access revoke` | Preview or confirm a grant revocation. | `mutate` / `bounded` | `--grant`<br>`--receipt`<br>`--confirm` |
| `memory access extend` | Review or extend one active temporary grant. | `mutate` / `bounded` | `--grant`<br>`--until`<br>`--receipt`<br>`--confirm` |
| `memory notes` | Publish or transfer a reviewed selection. | `read` / `bounded` | - |
| `memory notes transfer` | Preview or confirm a reviewed transfer plan. | `mutate` / `bounded` | `--retire-copy`<br>`--plan`<br>`--receipt`<br>`--confirm` |
| `memory notes publish` | Review or authorize a pinned publication recipe. | `mutate` / `bounded` | `--recipe`<br>`--disable`<br>`--receipt`<br>`--confirm` |
| `fleet` | Cross-host visibility across the declared operator topology. | `read` / `bounded` | - |
| `fleet workloads` | Read a bounded canonical workload snapshot from one fleet controller. | `read` / `bounded` | `--controller-url`<br>`--auth-env`<br>`--expected-node`<br>`--owner`<br>`--kind`<br>`--state`<br>`--host`<br>`--active-only`<br>`--recent-seconds`<br>`--limit` |
| `fleet version` | Report anvil-serving version skew across declared fleet hosts. | `read` / `bounded` | `--host`<br>`--timeout` |
| `fleet drift` | Compare each host's live operator home against its repository snapshot. | `read` / `bounded` | `--repo`<br>`--host`<br>`--home`<br>`--timeout` |
| `harness` | Manage harness integration. | `read` / `bounded` | - |
| `harness memory-import` | Preview or import explicitly listed curated Markdown into Hindsight. | `mutate` / `bounded` | `--config`<br>`--confirm` |
| `harness sync` | Synchronize harness configuration | `read` / `bounded` | - |
| `harness sync openclaw` | Synchronize harness configuration for OpenClaw. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `harness sync clients` | Reconcile OpenClaw, Hermes profiles, and Pi from authenticated router metadata. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `harness sync hermes-media` | Install the narrow Anvil media MCP and packaged Hermes skill. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `harness sync pi-media` | Withdraw Pi's owned direct Anvil media MCP entry. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `harness restart` | Restart the harness | `read` / `bounded` | - |
| `harness restart openclaw` | Restart the harness for OpenClaw. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `harness status` | Show harness status | `read` / `bounded` | - |
| `harness status openclaw` | Show harness status for OpenClaw. | `read` / `bounded` | - |
| `mcp` | Expose bounded MCP management tools. | `read` / `bounded` | - |
| `mcp serve` | Run the MCP management server. | `read` / `protocol` | `--controller-url`<br>`--auth-env`<br>`--auth-file`<br>`--server-version-policy` |
| `mcp tools` | List bounded MCP tools. | `read` / `bounded` | - |
| `controller` | Manage the private controller service. | `read` / `bounded` | - |
| `controller serve` | Run the private controller. | `process` / `foreground` | `--propagation-profile`<br>`--propagation-profile-sha256` |
| `controller status` | Probe controller health. | `read` / `bounded` | - |
| `controller inspect` | Read-only metadata inspection for one controller container. | `read` / `bounded` | `--container` |
| `controller logs` | Read bounded metadata-only controller audit events. | `read` / `bounded` | `--container`<br>`--tail` |
| `host` | Inspect and repair declared host operations. | `read` / `bounded` | - |
| `host services` | Inspect, adopt, and operate declared portable supervised services. | `read` / `bounded` | - |
| `host services status` | Show bounded declared-service status. | `read` / `bounded` | `--manifest`<br>`--tail`<br>`--timeout-seconds` |
| `host services discover` | Discover eligible unmanaged local services. | `read` / `bounded` | - |
| `host services capabilities` | Show the owning runtime's supported service operations. | `read` / `bounded` | - |
| `host services logs` | Read a bounded declared-service log tail. | `read` / `bounded` | `--manifest`<br>`--tail`<br>`--timeout-seconds` |
| `host services adopt` | Preview or adopt an exact existing launchd or Docker service. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--no-dry-run`<br>`--manifest`<br>`--tail`<br>`--timeout-seconds`<br>`--manager`<br>`--service-label`<br>`--resource`<br>`--engine`<br>`--support`<br>`--container`<br>`--external-compose`<br>`--compose-project`<br>`--compose-service`<br>`--compose-config-source`<br>`--compose-config-target`<br>`--expected-image-id`<br>`--endpoint`<br>`--model`<br>`--health-path`<br>`--models-path`<br>`--feature`<br>`--startup-policy`<br>`--memory-mib`<br>`--serve`<br>`--serve-manifest` |
| `host services install` | Render a declared service supervisor definition without starting it. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--no-dry-run`<br>`--manifest`<br>`--tail`<br>`--timeout-seconds` |
| `host services up` | Start one declared service. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--no-dry-run`<br>`--manifest`<br>`--tail`<br>`--timeout-seconds`<br>`--expected-preview-sha256`<br>`--operator-authorization-file` |
| `host services down` | Stop one declared service. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--no-dry-run`<br>`--manifest`<br>`--tail`<br>`--timeout-seconds`<br>`--expected-preview-sha256`<br>`--operator-authorization-file` |
| `host services restart` | Restart one declared service. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--no-dry-run`<br>`--manifest`<br>`--tail`<br>`--timeout-seconds` |
| `host services enable` | Enable automatic start for one declared service. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--no-dry-run`<br>`--manifest`<br>`--tail`<br>`--timeout-seconds` |
| `host services disable` | Disable automatic start for one declared service. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--no-dry-run`<br>`--manifest`<br>`--tail`<br>`--timeout-seconds` |
| `host desktop` | Switch this Windows PC between Docker serving and gaming. | `read` / `bounded` | - |
| `host desktop mode` | Select a declared local gaming, secondary, or media mode. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--timeout` |
| `host desktop status` | Inspect local Desktop state and pending restoration. | `read` / `bounded` | `--timeout` |
| `host desktop stop` | Save running serves and gracefully shut down Docker Desktop. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--timeout` |
| `host desktop start` | Start Docker Desktop and restore saved serves. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--timeout` |
| `host desktop toggle` | Choose start or stop from live state; resume interrupted work. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--timeout` |
| `host config` | Inventory and safely export operator-owned configuration. | `read` / `bounded` | - |
| `host config inventory` | Classify operator-home files and verify dependency closure. | `read` / `bounded` | `--home`<br>`--max-bytes` |
| `host config export` | Export safe config and sanitized Anvil-owned gateway fragments. | `read` / `bounded` | `--home`<br>`--gateway-path`<br>`--path`<br>`--max-bytes` |
| `host status` | Show structured host status. | `read` / `bounded` | - |
| `host gpus` | Show GPU inventory. | `read` / `bounded` | - |
| `host gpu-sharing` | Inspect and probe CUDA GPU-sharing capabilities. | `read` / `bounded` | - |
| `host gpu-sharing inspect` | Inspect Green Context and MPS capability without mutation. | `read` / `bounded` | - |
| `host gpu-sharing probe` | Run the guarded Docker CUDA prerequisite probe. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `host nccl` | Check two-rank NCCL correctness and transport in a pinned local image. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--image`<br>`--gpu-uuid`<br>`--p2p`<br>`--cumem`<br>`--max-mib`<br>`--iterations`<br>`--timeout`<br>`--output` |
| `host gpu-test` | Run reviewed numerical tests in one bounded digest-pinned GPU container. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--spec`<br>`--output` |
| `host doctor` | Diagnose host configuration. | `read` / `bounded` | - |
| `host native-memory-containment` | Prepare or explicitly execute a bounded self-only fatal-memory canary. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--prepare`<br>`--execute`<br>`--allow-privileged-probe`<br>`--expected-binary-sha256`<br>`--output` |
| `host native-memory-probe` | Probe bounded Metal allocation accounting without loading a model. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--output` |
| `host memory` | Show host RAM and WSL VM memory usage. | `read` / `bounded` | - |
| `host shared-memory` | Inspect and reclaim vLLM native KV-offload shared memory. | `read` / `bounded` | - |
| `host shared-memory status` | Inspect ownership of vLLM offload mmap files. | `read` / `bounded` | - |
| `host shared-memory reclaim` | Remove only twice-verified orphan vLLM offload mmap files. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `host docker-image` | Build, inspect, or remove a declared local Docker image. | `read` / `bounded` | - |
| `host docker-image build` | Build a declared local image with CPU and memory limits. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config` |
| `host docker-image inspect` | Read the platform and selected build labels of one cached image. | `read` / `bounded` | `--label` |
| `host docker-image remove` | Remove one unreferenced full image ID or digest. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config-home` |
| `host docker-build-cache` | Inspect or prune exact build-cache IDs with old recorded last use. | `read` / `bounded` | - |
| `host docker-build-cache inventory` | Inspect old build cache. | `read` / `bounded` | `--context`<br>`--builder`<br>`--before` |
| `host docker-build-cache prune` | Prune only twice-verified old regular build-cache IDs. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--context`<br>`--builder`<br>`--before` |
| `host docker-disk` | Inspect, compact, or restore the Docker Desktop data disk. | `read` / `bounded` | - |
| `host docker-disk compact` | Stop Docker Desktop and compact one exact data VHDX. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `host docker-disk restore` | Restore SOURCE TARGET with a target backup; --move consumes SOURCE. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--move` |
| `host wsl-config` | Render or update WSL configuration. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `host restart-docker` | Restart Docker Desktop. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `host reset-wsl` | Reset WSL. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `host reclaim` | Drop the WSL VM page cache. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--watch` |
| `doctor` | Check dependencies and configured health. | `read` / `bounded` | - |
| `upgrade` | Upgrade this CLI to the newest stable published release. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `topology` | Inspect and resolve deployment topology. | `read` / `bounded` | - |
| `topology show` | Show a validated topology summary. | `read` / `bounded` | - |
| `topology validate` | Validate a topology offline. | `read` / `bounded` | - |
| `topology resolve` | Resolve one canonical command against a topology. | `read` / `bounded` | - |
| `topology drift` | Compare the installed topology against a canonical fleet reference. | `read` / `bounded` | - |
| `topology validate-router-config` | Validate a router config against declared topology offline. | `read` / `bounded` | `--config` |
| `collectors` | Configure and inspect optional read-only collector adapters. | `read` / `bounded` | - |
| `collectors configure` | Validate and optionally write adapter configuration. | `mutate` / `bounded` | `--output`<br>`--confirm` |
| `collectors validate` | Validate adapter configuration without network access. | `read` / `bounded` | - |
| `collectors capabilities` | Report configured adapter capabilities offline. | `read` / `bounded` | - |
| `collectors inspect` | Perform one bounded read-only adapter inspection. | `read` / `bounded` | - |
| `dashboard` | Serve the authenticated Workbench or local telemetry dashboard. | `read` / `bounded` | - |
| `dashboard serve` | Serve the configured Anvil Workbench or packaged local dashboard. | `process` / `foreground` | `--host`<br>`--port`<br>`--auth-env`<br>`--workload-controller-url`<br>`--workload-expected-node`<br>`--workload-authorization-policy`<br>`--observatory-config` |
| `edge` | Own the Tailscale tailnet edge in front of the unchanged router. | `read` / `bounded` | - |
| `edge bundle` | Plan a portable tailnet model endpoint offline. | `read` / `bounded` | - |
| `edge bundle validate` | Validate a portable endpoint manifest offline. | `read` / `bounded` | `--manifest` |
| `edge bundle render` | Render Compose, Serve, and router fragments without applying. | `read` / `bounded` | `--manifest` |
| `edge render` | Render the tailscale serve invocations without applying. | `read` / `bounded` | - |
| `edge status` | Show serve mappings, flagging which this tool manages. | `read` / `bounded` | - |
| `edge up` | Apply the managed route map (additive; idempotent). | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `edge down` | Remove ONLY the mounts this tool manages. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `connect` | Manage authenticated API and browser access with Anvil Connect. | `read` / `bounded` | - |
| `connect native-agents-check` | Run finite local Agents checks without browser or email sign-in. | `mutate` / `bounded` | `--config`<br>`--dry-run`<br>`--confirm` |
| `connect native-agents` | Run the native Agents broker behind a managed TLS edge. | `process` / `bounded` | `--config` |
| `connect resources` | List declared browser services and copyable grant values. | `read` / `bounded` | `--manifest` |
| `connect hold` | Hold or release one resource at its local connector listener. | `mutate` / `bounded` | - |
| `connect hold status` | Show holds and any other rule blocking a connector listener. | `read` / `bounded` | `--manifest`<br>`--resource` |
| `connect hold apply` | Preview or reset new connections to one resource's listener. | `mutate` / `bounded` | `--manifest`<br>`--resource`<br>`--dry-run`<br>`--confirm` |
| `connect hold release` | Preview or remove only this command's hold for one resource. | `mutate` / `bounded` | `--manifest`<br>`--resource`<br>`--dry-run`<br>`--confirm` |
| `connect users` | Manage local accounts, service entitlements, enrollment codes and authentication backups. | `mutate` / `bounded` | - |
| `connect users list` | List local sign-in accounts (not Connect grants). | `read` / `bounded` | `--manifest` |
| `connect users show` | Show one local sign-in account (not Connect grants). | `read` / `bounded` | `--manifest` |
| `connect users create` | Create an account and request a password-setup email or private handoff. | `mutate` / `bounded` | `--manifest`<br>`--email`<br>`--role`<br>`--grant`<br>`--output`<br>`--dry-run`<br>`--confirm` |
| `connect users access` | Replace ALL browser grants, enable the account and revoke its Connect sessions. | `mutate` / `bounded` | `--manifest`<br>`--grant`<br>`--dry-run`<br>`--confirm` |
| `connect users memory` | Provision user memory banks, preserve browser grants and revoke Connect sessions. | `mutate` / `bounded` | `--manifest`<br>`--dry-run`<br>`--confirm` |
| `connect users memory-key` | Create or verify the personal API key for the configured user memory bank. | `mutate` / `bounded` | `--manifest`<br>`--dry-run`<br>`--confirm` |
| `connect users configure-memory` | Install protected user-bank settings; does not restart services. | `mutate` / `bounded` | `--manifest`<br>`--input`<br>`--dry-run`<br>`--confirm` |
| `connect users suspend` | Disable sign-in and revoke Connect browser and terminal sessions. | `mutate` / `bounded` | `--manifest`<br>`--dry-run`<br>`--confirm` |
| `connect users delete` | Remove the account and factors; retain backups and disabled authority history. | `mutate` / `bounded` | `--manifest`<br>`--dry-run`<br>`--confirm` |
| `connect users reset-password` | Request password setup; preserve groups, grants and registered factors. | `mutate` / `bounded` | `--manifest`<br>`--output`<br>`--dry-run`<br>`--confirm` |
| `connect users reset-mfa` | Remove passkeys and TOTP; suspend first for a lost or compromised device. | `mutate` / `bounded` | `--manifest`<br>`--dry-run`<br>`--confirm` |
| `connect users code` | Export a fresh enrollment code or setup link when using filesystem delivery. | `mutate` / `bounded` | `--manifest`<br>`--output`<br>`--dry-run`<br>`--confirm` |
| `connect users backup` | Back up all authentication accounts and factors. | `mutate` / `bounded` | `--manifest`<br>`--include-gateway`<br>`--scheduled`<br>`--dry-run`<br>`--confirm` |
| `connect users sync-roles` | Reconcile explicitly bound native application roles and session revocation. | `mutate` / `bounded` | `--manifest`<br>`--dry-run`<br>`--confirm` |
| `connect users sync-operators` | Reconcile the derived Connect-operator identity-provider group. | `mutate` / `bounded` | `--manifest`<br>`--dry-run`<br>`--confirm` |
| `connect users schedule` | Install the daily authentication and gateway backup timer. | `mutate` / `bounded` | `--manifest`<br>`--dry-run`<br>`--confirm` |
| `connect users deletion-schedule` | Install the periodic account-reconciliation worker. | `mutate` / `bounded` | `--manifest`<br>`--dry-run`<br>`--confirm` |
| `connect users process-deletions` | Reconcile native roles and operator access, then process one authorized deletion. | `mutate` / `bounded` | `--manifest`<br>`--dry-run`<br>`--confirm` |
| `connect users restore` | Restore authentication backup into a fresh directory without activating it. | `mutate` / `bounded` | `--input`<br>`--sha256`<br>`--destination`<br>`--dry-run`<br>`--confirm` |
| `connect qualify` | Run an isolated Connect qualification lane using saved local settings. | `process` / `bounded` | `--prepare-container`<br>`--lane`<br>`--config` |
| `connect validate` | Validate declarations and selected native components. | `read` / `bounded` | `--manifest`<br>`--service` |
| `connect native-authority` | Project fresh Connect grants for native Agents admission. | `mutate` / `bounded` | `--manifest`<br>`--resource`<br>`--output`<br>`--reader-gid`<br>`--dry-run`<br>`--confirm` |
| `connect native-memory-service` | Manage one OIDC-authenticated native Memory sidecar. | `mutate` / `bounded` | - |
| `connect native-memory-service install` | Preview or install and start the exact declared sidecar. | `mutate` / `bounded` | `--declaration`<br>`--dry-run`<br>`--confirm` |
| `connect native-memory-service status` | Verify the exact declared sidecar and authority schedule. | `read` / `bounded` | `--declaration` |
| `connect native-memory-service remove` | Preview or remove only the exact receipt-owned sidecar. | `mutate` / `bounded` | `--declaration`<br>`--dry-run`<br>`--confirm` |
| `connect render` | Preview or stage an owned configuration generation. | `mutate` / `bounded` | `--manifest`<br>`--dry-run`<br>`--confirm` |
| `connect up` | Preview or activate only the selected owned services. | `mutate` / `bounded` | `--manifest`<br>`--service`<br>`--services`<br>`--upgrade`<br>`--dry-run`<br>`--confirm` |
| `connect down` | Preview or stop only the selected owned services. | `mutate` / `bounded` | `--manifest`<br>`--service`<br>`--dry-run`<br>`--confirm` |
| `connect status` | Inspect owned service state without claiming origin readiness. | `read` / `bounded` | `--manifest`<br>`--service` |
| `connect doctor` | Check declared paths, components, and ownership. | `read` / `bounded` | `--manifest`<br>`--service` |
| `connect logs` | Read bounded service event metadata. | `read` / `bounded` | `--manifest`<br>`--service`<br>`--tail` |
| `connect init` | Initialize an authority or enroll a connector explicitly. | `mutate` / `bounded` | `--manifest`<br>`--service`<br>`--bundle`<br>`--dry-run`<br>`--confirm` |
| `connect identity` | Read the public fingerprint of a declared connector. | `read` / `bounded` | `--manifest`<br>`--service` |
| `connect admin` | Send a declared request to the local gateway authority. | `mutate` / `bounded` | `--manifest`<br>`--request`<br>`--output`<br>`--dry-run`<br>`--confirm` |
| `connect keygen` | Create a private key for a declared local SDK forwarder. | `mutate` / `bounded` | `--manifest`<br>`--service`<br>`--output`<br>`--dry-run`<br>`--confirm` |
| `connect backup` | Back up the stopped gateway authority to a private file. | `mutate` / `bounded` | `--manifest`<br>`--output`<br>`--dry-run`<br>`--confirm` |
| `connect restore` | Restore fenced authority into a fresh private directory. | `mutate` / `bounded` | `--manifest`<br>`--input`<br>`--destination`<br>`--sha256`<br>`--native-sha256`<br>`--dry-run`<br>`--confirm` |
| `connect migration` | Preview Observatory access at one canonical origin. | `read` / `bounded` | `--manifest`<br>`--observatory-config`<br>`--resource` |
| `connect edge-status` | Compare declared resources with the live Cloudflare edge. | `read` / `bounded` | `--manifest`<br>`--edge-config` |
| `connect edge-apply` | Apply declared DNS records and tunnel ingress rules through Cloudflare. | `mutate` / `bounded` | `--manifest`<br>`--edge-config`<br>`--retire-orphans`<br>`--dry-run`<br>`--confirm` |
| `connect extend` | Extend one enrolled connector with newly declared resources. | `mutate` / `bounded` | `--manifest`<br>`--service`<br>`--dry-run`<br>`--confirm` |
| `workbench` | Build Workbench runners and manage the optional companion hub. | `read` / `bounded` | - |
| `workbench jev` | Configure and request explicitly attributed optional Jev advice. | `read` / `bounded` | - |
| `workbench jev setup` | Record an installed trusted Anvil bridge without enabling cloud calls. | `mutate` / `bounded` | `--anvil-binary`<br>`--confirm` |
| `workbench jev status` | Show Jev policy without credentials or network access. | `read` / `bounded` | - |
| `workbench jev enable` | Enable one named optional capability with explicit cloud export permission. | `mutate` / `bounded` | `--allow-api`<br>`--allow-export`<br>`--confirm` |
| `workbench jev disable` | Stop new calls globally or for one named capability. | `mutate` / `bounded` | `--confirm` |
| `workbench jev advise` | Request advice on selected JSON without changing a resource or task. | `read` / `bounded` | `--input`<br>`--allow-export`<br>`--no-jev` |
| `workbench build` | Build the Workbench hub image from the local companion checkout. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--source`<br>`--image`<br>`--runner` |
| `workbench pi-egress` | Approve or remove the isolated Pi provider gateway policy. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config`<br>`--provider`<br>`--remove` |
| `workbench pi-storage` | Provision and verify the bounded Pi runner storage pool. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config` |
| `workbench pi-web-install` | Install the pinned Pi Web session UI service on loopback. | `mutate` / `bounded` | `--dry-run`<br>`--confirm`<br>`--config` |
| `workbench pi-web-up` | Start the managed Pi Web session UI service. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `workbench pi-web-down` | Stop the managed Pi Web session UI service. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `workbench pi-web-status` | Show the managed Pi Web service state and loopback readiness. | `read` / `bounded` | `--config` |
| `workbench pi-web-logs` | Read bounded managed Pi Web service journal logs. | `read` / `bounded` | `--config`<br>`--tail` |
| `workbench up` | Start the private Workbench hub, Postgres, and Neo4j projection. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `workbench down` | Stop the Workbench hub stack while preserving its named data volumes. | `mutate` / `bounded` | `--dry-run`<br>`--confirm` |
| `workbench status` | Show the bounded Docker Compose service status for Workbench. | `read` / `bounded` | - |
| `workbench logs` | Read bounded Workbench hub stack logs. | `read` / `bounded` | - |
| `workflows` | Operate approved propagation through the authenticated owner. | `read` / `bounded` | - |
| `workflows capabilities` | Require the installed owner to expose this release's complete contract. | `read` / `bounded` | - |
| `workflows start` | Accept one approved propagation contract. | `mutate` / `bounded` | `--approval-ref`<br>`--request-id`<br>`--confirm` |
| `workflows status` | Read complete owner and workflow progress. | `read` / `bounded` | `--intent-id` |
| `workflows resume` | Resume retained work under the same approved revision. | `mutate` / `bounded` | `--intent-id`<br>`--expected-digest`<br>`--confirm` |
| `workflows cancel` | Request cancellation of retained work. | `mutate` / `bounded` | `--intent-id`<br>`--expected-digest`<br>`--confirm` |
| `workflows deployment` | Inspect pinned release artifacts and installed owner profile. | `read` / `bounded` | - |
| `workflows deployment preview` | Verify local release bytes without installation. | `read` / `bounded` | `--profile` |
| `workflows deployment verify` | Compare pinned release and installed owner profile. | `read` / `bounded` | `--profile` |
| `workflows recovery` | Inspect isolated recovery evidence through the owner. | `read` / `bounded` | - |
| `workflows recovery cancel` | Reconcile a revoked original job with proven empty native custody. | `mutate` / `bounded` | `--intent-id`<br>`--job-id`<br>`--expected-digest`<br>`--confirm` |
| `workflows recovery verify` | Read verified isolated-restore evidence. | `read` / `bounded` | `--profile` |
| `workflows recovery snapshot-journal` | Copy the guarded native operation journal for encrypted backup. | `mutate` / `bounded` | `--profile`<br>`--output`<br>`--confirm` |
<!-- END GENERATED CLI MANIFEST INDEX -->

## Migration from legacy commands

The co-located managed aggregate is now `anvil-serving voice up` and
`anvil-serving voice down`. The remaining removed module-level voice paths
retain actionable replacements:

| Removed path | Replacement |
| --- | --- |
| `anvil-serving voice start` | `anvil-serving voice audio up` |
| `anvil-serving voice stop` | `anvil-serving voice audio down` |
| `anvil-serving voice run` | `anvil-serving voice proxy run` |
| `anvil-serving voice bridge` | `anvil-serving voice proxy bridge` |

Split-host deployments must operate the audio and proxy owners explicitly;
the aggregate refuses to compose lifecycle operations across hosts.

## Related references

- [Configuration](CONFIGURATION.md)
- [Getting started](GETTING-STARTED.md)
- [Troubleshooting](TROUBLESHOOTING.md)
- [Operator playbooks](OPERATOR-PLAYBOOKS.md)
- [Terminology](TERMINOLOGY.md)

"""Canonical Anvil Serving product families and operator journeys.

This module is deliberately independent of the command registry.  The CLI,
manifest, documentation checks, and other callers can consume the same bounded
catalog without importing operational handlers or reading operator state.
"""

from __future__ import annotations

from dataclasses import dataclass


CATALOG_SCHEMA_VERSION = "anvil-serving.product-families/v1"


def _umbrella_data() -> dict[str, str]:
    """Return the stable umbrella object shared by every catalog response."""
    return {
        "name": "Anvil Serving",
        "promise": (
            "Operate, qualify, and expose local AI capabilities through explicit, "
            "reviewable contracts."
        ),
        "boundary": (
            "Anvil Serving never infers a caller's intent, silently substitutes a model, "
            "auto-promotes evidence, or moves an operation outside declared ownership."
        ),
    }


@dataclass(frozen=True)
class JourneyStep:
    """One ordered, user-visible step through a product family."""

    stage: str
    intent: str
    cli: str
    outcome: str

    def as_dict(self) -> dict[str, str]:
        return {
            "stage": self.stage,
            "intent": self.intent,
            "cli": self.cli,
            "outcome": self.outcome,
        }


@dataclass(frozen=True)
class ProductFamily:
    """One stable product boundary inside the Anvil Serving umbrella."""

    id: str
    name: str
    promise: str
    boundary: str
    commands: tuple[str, ...]
    docs_anchor: str
    journey: tuple[JourneyStep, ...]

    def as_dict(self, *, include_journey: bool = True) -> dict[str, object]:
        data: dict[str, object] = {
            "id": self.id,
            "name": self.name,
            "promise": self.promise,
            "boundary": self.boundary,
            "commands": list(self.commands),
            "docs_anchor": self.docs_anchor,
        }
        if include_journey:
            data["journey"] = [step.as_dict() for step in self.journey]
        return data


PRODUCT_FAMILIES = (
    ProductFamily(
        id="model-serving",
        name="Model Serving",
        promise="Discover, pin, start, inspect, switch, and stop local model serves.",
        boundary=(
            "Owns model artifacts, recipes, serve lifecycle, and reservations; it does "
            "not choose a capability for callers or promote a candidate automatically."
        ),
        commands=("init", "models", "serves"),
        docs_anchor="docs/PRODUCT-FAMILIES.md#model-serving",
        journey=(
            JourneyStep(
                "initialize",
                "Create the private operator scaffold, then export ANVIL_SERVING_HOME=<OPERATOR_HOME> "
                "so every later command reads it.",
                "anvil-serving init --out-dir <OPERATOR_HOME>",
                "A reviewable host-local configuration scaffold exists outside the public repo.",
            ),
            JourneyStep(
                "select",
                "Inspect pinned, reproducible model recipes.",
                "anvil-serving models recipes list",
                "Candidate identities and activation roles are visible before lifecycle work.",
            ),
            JourneyStep(
                "preview",
                "Validate a declared serve group without starting it.",
                "anvil-serving serves up --group <GROUP> --dry-run",
                "The exact lifecycle and reservation plan is available for review.",
            ),
            JourneyStep(
                "apply",
                "Start only the reviewed serve group.",
                "anvil-serving serves up --group <GROUP> --confirm",
                "Managed services start under the declared manifest and ownership contract.",
            ),
            JourneyStep(
                "observe",
                "Inspect managed serve state.",
                "anvil-serving serves status",
                "Readiness and ownership are visible without changing routing or promotion state.",
            ),
        ),
    ),
    ProductFamily(
        id="capability-gateway",
        name="Capability Gateway",
        promise="Expose explicit capability aliases through one authenticated protocol boundary.",
        boundary=(
            "Owns auth, exact alias resolution, dialect translation, readiness, admission, "
            "streaming, and relay; it never classifies intent or selects a model semantically, "
            "and falls back to another tier only through one operator-declared unavailable redirect."
        ),
        commands=("router",),
        docs_anchor="docs/PRODUCT-FAMILIES.md#capability-gateway",
        journey=(
            JourneyStep(
                "preview",
                "Review router lifecycle against the declared topology.",
                "anvil-serving router up --dry-run",
                "The exact router service and configuration action is shown without mutation.",
            ),
            JourneyStep(
                "apply",
                "Start the authenticated gateway.",
                "anvil-serving router up --confirm",
                "The deployed router serves only explicitly configured routes.",
            ),
            JourneyStep(
                "observe",
                "Inspect the installed router and backing capability state.",
                "anvil-serving router status",
                "Router health is visible without changing alias bindings.",
            ),
            JourneyStep(
                "verify",
                "Exercise the caller-visible route contract.",
                "anvil-serving eval routed --help",
                "The routed acceptance workflow and required evidence inputs are explicit.",
            ),
        ),
    ),
    ProductFamily(
        id="evaluation-evidence",
        name="Evaluation & Evidence",
        promise="Prove functional compatibility and record comparison-safe benchmark evidence.",
        boundary=(
            "Owns preflight, routed acceptance, benchmarks, and durable evidence; results never "
            "change a serve, route, or promotion without a separate human-reviewed transaction."
        ),
        commands=("eval",),
        docs_anchor="docs/PRODUCT-FAMILIES.md#evaluation-evidence",
        journey=(
            JourneyStep(
                "plan",
                "Resolve a bounded functional gate for one declared serve without sending requests.",
                "anvil-serving eval preflight --tier <SERVE> --dry-run",
                "Endpoint, model, checks, and output contract are validated before execution.",
            ),
            JourneyStep(
                "qualify",
                "Run the independently defined endpoint checks.",
                "anvil-serving eval preflight --tier <SERVE> --confirm",
                "A concrete served configuration receives pass/fail evidence.",
            ),
            JourneyStep(
                "measure",
                "Choose the benchmark family appropriate to the claim.",
                "anvil-serving eval benchmark --help",
                "Capacity, quality, context, agentic, SWE, or multimodal evidence stays explicit.",
            ),
            JourneyStep(
                "review",
                "Inspect retained evidence before any promotion decision.",
                "anvil-serving eval benchmark evidence list",
                "Recorded runs can be compared without mutating serving state.",
            ),
        ),
    ),
    ProductFamily(
        id="anvil-forge",
        name="Anvil Forge",
        promise=(
            "Turn local ToS-clean session logs and project state into qualified, "
            "lineage-tracked LoRA adapters and candidate serve packages."
        ),
        boundary=(
            "Owns deterministic dataset pipelines, managed GPU maintenance windows, "
            "isolated LoRA training, adapter lineage registries, 3-arm A/B evaluation, "
            "and candidate FLARE/BF16 packaging; it never deploys to callers directly or "
            "bypasses human promotion gates."
        ),
        commands=("datasets", "forge"),
        docs_anchor="docs/PRODUCT-FAMILIES.md#anvil-forge",
        journey=(
            JourneyStep(
                "extract-dataset",
                "Preview deterministic extraction, filtering, and FLARE SFT dataset export.",
                "anvil-serving datasets run --config <FILE> --dry-run",
                "Dataset source counts and filter pipeline invariants are checked without disk writes.",
            ),
            JourneyStep(
                "snapshot-gpu",
                "Capture local GPU memory, host RAM, and running managed recipe containers.",
                "anvil-serving forge maintenance snapshot --json",
                "Current serving custody is visible before scheduling exclusive GPU work.",
            ),
            JourneyStep(
                "train-adapter",
                "Preview declarative LoRA training inside an optional maintenance window.",
                "anvil-serving forge train run --config <FILE> --dry-run",
                "Manifest SHA-256, worker arguments, and restoration steps are validated offline.",
            ),
            JourneyStep(
                "track-adapters",
                "List registered LoRA adapters and their artifact checksums.",
                "anvil-serving forge adapters list",
                "Candidate, qualified, promoted, and retired lineage stays auditable on disk.",
            ),
            JourneyStep(
                "evaluate-adapter",
                "Preview a 3-arm deterministic A/B evaluation across base, LoRA, and live serve.",
                "anvil-serving forge eval run --config <FILE> --dry-run",
                "Task-pack integrity, deterministic graders, and serve restoration plan are verified.",
            ),
            JourneyStep(
                "package-candidate",
                "Preview offline LoRA weight merge, Ignition NVFP4/CSF export, and candidate recipe emission.",
                "anvil-serving forge package run --config <FILE> --dry-run",
                "Isolated candidate-recipe output and preflight plan are verified without altering promoted serves.",
            ),
        ),
    ),
    ProductFamily(
        id="anvil-voice",
        name="Anvil Voice",
        promise="Operate qualified STT, TTS, and realtime voice paths as one explicit domain.",
        boundary=(
            "Owns audio serve and realtime-proxy lifecycle plus voice qualification; it does not "
            "move models to undeclared hosts or hide split-host ownership behind fallback."
        ),
        commands=("voice",),
        docs_anchor="docs/PRODUCT-FAMILIES.md#anvil-voice",
        journey=(
            JourneyStep(
                "validate",
                "Validate an explicit voice profile.",
                "anvil-serving voice profiles validate --profile <PROFILE>",
                "Audio routes and lifecycle ownership are checked before startup.",
            ),
            JourneyStep(
                "preview-audio",
                "Review STT/TTS lifecycle on the resource owner.",
                "anvil-serving voice audio up --profile <PROFILE> --dry-run",
                "The bounded audio-serve action is visible without starting models.",
            ),
            JourneyStep(
                "preview-proxy",
                "Review the realtime proxy lifecycle separately.",
                "anvil-serving voice proxy up --profile <PROFILE> --dry-run",
                "Split-host proxy ownership remains explicit.",
            ),
            JourneyStep(
                "observe",
                "Inspect the running audio path.",
                "anvil-serving voice audio status --profile <PROFILE>",
                "Managed STT/TTS status is reported without changing the route.",
            ),
            JourneyStep(
                "qualify",
                "Select the voice benchmark appropriate to the claim.",
                "anvil-serving voice benchmark --help",
                "Latency and quality claims require retained, independent evidence.",
            ),
        ),
    ),
    ProductFamily(
        id="anvil-media",
        name="Anvil Media",
        promise="Run bounded named image and video workflows with durable jobs and artifacts.",
        boundary=(
            "Owns workflow validation, job state, cancellation, reconciliation, qualification, "
            "and opaque artifacts; callers cannot submit raw backend graphs, paths, installs, "
            "placement choices, or fallback lists."
        ),
        commands=("media",),
        docs_anchor="docs/PRODUCT-FAMILIES.md#anvil-media",
        journey=(
            JourneyStep(
                "discover",
                "List named workflows and their qualification-gated availability.",
                "anvil-serving media capabilities",
                "Callers see explicit workflow ids, versions, schemas, profiles, and blockers.",
            ),
            JourneyStep(
                "inventory",
                "Verify exact pinned worker assets before execution.",
                "anvil-serving media bundle inventory <WORKFLOW> --version <VERSION> --models-volume <VOLUME>",
                "Missing or mismatched model assets fail closed without modifying the worker.",
            ),
            JourneyStep(
                "validate",
                "Validate one workflow against its selected backend.",
                "anvil-serving media workflow validate <WORKFLOW> --version <VERSION> --backend-url <URL>",
                "Runtime compatibility is checked without accepting a raw workflow graph.",
            ),
            JourneyStep(
                "preview",
                "Review a bounded submission without creating work.",
                "anvil-serving media workflow run <WORKFLOW> --version <VERSION> --parameters <JSON> --principal <ID> --backend-url <URL> --dry-run",
                "The exact named workflow and parameter binding is available for review.",
            ),
            JourneyStep(
                "observe",
                "Inspect the durable job and its opaque artifact metadata.",
                "anvil-serving media job status <JOB_ID> --principal <ID>",
                "Progress, terminal state, and artifact identity survive caller disconnects.",
            ),
        ),
    ),
    ProductFamily(
        id="anvil-scribe",
        name="Anvil Scribe",
        promise=(
            "Record dictation first, then rewrite it on demand with saved profiles, keeping the "
            "raw transcript and every rewrite in a private history."
        ),
        boundary=(
            "Owns the capture API, the memo store, rewrite profiles and the target allowlist; it "
            "transcribes and rewrites only through the gateway with a route-bound key, never calls "
            "a model serve directly, and its store never feeds training or evaluation."
        ),
        commands=("scribe",),
        docs_anchor="docs/PRODUCT-FAMILIES.md#anvil-scribe",
        journey=(
            JourneyStep(
                "validate",
                "Check the Scribe config and its references offline.",
                "anvil-serving scribe validate",
                "A missing key or login allowlist, or a non-loopback bind, fails before anything binds.",
            ),
            JourneyStep(
                "grant",
                "Review the route-bound device key Scribe needs.",
                "anvil-serving router keys create --help",
                "The key names one STT route and the chat aliases its rewrite targets use.",
            ),
            JourneyStep(
                "preview",
                "Review the managed Scribe container start.",
                "anvil-serving serves up scribe --manifest <OPERATOR_HOME>/serves.scribe.toml --dry-run",
                "The exact Compose action is visible before the loopback service starts.",
            ),
            JourneyStep(
                "observe",
                "Inspect the running Scribe container.",
                "anvil-serving serves status --manifest <OPERATOR_HOME>/serves.scribe.toml",
                "Container state and health are reported without reading memos.",
            ),
        ),
    ),
    ProductFamily(
        id="anvil-agent",
        name="Anvil Agent",
        promise=(
            "Talk to your own agents from smart glasses and read their replies on the HUD, and let "
            "those agents show cards, run a teleprompter or ask you a question through one MCP tool."
        ),
        boundary=(
            "Owns the glasses turn API, the bounded glasses event queue and the memomind_glasses MCP "
            "tool; it transcribes only through the gateway with a route-bound key, holds agent "
            "credentials server-side, stores no turns, and never opens a microphone without the "
            "wearer's press."
        ),
        commands=("agent",),
        docs_anchor="docs/PRODUCT-FAMILIES.md#anvil-agent",
        journey=(
            JourneyStep(
                "validate",
                "Check the Anvil Agent config and its references offline.",
                "anvil-serving agent validate",
                "A missing key, login allowlist or backend credential, or a non-loopback bind, fails "
                "before anything binds.",
            ),
            JourneyStep(
                "grant",
                "Review the route-bound device key Anvil Agent needs for speech.",
                "anvil-serving router keys create --help",
                "The key names one STT route and only the transcription path.",
            ),
            JourneyStep(
                "preview",
                "Review the managed Anvil Agent container start.",
                "anvil-serving serves up agent --manifest <OPERATOR_HOME>/serves.agent.toml --dry-run",
                "The exact Compose action is visible before the loopback service starts.",
            ),
            JourneyStep(
                "observe",
                "Inspect the running Anvil Agent container.",
                "anvil-serving serves status --manifest <OPERATOR_HOME>/serves.agent.toml",
                "Container state and health are reported without reading turns.",
            ),
        ),
    ),
    ProductFamily(
        id="anvil-memory",
        name="Anvil Memory",
        promise="Enroll people and bots, inspect protected banks and manage scoped access.",
        boundary="The serving owner controls grants; management does not itself grant access to bank content.",
        commands=("memory",),
        docs_anchor="docs/HINDSIGHT.md#owner-commands",
        journey=(
            JourneyStep("inspect", "Inspect banks and recovery state.", "sudo anvil-serving memory bank show",
                        "The owner receives bounded bank and receipt metadata."),
            JourneyStep("outbox", "Inspect uncertain sends as the queue owner.", "sudo anvil-serving memory outbox show --queue <PATH>",
                        "Only the receipt, bank and intent digest are displayed."),
            JourneyStep("settle", "Review one uncertain send.", "sudo anvil-serving memory outbox settle --queue <PATH> --receipt <ID> --proof <PATH>",
                        "The owner checks the native evidence and confirms the exact digest without replay."),
            JourneyStep("publish", "Review a scoped recipe.", "sudo anvil-serving memory notes publish --recipe <ID>",
                        "The owner can enable or suspend a publication. Connect approval remains separate."),
            JourneyStep("check", "Check a named set through its governed client.", "sudo anvil-serving memory bank check --set <ID>",
                        "The check uses a separate device credential and does not read content as owner."),
            JourneyStep("enroll", "Preview protected enrollment.", "sudo anvil-serving memory bank create --principal <ID>",
                        "The owner verifies identity, bank, readers and protection before confirming."),
            JourneyStep("access", "Inspect effective grants.", "sudo anvil-serving memory access show",
                        "Access is explained without exposing memory contents."),
            JourneyStep("grant", "Preview a bounded grant.", "sudo anvil-serving memory access grant --bank <ID> --principal <ID> --for 2h",
                        "The owner reviews an exact receipt before confirmation."),
            JourneyStep("extend", "Review an active temporary grant and choose a later deadline.", "sudo anvil-serving memory access extend",
                        "The owner confirms one preserved grant identifier and its new absolute deadline."),
            JourneyStep("revoke", "Preview withdrawal of a grant.", "sudo anvil-serving memory access revoke --grant <ID>",
                        "The owner reviews an exact receipt before confirmation."),
            JourneyStep("transfer", "Preview a reviewed same-trust transfer.", "sudo anvil-serving memory notes transfer --plan <ID>",
                        "Recovery qualification can hold the transfer before export."),
        ),
    ),
    ProductFamily(
        id="anvil-connect",
        name="Anvil Connect",
        promise=(
            "Publish local browser surfaces through one self-hosted, authenticated edge "
            "with no application changes."
        ),
        boundary=(
            "Owns edge TLS, OIDC login, session admission, identity handoff, reverse-tunnel "
            "transport, and per-resource exposure contracts; it does not rewrite origins, bind "
            "an origin wider than loopback, expose a resource outside a rendered and activated "
            "declaration, or place identity under a hosted vendor."
        ),
        commands=("connect",),
        docs_anchor="docs/PRODUCT-FAMILIES.md#anvil-connect",
        journey=(
            JourneyStep(
                "validate",
                "Validate the closed deployment declaration offline.",
                "anvil-serving connect validate --manifest <PATH>",
                "Hosts, access profiles, methods, limits, and ownership are checked before anything renders.",
            ),
            JourneyStep(
                "render",
                "Render the declared edge configuration and review the exact file plan.",
                "anvil-serving connect render --manifest <PATH> --confirm",
                "Caddy, Authelia, gateway, and connector configuration stays reviewable and reversible.",
            ),
            JourneyStep(
                "activate",
                "Apply the rendered generation to selected managed targets.",
                "anvil-serving connect up --manifest <PATH> --service gateway --confirm",
                "Activation is a bounded transaction with rollback on failure.",
            ),
            JourneyStep(
                "enroll",
                "Enroll a connector and approve its fingerprint independently.",
                "anvil-serving connect init --manifest <PATH> --service connector:<ID> --bundle <FILE> --confirm",
                "Trust is established out of band: invitation, identity fingerprint, human approval.",
            ),
            JourneyStep(
                "administer",
                "Operate invitations, approvals, and principal resources through the admin boundary.",
                "anvil-serving connect admin --manifest <PATH> --request <FILE> --confirm",
                "Identity operations stay explicit, classified, and auditable.",
            ),
        ),
    ),
    ProductFamily(
        id="control-plane-fleet",
        name="Control Plane & Fleet",
        promise="Resolve ownership, dispatch bounded operations, and expose fleet-wide state.",
        boundary=(
            "Owns topology, controller/MCP dispatch, host repair, client integration, fleet "
            "visibility, and observability; it does not bypass resource owners, embed secrets, "
            "or turn SSH into the normal operation path."
        ),
        commands=(
            "fleet",
            "harness",
            "mcp",
            "controller",
            "host",
            "maintenance",
            "doctor",
            "upgrade",
            "topology",
            "collectors",
            "dashboard",
            "edge",
            "workbench",
            "workflows",
        ),
        docs_anchor="docs/PRODUCT-FAMILIES.md#control-plane-fleet",
        journey=(
            JourneyStep(
                "diagnose",
                "Check this install, its dependencies, and configured endpoint health.",
                "anvil-serving doctor",
                "Missing prerequisites and unreachable configured endpoints are named first.",
            ),
            JourneyStep(
                "validate",
                "Validate the public schema and private topology values offline.",
                "anvil-serving topology validate",
                "Ownership and transport declarations are checked before dispatch.",
            ),
            JourneyStep(
                "inspect-host",
                "Inspect the command host through the supported utility surface.",
                "anvil-serving host status",
                "Capacity and runtime state are visible without raw lifecycle commands.",
            ),
            JourneyStep(
                "inspect-controller",
                "Probe the typed remote-operation boundary.",
                "anvil-serving controller status",
                "Authentication and declared operation capabilities fail closed.",
            ),
            JourneyStep(
                "inspect-fleet",
                "Check package parity across declared hosts.",
                "anvil-serving fleet version",
                "Version skew, missing installs, and availability states are reported per host.",
            ),
            JourneyStep(
                "integrate",
                "Inspect agent-facing tools before syncing a client.",
                "anvil-serving mcp tools",
                "The bounded tool catalog is visible without granting lifecycle authority.",
            ),
        ),
    ),
)


_BY_ID = {family.id: family for family in PRODUCT_FAMILIES}
_BY_COMMAND = {command: family.id for family in PRODUCT_FAMILIES for command in family.commands}
_ALIASES = {
    "serving": "model-serving",
    "gateway": "capability-gateway",
    "evaluation": "evaluation-evidence",
    "eval": "evaluation-evidence",
    "forge": "anvil-forge",
    "datasets": "anvil-forge",
    "voice": "anvil-voice",
    "media": "anvil-media",
    "scribe": "anvil-scribe",
    "agent": "anvil-agent",
    "memory": "anvil-memory",
    "connect": "anvil-connect",
    "control": "control-plane-fleet",
    "fleet": "control-plane-fleet",
}


def family_for_id(value: str) -> ProductFamily:
    """Resolve a stable id or documented short alias to one family."""
    normalized = value.strip().casefold()
    family_id = _ALIASES.get(normalized, normalized)
    try:
        return _BY_ID[family_id]
    except KeyError:
        choices = ", ".join(family.id for family in PRODUCT_FAMILIES)
        raise ValueError(f"unknown product family {value!r}; choose one of: {choices}") from None


def family_id_for_command(root_command: str) -> str | None:
    """Return the family id for one root command, or ``None`` for discovery."""
    return _BY_COMMAND.get(root_command)


def family_name_for_command(root_command: str) -> str | None:
    family_id = family_id_for_command(root_command)
    return _BY_ID[family_id].name if family_id is not None else None


def validate_command_coverage(
    root_commands: tuple[str, ...], *, excluded: tuple[str, ...] = ()
) -> None:
    """Fail if the operational root surface is not partitioned exactly once."""
    declared = [command for family in PRODUCT_FAMILIES for command in family.commands]
    duplicates = sorted({command for command in declared if declared.count(command) > 1})
    expected = set(root_commands) - set(excluded)
    actual = set(declared)
    missing = sorted(expected - actual)
    unexpected = sorted(actual - expected)
    if duplicates or missing or unexpected:
        raise ValueError(
            "product-family command coverage mismatch: "
            f"duplicates={duplicates} missing={missing} unexpected={unexpected}"
        )


def catalog_data(*, include_journeys: bool = False) -> dict[str, object]:
    """Return the bounded, deterministic umbrella product catalog."""
    return {
        "schema_version": CATALOG_SCHEMA_VERSION,
        "umbrella": _umbrella_data(),
        "families": [
            family.as_dict(include_journey=include_journeys) for family in PRODUCT_FAMILIES
        ],
    }


def journey_data(family_id: str) -> dict[str, object]:
    """Return one complete ordered user journey."""
    family = family_for_id(family_id)
    return {
        "schema_version": CATALOG_SCHEMA_VERSION,
        "umbrella": _umbrella_data(),
        "family": family.as_dict(include_journey=True),
    }

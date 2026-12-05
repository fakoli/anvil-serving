"""Command declarations for the ``forge`` training and maintenance family."""

from .common import CONFIRM_OPTIONS
from .family import command_family
from .spec import CommandNode, _handler, _node, _option

_MAINTENANCE_OPTIONS = (
    _option("--config", value_name="PATH", summary="Optional maintenance-window TOML config."),
    _option("--recipe", value_name="MODEL", summary="Repeatable promoted recipe selector to manage."),
    _option("--container", value_name="NAME", summary="Optional container name paired with --recipe."),
    _option("--registry", value_name="PATH", summary="Optional serve-recipe registry TOML."),
    _option("--workload-cmd", value_name="CMD", summary="Bounded workload command string."),
    _option("--workload-cwd", value_name="PATH", summary="Working directory for the workload."),
    _option("--workload-timeout", value_name="SECONDS", summary="Workload timeout in seconds (1-86400)."),
    _option("--health-timeout", value_name="SECONDS", summary="Reload health timeout in seconds (1-3600)."),
    _option("--preflight-timeout", value_name="SECONDS", summary="Eval preflight timeout in seconds (1-3600)."),
    _option("--preflight-base-url", value_name="URL", summary="Optional 127.0.0.1 OpenAI-compatible base URL for preflight."),
    _option("--preflight-model", value_name="MODEL", summary="Model id paired with --preflight-base-url."),
    _option("--preflight-checks", value_name="LIST", summary="Comma-separated eval preflight checks (default: smoke)."),
    _option("--no-preflight", summary="Skip eval preflight verification after reload health succeeds."),
    _option("--receipt", value_name="PATH", summary="Atomic JSON receipt output path."),
)


_TRAIN_OPTIONS = (
    _option("--config", value_name="PATH", summary="Declarative LoRA training TOML config."),
    _option("--dataset-manifest", value_name="PATH", summary="Override dataset manifest.json path."),
    _option("--expected-manifest-sha256", value_name="HEX", summary="Pin expected SHA-256 digest of dataset manifest.json."),
    _option("--base-model", value_name="PATH", summary="Override base model directory path."),
    _option("--output-dir", value_name="PATH", summary="Override adapter and evidence output directory."),
    _option("--trainer-python", value_name="PATH", summary="Override external trainer Python executable."),
    _option("--maintenance-config", value_name="PATH", summary="Optional maintenance-window TOML config."),
    _option("--max-seq-len", value_name="TOKENS", summary="Override max sequence length (256-32768)."),
    _option("--epochs", value_name="N", summary="Override training epochs (1-50)."),
    _option("--dry-run-tokenize", summary="Validate worker tokenization only without loading model weights."),
)

_ADAPTER_LIST_OPTIONS = (
    _option("--registry", value_name="PATH", summary="Override adapter registry JSON path."),
    _option("--state", value_name="STATE", summary="Filter by lifecycle state (candidate, qualified, promoted, retired)."),
    _option("--base-model", value_name="MODEL", summary="Filter by base model identifier or path."),
)

_ADAPTER_INSPECT_OPTIONS = (
    _option("--registry", value_name="PATH", summary="Override adapter registry JSON path."),
    _option("--no-verify", summary="Skip recomputing SHA-256 checksums across adapter files."),
)

_ADAPTER_REGISTER_OPTIONS = (
    _option("--id", value_name="ID", summary="Unique adapter id slug."),
    _option("--adapter-dir", value_name="PATH", summary="Adapter directory path (optional with --training-receipt)."),
    _option("--base-model", value_name="MODEL", summary="Base model path or identifier."),
    _option("--base-model-revision", value_name="REV", summary="Expected base model revision."),
    _option("--family-preset", value_name="PRESET", summary="Model family LoRA target preset."),
    _option("--dataset-manifest", value_name="PATH", summary="Dataset manifest.json path."),
    _option("--dataset-manifest-sha256", value_name="HEX", summary="Expected SHA-256 digest of dataset manifest.json."),
    _option("--training-receipt", value_name="PATH", summary="Optional training-receipt.json for lineage verification."),
    _option("--state", value_name="STATE", summary="Initial lifecycle state (candidate, qualified, retired; default: candidate)."),
    _option("--notes", value_name="TEXT", summary="Optional registration notes."),
    _option("--overwrite", summary="Replace an existing adapter entry with the same --id."),
    _option("--registry", value_name="PATH", summary="Override adapter registry JSON path."),
)

_ADAPTER_RETIRE_OPTIONS = (
    _option("--reason", value_name="TEXT", summary="Reason for retiring this adapter."),
    _option("--registry", value_name="PATH", summary="Override adapter registry JSON path."),
)

_EVAL_COMMON_OPTIONS = (
    _option("--config", value_name="PATH", summary="Declarative A/B evaluation TOML config."),
    _option("--arms", value_name="LIST", summary="Comma-separated arms (live_serve,base_bf16,adapter_bf16)."),
    _option("--task-pack", value_name="PATH", summary="Override task pack JSON path."),
    _option("--output-dir", value_name="PATH", summary="Override evaluation output directory."),
    _option("--adapter-id", value_name="ID", summary="Override registered adapter id."),
    _option("--registry", value_name="PATH", summary="Override adapter registry JSON path."),
    _option("--maintenance-config", value_name="PATH", summary="Override maintenance window TOML config."),
    _option("--live-base-url", value_name="URL", summary="Override 127.0.0.1 live serve OpenAI base URL."),
    _option("--live-model", value_name="MODEL", summary="Override live serve model id."),
    _option("--reasoning-effort", value_name="EFFORT", summary="Override default reasoning effort."),
)

_EVAL_REPORT_OPTIONS = (
    _option("--summary", value_name="PATH", summary="Path to comparison-summary.json."),
)

_PACKAGE_COMMON_OPTIONS = (
    _option("--config", value_name="PATH", summary="Declarative FLARE packaging TOML config."),
    _option("--output-dir", value_name="PATH", summary="Override packaging output directory."),
    _option("--adapter-id", value_name="ID", summary="Override registered adapter id."),
    _option("--registry", value_name="PATH", summary="Override adapter registry JSON path."),
    _option("--candidate-recipe", value_name="PATH", summary="Override candidate recipe TOML output path."),
    _option("--export-format", value_name="FMT", summary="Override export format (flare_nvfp4_csf, merged_bf16)."),
    _option("--maintenance-config", value_name="PATH", summary="Override maintenance window TOML config."),
    _option("--run-preflight", summary="Run eval preflight against configured candidate endpoint without auto-promoting."),
    _option("--overwrite-candidate", summary="Overwrite an existing unpromoted candidate recipe TOML."),
)


@command_family(category="Forge")
def commands() -> CommandNode:
    return _node(
        "forge",
        "Manage GPU maintenance windows, LoRA training, and promotion workflows.",
        children=(
            _node(
                "maintenance",
                "Unload promoted serves cleanly via managed verbs, run bounded work, and guarantee restoration.",
                children=(
                    _node(
                        "snapshot",
                        "Capture GPU VRAM, host RAM, and running recipe state.",
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("maintenance", "snapshot"),
                        ),
                        docs_anchor="docs/cli/forge.md#maintenance-snapshot",
                    ),
                    _node(
                        "validate",
                        "Validate a maintenance-window configuration offline.",
                        options=_MAINTENANCE_OPTIONS,
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("maintenance", "validate"),
                        ),
                        docs_anchor="docs/cli/forge.md#maintenance-validate",
                    ),
                    _node(
                        "run",
                        "Run bounded GPU work inside a maintenance window with guaranteed restoration.",
                        options=CONFIRM_OPTIONS + _MAINTENANCE_OPTIONS,
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("maintenance", "run"),
                        ),
                        mutation_class="mutate",
                        docs_anchor="docs/cli/forge.md#maintenance-run",
                    ),
                ),
                docs_anchor="docs/cli/forge.md#maintenance",
            ),
            _node(
                "train",
                "Validate declarative LoRA configs, verify dataset digests, and run isolated training.",
                children=(
                    _node(
                        "validate",
                        "Validate a LoRA training config and verify pinned dataset manifest digests.",
                        options=_TRAIN_OPTIONS,
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("train", "validate"),
                        ),
                        docs_anchor="docs/cli/forge.md#train-validate",
                    ),
                    _node(
                        "run",
                        "Run declarative LoRA training in an isolated trainer Python environment.",
                        options=CONFIRM_OPTIONS + _TRAIN_OPTIONS,
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("train", "run"),
                        ),
                        mutation_class="mutate",
                        docs_anchor="docs/cli/forge.md#train-run",
                    ),
                ),
                docs_anchor="docs/cli/forge.md#train",
            ),
            _node(
                "adapters",
                "Track, verify, and retire LoRA adapters and their dataset/training lineage.",
                children=(
                    _node(
                        "list",
                        "List registered LoRA adapters.",
                        options=_ADAPTER_LIST_OPTIONS,
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("adapters", "list"),
                        ),
                        docs_anchor="docs/cli/forge.md#adapters-list",
                    ),
                    _node(
                        "inspect",
                        "Inspect a registered adapter and verify SHA-256 artifact integrity.",
                        options=_ADAPTER_INSPECT_OPTIONS,
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("adapters", "inspect"),
                        ),
                        docs_anchor="docs/cli/forge.md#adapters-inspect",
                    ),
                    _node(
                        "register",
                        "Register a LoRA adapter with verified SHA-256 digests and lineage.",
                        options=CONFIRM_OPTIONS + _ADAPTER_REGISTER_OPTIONS,
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("adapters", "register"),
                        ),
                        mutation_class="mutate",
                        docs_anchor="docs/cli/forge.md#adapters-register",
                    ),
                    _node(
                        "retire",
                        "Mark a registered LoRA adapter as retired.",
                        options=CONFIRM_OPTIONS + _ADAPTER_RETIRE_OPTIONS,
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("adapters", "retire"),
                        ),
                        mutation_class="mutate",
                        docs_anchor="docs/cli/forge.md#adapters-retire",
                    ),
                ),
                docs_anchor="docs/cli/forge.md#adapters",
            ),
            _node(
                "eval",
                "Validate and run 3-arm A/B evaluations with tamper-resistant grading.",
                children=(
                    _node(
                        "validate",
                        "Validate an A/B eval config, task pack, and optional adapter lineage.",
                        options=_EVAL_COMMON_OPTIONS,
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("eval", "validate"),
                        ),
                        docs_anchor="docs/cli/forge.md#eval-validate",
                    ),
                    _node(
                        "run",
                        "Run a 3-arm A/B evaluation across live_serve, base_bf16, and adapter_bf16.",
                        options=CONFIRM_OPTIONS + _EVAL_COMMON_OPTIONS,
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("eval", "run"),
                        ),
                        mutation_class="mutate",
                        docs_anchor="docs/cli/forge.md#eval-run",
                    ),
                    _node(
                        "report",
                        "Render a Markdown scorecard from comparison-summary.json.",
                        options=_EVAL_REPORT_OPTIONS,
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("eval", "report"),
                        ),
                        docs_anchor="docs/cli/forge.md#eval-report",
                    ),
                ),
                docs_anchor="docs/cli/forge.md#eval",
            ),
            _node(
                "package",
                "Merge LoRA weights, export candidate FLARE packages, and emit candidate serve recipes.",
                children=(
                    _node(
                        "validate",
                        "Validate a FLARE packaging config, adapter digests, and promotion guards.",
                        options=_PACKAGE_COMMON_OPTIONS,
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("package", "validate"),
                        ),
                        docs_anchor="docs/cli/forge.md#package-validate",
                    ),
                    _node(
                        "run",
                        "Execute offline weight merge, optional ignition export, and candidate recipe generation.",
                        options=CONFIRM_OPTIONS + _PACKAGE_COMMON_OPTIONS,
                        handler=_handler(
                            "anvil_serving.forge.cli",
                            attribute="run_cli",
                            argv_prefix=("package", "run"),
                        ),
                        mutation_class="mutate",
                        docs_anchor="docs/cli/forge.md#package-run",
                    ),
                ),
                docs_anchor="docs/cli/forge.md#package",
            ),
        ),
        docs_anchor="docs/cli/forge.md",
    )

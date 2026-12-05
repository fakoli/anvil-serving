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
        ),
        docs_anchor="docs/cli/forge.md",
    )

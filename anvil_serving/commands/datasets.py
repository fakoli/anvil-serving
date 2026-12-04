"""Command declarations for the ``datasets`` pipeline family."""

from .common import CONFIRM_OPTIONS
from .family import command_family
from .spec import CommandNode, _handler, _node, _option

_CONFIG_OPT = _option("--config", value_name="PATH", summary="Optional datasets TOML config.")
_SOURCES_OPT = _option("--sources", value_name="LIST", summary="Comma-separated sources (pi,hermes).")
_PI_DIR_OPT = _option("--pi-dir", value_name="PATH", summary="Override Pi sessions directory.")
_HERMES_DB_OPT = _option("--hermes-db", value_name="PATH", summary="Override Hermes state.db path.")
_OUT_DIR_OPT = _option("--out-dir", value_name="PATH", summary="Output directory for JSONL and manifest.")


@command_family(category="Datasets")
def commands() -> CommandNode:
    return _node(
        "datasets",
        "Extract, filter, and export local session logs for FLARE fine-tuning.",
        children=(
            _node(
                "plugins",
                "List built-in and configured dataset pipeline plugins.",
                options=(_CONFIG_OPT,),
                handler=_handler("anvil_serving.datasets.cli", attribute="run_cli", argv_prefix=("plugins",)),
                docs_anchor="docs/cli/datasets.md#plugins",
            ),
            _node(
                "validate",
                "Validate dataset pipeline configuration offline.",
                options=(
                    _CONFIG_OPT,
                    _SOURCES_OPT,
                    _PI_DIR_OPT,
                    _HERMES_DB_OPT,
                    _OUT_DIR_OPT,
                ),
                handler=_handler("anvil_serving.datasets.cli", attribute="run_cli", argv_prefix=("validate",)),
                docs_anchor="docs/cli/datasets.md#validate",
            ),
            _node(
                "run",
                "Run deterministic extraction, filtering, and FLARE SFT export.",
                options=CONFIRM_OPTIONS + (
                    _CONFIG_OPT,
                    _SOURCES_OPT,
                    _PI_DIR_OPT,
                    _HERMES_DB_OPT,
                    _OUT_DIR_OPT,
                    _option("--limit", value_name="N", summary="Max sessions per source."),
                    _option("--val-percent", value_name="N", summary="Validation split percentage (0-100)."),
                    _option("--engine", value_name="auto|rust|python", summary="Batch execution engine."),
                    _option(
                        "--exec-plugin",
                        value_name="PATH",
                        summary="Attach an external anvil.dataset.plugin/v1 executable.",
                    ),
                ),
                handler=_handler("anvil_serving.datasets.cli", attribute="run_cli", argv_prefix=("run",)),
                mutation_class="mutate",
                docs_anchor="docs/cli/datasets.md#run",
            ),
            _node(
                "inspect",
                "Inspect a generated dataset manifest.json artifact.",
                options=(
                    _option("--manifest", value_name="PATH", summary="Path to dataset manifest.json."),
                ),
                handler=_handler("anvil_serving.datasets.cli", attribute="run_cli", argv_prefix=("inspect",)),
                docs_anchor="docs/cli/datasets.md#inspect",
            ),
        ),
        docs_anchor="docs/cli/datasets.md",
    )

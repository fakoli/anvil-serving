"""Command declarations for the harness family."""

from .family import command_family
from .common import CONFIRM_OPTIONS
from .spec import CommandNode, _handler, _node, _option, _remote, _resource_node


@command_family(category="Control plane & integrations")
def commands() -> CommandNode:
    return _node(
        "harness",
        "Manage harness integration.",
        children=(
            _node(
                "memory-import",
                "Preview or import explicitly listed curated Markdown into Hindsight.",
                handler=_handler(
                    "anvil_serving.memory_import", attribute="dispatch",
                    argv_prefix=(),
                    forward_confirm_flag=True,
                ),
                options=(
                    _option("--config", summary="Exact TOML import configuration.", value_name="PATH"),
                    _option("--confirm", summary="Confirm the guarded import.", requires_confirmation=True),
                ),
                mutation_class="mutate",
            ),
            _node(
                "context-pack",
                "Prepare specs and manage opt-in turn-1 repository context packs for Pi, OMP, and Hermes.",
                children=(
                    _node(
                        "spec",
                        "Preview or create a mode-0600 commit-pinned spec JSON.",
                        handler=_handler(
                            "anvil_serving.context_pack_install",
                            attribute="dispatch",
                            argv_prefix=("spec",),
                            forward_confirm_flag=True,
                        ),
                        options=(
                            _option("--repo", summary="Path to the Git repository.", value_name="PATH"),
                            _option("--out", summary="Destination path for the mode-0600 spec JSON.", value_name="PATH"),
                            _option("--collection", summary="Collection slug.", value_name="NAME"),
                            _option("--revision", summary="Git commit or ref (defaults to HEAD).", value_name="REV"),
                            _option("--prefix", summary="Tracked path prefix to include (repeatable).", value_name="PATH"),
                            _option("--epoch", summary="Permission epoch integer.", value_name="N"),
                            _option("--max-files", summary="Maximum tracked files.", value_name="N"),
                            _option("--confirm", summary="Write the spec file.", requires_confirmation=True),
                        ),
                        mutation_class="mutate",
                    ),
                    _node(
                        "install",
                        "Preview or install the context-pack extension/plugin for Pi, OMP, and/or Hermes.",
                        handler=_handler(
                            "anvil_serving.context_pack_install",
                            attribute="dispatch",
                            argv_prefix=("install",),
                            forward_confirm_flag=True,
                        ),
                        options=(
                            _option("--harness", summary="pi, omp, hermes, comma-separated list, or all.", value_name="NAME"),
                            _option("--spec", summary="Absolute path to an approved spec JSON.", value_name="PATH"),
                            _option("--enable", summary="Set enabled=true in config.json (requires --spec)."),
                            _option("--strategy", summary="Retrieval strategy (v1, v3, v4, v5).", value_name="STRATEGY"),
                            _option("--python", summary="Python interpreter path.", value_name="PATH"),
                            _option("--pythonpath", summary="PYTHONPATH containing anvil_serving.", value_name="PATH"),
                            _option("--timeout-ms", summary="Lookup timeout in ms (max 1500).", value_name="MS"),
                            _option("--target-dir", summary="Override install directory (single --harness only).", value_name="PATH"),
                            _option("--confirm", summary="Write extension/plugin files.", requires_confirmation=True),
                        ),
                        mutation_class="mutate",
                    ),
                    _node(
                        "enable",
                        "Enable context-pack in installed harness config(s).",
                        handler=_handler(
                            "anvil_serving.context_pack_install",
                            attribute="dispatch",
                            argv_prefix=("enable",),
                            forward_confirm_flag=True,
                        ),
                        options=(
                            _option("--harness", summary="pi, omp, hermes, comma-separated list, or all.", value_name="NAME"),
                            _option("--spec", summary="Spec JSON path (required if unset in config.json).", value_name="PATH"),
                            _option("--target-dir", summary="Override install directory (single --harness only).", value_name="PATH"),
                            _option("--confirm", summary="Write config.json.", requires_confirmation=True),
                        ),
                        mutation_class="mutate",
                    ),
                    _node(
                        "disable",
                        "Disable context-pack in installed harness config(s).",
                        handler=_handler(
                            "anvil_serving.context_pack_install",
                            attribute="dispatch",
                            argv_prefix=("disable",),
                            forward_confirm_flag=True,
                        ),
                        options=(
                            _option("--harness", summary="pi, omp, hermes, comma-separated list, or all.", value_name="NAME"),
                            _option("--spec", summary="Optional spec JSON path to retain.", value_name="PATH"),
                            _option("--target-dir", summary="Override install directory (single --harness only).", value_name="PATH"),
                            _option("--confirm", summary="Write config.json.", requires_confirmation=True),
                        ),
                        mutation_class="mutate",
                    ),
                    _node(
                        "status",
                        "Show read-only context-pack status for Pi, OMP, and/or Hermes.",
                        handler=_handler(
                            "anvil_serving.context_pack_install",
                            attribute="dispatch",
                            argv_prefix=("status",),
                        ),
                        options=(
                            _option("--harness", summary="pi, omp, hermes, comma-separated list, or all.", value_name="NAME"),
                            _option("--target-dir", summary="Override install directory (single --harness only).", value_name="PATH"),
                        ),
                        mutation_class="read",
                    ),
                ),
            ),
            _node(
                "sync",
                "Synchronize harness configuration",
                children=(
                    _resource_node(
                        "openclaw",
                        "Synchronize harness configuration for OpenClaw.",
                        "anvil_serving.harness",
                        role="gateway",
                        options=CONFIRM_OPTIONS,
                        mutation="mutate",
                        remote_operation=_remote(
                            "openclaw_sync",
                            confirmed=(("confirm", True),),
                            allowed=(
                                "config",
                                "base_url",
                                "api_key_env",
                                "out",
                                "overwrite",
                                "voice",
                                "voice_realtime_url",
                                "voice_model",
                                "voice_api_key_env",
                                "dry_run",
                            ),
                        ),
                    ),
                    _resource_node(
                        "clients",
                        "Reconcile OpenClaw, Hermes profiles, and Pi from authenticated router metadata.",
                        "anvil_serving.harness",
                        role="gateway",
                        options=CONFIRM_OPTIONS,
                        mutation="mutate",
                        remote_operation=_remote(
                            "client_catalog_sync",
                            confirmed=(("confirm", True),),
                            allowed=(
                                "base_url",
                                "api_key_env",
                                "clients",
                                "expected_config_sha256", "align_compaction_reserve",
                                "pi_exclude_aliases", "openclaw_exclude_aliases",
                                "openclaw_allow_aliases",
                                "openclaw_config",
                                "hermes_config",
                                "hermes_bin",
                                "hermes_home",
                                "hermes_profiles",
                                "pi_models",
                                "pi_settings",
                                "state_path",
                                "backup_root",
                                "restart_openclaw_on_change",
                                "restart_hermes_on_change",
                                "timeout_seconds",
                                "dry_run",
                            ),
                        ),
                    ),
                    _resource_node(
                        "hermes-media",
                        "Install the narrow Anvil media MCP and packaged Hermes skill.",
                        "anvil_serving.harness",
                        role="gateway",
                        options=CONFIRM_OPTIONS,
                        mutation="mutate",
                        remote_operation=_remote(
                            "hermes_media_sync",
                            confirmed=(("confirm", True),),
                            allowed=(
                                "hermes_bin",
                                "hermes_home",
                                "hermes_profiles",
                                "skill_path",
                                "backup_root",
                                "anvil_command",
                                "mcp_url_env",
                                "token_env",
                                "restart_hermes_on_change",
                                "timeout_seconds",
                                "dry_run",
                            ),
                        ),
                    ),
                    _resource_node(
                        "pi-media",
                        "Withdraw Pi's owned direct Anvil media MCP entry.",
                        "anvil_serving.harness",
                        role="gateway",
                        options=CONFIRM_OPTIONS,
                        mutation="mutate",
                    ),
                ),
            ),
            _node(
                "restart",
                "Restart the harness",
                children=(
                    _resource_node(
                        "openclaw",
                        "Restart the harness for OpenClaw.",
                        "anvil_serving.harness",
                        role="gateway",
                        options=CONFIRM_OPTIONS,
                        mutation="mutate",
                        recovery=True,
                        remote_operation=_remote(
                            "openclaw_gateway_restart",
                            confirmed=(("confirm", True),),
                            allowed=("dry_run", "timeout_seconds"),
                        ),
                    ),
                ),
            ),
            _node(
                "status",
                "Show harness status",
                children=(
                    _resource_node(
                        "openclaw",
                        "Show harness status for OpenClaw.",
                        "anvil_serving.harness",
                        role="gateway",
                        remote_operation=_remote(
                            "openclaw_gateway_status",
                            allowed=("timeout_seconds", "max_output_bytes"),
                        ),
                    ),
                ),
            ),
        ),
        docs_anchor="docs/cli/control-plane.md#harness",
    )

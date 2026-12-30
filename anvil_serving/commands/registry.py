"""Deterministic assembly for the modular command registry."""

from __future__ import annotations

from dataclasses import replace

from .agent import commands as agent_commands
from .connect import commands as connect_commands
from .control_plane import commands as control_plane_commands
from .datasets import commands as datasets_commands
from .eval import commands as eval_commands
from .family import CommandFamily
from .fleet import commands as fleet_commands
from .forge import commands as forge_commands
from .harness import commands as harness_commands
from .host import commands as host_commands
from .maintenance import commands as maintenance_commands
from .models import commands as model_commands
from .media import commands as media_commands
from .memory import commands as memory_commands
from .product import commands as product_commands
from .router import commands as router_commands
from .scribe import commands as scribe_commands
from .serves import commands as serves_commands
from .voice import commands as voice_commands

from .spec import (
    GLOBAL_OPTIONS,
    CommandNode,
    CommandTree,
    _inherit_docs_anchor,
    validate_command_tree,
)
from ..product_families import (
    family_name_for_command,
    validate_command_coverage,
)


ROOT_ORDER = (
    "product",
    "init",
    "models",
    "datasets",
    "forge",
    "serves",
    "router",
    "eval",
    "voice",
    "media",
    "scribe",
    "agent",
    "memory",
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
    "connect",
    "workbench",
    "workflows",
)


def build_command_tree(
    families: tuple[CommandFamily, ...] | None = None,
) -> CommandTree:
    """Build the canonical tree from an explicit, deterministic family list."""

    selected = FAMILIES if families is None else families
    roots: dict[str, CommandNode] = {}
    for family in selected:
        for declaration in family.build():
            product_name = family_name_for_command(declaration.name)
            node = replace(
                _inherit_docs_anchor(declaration),
                group=product_name or family.category,
            )
            if node.name in roots:
                raise ValueError(f"duplicate command family root {node.name!r}")
            roots[node.name] = node

    missing = set(ROOT_ORDER) - roots.keys()
    unexpected = roots.keys() - set(ROOT_ORDER)
    if missing or unexpected:
        raise ValueError(
            "command family roots do not match the public surface: "
            f"missing={sorted(missing)} unexpected={sorted(unexpected)}"
        )
    validate_command_coverage(ROOT_ORDER, excluded=("product",))
    tree = CommandTree(
        nodes=tuple(roots[name] for name in ROOT_ORDER),
        global_options=GLOBAL_OPTIONS,
    )
    validate_command_tree(tree, resolve_handlers=False)
    return tree


# This explicit list is the registration boundary. There is no filesystem
# discovery, and decorator evaluation imports no command handlers.
FAMILIES = (
    product_commands,
    host_commands,
    maintenance_commands,
    router_commands,
    fleet_commands,
    serves_commands,
    model_commands,
    datasets_commands,
    forge_commands,
    eval_commands,
    voice_commands,
    media_commands,
    memory_commands,
    scribe_commands,
    agent_commands,
    harness_commands,
    control_plane_commands,
    connect_commands,
)
COMMAND_TREE = build_command_tree(FAMILIES)

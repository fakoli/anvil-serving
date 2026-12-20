"""Owner journeys have one CLI entry each and no administrative MCP exposure."""
import json
from pathlib import Path

from anvil_serving import cli
from anvil_serving.product_families import PRODUCT_FAMILIES, family_for_id, family_id_for_command, journey_data
from anvil_serving.router.memory_mcp import _tools

ROOT = Path(__file__).resolve().parents[2]
LEAVES = {"memory outbox show": "read", "memory outbox settle": "mutate",
          "memory bank show": "read", "memory bank check": "read", "memory bank create": "mutate", "memory access show": "read",
          "memory access grant": "mutate", "memory access extend": "mutate", "memory access revoke": "mutate", "memory notes publish": "mutate", "memory notes transfer": "mutate"}


def test_memory_family_catalog_and_manifest_agree():
    family = family_for_id("memory")
    assert family.id == family_id_for_command("memory") == "anvil-memory"
    assert family.commands == ("memory",)
    assert len({item.id for item in PRODUCT_FAMILIES}) == len(PRODUCT_FAMILIES)
    steps = journey_data(family.id)["family"]["journey"]
    assert {step["cli"].split(" --")[0].removeprefix("sudo anvil-serving ") for step in steps} == set(LEAVES)
    manifest = json.loads((ROOT / "docs/CLI-COMMAND-MANIFEST.json").read_text(encoding="utf-8"))
    rows = [row for row in manifest["commands"] if row["path"].startswith("memory ") and row["handler"]]
    assert len(rows) == len(LEAVES)
    assert {row["path"]: row["mutation_class"] for row in rows} == LEAVES
    for row in rows:
        assert row["handler"] == "anvil_serving.memory.cli:dispatch"
        flags = {flag for item in row["options"] for flag in item["flags"]}
        if row["mutation_class"] == "mutate":
            assert {"--confirm", "--receipt"} <= flags


def test_owner_help_and_documents(capsys):
    journey = (ROOT / "docs/journeys/anvil-memory.md").read_text(encoding="utf-8")
    skill = (ROOT / ".agents/skills/anvil-serving-memory/SKILL.md").read_text(encoding="utf-8")
    for command in LEAVES:
        assert cli.main([*command.split(), "--help"]) == 0
        assert command in capsys.readouterr().out
        assert "`" + command + "`" in journey and "sudo anvil-serving " + command in skill
    assert "memory.imported" in journey and "memory.imported" in skill


def test_client_catalog_contains_only_consumer_operations():
    fixed = {"memory_recall", "memory_retain", "memory_reflect"}
    assert set(_tools(["memory.imported"])) == fixed
    assert set(_tools(["memory.user"], user_banks=True, grants={"recall": ["loan"]})) == fixed | {"memory_banks"}


def test_product_journey_shows_direct_owner_invocation(capsys):
    assert cli.main(["product", "journey", "anvil-memory"]) == 0
    output = capsys.readouterr().out
    for command in LEAVES:
        assert "sudo anvil-serving " + command in output

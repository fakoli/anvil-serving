"""Tests verifying Anvil Forge is registered as a first-class product family."""

from __future__ import annotations

from pathlib import Path

from anvil_serving.product_families import (
    PRODUCT_FAMILIES,
    catalog_data,
    family_for_id,
    family_id_for_command,
    journey_data,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_anvil_forge_family_registration_and_command_ownership() -> None:
    assert len(PRODUCT_FAMILIES) == 10
    forge = family_for_id("anvil-forge")
    assert forge.id == "anvil-forge"
    assert forge.name == "Anvil Forge"
    assert forge.commands == ("datasets", "forge")
    assert forge.docs_anchor == "docs/PRODUCT-FAMILIES.md#anvil-forge"

    # Short aliases resolve cleanly
    assert family_for_id("forge").id == "anvil-forge"
    assert family_for_id("datasets").id == "anvil-forge"

    # Command ownership partitioned from model-serving -> anvil-forge
    assert family_id_for_command("datasets") == "anvil-forge"
    assert family_id_for_command("forge") == "anvil-forge"
    model_serving = family_for_id("model-serving")
    assert "datasets" not in model_serving.commands
    assert "forge" not in model_serving.commands
    assert model_serving.commands == ("init", "models", "serves")


def test_anvil_forge_journey_and_design_docs_present() -> None:
    journey = journey_data("anvil-forge")
    stages = [step["stage"] for step in journey["family"]["journey"]]
    assert stages == [
        "extract-dataset",
        "snapshot-gpu",
        "train-adapter",
        "track-adapters",
        "evaluate-adapter",
        "package-candidate",
    ]

    catalog = catalog_data()
    assert [fam["id"] for fam in catalog["families"]].count("anvil-forge") == 1

    journey_doc = REPO_ROOT / "docs" / "journeys" / "anvil-forge.md"
    assert journey_doc.is_file()
    assert "<!-- product-journey:anvil-forge -->" in journey_doc.read_text(encoding="utf-8")

    design_doc = REPO_ROOT / "docs" / "forge" / "DESIGN.md"
    assert design_doc.is_file()
    design_text = design_doc.read_text(encoding="utf-8")
    assert "flowchart LR" in design_text
    assert "anvil-serving.serve-recipes/v1" in design_text
    assert "Standalone repository extraction boundary" in design_text

"""Synthetic offline inventory controls; these are not study qualification."""

import hashlib
from dataclasses import replace

import pytest

from anvil_serving.benchmarking.context_study import (
    EvidenceRange,
    InventoryEntry,
    StudyCase,
    validate_inventory,
)
from anvil_serving.benchmarking.jobs import BenchmarkJobError


def pin(value):
    return hashlib.sha256(value.encode()).hexdigest()


def inventory():
    result = []
    for index, split in enumerate(
        ("development", "calibration", "decision", "replication", "negative")
    ):
        source = f"input {split}\n".encode()
        case = StudyCase(
            task_id=split,
            split=split,
            family="tool",
            difficulty="medium",
            repository=split,
            revision=f"{index + 1:040x}",
            related_revisions=(),
            fix_revision=f"{index + 11:040x}",
            change_id=split,
            prompt_sha256=pin(split),
            source_files={"source.txt": source},
            evidence=(
                EvidenceRange("source.txt", 0, len(source), hashlib.sha256(source).hexdigest()),
            ),
            allowed_edits=(),
            expected_state_sha256=pin("state"),
            hidden_checks=(pin("hidden" + split),),
            solution_blobs=(pin("solution" + split),),
        )
        result.append(
            InventoryEntry(
                case,
                split,
                pin("permission"),
                pin("history"),
                (pin("tool"),),
                (pin("test"),),
                pin("correct"),
                pin("fault"),
                pin("effect"),
            )
        )
    return result


def verifier(entry, check):
    # Simulated independent executable check: good state passes, both bad states fail.
    def grader(state):
        return state == {"visible": True, "effect": "correct"}

    controls = {
        "correct": grader({"visible": True, "effect": "correct"}),
        "visible_fault": not grader({"visible": True, "effect": "wrong"}),
        "wrong_effect": not grader({"visible": False, "effect": "wrong"}),
    }
    return controls.get(check, True)


def test_inventory_requires_all_splits_and_independent_controls():
    entries = inventory()
    assert validate_inventory(entries, verify=verifier)["pilot_ready"] is False
    with pytest.raises(BenchmarkJobError):
        validate_inventory(entries[:-1], verify=verifier)
    with pytest.raises(BenchmarkJobError):
        validate_inventory(entries, verify=lambda entry, check: check != "visible_fault")


def test_inventory_rejects_cross_split_family_and_unpinned_tool():
    entries = inventory()
    entries[1] = replace(entries[1], issue_family=entries[0].issue_family)
    with pytest.raises(BenchmarkJobError):
        validate_inventory(entries, verify=verifier)
    entries = inventory()
    entries[0] = replace(entries[0], tool_pins=("latest",))
    with pytest.raises(BenchmarkJobError):
        validate_inventory(entries, verify=verifier)

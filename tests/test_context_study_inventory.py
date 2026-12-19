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
    with pytest.raises(BenchmarkJobError):
        validate_inventory(entries, verify=verifier)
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


def test_artifact_bound_state_and_embedded_leakage():
    from anvil_serving.benchmarking.context_inventory import (
        StateControl,
        check_state_controls,
        reject_answer_bytes,
    )

    values = [b"correct state", b"visible pass wrong patch", b"wrong transaction"]
    artifacts = {hashlib.sha256(value).hexdigest(): value for value in values}
    expected, faulty, wrong = tuple(artifacts)
    control = StateControl(expected, expected, faulty, wrong)
    check_state_controls(control, artifacts)
    with pytest.raises(BenchmarkJobError):
        check_state_controls(replace(control, visible_fault_sha256=expected), artifacts)
    with pytest.raises(BenchmarkJobError):
        check_state_controls(control, {**artifacts, faulty: b"altered"})
    reject_answer_bytes({"source": b"ordinary input"}, {expected: values[0]})
    with pytest.raises(BenchmarkJobError):
        reject_answer_bytes({"source": b"before correct state after"}, {expected: values[0]})


def test_history_checks_synthetic_git_only(tmp_path):
    import subprocess

    from anvil_serving.benchmarking.context_inventory import check_synthetic_ancestry

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "core.hooksPath=/dev/null", *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.test")
    (tmp_path / "source.txt").write_text("before\n")
    git("add", "source.txt")
    git("commit", "-qm", "input")
    before = git("rev-parse", "HEAD")
    (tmp_path / "source.txt").write_text("after\n")
    git("commit", "-qam", "fix")
    after = git("rev-parse", "HEAD")
    check_synthetic_ancestry(tmp_path, before, after)
    with pytest.raises(BenchmarkJobError):
        check_synthetic_ancestry(tmp_path, after, before)
    with pytest.raises(BenchmarkJobError):
        check_synthetic_ancestry(tmp_path, before, before)


def test_admission_uses_snapshot_and_executable_controls(tmp_path):
    import json
    import subprocess

    from anvil_serving.benchmarking.context_inventory import (
        OfflineCaseMaterial,
        OfflineInventoryVerifier,
        inventory_approval_digest,
    )

    artifacts = {}

    def artifact(value):
        data = json.dumps(value, sort_keys=True).encode()
        key = hashlib.sha256(data).hexdigest()
        artifacts[key] = data
        return key

    visible = artifact({"field": "visible", "equals": True})
    hidden = artifact({"field": "effect", "equals": "correct"})
    correct = artifact({"visible": True, "effect": "correct"})
    faulty = artifact({"visible": True, "effect": "faulty"})
    wrong = artifact({"visible": False, "effect": "wrong"})
    tool = artifact({"tool": "pinned"})
    solution = artifact({"solution": "private"})
    entries = []
    materials = {}
    for split in ("development", "calibration", "decision", "replication", "negative"):
        repo = tmp_path / split
        repo.mkdir()

        def git(*args):
            return subprocess.run(
                ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        git("init", "-q")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.test")
        source = f"source for {split}\n".encode()
        (repo / "source.txt").write_bytes(source)
        git("add", "source.txt")
        git("commit", "-qm", "input")
        revision = git("rev-parse", "HEAD")
        (repo / "source.txt").write_bytes(b"later fix\n")
        git("commit", "-qam", "fix")
        fix = git("rev-parse", "HEAD")
        case = StudyCase(
            task_id=split,
            split=split,
            family="tool",
            difficulty="medium",
            repository=split,
            revision=revision,
            related_revisions=(),
            fix_revision=fix,
            change_id=split,
            prompt_sha256=pin(split),
            source_files={"source.txt": source},
            evidence=(
                EvidenceRange("source.txt", 0, len(source), hashlib.sha256(source).hexdigest()),
            ),
            allowed_edits=(),
            expected_state_sha256=correct,
            hidden_checks=(hidden,),
            solution_blobs=(solution,),
        )
        entries.append(
            InventoryEntry(
                case,
                split,
                pin("permission"),
                pin("history"),
                (tool,),
                (visible,),
                correct,
                faulty,
                wrong,
            )
        )
        materials[split] = OfflineCaseMaterial(repo, artifacts, (visible,))
    entries = [
        replace(
            entry,
            source_permission_sha256=inventory_approval_digest(
                entry, materials[entry.case.task_id], "permission"
            ),
            history_review_sha256=inventory_approval_digest(
                entry, materials[entry.case.task_id], "history"
            ),
        )
        for entry in entries
    ]
    verify = OfflineInventoryVerifier(
        materials,
        approved_permissions=[entry.source_permission_sha256 for entry in entries],
        reviewed_histories=[entry.history_review_sha256 for entry in entries],
    )
    result = validate_inventory(entries, verify=verify)
    assert result["entries"] == 5
    assert (
        result["inventory_sha256"]
        == validate_inventory(list(reversed(entries)), verify=verify)["inventory_sha256"]
    )
    from anvil_serving.benchmarking.context_study import freeze_inventory

    with pytest.raises(BenchmarkJobError):
        freeze_inventory(entries, verify=verify, controls_sha256=pin("controls"))
    family_collision = [
        entries[0],
        replace(entries[1], issue_family=entries[0].issue_family),
        *entries[2:],
    ]
    with pytest.raises(BenchmarkJobError):
        validate_inventory(family_collision, verify=verify)
    transferred = replace(entries[0], source_permission_sha256=entries[1].source_permission_sha256)
    assert verify(transferred, "permission") is False
    saved = artifacts[hidden]
    artifacts[hidden] = b"tampered"
    with pytest.raises(BenchmarkJobError):
        validate_inventory(entries, verify=verify)
    artifacts[hidden] = saved
    bad_case = replace(entries[0].case, source_files={"source.txt": b"changed"}, evidence=())
    bad_entries = [replace(entries[0], case=bad_case), *entries[1:]]
    assert verify(bad_entries[0], "history") is False
    bad_entry = replace(entries[0], visible_fault_sha256=correct)
    assert verify(bad_entry, "visible_fault") is False
    revoked = OfflineInventoryVerifier(
        materials,
        approved_permissions=[],
        reviewed_histories=[entry.history_review_sha256 for entry in entries],
    )
    with pytest.raises(BenchmarkJobError):
        validate_inventory(entries, verify=revoked)

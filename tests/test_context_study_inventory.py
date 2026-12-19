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


def test_rejects_unsupported_verifier():
    with pytest.raises(BenchmarkJobError, match="unsupported inventory verifier"):
        validate_inventory([], verify=lambda *_: True)


def test_artifact_bound_state_and_embedded_leakage():
    from anvil_serving.benchmarking.context_inventory import reject_answer_bytes

    values = [b"correct state"]
    expected = hashlib.sha256(values[0]).hexdigest()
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
            solution_blobs=(artifact({"solution": split}),),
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

    with pytest.raises(BenchmarkJobError, match="unexpected study size"):
        freeze_inventory(entries, verify=verify, controls_sha256=pin("controls"))
    with pytest.raises(BenchmarkJobError, match="missing inventory split"):
        validate_inventory(entries[:-1], verify=verify)
    unpinned = [replace(entries[0], tool_pins=("latest",)), *entries[1:]]
    with pytest.raises(BenchmarkJobError, match="invalid content pin"):
        validate_inventory(unpinned, verify=verify)
    from itertools import combinations

    for field, expected in (
        ("change_id", "change"),
        ("fix_revision", "fix"),
        ("prompt_sha256", "prompt"),
        ("solution_blobs", "solution"),
    ):
        for first, second in combinations(range(len(entries)), 2):
            candidates = list(entries)
            candidates[second] = replace(
                entries[second],
                case=replace(entries[second].case, **{field: getattr(entries[first].case, field)}),
            )
            with pytest.raises(BenchmarkJobError, match=f"{expected} overlap across splits"):
                validate_inventory(candidates, verify=verify)
    protected_prompt = replace(
        entries[0], case=replace(entries[0].case, prompt_sha256=entries[1].case.solution_blobs[0])
    )
    with pytest.raises(BenchmarkJobError, match="protected prompt"):
        validate_inventory([protected_prompt, *entries[1:]], verify=verify)
    family_collision = [
        entries[0],
        replace(entries[1], issue_family=entries[0].issue_family),
        *entries[2:],
    ]
    with pytest.raises(BenchmarkJobError, match="issue family overlap"):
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
    bad_entry = replace(
        bad_entry,
        source_permission_sha256=inventory_approval_digest(
            bad_entry, materials[bad_entry.case.task_id], "permission"
        ),
        history_review_sha256=inventory_approval_digest(
            bad_entry, materials[bad_entry.case.task_id], "history"
        ),
    )
    bad_verify = OfflineInventoryVerifier(
        materials,
        approved_permissions=[
            bad_entry.source_permission_sha256,
            *(entry.source_permission_sha256 for entry in entries[1:]),
        ],
        reviewed_histories=[
            bad_entry.history_review_sha256,
            *(entry.history_review_sha256 for entry in entries[1:]),
        ],
    )
    with pytest.raises(BenchmarkJobError, match="independent verification failed"):
        validate_inventory([bad_entry, *entries[1:]], verify=bad_verify)
    revoked = OfflineInventoryVerifier(
        materials,
        approved_permissions=[],
        reviewed_histories=[entry.history_review_sha256 for entry in entries],
    )
    with pytest.raises(BenchmarkJobError):
        validate_inventory(entries, verify=revoked)


def test_git_reader_uses_resolved_executable_and_caps_output(monkeypatch, tmp_path):
    import io
    import shutil
    import subprocess

    from anvil_serving.benchmarking.context_inventory import _run_git

    observed = []
    output = [b"valid", b"x" * (1024 * 1024 + 1)]

    class FakeProcess:
        def __init__(self, command, **kwargs):
            observed.append((command, kwargs["env"]))
            self.stdout = io.BytesIO(output.pop(0))

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(shutil, "which", lambda name: "/approved/git")
    monkeypatch.setattr(subprocess, "Popen", FakeProcess)
    monkeypatch.setenv("SystemRoot", "example-system-root")
    assert _run_git(tmp_path, "status") == (0, b"valid")
    assert observed[0][0][0] == "/approved/git"
    assert observed[0][1]["SystemRoot"] == "example-system-root"
    with pytest.raises(ValueError, match="oversized Git output"):
        _run_git(tmp_path, "status")


def test_git_reader_stops_timed_out_process(monkeypatch, tmp_path):
    import shutil
    import subprocess
    import threading

    from anvil_serving.benchmarking import context_inventory

    stopped = threading.Event()

    class BlockedStream:
        def read(self, size):
            stopped.wait(1)
            return b""

        def close(self):
            pass

    class FakeProcess:
        def __init__(self, command, **kwargs):
            self.stdout = BlockedStream()

        def poll(self):
            return 0 if stopped.is_set() else None

        def kill(self):
            stopped.set()

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(shutil, "which", lambda name: "/approved/git")
    monkeypatch.setattr(subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(context_inventory, "_GIT_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(subprocess.TimeoutExpired):
        context_inventory._run_git(tmp_path, "status")
    assert stopped.is_set()

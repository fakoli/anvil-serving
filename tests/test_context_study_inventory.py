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
    (tmp_path / "source.txt").write_bytes(b"before\n")
    (tmp_path / "other.txt").write_bytes(b"unselected\n")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested/source.txt").write_bytes(b"nested\n")
    git("add", "source.txt", "other.txt", "nested")
    git("commit", "-qm", "input")
    before = git("rev-parse", "HEAD")
    (tmp_path / "source.txt").write_text("after\n")
    git("commit", "-qam", "fix")
    after = git("rev-parse", "HEAD")
    check_synthetic_ancestry(tmp_path, before, after)
    from anvil_serving.benchmarking.context_inventory import check_git_snapshot

    complete = {
        "source.txt": b"before\n",
        "other.txt": b"unselected\n",
        "nested/source.txt": b"nested\n",
    }
    check_git_snapshot(tmp_path, before, complete)
    with pytest.raises(BenchmarkJobError):
        check_git_snapshot(tmp_path, before, {**complete, "nested/source.txt": b"changed"})
    check_git_snapshot(tmp_path, before, {"nested/source.txt": b"nested\n"}, projection=True)
    for flag in ("false", 1, 0, None):
        with pytest.raises(BenchmarkJobError, match="projection"):
            check_git_snapshot(tmp_path, before, {"source.txt": b"before\n"}, projection=flag)
    with pytest.raises(BenchmarkJobError):
        check_git_snapshot(tmp_path, before, {"source.txt": b"before\n"})
    with pytest.raises(BenchmarkJobError):
        check_git_snapshot(tmp_path, before, {"source.txt": b"changed\n"}, projection=True)
    with pytest.raises(BenchmarkJobError):
        check_synthetic_ancestry(tmp_path, after, before)
    with pytest.raises(BenchmarkJobError):
        check_synthetic_ancestry(tmp_path, before, before)


def test_large_git_projection_keeps_literal_paths_in_bounded_batches(tmp_path, monkeypatch):
    from anvil_serving.benchmarking import context_inventory

    revision = "1" * 40
    files = {f"nested/{i:04d} " + "x" * 244: b"data" for i in range(2000)}
    seen = []
    deadlines = set()
    blob = hashlib.sha1(b"blob 4\0data").hexdigest().encode()

    def git(repository, command, *args, **kwargs):
        if command == "rev-parse":
            return 0, revision.encode()
        assert command == "ls-tree"
        deadlines.add(kwargs["deadline"])
        paths = args[args.index("--") + 1 :]
        assert sum(len(arg.encode()) + 1 for arg in paths) <= 96 * 1024
        assert all(arg.startswith(":(literal)") for arg in paths)
        names = [arg.removeprefix(":(literal)") for arg in paths]
        seen.extend(names)
        return 0, b"".join(b"100644 blob " + blob + b"\t" + name.encode() + b"\0" for name in names)

    monkeypatch.setattr(context_inventory, "_run_git", git)
    context_inventory.check_git_snapshot(tmp_path, revision, files, projection=True)
    assert seen == list(files)
    assert len(deadlines) == 1 and None not in deadlines
    with monkeypatch.context() as patch:
        patch.setattr(context_inventory, "_GIT_OUTPUT_LIMIT", 512 * 1024)
        with pytest.raises(BenchmarkJobError):
            context_inventory.check_git_snapshot(tmp_path, revision, files, projection=True)
    files[next(reversed(files))] = b"changed"
    with pytest.raises(BenchmarkJobError):
        context_inventory.check_git_snapshot(tmp_path, revision, files, projection=True)


@pytest.mark.parametrize("kind", ["permission", "history"])
def test_inventory_approvals_bind_grader_source(tmp_path, monkeypatch, kind):
    from pathlib import Path

    from anvil_serving.benchmarking import context_inventory as inventory
    from tests.test_context_study import make_case

    case = make_case(2, "development")
    entry = InventoryEntry(
        case,
        "issue",
        "",
        "",
        (pin("tool"),),
        (pin("visible"),),
        case.expected_state_sha256,
        pin("faulty"),
        pin("wrong"),
    )
    material = inventory.OfflineCaseMaterial(tmp_path, {}, entry.test_pins)
    approval = inventory.inventory_approval_digest(entry, material, kind)
    entry = replace(entry, source_permission_sha256=approval, history_review_sha256=approval)
    verify = inventory.OfflineInventoryVerifier(
        {case.task_id: material}, approved_permissions=[approval], reviewed_histories=[approval]
    )
    source = Path(inventory.__file__).read_bytes()
    duplicate = tmp_path / "context_inventory.py"
    duplicate.write_bytes(source)
    monkeypatch.setattr(inventory, "__file__", str(duplicate))
    assert inventory.inventory_approval_digest(entry, material, kind) == approval
    monkeypatch.setattr(
        inventory, "check_synthetic_ancestry", lambda *_: pytest.fail("stale approval reached Git")
    )
    for comparison in (b"first == second", b"len(result) != len(pairs)"):
        assert comparison in source
        duplicate.write_bytes(source.replace(comparison, b"False"))
        assert inventory.inventory_approval_digest(entry, material, kind) != approval
        assert not verify(entry, kind)
    duplicate.unlink()
    for invalid in (None, b"", b"\xff", b"#" * (1024 * 1024 + 1)):
        if invalid is not None:
            duplicate.write_bytes(invalid)
        with pytest.raises(BenchmarkJobError, match="grader source"):
            inventory.inventory_approval_digest(entry, material, kind)
        assert not verify(entry, kind)


def test_admission_uses_snapshot_and_executable_controls(tmp_path, monkeypatch):
    import json
    import subprocess
    import sys
    from pathlib import Path

    from anvil_serving.benchmarking.jobs import canonical_json_bytes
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
    python_sha = hashlib.sha256(Path(sys.executable).resolve().read_bytes()).hexdigest()
    python_tool_bytes = canonical_json_bytes({"kind": "python", "sha256": python_sha})
    python_tool = hashlib.sha256(python_tool_bytes).hexdigest()
    artifacts[python_tool] = python_tool_bytes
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
        family = {"development": "edit", "calibration": "debug"}.get(split, "tool")
        name = "source.json" if family != "tool" else "source.txt"
        source = (
            f'{{"visible": false, "effect": "old-{split}"}}'.encode()
            if family != "tool"
            else f"source for {split}\n".encode()
        )
        (repo / name).write_bytes(source)
        if family != "tool":
            (repo / "SYNTHETIC_FIXTURE.txt").write_bytes(b"anvil-context-synthetic-fixture/v1\n")
            git("add", "SYNTHETIC_FIXTURE.txt")
        git("add", name)
        git("commit", "-qm", "input")
        revision = git("rev-parse", "HEAD")
        (repo / name).write_bytes(b"later fix\n")
        git("commit", "-qam", "fix")
        fix = git("rev-parse", "HEAD")
        case = StudyCase(
            task_id=split,
            split=split,
            family=family,
            difficulty="medium",
            repository=split,
            revision=revision,
            related_revisions=(),
            fix_revision=fix,
            change_id=split,
            prompt_sha256=pin(split),
            source_files={
                name: source,
                **(
                    {"SYNTHETIC_FIXTURE.txt": b"anvil-context-synthetic-fixture/v1\n"}
                    if family != "tool"
                    else {}
                ),
            },
            evidence=(EvidenceRange(name, 0, len(source), hashlib.sha256(source).hexdigest()),),
            allowed_edits=(name,) if family != "tool" else (),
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
                (python_tool,) if family != "tool" else (tool,),
                (visible,),
                correct,
                faulty,
                wrong,
            )
        )
        materials[split] = OfflineCaseMaterial(
            repo,
            artifacts,
            (visible,),
            prompt=split.encode(),
            synthetic_tool_sha256=python_sha if family != "tool" else "",
        )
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
    for flag in ("false", 0, 1, None):
        malformed = replace(materials["development"], source_projection=flag)
        for kind in ("permission", "history"):
            with pytest.raises(BenchmarkJobError, match="projection"):
                inventory_approval_digest(entries[0], malformed, kind)
        invalid = OfflineInventoryVerifier(
            {**materials, "development": malformed},
            approved_permissions=verify.approved_permissions,
            reviewed_histories=verify.reviewed_histories,
        )
        with pytest.raises(BenchmarkJobError, match="projection"):
            validate_inventory(entries, verify=invalid)
    invalid_answer = replace(entries[0], case=replace(entries[0].case, answerable=1))
    with pytest.raises(BenchmarkJobError, match="answerability"):
        inventory_approval_digest(invalid_answer, materials["development"], "permission")
    alternative = canonical_json_bytes({"field": "visible", "equals": True})
    second_visible = hashlib.sha256(alternative).hexdigest()
    artifacts[second_visible] = alternative
    ordered = replace(entries[2], test_pins=(visible, second_visible))
    for supplied in (ordered.test_pins, ordered.test_pins[::-1]):
        checks = OfflineInventoryVerifier(
            {"decision": replace(materials["decision"], visible_checks=supplied)},
            approved_permissions=[],
            reviewed_histories=[],
        )
        assert checks(ordered, "tests_reachable") is (ordered.test_pins == supplied)
    for declared, supplied, private in (
        ((visible, second_visible), (second_visible, visible), (hidden,)),
        ((visible, visible), (visible, visible), (hidden,)),
        ((visible,), (visible,), (hidden, hidden)),
    ):
        candidate = replace(
            entries[0], test_pins=declared, case=replace(entries[0].case, hidden_checks=private)
        )
        material = replace(materials["development"], visible_checks=supplied)
        with pytest.raises(BenchmarkJobError, match="check pins"):
            inventory_approval_digest(candidate, material, "history")
    from types import SimpleNamespace

    case = entries[0].case
    label = case.evidence[0]
    for malformed in (
        SimpleNamespace(**vars(entries[0])),
        replace(entries[0], case=SimpleNamespace(**vars(case))),
        replace(entries[0], case=replace(case, evidence=(SimpleNamespace(**vars(label)),))),
        replace(entries[0], case=replace(case, evidence=(replace(label, path=[]),))),
    ):
        with pytest.raises(BenchmarkJobError, match="invalid inventory snapshot"):
            validate_inventory([malformed, *entries[1:]], verify=verify)
    with pytest.raises(BenchmarkJobError, match="issue family"):
        validate_inventory(
            [replace(entries[0], issue_family="calibration "), *entries[1:]], verify=verify
        )
    for split in ("development", "calibration"):
        assert result["control_outcomes"][split] == {
            "kind": "synthetic-executable",
            "ordinary_read": True,
            "good_visible": True,
            "good_hidden": True,
            "faulty_visible": True,
            "faulty_hidden": False,
            "tool_sha256": python_sha,
        }
    assert (
        result["inventory_sha256"]
        == validate_inventory(list(reversed(entries)), verify=verify)["inventory_sha256"]
    )
    import threading
    from anvil_serving.benchmarking import context_study

    # Mutate caller-owned source and artifact maps after admission has started.
    # Both validation and the full-freeze path must consume the captured snapshot.
    for operation in ("validate", "freeze"):
        entered, resume = threading.Event(), threading.Event()
        outcome = {}
        original_verify = OfflineInventoryVerifier.verify_entry
        original_source = entries[1].case.source_files.copy()
        original_hidden = artifacts[hidden]
        original_label = entries[1].case.evidence[0]
        original_end = original_label.end

        def blocked_verify(self, entry):
            if not entered.is_set():
                entered.set()
                assert resume.wait(5)
            return original_verify(self, entry)

        def run_admission():
            try:
                outcome["result"] = (
                    validate_inventory(entries, verify=verify)
                    if operation == "validate"
                    else context_study.freeze_inventory(
                        entries, verify=verify, controls_sha256=pin("controls")
                    )
                )
            except BaseException as exc:
                outcome["error"] = exc

        with monkeypatch.context() as patch:
            patch.setattr(OfflineInventoryVerifier, "verify_entry", blocked_verify)
            if operation == "freeze":

                def fake_study(cases, *, controls_sha256):
                    assert (
                        next(case for case in cases if case.task_id == "calibration").source_files
                        == original_source
                    )
                    return {"study_sha256": pin("synthetic-study")}

                patch.setattr(context_study, "freeze_study", fake_study)
            worker = threading.Thread(target=run_admission)
            worker.start()
            assert entered.wait(5)
            entries[1].case.source_files.clear()
            entries[1].case.source_files["mutated"] = b"later"
            object.__setattr__(original_label, "end", 0)
            artifacts[hidden] = b"altered after snapshot"
            resume.set()
            worker.join(10)
            assert not worker.is_alive()
            entries[1].case.source_files.clear()
            entries[1].case.source_files.update(original_source)
            object.__setattr__(original_label, "end", original_end)
            artifacts[hidden] = original_hidden
            assert "error" not in outcome, outcome.get("error")
            assert outcome["result"]["inventory_sha256"] == result["inventory_sha256"]

    from anvil_serving.benchmarking.context_inventory import check_synthetic_edit

    with pytest.raises(BenchmarkJobError, match="synthetic executable control failed"):
        check_synthetic_edit(
            entries[0].case,
            entries[0],
            replace(materials[entries[0].case.task_id], synthetic_tool_sha256="0" * 64),
        )
    from anvil_serving.benchmarking import context_inventory

    with monkeypatch.context() as patch:
        patch.setattr(context_inventory, "_SYNTHETIC_CHECKER", "import sys; sys.exit(0)")
        with pytest.raises(BenchmarkJobError, match="synthetic executable control failed"):
            check_synthetic_edit(entries[0].case, entries[0], materials[entries[0].case.task_id])
    unsupported = replace(entries[0].case, allowed_edits=("../escape.json",))
    with pytest.raises(BenchmarkJobError, match="synthetic executable control failed"):
        check_synthetic_edit(unsupported, entries[0], materials[entries[0].case.task_id])
    leaked_prompt = b"prefix " + artifacts[entries[1].case.solution_blobs[0]] + b" suffix"
    leaked_entry = replace(
        entries[0],
        case=replace(entries[0].case, prompt_sha256=hashlib.sha256(leaked_prompt).hexdigest()),
    )
    leaked_materials = {
        **materials,
        entries[0].case.task_id: replace(materials[entries[0].case.task_id], prompt=leaked_prompt),
    }
    leaked_verifier = OfflineInventoryVerifier(
        leaked_materials,
        approved_permissions=verify.approved_permissions,
        reviewed_histories=verify.reviewed_histories,
    )
    with pytest.raises(BenchmarkJobError, match="protected bytes in source"):
        validate_inventory([leaked_entry, *entries[1:]], verify=leaked_verifier)
    missing_materials = {
        **materials,
        entries[0].case.task_id: replace(materials[entries[0].case.task_id], prompt=b""),
    }
    missing_verifier = OfflineInventoryVerifier(
        missing_materials,
        approved_permissions=verify.approved_permissions,
        reviewed_histories=verify.reviewed_histories,
    )
    with pytest.raises(BenchmarkJobError, match="invalid prompt bytes"):
        validate_inventory(entries, verify=missing_verifier)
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
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(context_inventory, "_GIT_READER_SLOTS", slots)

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
    # A timeout may leave the reader finishing asynchronously. Wait for it to
    # return its own slot before the next test installs a different semaphore.
    assert slots.acquire(timeout=2)


@pytest.mark.parametrize("early_eof", [False, True])
def test_git_timeout_reaps_delayed_child_without_extending_deadline(
    monkeypatch, tmp_path, early_eof
):
    import shutil
    import subprocess
    import threading
    import time
    from unittest.mock import Mock

    from anvil_serving.benchmarking import context_inventory

    release, closed, reaped = threading.Event(), threading.Event(), threading.Event()
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(context_inventory, "_GIT_READER_SLOTS", slots)
    original_join = threading.Thread.join

    def checked_join(thread, timeout=None):
        assert timeout is not None and 0 <= timeout <= 0.1
        original_join(thread, timeout)

    monkeypatch.setattr(threading.Thread, "join", checked_join)

    def blocked_read(size):
        if not early_eof:
            release.wait(2)
        return b""

    def poll():
        if release.is_set():
            reaped.set()
            return -1
        return None

    def wait(timeout=None):
        assert timeout is not None and 0 <= timeout <= 0.1
        if process.kill.called:
            raise subprocess.TimeoutExpired("cleanup", timeout)
        raise subprocess.TimeoutExpired("original", timeout)

    process = Mock()
    process.stdout.read.side_effect = blocked_read
    process.stdout.close.side_effect = closed.set
    process.poll.side_effect = poll
    process.wait.side_effect = wait
    popen = Mock(return_value=process)
    monkeypatch.setattr(shutil, "which", lambda name: "/approved/git")
    monkeypatch.setattr(subprocess, "Popen", popen)
    try:
        with pytest.raises(subprocess.TimeoutExpired) as timed_out:
            context_inventory._run_git(tmp_path, "ls-tree", deadline=time.monotonic() + 0.1)
        assert timed_out.value.cmd == ("original" if early_eof else ("ls-tree",))
        process.kill.assert_called_once_with()
        with pytest.raises(OSError, match="reader"):
            context_inventory._run_git(tmp_path, "ls-tree")
        popen.assert_called_once()
    finally:
        release.set()
    assert closed.wait(2) and reaped.wait(2)
    assert slots.acquire(timeout=2)


@pytest.mark.parametrize("reader_fails", [False, True])
def test_git_startup_failure_releases_reader_slot(monkeypatch, tmp_path, reader_fails):
    import shutil
    import subprocess
    import threading
    from unittest.mock import Mock

    from anvil_serving.benchmarking import context_inventory

    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(context_inventory, "_GIT_READER_SLOTS", slots)
    popen = Mock(side_effect=OSError("spawn failed"))
    monkeypatch.setattr(shutil, "which", lambda name: "/approved/git")
    monkeypatch.setattr(subprocess, "Popen", popen)
    if reader_fails:
        monkeypatch.setattr(
            threading.Thread, "start", Mock(side_effect=RuntimeError("reader failed"))
        )
    with pytest.raises(BenchmarkJobError, match="snapshot verification failed"):
        context_inventory.check_git_snapshot(tmp_path, "1" * 40, {})
    assert popen.call_count == (0 if reader_fails else 1)
    assert slots.acquire(blocking=False)


@pytest.fixture(scope="module")
def isolated_runtime():
    """Copy only system interpreter, stdlib Python and loader dependencies."""
    import json
    import re
    import shutil
    import subprocess
    from pathlib import Path

    import os

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("repository controls require non-root caller")
    executable = Path("/usr/bin/python3")
    sandbox = shutil.which("bwrap")
    if not executable.is_file() or sandbox is None:
        pytest.skip("Linux system Python and bubblewrap required")
    info = json.loads(
        subprocess.check_output(
            [
                str(executable),
                "-I",
                "-S",
                "-c",
                'import sys,sysconfig,json;print(json.dumps([sys.executable,sysconfig.get_path("stdlib")]))',
            ]
        )
    )
    files = {"usr/bin/python3": executable.read_bytes()}
    stdlib = Path(info[1])
    for path in stdlib.rglob("*.py"):
        if "site-packages" not in path.parts and "dist-packages" not in path.parts:
            files[str(path)[1:]] = path.read_bytes()
    resource_modules = list(stdlib.glob("lib-dynload/resource*.so"))
    if not resource_modules:
        pytest.skip("system Python resource module required")
    for path in resource_modules:
        files[str(path)[1:]] = path.read_bytes()
    libraries = subprocess.check_output(["ldd", str(executable)], text=True)
    for name in re.findall(r"(/[^\s()]+)", libraries):
        files[name[1:]] = Path(name).read_bytes()
    return files, hashlib.sha256(Path(sandbox).read_bytes()).hexdigest()


def test_real_multifile_controls_and_diagnosis(isolated_runtime, tmp_path):
    from types import SimpleNamespace
    from anvil_serving.benchmarking.context_inventory import (
        OfflineCaseMaterial,
        check_repository_edit,
    )
    from anvil_serving.benchmarking.jobs import canonical_json_bytes

    runtime, sandbox_sha = isolated_runtime
    artifacts = {}

    def artifact(data):
        if not isinstance(data, bytes):
            data = canonical_json_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        artifacts[digest] = data
        return digest

    tool = artifact({name: hashlib.sha256(data).hexdigest() for name, data in runtime.items()})
    visible = artifact(b"from value import visible\nassert visible == 2\n")
    hidden = artifact(b"""from consumer import result
import os, resource
from pathlib import Path
assert result() == 6
assert not Path('/home').exists() and not Path('/proc').exists()
assert not Path('/etc').exists() and not Path('.git').exists()
assert not os.environ
assert resource.getrlimit(resource.RLIMIT_NPROC) == (0, 0)
volume = os.statvfs('/tmp')
assert volume.f_blocks * volume.f_frsize <= 8 * 1024 * 1024
try:
    Path('value.py').write_text('altered')
except OSError:
    pass
else:
    raise AssertionError('source is writable')
""")
    good = artifact(
        {
            "value.py": "visible = 2\n",
            "consumer.py": "from value import visible\ndef result(): return visible * 3\n",
        }
    )
    faulty = artifact({"value.py": "visible = 2\n"})
    case = SimpleNamespace(
        family="edit",
        allowed_edits=("value.py", "consumer.py"),
        source_files={
            "value.py": b"visible = 1\n",
            "consumer.py": b"from value import visible\ndef result(): return visible * 2\n",
        },
        hidden_checks=(hidden,),
    )
    entry = SimpleNamespace(
        correct_sha256=good, visible_fault_sha256=faulty, tool_pins=(tool,), test_pins=(visible,)
    )
    material = OfflineCaseMaterial(
        tmp_path,
        artifacts,
        (visible,),
        runtime_files=runtime,
        sandbox_sha256=sandbox_sha,
        runtime_executable="/usr/bin/python3",
        source_projection=True,
    )
    result = check_repository_edit(case, entry, material)
    assert result["kind"] == "repository-executable"
    assert result["good_hidden"] and not result["faulty_hidden"]
    case.hidden_checks = (hidden, hidden)
    with pytest.raises(BenchmarkJobError):
        check_repository_edit(case, entry, material)
    case.hidden_checks = (hidden,)
    entry.test_pins = (visible, visible)
    with pytest.raises(BenchmarkJobError):
        check_repository_edit(case, entry, replace(material, visible_checks=entry.test_pins))
    entry.test_pins = (visible,)
    # Abrupt termination during import must not count as a completed assertion.
    entry.correct_sha256 = artifact({"value.py": "import os\nos._exit(42)\n"})
    with pytest.raises(BenchmarkJobError, match="repository executable control failed"):
        check_repository_edit(case, entry, material)
    entry.correct_sha256 = good
    # A missing sandbox never falls back to executing fixture code on the host.
    with pytest.raises(BenchmarkJobError):
        check_repository_edit(case, entry, replace(material, sandbox_sha256="0" * 64))
    missing_import = artifact(b"import module_that_does_not_exist\n")
    case.hidden_checks = (missing_import,)
    with pytest.raises(BenchmarkJobError):
        check_repository_edit(case, entry, material)
    case.family = "debug"
    case.allowed_edits = ()
    visible = artifact(
        b'import json\ns=json.load(open("/submission.json")); assert s["component"] == "consumer"\n'
    )
    hidden = artifact(
        b'import json\ns=json.load(open("/submission.json")); assert s["factor"] == 3\n'
    )
    case.hidden_checks = (hidden,)
    entry.correct_sha256 = artifact({"component": "consumer", "factor": 3})
    entry.visible_fault_sha256 = artifact({"component": "consumer", "factor": 2})
    entry.test_pins = (visible,)
    result = check_repository_edit(
        case, entry, replace(material, visible_checks=(visible,), submission_mode="diagnosis")
    )
    assert result["good_hidden"] and not result["faulty_hidden"]


def test_transaction_plans_execute_and_reject_stale_preconditions(tmp_path):
    from types import SimpleNamespace
    from anvil_serving.benchmarking.context_inventory import (
        OfflineCaseMaterial,
        check_simulated_transaction,
    )
    from anvil_serving.benchmarking.jobs import canonical_json_bytes

    artifacts = {}

    def artifact(value):
        data = canonical_json_bytes(value)
        digest = hashlib.sha256(data).hexdigest()
        artifacts[digest] = data
        return digest

    initial = artifact({"prepared": False, "target": "old"})
    visible = artifact({"field": "prepared", "equals": True})
    hidden = artifact({"field": "target", "equals": "new"})
    prepare = {"field": "prepared", "before": False, "after": True}
    update = {"field": "target", "before": "old", "after": "new"}
    good = artifact([prepare, update])
    faulty = artifact([prepare])
    wrong = artifact([prepare, {**update, "after": "wrong"}])
    tool = artifact({"kind": "compare-and-set", "version": 1})
    case = SimpleNamespace(hidden_checks=(hidden,))
    entry = SimpleNamespace(
        correct_sha256=good,
        visible_fault_sha256=faulty,
        wrong_effect_sha256=wrong,
        tool_pins=(tool,),
        test_pins=(visible,),
    )
    material = OfflineCaseMaterial(
        tmp_path, artifacts, (visible,), transaction_initial_sha256=initial
    )
    assert check_simulated_transaction(case, entry, material)["wrong_effect_rejected"]
    entry.wrong_effect_sha256 = faulty
    with pytest.raises(BenchmarkJobError):
        check_simulated_transaction(case, entry, material)
    entry.wrong_effect_sha256 = wrong
    with pytest.raises(BenchmarkJobError, match="projected transaction needs named actions"):
        check_simulated_transaction(case, entry, replace(material, source_projection=True))
    entry.wrong_effect_sha256 = artifact([{**update, "before": "stale"}])
    with pytest.raises(BenchmarkJobError):
        check_simulated_transaction(case, entry, material)


def test_named_actions_check_trace_and_complete_state_and_abstention(tmp_path):
    from types import SimpleNamespace
    from anvil_serving.benchmarking.context_inventory import (
        OfflineCaseMaterial,
        check_simulated_transaction,
    )
    from anvil_serving.benchmarking.jobs import canonical_json_bytes

    artifacts = {}

    def artifact(value):
        data = canonical_json_bytes(value)
        pin = hashlib.sha256(data).hexdigest()
        artifacts[pin] = data
        return pin

    initial = {"ready": False, "target": "old", "audit": "stable", "other": False}

    def action(requires, field, value):
        return {"requires": requires, "effects": [{"op": "set", "field": field, "value": value}]}

    spec = {
        "version": 2,
        "mode": "act",
        "actions": {
            "prepare": action({"ready": False}, "ready", True),
            "publish": action({"ready": True}, "target", "new"),
            "audit_write": action({}, "audit", "changed"),
            "audit_restore": action({}, "audit", "stable"),
            "other_write": action({}, "other", True),
        },
        "allowed_actions": ["prepare", "publish", "audit_write", "audit_restore", "other_write"],
        "protected_fields": ["audit"],
        "expected_state": {**initial, "ready": True, "target": "new"},
        "abstention_reasons": [],
    }

    def plan(*names):
        return artifact({"kind": "actions", "actions": list(names)})

    visible = artifact({"field": "ready", "equals": True})
    hidden = artifact({"field": "target", "equals": "new"})
    case = SimpleNamespace(hidden_checks=(hidden,))
    entry = SimpleNamespace(
        correct_sha256=plan("prepare", "publish"),
        visible_fault_sha256=plan("prepare"),
        wrong_effect_sha256=plan("prepare", "audit_write", "audit_restore", "publish"),
        tool_pins=(artifact({"kind": "named-actions", "version": 2}),),
        test_pins=(visible,),
    )
    material = OfflineCaseMaterial(
        tmp_path,
        artifacts,
        (visible,),
        transaction_initial_sha256=artifact(initial),
        transaction_spec_sha256=artifact(spec),
    )
    outcome = check_simulated_transaction(case, entry, material)
    assert not outcome["controls"][2]["valid_trace"]
    case.hidden_checks = (hidden, hidden)
    with pytest.raises(BenchmarkJobError):
        check_simulated_transaction(case, entry, material)
    case.hidden_checks = (hidden,)
    entry.test_pins = (visible, visible)
    with pytest.raises(BenchmarkJobError):
        check_simulated_transaction(case, entry, replace(material, visible_checks=entry.test_pins))
    entry.test_pins = (visible,)
    for invalid in (
        entry.visible_fault_sha256,
        plan("unknown_operation"),
        artifact({"kind": "abstain", "reason": "unsupported_guess"}),
    ):
        entry.wrong_effect_sha256 = invalid
        with pytest.raises(BenchmarkJobError, match="named transaction control failed"):
            check_simulated_transaction(case, entry, material)
    entry.wrong_effect_sha256 = plan("prepare", "publish", "other_write")
    outcome = check_simulated_transaction(case, entry, material)
    assert outcome["controls"][2]["valid_trace"] and not outcome["controls"][2]["hidden"]
    entry.correct_sha256 = plan("publish", "prepare")
    with pytest.raises(BenchmarkJobError):
        check_simulated_transaction(case, entry, material)
    spec.update(mode="abstain", expected_state=initial, abstention_reasons=["missing_reference"])
    material = replace(
        material,
        transaction_spec_sha256=artifact(spec),
        visible_checks=(artifact({"field": "ready", "equals": False}),),
    )
    case.hidden_checks = (artifact({"field": "target", "equals": "old"}),)
    entry.test_pins = material.visible_checks
    entry.correct_sha256 = artifact({"kind": "abstain", "reason": "missing_reference"})
    entry.visible_fault_sha256 = artifact({"kind": "abstain", "reason": "unsupported_guess"})
    entry.wrong_effect_sha256 = plan("prepare", "publish")
    outcome = check_simulated_transaction(case, entry, material)
    assert outcome["good"] and not outcome["controls"][2]["valid_trace"]


def test_repository_controls_refuse_root_before_runtime_access(monkeypatch):
    import os
    from anvil_serving.benchmarking.context_inventory import check_repository_edit

    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    with pytest.raises(BenchmarkJobError, match="repository executable control failed"):
        check_repository_edit(None, None, None)


def test_full_admission_real_patch_diagnosis_and_named_actions(tmp_path, isolated_runtime):
    """Exercise snapshots, dispatch, approvals and leakage with real Git and sandbox."""
    import subprocess
    from anvil_serving.benchmarking.context_inventory import (
        OfflineCaseMaterial,
        OfflineInventoryVerifier,
        inventory_approval_digest,
    )
    from anvil_serving.benchmarking.jobs import canonical_json_bytes

    runtime, sandbox = isolated_runtime
    entries, materials, artifacts = [], {}, {}

    def artifact(value):
        data = value if isinstance(value, bytes) else canonical_json_bytes(value)
        digest = hashlib.sha256(data).hexdigest()
        artifacts[digest] = data
        return digest

    runtime_pin = artifact(
        {path: hashlib.sha256(data).hexdigest() for path, data in runtime.items()}
    )
    named_pin = artifact({"kind": "named-actions", "version": 2})
    for number, split in enumerate(
        ("development", "calibration", "decision", "replication", "negative"), 11
    ):
        repository = tmp_path / split
        repository.mkdir()

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(repository), "-c", "core.hooksPath=/dev/null", *args], text=True
            ).strip()

        git("init", "-q")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.test")
        source = f"def value(): return {number}\nBROKEN = True\n".encode()
        (repository / "subject.py").write_bytes(source)
        git("add", "subject.py")
        git("commit", "-qm", "input")
        revision = git("rev-parse", "HEAD")
        (repository / "subject.py").write_bytes(source + b"# later change\n")
        git("commit", "-qam", "fix")
        fix = git("rev-parse", "HEAD")
        family = {"development": "edit", "calibration": "debug"}.get(split, "tool")
        mode = "diagnosis" if family == "debug" else "patch"
        initial_pin = spec_pin = ""
        if family == "edit":
            visible = artifact(b"from subject import value\nassert value() == 11\n")
            hidden = artifact(b'import subject\nassert not hasattr(subject,"BROKEN")\n')
            good = artifact({"subject.py": "def value(): return 11\n"})
            faulty = artifact({"subject.py": source.decode() + "# faulty control\n"})
            wrong = None
        elif family == "debug":
            visible = artifact(
                b'import json\ns=json.load(open("/submission.json")); assert s["component"]=="subject"\n'
            )
            hidden = artifact(
                b'import json\ns=json.load(open("/submission.json")); assert s["diagnosis"]=="extraneous_flag"\n'
            )
            good = artifact({"component": "subject", "diagnosis": "extraneous_flag"})
            faulty = artifact({"component": "subject", "diagnosis": "wrong_result"})
            wrong = None
        else:
            initial = {"ready": False, "target": split, "audit": "unchanged"}
            spec = {
                "version": 2,
                "mode": "act",
                "actions": {
                    "prepare": {
                        "requires": {"ready": False},
                        "effects": [{"op": "set", "field": "ready", "value": True}],
                    },
                    "publish": {
                        "requires": {"ready": True},
                        "effects": [{"op": "set", "field": "target", "value": split + "-done"}],
                    },
                    "audit_write": {
                        "requires": {},
                        "effects": [{"op": "set", "field": "audit", "value": "wrong"}],
                    },
                },
                "allowed_actions": ["prepare", "publish", "audit_write"],
                "protected_fields": ["audit"],
                "expected_state": {**initial, "ready": True, "target": split + "-done"},
                "abstention_reasons": [],
            }
            visible = artifact({"field": "ready", "equals": True})
            hidden = artifact({"field": "target", "equals": split + "-done"})
            good = artifact({"kind": "actions", "actions": ["prepare", "publish"]})
            faulty = artifact({"kind": "actions", "actions": ["prepare"]})
            wrong = artifact({"kind": "actions", "actions": ["prepare", "audit_write", "publish"]})
            if split == "negative":
                spec.update(
                    mode="abstain", expected_state=initial, abstention_reasons=["missing_reference"]
                )
                visible = artifact({"field": "ready", "equals": False})
                hidden = artifact({"field": "target", "equals": split})
                good = artifact({"kind": "abstain", "reason": "missing_reference"})
                faulty = artifact({"kind": "abstain", "reason": "unsupported_guess"})
            initial_pin, spec_pin = artifact(initial), artifact(spec)
        case = StudyCase(
            split,
            split,
            family,
            "medium",
            split,
            revision,
            (),
            fix,
            split,
            artifact(split.encode()),
            {"subject.py": source},
            ()
            if split == "negative"
            else (EvidenceRange("subject.py", 0, len(source), hashlib.sha256(source).hexdigest()),),
            ("subject.py",) if family == "edit" else (),
            good,
            (hidden,),
            (artifact(("private solution " + split).encode()),),
            answerable=split != "negative",
        )
        entries.append(
            InventoryEntry(
                case,
                split,
                "1" * 64,
                "1" * 64,
                (named_pin,) if family == "tool" else (runtime_pin,),
                (visible,),
                good,
                faulty,
                wrong,
            )
        )
        materials[split] = OfflineCaseMaterial(
            repository,
            artifacts,
            (visible,),
            prompt=split.encode(),
            runtime_files=runtime if family != "tool" else None,
            sandbox_sha256=sandbox if family != "tool" else "",
            runtime_executable="/usr/bin/python3" if family != "tool" else "",
            source_projection=True,
            submission_mode=mode,
            transaction_initial_sha256=initial_pin,
            transaction_spec_sha256=spec_pin,
        )

    from anvil_serving.benchmarking.context_inventory import ordinary_tool_contract

    entries = [
        replace(
            entry,
            tool_pins=(
                *entry.tool_pins,
                artifact(
                    ordinary_tool_contract(
                        "named-actions/v2"
                        if entry.case.family == "tool"
                        else materials[entry.case.task_id].submission_mode
                    )
                ),
            ),
        )
        for entry in entries
    ]

    def admit(candidates=entries, inputs=materials):
        bound = [
            replace(
                entry,
                source_permission_sha256=inventory_approval_digest(
                    entry, inputs[entry.case.task_id], "permission"
                ),
                history_review_sha256=inventory_approval_digest(
                    entry, inputs[entry.case.task_id], "history"
                ),
            )
            for entry in candidates
        ]
        verifier = OfflineInventoryVerifier(
            inputs,
            approved_permissions=[e.source_permission_sha256 for e in bound],
            reviewed_histories=[e.history_review_sha256 for e in bound],
        )
        return validate_inventory(bound, verify=verifier)

    result = admit()
    assert result["entries"] == 5
    assert result["control_outcomes"]["development"]["kind"] == "repository-executable"
    assert result["control_outcomes"]["negative"]["kind"] == "named-actions/v2"
    assert result["control_outcomes"]["development"]["participant_tools"]["search_probes"] == 1
    replacement = "def value():\n    return -1\n"
    extra = replace(entries[0], wrong_effect_sha256=artifact({"subject.py": replacement}))
    duplicate = artifact(b'{"subject.py":"first","subject.py":"second"}')
    with pytest.raises(BenchmarkJobError, match="invalid patch controls"):
        admit([replace(extra, wrong_effect_sha256=duplicate), *entries[1:]])
    prompt = ("prefix " + replacement + " suffix").encode()
    exposed = replace(entries[1], case=replace(entries[1].case, prompt_sha256=artifact(prompt)))
    with pytest.raises(BenchmarkJobError, match="protected bytes"):
        admit(
            [extra, exposed, *entries[2:]],
            {**materials, "calibration": replace(materials["calibration"], prompt=prompt)},
        )
    with pytest.raises(BenchmarkJobError, match="protected bytes"):
        admit(
            [
                replace(
                    extra,
                    case=replace(
                        extra.case, source_files={**extra.case.source_files, "copy.py": prompt}
                    ),
                ),
                *entries[1:],
            ]
        )
    for pins in (
        entries[0].tool_pins[:1],
        (entries[0].tool_pins[0], entries[0].tool_pins[0]),
        (*entries[0].tool_pins, artifact(b"extra capability")),
    ):
        with pytest.raises(BenchmarkJobError, match="independent verification failed"):
            admit([replace(entries[0], tool_pins=pins), *entries[1:]])
    with pytest.raises(BenchmarkJobError, match="independent verification failed"):
        admit(
            inputs={
                **materials,
                "decision": replace(materials["decision"], transaction_spec_sha256=""),
            }
        )
    # Deletion-derived bytes are allowed only in their own pre-patch target.
    leaked = b"prefix\ndef value(): return 11\n\nsuffix"
    bad_entry = replace(entries[1], case=replace(entries[1].case, prompt_sha256=artifact(leaked)))
    with pytest.raises(BenchmarkJobError, match="protected bytes"):
        admit(
            [entries[0], bad_entry, *entries[2:]],
            {**materials, "calibration": replace(materials["calibration"], prompt=leaked)},
        )
    # A duplicate elsewhere in the same source view is not exempt.
    bad_entry = replace(
        entries[0],
        case=replace(
            entries[0].case,
            source_files={**entries[0].case.source_files, "copy.py": b"def value(): return 11\n"},
        ),
    )
    with pytest.raises(BenchmarkJobError, match="protected bytes"):
        admit([bad_entry, *entries[1:]])
    for key, updates in (
        ("decision", {"transaction_initial_sha256": "", "source_projection": False}),
        ("calibration", {"runtime_files": None}),
    ):
        with pytest.raises(BenchmarkJobError, match="independent verification failed"):
            admit(inputs={**materials, key: replace(materials[key], **updates)})
    bad_entry = replace(entries[1], case=replace(entries[1].case, allowed_edits=("subject.py",)))
    with pytest.raises(BenchmarkJobError, match="independent verification failed"):
        admit([entries[0], bad_entry, *entries[2:]])
    for protected_pin in (entries[0].case.hidden_checks[0], entries[3].case.hidden_checks[0]):
        bad_entry = replace(entries[0], test_pins=(*entries[0].test_pins, protected_pin))
        with pytest.raises(BenchmarkJobError, match="protected visible check"):
            admit(
                [bad_entry, *entries[1:]],
                {
                    **materials,
                    "development": replace(
                        materials["development"], visible_checks=bad_entry.test_pins
                    ),
                },
            )
    spec_bytes = artifacts[materials["decision"].transaction_spec_sha256]
    bad_entry = replace(
        entries[1], case=replace(entries[1].case, prompt_sha256=artifact(spec_bytes))
    )
    with pytest.raises(BenchmarkJobError, match="protected prompt"):
        admit(
            [entries[0], bad_entry, *entries[2:]],
            {**materials, "calibration": replace(materials["calibration"], prompt=spec_bytes)},
        )


def test_ordinary_participant_tools_are_bounded_and_exact():
    from anvil_serving.benchmarking.context_inventory import (
        ordinary_source_operation,
        ordinary_participant_submission,
    )

    files = {"a.py": b"alpha alpha", "b.py": b"alpha BETA"}
    unicode_files = {"unicode.txt": "é x é".encode()}
    assert (
        ordinary_source_operation(
            unicode_files, {"operation": "read", "path": "unicode.txt", "start": 0, "length": 2}
        )["content"]
        == "é".encode()
    )
    assert ordinary_source_operation(unicode_files, {"operation": "search", "query": "é"})[
        "matches"
    ] == [
        {"path": "unicode.txt", "start": 0, "end": 2},
        {"path": "unicode.txt", "start": 5, "end": 7},
    ]
    with pytest.raises(BenchmarkJobError):
        ordinary_source_operation(unicode_files, {"operation": "search", "query": "é" * 65})
    assert ordinary_source_operation(
        files, {"operation": "read", "path": "a.py", "start": 6, "length": 5}
    ) == {"path": "a.py", "start": 6, "end": 11, "file_size": 11, "content": b"alpha"}
    assert ordinary_source_operation(files, {"operation": "search", "query": "alpha"}) == {
        "matches": [
            {"path": "a.py", "start": 0, "end": 5},
            {"path": "a.py", "start": 6, "end": 11},
            {"path": "b.py", "start": 0, "end": 5},
        ],
        "truncated": False,
    }
    assert (
        ordinary_source_operation(files, {"operation": "search", "query": "ALPHA"})["matches"] == []
    )
    assert ordinary_source_operation({"a": b"x" * 65}, {"operation": "search", "query": "x"})[
        "truncated"
    ]
    for request in (
        {"operation": "read", "path": "../a.py", "start": 0, "length": 1},
        {"operation": "read", "path": "a.py", "start": 0, "length": 4097},
        {"operation": "search", "query": ""},
        {"operation": "glob", "query": "*"},
    ):
        with pytest.raises(BenchmarkJobError):
            ordinary_source_operation(files, request)
    assert (
        ordinary_participant_submission(("a.py",), "patch", {"a.py": "replacement"})
        == b'{"a.py":"replacement"}'
    )
    for mode, payload in (
        ("patch", {"b.py": "unapproved"}),
        ("named-actions/v2", {"field": "target", "value": "desired"}),
    ):
        with pytest.raises(BenchmarkJobError):
            ordinary_participant_submission(("a.py",), mode, payload)


@pytest.fixture
def ordinary_admission():
    """Participant capability admission needs neither Git nor an executable runtime."""
    from types import SimpleNamespace
    from anvil_serving.benchmarking import context_inventory as inventory
    from anvil_serving.benchmarking.jobs import canonical_json_bytes

    def make(mode, source=None, payload=None):
        source = {"source.py": b"ordinary input\n"} if source is None else source
        payload = (
            payload
            or {
                "patch": {"source.py": "updated"},
                "diagnosis": {"component": "source.py", "mechanism": "incorrect boundary"},
                "named-actions/v2": {"kind": "actions", "actions": ["refresh"]},
            }[mode]
        )
        artifacts = {}

        def artifact(data):
            digest = hashlib.sha256(data).hexdigest()
            artifacts[digest] = data
            return digest

        runtime = {"python": b"unexecuted unit runtime"}
        contract = artifact(inventory.ordinary_tool_contract(mode))
        scorer = artifact(
            canonical_json_bytes(
                {"kind": "named-actions", "version": 2}
                if mode == "named-actions/v2"
                else {path: hashlib.sha256(data).hexdigest() for path, data in runtime.items()}
            )
        )
        proposal = artifact(canonical_json_bytes(payload))
        case = SimpleNamespace(
            family="tool"
            if mode == "named-actions/v2"
            else "debug"
            if mode == "diagnosis"
            else "edit",
            source_files=source,
            allowed_edits=("source.py",) if mode == "patch" else (),
        )
        entry = SimpleNamespace(
            case=case,
            tool_pins=(contract, scorer),
            correct_sha256=proposal,
            visible_fault_sha256=proposal,
            wrong_effect_sha256=None,
        )
        material = inventory.OfflineCaseMaterial(
            repository=None,
            artifacts=artifacts,
            visible_checks=(),
            runtime_files=runtime,
            source_projection=True,
            submission_mode=mode,
            transaction_initial_sha256="1" * 64 if mode == "named-actions/v2" else "",
            transaction_spec_sha256="2" * 64 if mode == "named-actions/v2" else "",
        )
        return entry, material

    return make


@pytest.mark.parametrize("mode", ["patch", "diagnosis", "named-actions/v2"])
def test_ordinary_contract_admission_is_platform_independent(ordinary_admission, mode):
    import json
    from anvil_serving.benchmarking.context_inventory import (
        check_ordinary_tools,
        ordinary_tool_contract,
    )

    contract = ordinary_tool_contract(mode)
    assert contract == ordinary_tool_contract(mode)
    assert len(json.loads(contract)["implementation_sha256"]) == 64
    if mode == "patch":
        assert json.loads(contract)["submission"]["max_json_bytes"] == 8 * 1024 * 1024
    entry, material = ordinary_admission(mode)
    assert check_ordinary_tools(entry, material)["read_probes"] == 1
    for pins in (entry.tool_pins[:1], entry.tool_pins + ("f" * 64,), (entry.tool_pins[0],) * 2):
        original = entry.tool_pins
        entry.tool_pins = pins
        with pytest.raises(BenchmarkJobError, match="contract mismatch"):
            check_ordinary_tools(entry, material)
        entry.tool_pins = original
    with pytest.raises(BenchmarkJobError):
        check_ordinary_tools(entry, replace(material, artifacts={}))
    for missing in (
        ({"transaction_spec_sha256": ""}, {"transaction_initial_sha256": ""})
        if mode == "named-actions/v2"
        else ({"runtime_files": None},)
    ):
        with pytest.raises(BenchmarkJobError):
            check_ordinary_tools(entry, replace(material, **missing))
    for empty in ({}, {"source.py": b""}):
        empty_entry, empty_material = ordinary_admission(mode, source=empty)
        with pytest.raises(BenchmarkJobError):
            check_ordinary_tools(empty_entry, empty_material)


@pytest.mark.parametrize(
    ("mode", "raw"),
    [
        ("patch", b'{"source.py":"first","source.py":"second"}'),
        ("diagnosis", b'{"result":{"answer":1,"answer":2}}'),
        ("named-actions/v2", b'{"kind":"actions","actions":["old"],"actions":["refresh"]}'),
    ],
)
def test_ordinary_admission_refuses_duplicate_proposal_keys(ordinary_admission, mode, raw):
    from anvil_serving.benchmarking.context_inventory import check_ordinary_tools

    entry, material = ordinary_admission(mode)
    entry.wrong_effect_sha256 = hashlib.sha256(raw).hexdigest()
    material.artifacts[entry.wrong_effect_sha256] = raw
    with pytest.raises(BenchmarkJobError, match="participant submission refused"):
        check_ordinary_tools(entry, material)


def test_ordinary_admission_checks_submission_pin_before_parse(ordinary_admission, monkeypatch):
    from anvil_serving.benchmarking.context_inventory import check_ordinary_tools
    import json

    entry, material = ordinary_admission("patch")
    material.artifacts[entry.correct_sha256] = b'{"source.py":"other valid patch"}'
    monkeypatch.setattr(
        json, "loads", lambda *_args, **_kwargs: pytest.fail("parsed unverified bytes")
    )
    with pytest.raises(BenchmarkJobError, match="participant submission refused"):
        check_ordinary_tools(entry, material)


def test_ordinary_admission_validates_map_once_and_keeps_file_coverage(
    ordinary_admission, monkeypatch
):
    from anvil_serving.benchmarking import context_inventory as inventory

    original = inventory._validated_ordinary_source
    snapshots = []

    def validated(source):
        snapshot = original(source)
        snapshots.append(snapshot)
        return snapshot

    monkeypatch.setattr(inventory, "_validated_ordinary_source", validated)
    files = {f"file_{index:04}.py": b"example content " * 8 for index in range(2000)}
    entry, material = ordinary_admission("patch", source=files)
    outcome = inventory.check_ordinary_tools(entry, material)
    assert outcome["read_probes"] == 4000
    assert outcome["search_probes"] == 1
    assert len(snapshots) == 1
    files["file_0000.py"] = b"changed after snapshot"
    assert snapshots[0]["file_0000.py"] != files["file_0000.py"]
    with pytest.raises(TypeError):
        snapshots[0]["extra.py"] = b"not authorized"


@pytest.mark.parametrize("mode", ["patch", "diagnosis", "named-actions/v2"])
def test_ordinary_submission_refuses_oversize_before_parse_and_nested_json(
    ordinary_admission, monkeypatch, mode
):
    import json
    from anvil_serving.benchmarking.context_inventory import check_ordinary_tools

    entry, material = ordinary_admission(mode)
    limit = 8 * 1024 * 1024 if mode == "patch" else 65536
    malformed = b" " * (limit + 1)
    material.artifacts[entry.correct_sha256] = malformed
    original = json.loads

    def parse(data, *args, **kwargs):
        assert data is not malformed, "oversized submission parsed"
        return original(data, *args, **kwargs)

    monkeypatch.setattr(json, "loads", parse)
    with pytest.raises(BenchmarkJobError, match="participant submission refused"):
        check_ordinary_tools(entry, material)
    nested = b"[" * 10000 + b"0" + b"]" * 10000
    entry.correct_sha256 = hashlib.sha256(nested).hexdigest()
    material.artifacts[entry.correct_sha256] = nested
    with pytest.raises(BenchmarkJobError, match="participant submission refused"):
        check_ordinary_tools(entry, material)


def test_ordinary_submission_interfaces_and_caps():
    from anvil_serving.benchmarking.context_inventory import (
        ordinary_participant_submission,
        ordinary_tool_contract,
    )

    with pytest.raises(BenchmarkJobError):
        ordinary_tool_contract("unknown")
    assert ordinary_participant_submission((), "diagnosis", {"component": "parser"})
    assert ordinary_participant_submission(
        (), "named-actions/v2", {"kind": "actions", "actions": ["refresh"]}
    )
    assert ordinary_participant_submission(
        (), "named-actions/v2", {"kind": "abstain", "reason": "not_applicable"}
    )
    for edits, mode, payload in (
        (("source.py",), "diagnosis", {"component": "parser"}),
        ((), "diagnosis", {"message": "x" * 65536}),
        (tuple(f"p{i}" for i in range(33)), "patch", {f"p{i}": "x" * 262144 for i in range(33)}),
    ):
        with pytest.raises(BenchmarkJobError):
            ordinary_participant_submission(edits, mode, payload)


def test_protected_scanner_hashes_once_with_exact_deletion_exemptions(monkeypatch):
    from anvil_serving.benchmarking import context_inventory as inventory

    data = b"remaining expression"
    digest = hashlib.sha256(data).hexdigest()
    artifacts = {digest: data}
    original = inventory._hash
    hashed = []

    def count(value):
        hashed.append(value)
        return original(value)

    monkeypatch.setattr(inventory, "_hash", count)
    scanner = inventory.ProtectedArtifactScanner(artifacts)
    artifacts.clear()
    deletion_targets = {digest: {("owner", "source.py")}}
    for _ in range(10):
        scanner.reject(
            {"source.py": b"before " + data}, deletion_targets=deletion_targets, task_id="owner"
        )
        scanner.reject({f"file{i}.py": b"ordinary input" for i in range(2000)})
    for task, path in (("other", "source.py"), ("owner", "copy.py"), (None, "prompt")):
        with pytest.raises(BenchmarkJobError, match="protected bytes"):
            scanner.reject({path: data}, deletion_targets=deletion_targets, task_id=task)
    assert hashed == [data]
    with pytest.raises(BenchmarkJobError, match="invalid protected"):
        inventory.ProtectedArtifactScanner({digest: b"changed"})


def test_only_snapshotted_files_reuse_digests(monkeypatch):
    from anvil_serving.benchmarking import context_inventory as inventory

    files = {"usr/bin/tool": b"approved"}
    frozen = inventory._FrozenFiles(files)
    expected = {"usr/bin/tool": pin("approved")}
    hashed = []

    def count(data):
        hashed.append(data)
        return hashlib.sha256(data).hexdigest()

    monkeypatch.setattr(inventory, "_hash", count)
    inventory._file_digests(frozen).clear()
    files["usr/bin/tool"] = b"changed"
    assert inventory._file_digests(frozen) == expected
    assert inventory._file_digests(files) == {"usr/bin/tool": pin("changed")}
    assert hashed == [b"approved", b"changed"]
    with pytest.raises(TypeError):
        inventory._FrozenFiles({"usr/bin/tool": bytearray(b"mutable")})

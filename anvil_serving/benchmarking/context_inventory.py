"""Small deterministic controls for independently prepared offline fixtures.

These checks handle exact simulated state; they do not execute repository code.
Independent review must establish that the expected state models the real task.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Mapping

from .jobs import BenchmarkJobError, canonical_json_bytes


@dataclass(frozen=True)
class StateControl:
    expected_sha256: str
    correct_sha256: str
    visible_fault_sha256: str
    wrong_effect_sha256: str


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_state_controls(control: StateControl, artifacts: Mapping[str, bytes]) -> None:
    """Check artifact integrity and require both wrong controls to fail equality."""
    pins = (
        control.expected_sha256,
        control.correct_sha256,
        control.visible_fault_sha256,
        control.wrong_effect_sha256,
    )
    if any(pin not in artifacts or _hash(artifacts[pin]) != pin for pin in pins):
        raise BenchmarkJobError("invalid_context_study", "missing or altered control artifact")
    expected, correct, visible_fault, wrong_effect = (artifacts[pin] for pin in pins)
    if not expected or correct != expected or visible_fault == expected or wrong_effect == expected:
        raise BenchmarkJobError("invalid_context_study", "invalid state controls")


def reject_answer_bytes(
    source_files: Mapping[str, bytes], protected_artifacts: Mapping[str, bytes]
) -> None:
    """Reject exact or embedded protected artifact bytes from eligible source."""
    for pin, protected in protected_artifacts.items():
        if not protected or _hash(protected) != pin:
            raise BenchmarkJobError("invalid_context_study", "invalid protected artifact")
        if any(protected in source for source in source_files.values()):
            raise BenchmarkJobError("invalid_context_study", "protected bytes in source")


def check_synthetic_ancestry(repository, input_revision: str, fix_revision: str) -> None:
    """Verify a frozen historical input precedes the fix in a local Git fixture.

    Caller must supply an authorized isolated repository. This only establishes
    ancestry, not that the input has no equivalent fix or that its bytes match
    a registered source manifest; those require separate independent review.
    """
    import os
    import re
    import subprocess

    if any(
        not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", x)
        for x in (input_revision, fix_revision)
    ):
        raise BenchmarkJobError("invalid_context_study", "invalid revision")
    environment = {
        "PATH": os.defpath,
        "HOME": "/nonexistent",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
    }
    try:

        def git(*args):
            return subprocess.run(
                ["git", "-C", str(repository), *args],
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
                check=False,
            )

        for revision in (input_revision, fix_revision):
            result = git("rev-parse", "--verify", revision + "^{commit}")
            if result.returncode or result.stdout.strip().decode("ascii") != revision:
                raise ValueError("missing commit")
        forward = git("merge-base", "--is-ancestor", input_revision, fix_revision)
        reverse = git("merge-base", "--is-ancestor", fix_revision, input_revision)
        if forward.returncode != 0 or reverse.returncode != 1:
            raise ValueError("invalid ancestry")
    except (OSError, ValueError, UnicodeError, subprocess.TimeoutExpired):
        raise BenchmarkJobError("invalid_context_study", "history verification failed") from None


def check_declarative_grader(
    *,
    artifacts: Mapping[str, bytes],
    visible_checks: tuple[str, ...],
    hidden_checks: tuple[str, ...],
    correct: str,
    visible_fault: str,
    wrong_effect: str | None,
) -> None:
    """Execute pinned field-equality checks against three pinned JSON states.

    This restricted grader supports flat JSON objects only. Checks are JSON
    objects with exactly `field` and `equals`; unsupported checks fail closed.
    """
    import json

    def unique(pairs):
        output = dict(pairs)
        if len(output) != len(pairs):
            raise ValueError("duplicate JSON key")
        return output

    def load(pin):
        data = artifacts[pin]
        if not isinstance(data, bytes) or len(data) > 65536 or _hash(data) != pin:
            raise ValueError("artifact mismatch")
        return json.loads(data, object_pairs_hook=unique)

    def scalar(value):
        return value is None or type(value) in (str, int, bool)

    def state(pin):
        data = load(pin)
        if (
            not isinstance(data, dict)
            or not data
            or not all(isinstance(key, str) and scalar(value) for key, value in data.items())
        ):
            raise ValueError("unsupported state")
        return data

    def checks(pins):
        if not pins or len(pins) != len(set(pins)):
            raise ValueError("missing checks")
        result = []
        for pin in pins:
            item = load(pin)
            if (
                not isinstance(item, dict)
                or set(item) != {"field", "equals"}
                or not isinstance(item["field"], str)
                or not scalar(item["equals"])
            ):
                raise ValueError("unsupported check")
            result.append(item)
        return result

    def run(tests, actual):
        return all(
            test["field"] in actual
            and type(actual[test["field"]]) is type(test["equals"])
            and actual[test["field"]] == test["equals"]
            for test in tests
        )

    try:
        visible, hidden = checks(visible_checks), checks(hidden_checks)
        good, faulty = state(correct), state(visible_fault)
        if not run(visible, good) or not run(hidden, good):
            raise ValueError("correct control failed")
        if not run(visible, faulty) or run(hidden, faulty):
            raise ValueError("fault control failed")
        if wrong_effect is not None and run(hidden, state(wrong_effect)):
            raise ValueError("wrong effect accepted")
    except (KeyError, ValueError, TypeError, UnicodeError, RecursionError):
        raise BenchmarkJobError("invalid_context_study", "declarative grader failed") from None


def check_git_snapshot(repository, revision: str, source_files: Mapping[str, bytes]) -> None:
    """Compare the complete regular-file tree at a full commit ID to registered bytes."""
    import os
    import re
    import subprocess

    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
        raise BenchmarkJobError("invalid_context_study", "invalid revision")
    environment = {
        "PATH": os.defpath,
        "HOME": "/nonexistent",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
    }
    try:

        def git(*args):
            import selectors
            import time

            process = subprocess.Popen(
                ["git", "-C", str(repository), *args],
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            output = bytearray()
            deadline = time.monotonic() + 5
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise subprocess.TimeoutExpired(args, 5)
                        chunk = os.read(process.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        output.extend(chunk)
                        if len(output) > 1024 * 1024:
                            raise ValueError("oversized tree")
                if process.wait(timeout=max(0.001, deadline - time.monotonic())):
                    raise ValueError("git failed")
                return bytes(output)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                process.stdout.close()

        if git("rev-parse", "--verify", revision + "^{commit}").strip().decode("ascii") != revision:
            raise ValueError("invalid commit")
        records = git("ls-tree", "-rz", "--full-tree", revision).split(b"\0")
        paths = set()
        for record in records:
            if not record:
                continue
            header, path = record.split(b"\t", 1)
            mode, kind, object_id = header.split(b" ")
            name = path.decode("utf-8")
            if mode not in (b"100644", b"100755") or kind != b"blob" or name in paths:
                raise ValueError("unsupported tree entry")
            paths.add(name)
            if len(paths) > 2000 or name not in source_files:
                raise ValueError("source mismatch")
            data = source_files[name]
            if not isinstance(data, bytes) or len(data) > 256 * 1024:
                raise ValueError("source size mismatch")
            algorithm = hashlib.sha1 if len(object_id) == 40 else hashlib.sha256
            expected = (
                algorithm(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest().encode()
            )
            if object_id != expected:
                raise ValueError("source mismatch")

        if paths != set(source_files):
            raise ValueError("source mismatch")
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        raise BenchmarkJobError("invalid_context_study", "snapshot verification failed") from None


@dataclass(frozen=True)
class OfflineCaseMaterial:
    repository: object
    artifacts: Mapping[str, bytes]
    visible_checks: tuple[str, ...]


def inventory_approval_digest(entry, material: OfflineCaseMaterial, kind: str) -> str:
    """Bind an approval to exact source, local root, task and control identities."""
    from pathlib import Path

    if kind not in {"permission", "history"}:
        raise ValueError("unsupported approval kind")
    case = entry.case
    record = {
        "kind": kind,
        "task": case.task_id,
        "split": case.split,
        "issue_family": entry.issue_family,
        "task_family": case.family,
        "difficulty": case.difficulty,
        "change_id": case.change_id,
        "prompt_sha256": case.prompt_sha256,
        "answerable": case.answerable,
        "evidence": [
            {"path": e.path, "start": e.start, "end": e.end, "sha256": e.sha256}
            for e in case.evidence
        ],
        "allowed_edits": list(case.allowed_edits),
        "repository": case.repository,
        "root": str(Path(material.repository).resolve(strict=True)),
        "revision": case.revision,
        "fix_revision": case.fix_revision,
        "related_revisions": list(case.related_revisions),
        "source": {path: _hash(data) for path, data in case.source_files.items()},
        "tools": list(entry.tool_pins),
        "visible_checks": list(entry.test_pins),
        "hidden_checks": list(case.hidden_checks),
        "solution_blobs": list(case.solution_blobs),
        "expected_state": case.expected_state_sha256,
        "correct": entry.correct_sha256,
        "visible_fault": entry.visible_fault_sha256,
        "wrong_effect": entry.wrong_effect_sha256,
    }
    return _hash(canonical_json_bytes(record))


class OfflineInventoryVerifier:
    """Fail-closed adapter for the declarative inventory subset only.

    `approved_permissions` and `reviewed_histories` are independently supplied
    approval digests; their presence is not a grant to access source.
    """

    def __init__(self, materials, *, approved_permissions, reviewed_histories):
        self.materials = materials
        self.approved_permissions = frozenset(approved_permissions)
        self.reviewed_histories = frozenset(reviewed_histories)

    def __call__(self, entry, check):
        try:
            case = entry.case
            material = self.materials[case.task_id]
            artifacts = material.artifacts
            if check == "permission":
                return (
                    entry.source_permission_sha256 in self.approved_permissions
                    and entry.source_permission_sha256
                    == inventory_approval_digest(entry, material, "permission")
                )
            if check == "history":
                if (
                    entry.history_review_sha256 not in self.reviewed_histories
                    or entry.history_review_sha256
                    != inventory_approval_digest(entry, material, "history")
                ):
                    return False
                check_synthetic_ancestry(material.repository, case.revision, case.fix_revision)
                check_git_snapshot(material.repository, case.revision, case.source_files)
                return True
            if check == "leakage":
                pins = (
                    *case.hidden_checks,
                    *case.solution_blobs,
                    entry.correct_sha256,
                    entry.visible_fault_sha256,
                )
                if entry.wrong_effect_sha256:
                    pins += (entry.wrong_effect_sha256,)
                reject_answer_bytes(case.source_files, {pin: artifacts[pin] for pin in pins})
                return True
            if check == "tools":
                return all(
                    pin in artifacts and _hash(artifacts[pin]) == pin for pin in entry.tool_pins
                )
            if check in {"tests_reachable", "correct", "visible_fault", "wrong_effect"}:
                if set(entry.test_pins) != set(material.visible_checks):
                    return False
                check_declarative_grader(
                    artifacts=artifacts,
                    visible_checks=material.visible_checks,
                    hidden_checks=case.hidden_checks,
                    correct=entry.correct_sha256,
                    visible_fault=entry.visible_fault_sha256,
                    wrong_effect=entry.wrong_effect_sha256,
                )
                return True
            return False
        except (BenchmarkJobError, KeyError, TypeError, AttributeError, OSError, ValueError):
            return False

    def verify_entry(self, entry):
        for check in ("permission", "history", "leakage", "tools", "tests_reachable"):
            if self(entry, check) is not True:
                return False
        return True

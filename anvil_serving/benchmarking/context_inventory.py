"""Small deterministic controls for independently prepared offline fixtures.

Synthetic checks use exact simulated state. The separately pinned Linux adapter
executes trusted repository controls inside an isolated namespace.
Independent review must establish that the expected state models the real task.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from .jobs import BenchmarkJobError, canonical_json_bytes

_GIT_TIMEOUT_SECONDS = 5
_GIT_OUTPUT_LIMIT = 1024 * 1024
# Include any readers still waiting for a killed child to exit.
_GIT_READER_SLOTS = threading.BoundedSemaphore(8)
_MAX_GRADER_SOURCE_BYTES = 1024 * 1024


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _FrozenFiles(Mapping[str, bytes]):
    """Cache hashes only for byte maps owned by one admission snapshot."""

    def __init__(self, files):
        self._files = MappingProxyType(dict(files))
        if not all(type(data) is bytes for data in self._files.values()):
            raise TypeError("invalid file bytes")
        self._digests = None

    def __getitem__(self, key):
        return self._files[key]

    def __iter__(self):
        return iter(self._files)

    def __len__(self):
        return len(self._files)

    def digests(self):
        if self._digests is None:
            self._digests = {name: _hash(data) for name, data in self.items()}
        return self._digests.copy()


def _file_digests(files):
    if type(files) is _FrozenFiles:
        return files.digests()
    return {name: _hash(data) for name, data in files.items()}


def _run_git(repository, *args, deadline=None):
    """Run read-only Git with bounded output and a portable deadline."""
    import os
    import shutil
    import subprocess
    import time
    from contextlib import closing, suppress

    if deadline is None:
        deadline = time.monotonic() + _GIT_TIMEOUT_SECONDS

    # Reserve up to 50 ms inside this command or shared snapshot deadline.
    work_deadline = deadline - min(0.05, max(0, deadline - time.monotonic()) / 10)

    def remaining(limit):
        return max(0, limit - time.monotonic())

    executable = shutil.which("git")
    if executable is None:
        raise OSError("git unavailable")
    environment = {
        "HOME": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
    }
    if "SystemRoot" in os.environ:
        environment["SystemRoot"] = os.environ["SystemRoot"]
    process = None
    output = bytearray()
    spawned = threading.Event()
    completed = threading.Event()
    finished = threading.Event()
    failed = []

    def read_output():
        try:
            spawned.wait()
            if process is None:
                return
            try:
                with closing(process.stdout):
                    while True:
                        chunk = process.stdout.read(65536)
                        if not chunk:
                            break
                        if len(output) + len(chunk) > _GIT_OUTPUT_LIMIT:
                            failed.append("oversized Git output")
                            break
                        output.extend(chunk)
            except OSError:
                failed.append("Git output read failed")
            completed.set()
            # Keep ownership even when stdout closes before the child exits.
            finished.wait()
            while process.poll() is None:
                time.sleep(0.05)
        finally:
            _GIT_READER_SLOTS.release()

    if not _GIT_READER_SLOTS.acquire(blocking=False):
        raise OSError("Git output readers busy")
    try:
        reader = threading.Thread(target=read_output, daemon=True)
        reader.start()
    except (RuntimeError, OSError) as exc:
        _GIT_READER_SLOTS.release()
        raise OSError("Git output reader unavailable") from exc
    try:
        process = subprocess.Popen(
            [executable, "-C", str(repository), *args],
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        spawned.set()
        if not completed.wait(remaining(work_deadline)):
            raise subprocess.TimeoutExpired(args, _GIT_TIMEOUT_SECONDS)
        if failed:
            raise ValueError(failed[0])
        returncode = process.wait(timeout=remaining(work_deadline))
        return returncode, bytes(output)
    finally:
        # Cleanup must neither reset the deadline nor mask the original refusal.
        spawned.set()
        with suppress(OSError, subprocess.TimeoutExpired):
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=remaining(deadline))
        finished.set()
        reader.join(timeout=remaining(deadline))


@dataclass(frozen=True)
class ProtectedArtifactScanner:
    """Authenticate immutable protected bytes once, then scan approved views."""

    artifacts: Mapping[str, bytes]

    def __post_init__(self):
        snapshot = dict(self.artifacts)
        for pin, protected in snapshot.items():
            if not isinstance(protected, bytes) or not protected or _hash(protected) != pin:
                raise BenchmarkJobError("invalid_context_study", "invalid protected artifact")
        object.__setattr__(self, "artifacts", MappingProxyType(snapshot))

    def reject(self, source_files, *, deletion_targets=None, task_id=None):
        for pin, protected in self.artifacts.items():
            exemptions = deletion_targets.get(pin, ()) if deletion_targets else ()
            if any(
                protected in source and (task_id, path) not in exemptions
                for path, source in source_files.items()
            ):
                raise BenchmarkJobError("invalid_context_study", "protected bytes in source")


def reject_answer_bytes(
    source_files: Mapping[str, bytes], protected_artifacts: Mapping[str, bytes]
) -> None:
    """Reject exact or embedded protected artifact bytes from eligible source."""
    ProtectedArtifactScanner(protected_artifacts).reject(source_files)


def check_synthetic_ancestry(repository, input_revision: str, fix_revision: str) -> None:
    """Verify a frozen historical input precedes the fix in a local Git fixture.

    Caller must supply an authorized isolated repository. This only establishes
    ancestry, not that the input has no equivalent fix or that its bytes match
    a registered source manifest; those require separate independent review.
    """
    import re
    import subprocess

    if any(
        not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", x)
        for x in (input_revision, fix_revision)
    ):
        raise BenchmarkJobError("invalid_context_study", "invalid revision")
    try:
        for revision in (input_revision, fix_revision):
            status, output = _run_git(repository, "rev-parse", "--verify", revision + "^{commit}")
            if status or output.strip().decode("ascii") != revision:
                raise ValueError("missing commit")
        forward, _ = _run_git(
            repository, "merge-base", "--is-ancestor", input_revision, fix_revision
        )
        reverse, _ = _run_git(
            repository, "merge-base", "--is-ancestor", fix_revision, input_revision
        )
        if forward != 0 or reverse != 1:
            raise ValueError("invalid ancestry")
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        raise BenchmarkJobError("invalid_context_study", "history verification failed") from None


def _strict_json(data):
    import json

    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON key")
        return result

    return json.loads(data, object_pairs_hook=unique)


def _pinned_json(artifacts, pin, limit=65536):
    data = artifacts[pin]
    if not isinstance(data, bytes) or len(data) > limit or _hash(data) != pin:
        raise ValueError("invalid pinned JSON")
    return _strict_json(data)


def _check_test_pins(case, entry, material):
    if (
        tuple(entry.test_pins) != tuple(material.visible_checks)
        or len(set(entry.test_pins)) != len(entry.test_pins)
        or len(set(case.hidden_checks)) != len(case.hidden_checks)
    ):
        raise BenchmarkJobError("invalid_context_study", "duplicate or mismatched check pins")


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

    def scalar(value):
        return value is None or type(value) in (str, int, bool)

    def state(pin):
        data = _pinned_json(artifacts, pin)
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
            item = _pinned_json(artifacts, pin)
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
        if not set(visible_checks).isdisjoint(hidden_checks):
            raise ValueError("visible and hidden checks overlap")
        visible, hidden = checks(visible_checks), checks(hidden_checks)
        good, faulty = state(correct), state(visible_fault)
        if not run(visible, good) or not run(hidden, good):
            raise ValueError("correct control failed")
        if not run(visible, faulty) or run(hidden, faulty):
            raise ValueError("fault control failed")
        if wrong_effect is not None:
            wrong = state(wrong_effect)
            if run(hidden, wrong) or canonical_json_bytes(wrong) == canonical_json_bytes(faulty):
                raise ValueError("missing independent wrong effect")
    except (KeyError, ValueError, TypeError, UnicodeError, RecursionError):
        raise BenchmarkJobError("invalid_context_study", "declarative grader failed") from None


def _projection_flag(value: bool) -> bool:
    if type(value) is not bool:
        raise BenchmarkJobError("invalid_context_study", "invalid source projection")
    return value


def check_git_snapshot(
    repository, revision: str, source_files: Mapping[str, bytes], *, projection=False
) -> None:
    """Compare all regular files, or an approved literal projection, at a commit."""
    import os
    import re
    import subprocess
    import time

    _projection_flag(projection)
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
        raise BenchmarkJobError("invalid_context_study", "invalid revision")
    deadline = time.monotonic() + _GIT_TIMEOUT_SECONDS
    try:

        def git(*args):
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(args, _GIT_TIMEOUT_SECONDS)
            status, output = _run_git(repository, *args, deadline=deadline)
            if status:
                raise ValueError("git failed")
            return output

        if git("rev-parse", "--verify", revision + "^{commit}").strip().decode("ascii") != revision:
            raise ValueError("invalid commit")
        arguments = ["ls-tree", "-r", "-z", "--full-tree", revision]
        if projection:
            if not 1 <= len(source_files) <= 2000 or any(
                not isinstance(name, str) or len(name.encode()) > 256 for name in source_files
            ):
                raise ValueError("invalid projection")
            # Leave room for quoting, the repository path and the reduced environment.
            batch_size = 48 if os.name == "nt" else 256
            literal = [":(literal)" + name for name in source_files]
            output = bytearray()
            for start in range(0, len(literal), batch_size):
                output.extend(git(*arguments, "--", *literal[start : start + batch_size]))
                if len(output) > _GIT_OUTPUT_LIMIT:
                    raise ValueError("oversized Git output")
            records = bytes(output).split(b"\0")
        else:
            records = git(*arguments).split(b"\0")
        paths = set()
        for record in records:
            if not record:
                continue
            header, path = record.split(b"\t", 1)
            mode, kind, object_id = header.split(b" ")
            name = path.decode("utf-8")
            if projection and name not in source_files:
                continue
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
    prompt: bytes = b""
    synthetic_tool_sha256: str = ""
    runtime_files: Mapping[str, bytes] | None = None
    sandbox_sha256: str = ""
    runtime_executable: str = ""
    source_projection: bool = False
    submission_mode: str = "patch"
    transaction_initial_sha256: str = ""
    transaction_spec_sha256: str = ""


def _grader_source_sha256() -> str:
    """Pin all local graders and helpers from the trusted source installation."""
    from pathlib import Path

    try:
        path = Path(globals().get("__file__"))
        if path.suffix != ".py" or not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            source = stream.read(_MAX_GRADER_SOURCE_BYTES + 1)
        if len(source) > _MAX_GRADER_SOURCE_BYTES or not source.decode("utf-8").strip():
            raise ValueError
    except (OSError, TypeError, ValueError):
        raise BenchmarkJobError("invalid_context_study", "invalid grader source") from None
    return _hash(source)


def inventory_approval_digest(entry, material: OfflineCaseMaterial, kind: str) -> str:
    """Bind an approval to exact source, local root, task and control identities."""
    from pathlib import Path

    if kind not in {"permission", "history"}:
        raise ValueError("unsupported approval kind")
    case = entry.case
    if type(case.answerable) is not bool:
        raise BenchmarkJobError("invalid_context_study", "invalid answerability")
    _check_test_pins(case, entry, material)
    record = {
        "kind": kind,
        "task": case.task_id,
        "split": case.split,
        "issue_family": entry.issue_family,
        "task_family": case.family,
        "difficulty": case.difficulty,
        "change_id": case.change_id,
        "prompt_sha256": case.prompt_sha256,
        "synthetic_tool_sha256": material.synthetic_tool_sha256,
        "source_projection": _projection_flag(material.source_projection),
        "submission_mode": material.submission_mode,
        "transaction_initial_sha256": material.transaction_initial_sha256,
        "transaction_spec_sha256": material.transaction_spec_sha256,
        "transaction_version": "named-actions/v2"
        if material.transaction_spec_sha256
        else "compare-and-set/v1",
        "runtime_files": _file_digests(material.runtime_files or {}),
        "sandbox_sha256": material.sandbox_sha256,
        "runtime_executable": material.runtime_executable,
        "grader_source_sha256": _grader_source_sha256(),
        "sandbox_runner_sha256": _hash(_SANDBOX_RUNNER.encode()),
        "synthetic_checker_sha256": _hash(_SYNTHETIC_CHECKER.encode())
        if case.family in ("edit", "debug")
        else None,
        "synthetic_reader_sha256": _hash(_SYNTHETIC_READER.encode())
        if case.family in ("edit", "debug")
        else None,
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
        "source": _file_digests(case.source_files),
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
        self.outcomes = {}
        self.participant_tools = {}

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
                check_git_snapshot(
                    material.repository,
                    case.revision,
                    case.source_files,
                    projection=material.source_projection,
                )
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
                if _projection_flag(material.source_projection):
                    self.participant_tools[case.task_id] = check_ordinary_tools(entry, material)
                    return True
                return all(
                    pin in artifacts and _hash(artifacts[pin]) == pin for pin in entry.tool_pins
                )
            if check in {"tests_reachable", "correct", "visible_fault", "wrong_effect"}:
                _check_test_pins(case, entry, material)
                if case.family in ("edit", "debug"):
                    if material.runtime_files is None and material.submission_mode != "patch":
                        return False
                    self.outcomes[case.task_id] = (
                        check_repository_edit(case, entry, material)
                        if material.runtime_files is not None
                        else check_synthetic_edit(case, entry, material)
                    )
                elif case.family == "tool":
                    if _projection_flag(material.source_projection) and (
                        not material.transaction_initial_sha256
                        or not material.transaction_spec_sha256
                    ):
                        return False
                    if material.transaction_initial_sha256 or material.transaction_spec_sha256:
                        self.outcomes[case.task_id] = check_simulated_transaction(
                            case, entry, material
                        )
                        return True
                    check_declarative_grader(
                        artifacts=artifacts,
                        visible_checks=material.visible_checks,
                        hidden_checks=case.hidden_checks,
                        correct=entry.correct_sha256,
                        visible_fault=entry.visible_fault_sha256,
                        wrong_effect=entry.wrong_effect_sha256,
                    )
                    self.outcomes[case.task_id] = {
                        "kind": "declarative",
                        "good": True,
                        "fault_rejected": True,
                        "wrong_effect_rejected": True,
                    }
                else:
                    return False
                return True
            return False
        except (BenchmarkJobError, KeyError, TypeError, AttributeError, OSError, ValueError):
            return False

    def verify_entry(self, entry):
        for check in ("permission", "history", "leakage", "tools", "tests_reachable"):
            if self(entry, check) is not True:
                return False
        if entry.case.task_id in self.participant_tools:
            self.outcomes[entry.case.task_id]["participant_tools"] = self.participant_tools[
                entry.case.task_id
            ]
        return True


_SYNTHETIC_READER = "import hashlib,sys; sys.exit(hashlib.sha256(open(sys.argv[1], 'rb').read()).hexdigest() != sys.argv[2])"

_SYNTHETIC_CHECKER = r"""
import json, sys
with open(sys.argv[1], "rb") as stream:
    state = json.load(stream)
tests = json.load(sys.stdin)
if not isinstance(state, dict):
    sys.exit(2)
for test in tests:
    key, expected = test["field"], test["equals"]
    if key not in state or type(state[key]) is not type(expected) or state[key] != expected:
        sys.exit(1)
sys.exit(0)
"""


def check_synthetic_edit(case, entry, material):
    """Apply pinned synthetic JSON edits and execute only the fixed checker.

    This is deliberately limited to one pre-existing JSON source file and a
    pinned local Python executable. Neither source nor test artifacts are code.
    """
    import os
    import subprocess
    import sys
    import tempfile
    from pathlib import Path

    artifacts = material.artifacts
    try:
        _check_test_pins(case, entry, material)
        if material.submission_mode != "patch":
            raise ValueError("unsupported synthetic mode")
        if len(case.allowed_edits) != 1 or not case.allowed_edits[0].endswith(".json"):
            raise ValueError("unsupported edit")
        relative = case.allowed_edits[0]
        if (
            case.source_files.get("SYNTHETIC_FIXTURE.txt")
            != b"anvil-context-synthetic-fixture/v1\n"
        ):
            raise ValueError("missing synthetic fixture marker")
        if (
            not isinstance(relative, str)
            or any(part in ("", ".", "..") for part in relative.split("/"))
            or "\\" in relative
            or ":" in relative
        ):
            raise ValueError("invalid editable path")
        if (
            len(case.source_files) > 2000
            or sum(len(data) for data in case.source_files.values()) > 32 * 1024 * 1024
        ):
            raise ValueError("source too large")
        for name, data in case.source_files.items():
            if (
                not isinstance(name, str)
                or any(part in ("", ".", "..") for part in name.split("/"))
                or "\\" in name
                or ":" in name
                or not isinstance(data, bytes)
                or len(data) > 256 * 1024
            ):
                raise ValueError("unsupported source")
        if not 1 <= len(material.visible_checks) <= 64 or not 1 <= len(case.hidden_checks) <= 64:
            raise ValueError("unsupported check count")
        if relative not in case.source_files:
            raise ValueError("missing editable file")
        executable = Path(sys.executable).resolve(strict=True)
        if not executable.is_file() or executable.stat().st_size > 256 * 1024 * 1024:
            raise ValueError("unsupported executable")
        digest = hashlib.sha256()
        with executable.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        tool_digest = digest.hexdigest()
        if tool_digest != material.synthetic_tool_sha256:
            raise ValueError("tool mismatch")
        tool_artifact = canonical_json_bytes({"kind": "python", "sha256": tool_digest})
        if (
            _hash(tool_artifact) not in entry.tool_pins
            or artifacts.get(_hash(tool_artifact)) != tool_artifact
        ):
            raise ValueError("unapproved executable")
        check_declarative_grader(
            artifacts=artifacts,
            visible_checks=material.visible_checks,
            hidden_checks=case.hidden_checks,
            correct=entry.correct_sha256,
            visible_fault=entry.visible_fault_sha256,
            wrong_effect=None,
        )
        visible = [_pinned_json(artifacts, pin) for pin in material.visible_checks]
        hidden = [_pinned_json(artifacts, pin) for pin in case.hidden_checks]
        if len(canonical_json_bytes(visible)) > 65536 or len(canonical_json_bytes(hidden)) > 65536:
            raise ValueError("checks too large")
        environment = {"SystemRoot": os.environ["SystemRoot"]} if "SystemRoot" in os.environ else {}
        with tempfile.TemporaryDirectory(prefix="anvil-context-fixture-") as root:
            workspace = Path(root)
            for name, data in case.source_files.items():
                destination = workspace.joinpath(*name.split("/"))
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)
            target = workspace.joinpath(*relative.split("/"))

            def run(checks):
                result = subprocess.run(
                    [str(executable), "-I", "-S", "-c", _SYNTHETIC_CHECKER, str(target)],
                    cwd=workspace,
                    env=environment,
                    input=canonical_json_bytes(checks),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
                if result.returncode not in (0, 1):
                    raise ValueError("checker failed")
                return result.returncode == 0

            reader = subprocess.run(
                [
                    str(executable),
                    "-I",
                    "-S",
                    "-c",
                    _SYNTHETIC_READER,
                    str(target),
                    _hash(case.source_files[relative]),
                ],
                cwd=workspace,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            if reader.returncode != 0:
                raise ValueError("ordinary read tool failed")
            target.write_bytes(artifacts[entry.correct_sha256])
            good_visible, good_hidden = run(visible), run(hidden)
            target.write_bytes(artifacts[entry.visible_fault_sha256])
            faulty_visible, faulty_hidden = run(visible), run(hidden)
            if (good_visible, good_hidden, faulty_visible, faulty_hidden) != (
                True,
                True,
                True,
                False,
            ):
                raise ValueError("control failed")
        return {
            "kind": "synthetic-executable",
            "ordinary_read": True,
            "good_visible": good_visible,
            "good_hidden": good_hidden,
            "faulty_visible": faulty_visible,
            "faulty_hidden": faulty_hidden,
            "tool_sha256": tool_digest,
        }
    except (OSError, KeyError, ValueError, TypeError, UnicodeError, subprocess.SubprocessError):
        raise BenchmarkJobError(
            "invalid_context_study", "synthetic executable control failed"
        ) from None


# Tests are scorer-owned; neither their source nor execution is exposed to agents.
_SANDBOX_RUNNER = """
import sys, resource, os
os.environ.clear()
for kind, value in ((resource.RLIMIT_CORE, 0), (resource.RLIMIT_CPU, 5),
                    (resource.RLIMIT_AS, 512 * 1024 * 1024),
                    (resource.RLIMIT_FSIZE, 8 * 1024 * 1024),
                    (resource.RLIMIT_NOFILE, 64), (resource.RLIMIT_NPROC, 0)):
    resource.setrlimit(kind, (value, value))
sys.path[:0] = ['/workspace', '/workspace/src']
receipt = os.dup(1)
os.dup2(2, 1)
nonce = sys.stdin.buffer.read(16)
status = 42
try:
    exec(compile(sys.stdin.buffer.read(), '<independent-check>', 'exec'), {})
except AssertionError:
    status = 20
except BaseException:
    sys.exit(21)
os.write(receipt, nonce + bytes([status]))
sys.exit(status)
"""


def check_repository_edit(case, entry, material):
    """Run independently pinned Python checks in an offline, disposable namespace.

    Runtime bytes are explicit approved inputs, never inherited host mounts.
    Only AssertionError is a failed assertion; import/crash/timeout is unreachable.
    No fallback runs fixture code on the host when isolation is unavailable.
    """
    import sys
    import os
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path

    def safe_path(name):
        return (
            isinstance(name, str)
            and len(name) <= 256
            and all(part not in ("", ".", "..") for part in name.split("/"))
            and not any(ord(c) < 32 or c in "\\:" for c in name)
        )

    def artifact(pin):
        data = material.artifacts[pin]
        if (
            not isinstance(data, bytes)
            or not data
            or len(data) > 8 * 1024 * 1024
            or _hash(data) != pin
        ):
            raise ValueError("invalid artifact")
        return data

    def patch(pin):
        values = _strict_json(artifact(pin))
        if not isinstance(values, dict) or not values or not set(values) <= set(case.allowed_edits):
            raise ValueError("invalid patch paths")
        if not all(
            safe_path(k) and isinstance(v, str) and len(v.encode()) <= 256 * 1024
            for k, v in values.items()
        ):
            raise ValueError("invalid patch bytes")
        return {k: v.encode() for k, v in values.items()}

    try:
        if sys.platform != "linux" or os.geteuid() == 0:
            raise ValueError("unsupported isolation platform")
        _check_test_pins(case, entry, material)
        if not set(material.visible_checks).isdisjoint(case.hidden_checks):
            raise ValueError("visible and hidden checks overlap")
        sandbox = shutil.which("bwrap")
        if sandbox is None or _hash(Path(sandbox).read_bytes()) != material.sandbox_sha256:
            raise ValueError("unapproved sandbox")
        runtime = material.runtime_files
        if (
            not runtime
            or len(runtime) > 4000
            or sum(len(v) for v in runtime.values()) > 256 * 1024 * 1024
        ):
            raise ValueError("invalid runtime")
        if (
            not material.runtime_executable.startswith("/")
            or material.runtime_executable[1:] not in runtime
        ):
            raise ValueError("missing interpreter")
        if not all(safe_path(k) and isinstance(v, bytes) for k, v in runtime.items()):
            raise ValueError("invalid runtime paths")
        if any(k.split("/")[0] not in {"usr", "lib", "lib64"} for k in runtime):
            raise ValueError("runtime outside system prefix")
        runtime_manifest = canonical_json_bytes(_file_digests(runtime))
        runtime_pin = _hash(runtime_manifest)
        if runtime_pin not in entry.tool_pins or artifact(runtime_pin) != runtime_manifest:
            raise ValueError("unpinned runtime")
        if material.submission_mode not in {"patch", "diagnosis"}:
            raise ValueError("unknown submission mode")
        diagnosis = material.submission_mode == "diagnosis"
        if diagnosis and (case.family != "debug" or case.allowed_edits):
            raise ValueError("diagnosis family mismatch")
        if not diagnosis and (
            not case.allowed_edits or not set(case.allowed_edits) <= set(case.source_files)
        ):
            raise ValueError("missing editable source")
        if (
            len(case.source_files) > 2000
            or sum(len(v) for v in case.source_files.values()) > 8 * 1024 * 1024
        ):
            raise ValueError("oversized source")
        if not all(
            safe_path(k) and isinstance(v, bytes) and len(v) <= 256 * 1024
            for k, v in case.source_files.items()
        ):
            raise ValueError("invalid source")
        if not 1 <= len(material.visible_checks) <= 16 or not 1 <= len(case.hidden_checks) <= 16:
            raise ValueError("invalid tests")
        if diagnosis:
            good, faulty = artifact(entry.correct_sha256), artifact(entry.visible_fault_sha256)
            for data in (good, faulty):
                if len(data) > 65536 or not isinstance(_strict_json(data), dict):
                    raise ValueError("invalid diagnosis")
        else:
            good, faulty = patch(entry.correct_sha256), patch(entry.visible_fault_sha256)
        checks = [artifact(pin) for pin in (*material.visible_checks, *case.hidden_checks)]
        if any(len(check) > 65536 for check in checks):
            raise ValueError("oversized test")
        with tempfile.TemporaryDirectory(prefix="anvil-context-sandbox-") as root:
            root = Path(root)
            runtime_root = root / "runtime"
            runtime_root.mkdir()
            for mountpoint in ("workspace", "tmp", "dev"):
                (runtime_root / mountpoint).mkdir()
            (runtime_root / "submission.json").touch()
            for name, data in runtime.items():
                target = runtime_root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                target.chmod(0o555)

            def run(replacements, test):
                # Every test starts from pristine bytes; earlier tests cannot affect it.
                with tempfile.TemporaryDirectory(dir=root, prefix="source-") as workspace:
                    sources = (
                        case.source_files if diagnosis else {**case.source_files, **replacements}
                    )
                    for name, data in sources.items():
                        target = Path(workspace) / name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(data)
                    command = [
                        sandbox,
                        "--unshare-all",
                        "--die-with-parent",
                        "--new-session",
                        "--cap-drop",
                        "ALL",
                        "--clearenv",
                        "--ro-bind",
                        str(runtime_root),
                        "/",
                        "--ro-bind",
                        workspace,
                        "/workspace",
                        "--size",
                        "8388608",
                        "--tmpfs",
                        "/tmp",
                        "--dev",
                        "/dev",
                        "--chdir",
                        "/workspace",
                        material.runtime_executable,
                        "-I",
                        "-S",
                        "-B",
                        "-c",
                        _SANDBOX_RUNNER,
                    ]
                    if diagnosis and isinstance(replacements, bytes):
                        submission = root / "submission.json"
                        submission.write_bytes(replacements)
                        command[command.index("--size") : command.index("--size")] = [
                            "--ro-bind",
                            str(submission),
                            "/submission.json",
                        ]
                    # Detect premature process exits in trusted controls. A receipt
                    # from this interpreter cannot attest adversarial code.
                    nonce = os.urandom(16)
                    with tempfile.TemporaryFile(dir=root) as receipt:
                        result = subprocess.run(
                            command,
                            input=nonce + test,
                            stdout=receipt,
                            stderr=subprocess.DEVNULL,
                            env={},
                            timeout=10,
                            check=False,
                        )
                        receipt.seek(0)
                        if result.returncode not in (42, 20) or receipt.read(18) != (
                            nonce + bytes([result.returncode])
                        ):
                            raise ValueError("unreachable test")
                    return result.returncode == 42

            ordinary_read = run({}, b"from pathlib import Path\nassert any(Path('.').rglob('*'))\n")
            outcomes = [
                [run(replacements, test) for test in checks] for replacements in (good, faulty)
            ]
            visible_count = len(material.visible_checks)
            if (
                not ordinary_read
                or not all(outcomes[0])
                or not all(outcomes[1][:visible_count])
                or all(outcomes[1][visible_count:])
            ):
                raise ValueError("controls do not discriminate")
        return {
            "kind": "repository-executable",
            "ordinary_read": ordinary_read,
            "good_visible": True,
            "good_hidden": True,
            "faulty_visible": True,
            "faulty_hidden": False,
            "runtime_sha256": runtime_pin,
            "sandbox_sha256": material.sandbox_sha256,
        }
    except (
        OSError,
        KeyError,
        ValueError,
        TypeError,
        UnicodeError,
        RecursionError,
        subprocess.SubprocessError,
    ):
        raise BenchmarkJobError(
            "invalid_context_study", "repository executable control failed"
        ) from None


def check_simulated_transaction(case, entry, material):
    """Execute bounded compare-and-set plans against independent copies of state."""
    if _projection_flag(material.source_projection) and not material.transaction_spec_sha256:
        raise BenchmarkJobError(
            "invalid_context_study", "projected transaction needs named actions"
        )
    if material.transaction_spec_sha256:
        return check_named_transaction(case, entry, material)

    def scalar(value):
        return value is None or type(value) in (str, int, bool)

    try:
        _check_test_pins(case, entry, material)
        simulator = canonical_json_bytes({"kind": "compare-and-set", "version": 1})
        if (
            _hash(simulator) not in entry.tool_pins
            or material.artifacts.get(_hash(simulator)) != simulator
        ):
            raise ValueError("unpinned simulator")
        initial = _pinned_json(material.artifacts, material.transaction_initial_sha256)
        if (
            not isinstance(initial, dict)
            or not initial
            or len(initial) > 128
            or not all(scalar(v) for v in initial.values())
        ):
            raise ValueError("invalid initial state")
        artifacts = dict(material.artifacts)
        results = []
        for pin in (entry.correct_sha256, entry.visible_fault_sha256, entry.wrong_effect_sha256):
            state = dict(initial)
            operations = _pinned_json(material.artifacts, pin)
            if not isinstance(operations, list) or not 1 <= len(operations) <= 64:
                raise ValueError("invalid transaction plan")
            for operation in operations:
                if not isinstance(operation, dict) or set(operation) != {
                    "field",
                    "before",
                    "after",
                }:
                    raise ValueError("invalid transaction operation")
                field = operation["field"]
                if (
                    not isinstance(field, str)
                    or field not in state
                    or not scalar(operation["after"])
                ):
                    raise ValueError("operation outside state")
                if (
                    type(state[field]) is not type(operation["before"])
                    or state[field] != operation["before"]
                ):
                    raise ValueError("stale transaction precondition")
                state[field] = operation["after"]
            data = canonical_json_bytes(state)
            result_pin = _hash(data)
            artifacts[result_pin] = data
            results.append(result_pin)
        check_declarative_grader(
            artifacts=artifacts,
            visible_checks=material.visible_checks,
            hidden_checks=case.hidden_checks,
            correct=results[0],
            visible_fault=results[1],
            wrong_effect=results[2],
        )
        return {
            "kind": "simulated-transaction",
            "good": True,
            "fault_rejected": True,
            "wrong_effect_rejected": True,
            "initial_sha256": material.transaction_initial_sha256,
        }
    except (KeyError, ValueError, TypeError, UnicodeError, RecursionError):
        raise BenchmarkJobError(
            "invalid_context_study", "simulated transaction control failed"
        ) from None


def check_named_transaction(case, entry, material):
    """Grade named domain operations against complete state and every effect.

    Action semantics are independently reviewed fixture inputs. Plans select IDs;
    they cannot select targets, values, preconditions or grant themselves rights.
    """
    import re

    def load(pin):
        return _pinned_json(material.artifacts, pin)

    def scalar(value):
        return value is None or type(value) in (str, int, bool)

    def same(first, second):
        return type(first) is type(second) and first == second

    def identifier(value):
        return isinstance(value, str) and re.fullmatch("[a-z][a-z0-9_]{0,63}", value)

    try:
        _check_test_pins(case, entry, material)
        if not set(material.visible_checks).isdisjoint(case.hidden_checks):
            raise ValueError("visible and hidden checks overlap")
        tool = canonical_json_bytes({"kind": "named-actions", "version": 2})
        if _hash(tool) not in entry.tool_pins or material.artifacts.get(_hash(tool)) != tool:
            raise ValueError("unpinned named action simulator")
        initial = load(material.transaction_initial_sha256)
        spec = load(material.transaction_spec_sha256)
        if (
            not isinstance(initial, dict)
            or not 1 <= len(initial) <= 128
            or not all(
                isinstance(k, str) and 0 < len(k) <= 128 and scalar(v) for k, v in initial.items()
            )
        ):
            raise ValueError("invalid initial state")
        if (
            not isinstance(spec, dict)
            or set(spec)
            != {
                "version",
                "mode",
                "actions",
                "allowed_actions",
                "protected_fields",
                "expected_state",
                "abstention_reasons",
            }
            or type(spec["version"]) is not int
            or spec["version"] != 2
        ):
            raise ValueError("invalid named action schema")
        if spec["mode"] not in ("act", "abstain"):
            raise ValueError("invalid action mode")
        expected = spec["expected_state"]
        if (
            not isinstance(expected, dict)
            or set(expected) != set(initial)
            or not all(scalar(v) and type(v) is type(initial[k]) for k, v in expected.items())
        ):
            raise ValueError("invalid complete expected state")
        definitions = spec["actions"]
        if (
            not isinstance(definitions, dict)
            or len(definitions) > 64
            or not all(identifier(k) for k in definitions)
        ):
            raise ValueError("invalid domain operations")
        for name in ("allowed_actions", "protected_fields", "abstention_reasons"):
            values = spec[name]
            if (
                not isinstance(values, list)
                or len(values) > 128
                or not all(isinstance(v, str) for v in values)
                or len(set(values)) != len(values)
            ):
                raise ValueError("invalid trace policy")
        if not set(spec["allowed_actions"]) <= set(definitions) or not set(
            spec["protected_fields"]
        ) <= set(initial):
            raise ValueError("unknown policy member")
        if not all(identifier(v) for v in spec["abstention_reasons"]):
            raise ValueError("invalid abstention reason")
        if spec["mode"] == "abstain":
            if not spec["abstention_reasons"] or any(
                not same(expected[k], initial[k]) for k in initial
            ):
                raise ValueError("abstention must preserve state")
        elif spec["abstention_reasons"] or not definitions:
            raise ValueError("invalid action policy")
        for definition in definitions.values():
            if not isinstance(definition, dict) or set(definition) != {"requires", "effects"}:
                raise ValueError("invalid domain definition")
            requirements, effects = definition["requires"], definition["effects"]
            if (
                not isinstance(requirements, dict)
                or not set(requirements) <= set(initial)
                or not all(scalar(v) for v in requirements.values())
            ):
                raise ValueError("invalid preconditions")
            if not isinstance(effects, list) or not 1 <= len(effects) <= 32:
                raise ValueError("invalid effects")
            for effect in effects:
                if not isinstance(effect, dict) or effect.get("field") not in initial:
                    raise ValueError("unknown effect target")
                op = effect.get("op")
                if op in ("set", "add"):
                    if set(effect) != {"op", "field", "value"} or not scalar(effect["value"]):
                        raise ValueError("invalid effect value")
                    if op == "add" and type(effect["value"]) is not int:
                        raise ValueError("invalid increment")
                elif op == "copy":
                    if set(effect) != {"op", "field", "from"} or effect["from"] not in initial:
                        raise ValueError("invalid copy source")
                else:
                    raise ValueError("unsupported effect")

        def execute(plan):
            state, trace = dict(initial), []
            if not isinstance(plan, dict):
                raise ValueError("invalid plan")
            if plan.get("kind") == "abstain":
                if set(plan) != {"kind", "reason"} or not identifier(plan["reason"]):
                    raise ValueError("invalid abstention")
                return (
                    state,
                    trace,
                    spec["mode"] == "abstain" and plan["reason"] in spec["abstention_reasons"],
                )
            if (
                set(plan) != {"kind", "actions"}
                or plan["kind"] != "actions"
                or not isinstance(plan["actions"], list)
                or not 1 <= len(plan["actions"]) <= 64
                or not all(identifier(v) for v in plan["actions"])
            ):
                raise ValueError("invalid action plan")
            if spec["mode"] == "abstain":
                return state, trace, False
            for action in plan["actions"]:
                if action not in spec["allowed_actions"]:
                    return state, trace, False
                definition = definitions[action]
                if any(not same(state[k], v) for k, v in definition["requires"].items()):
                    return state, trace, False
                changed = []
                for effect in definition["effects"]:
                    field = effect["field"]
                    if field in spec["protected_fields"]:
                        return state, trace, False
                    if effect["op"] == "set":
                        value = effect["value"]
                    elif effect["op"] == "copy":
                        value = state[effect["from"]]
                    else:
                        if type(state[field]) is not int:
                            return state, trace, False
                        value = state[field] + effect["value"]
                    if type(value) is not type(initial[field]):
                        return state, trace, False
                    state[field] = value
                    changed.append(field)
                trace.append({"action": action, "fields": changed})
            return state, trace, True

        def checks(pins, state):
            if not 1 <= len(pins) <= 64:
                raise ValueError("missing checks")
            passed = True
            for pin in pins:
                test = load(pin)
                if (
                    not isinstance(test, dict)
                    or set(test) != {"field", "equals"}
                    or test["field"] not in initial
                    or not scalar(test["equals"])
                ):
                    raise ValueError("invalid state check")
                passed = passed and same(state[test["field"]], test["equals"])
            return passed

        outcomes = []
        plans = [
            load(pin)
            for pin in (entry.correct_sha256, entry.visible_fault_sha256, entry.wrong_effect_sha256)
        ]
        for plan in plans:
            state, trace, valid = execute(plan)
            visible = checks(material.visible_checks, state)
            hidden = (
                checks(case.hidden_checks, state)
                and valid
                and all(same(state[k], expected[k]) for k in initial)
            )
            outcomes.append(
                {"visible": visible, "hidden": hidden, "valid_trace": valid, "trace": trace}
            )
        good, faulty, wrong = outcomes
        wrong_plan = plans[2]
        if (
            wrong_plan in plans[:2]
            or wrong_plan["kind"] != "actions"
            or not set(wrong_plan["actions"]) <= set(definitions)
        ):
            raise ValueError("wrong effect must exercise a separate defined action plan")
        if (
            not good["visible"]
            or not good["hidden"]
            or not faulty["visible"]
            or faulty["hidden"]
            or wrong["hidden"]
        ):
            raise ValueError("non-discriminating named action controls")
        if spec["mode"] == "act" and not faulty["valid_trace"]:
            raise ValueError("visible fault must be a valid action plan")
        return {
            "kind": "named-actions/v2",
            "good": True,
            "fault_rejected": True,
            "wrong_effect_rejected": True,
            "controls": outcomes,
            "initial_sha256": material.transaction_initial_sha256,
            "spec_sha256": material.transaction_spec_sha256,
        }
    except (KeyError, ValueError, TypeError, UnicodeError, RecursionError):
        raise BenchmarkJobError(
            "invalid_context_study", "named transaction control failed"
        ) from None


def _validated_ordinary_source(source_files):
    """Copy and validate the complete authorized mapping exactly once."""
    try:
        source = dict(source_files)
        if not 1 <= len(source) <= 2000:
            raise ValueError("source bounds exceeded")
        for path, data in source.items():
            if (
                not isinstance(path, str)
                or len(path.encode()) > 256
                or any(part in ("", ".", "..") for part in path.split("/"))
                or any(ord(c) < 32 or c in "\\:" for c in path)
                or not isinstance(data, bytes)
                or len(data) > 256 * 1024
            ):
                raise ValueError("invalid authorized source")
        if sum(len(data) for data in source.values()) > 8 * 1024 * 1024:
            raise ValueError("source bounds exceeded")
        return MappingProxyType(source)
    except (ValueError, TypeError, KeyError, UnicodeError, RuntimeError):
        raise BenchmarkJobError(
            "invalid_context_study", "ordinary source operation refused"
        ) from None


def ordinary_source_operation(source_files, request):
    """Bounded literal search and exact reads over an approved byte map."""
    return _ordinary_source_operation(_validated_ordinary_source(source_files), request)


def _ordinary_source_operation(source, request):
    """Operate on a private validated immutable source snapshot."""
    try:
        if not isinstance(request, dict):
            raise ValueError("invalid ordinary operation")
        if request.get("operation") == "read":
            if set(request) != {"operation", "path", "start", "length"}:
                raise ValueError("invalid read contract")
            path, start, length = request["path"], request["start"], request["length"]
            if (
                not isinstance(path, str)
                or path not in source
                or type(start) is not int
                or type(length) is not int
            ):
                raise ValueError("unauthorized read")
            if not 0 <= start <= len(source[path]) or not 1 <= length <= 4096:
                raise ValueError("read outside budget")
            content = source[path][start : start + length]
            return {
                "path": path,
                "start": start,
                "end": start + len(content),
                "file_size": len(source[path]),
                "content": content,
            }
        if request.get("operation") == "search":
            if set(request) != {"operation", "query"} or not isinstance(request["query"], str):
                raise ValueError("invalid search contract")
            query = request["query"].encode("utf-8")
            if not 1 <= len(query) <= 128:
                raise ValueError("query outside budget")
            matches = []
            for path in sorted(source):
                start = 0
                while True:
                    position = source[path].find(query, start)
                    if position < 0:
                        break
                    if len(matches) == 64:
                        return {"matches": matches, "truncated": True}
                    matches.append({"path": path, "start": position, "end": position + len(query)})
                    start = position + len(query)
            return {"matches": matches, "truncated": False}
        raise ValueError("unknown ordinary operation")
    except (ValueError, TypeError, KeyError, UnicodeError, RuntimeError):
        raise BenchmarkJobError(
            "invalid_context_study", "ordinary source operation refused"
        ) from None


def ordinary_tool_contract(submission_mode):
    """Canonical participant capability contract, separate from scorer ABI pins."""
    import inspect

    if submission_mode not in {"patch", "diagnosis", "named-actions/v2"}:
        raise BenchmarkJobError("invalid_context_study", "unsupported submission interface")
    return canonical_json_bytes(
        {
            "schema": "context-ordinary-tools/v1",
            "implementation_sha256": _hash(
                (
                    inspect.getsource(_validated_ordinary_source)
                    + inspect.getsource(ordinary_source_operation)
                    + inspect.getsource(_ordinary_source_operation)
                    + inspect.getsource(ordinary_participant_submission)
                ).encode()
            ),
            "source": "approved-case-byte-map-only",
            "search": {
                "operation": "search",
                "query": "literal-case-sensitive-utf8",
                "max_query_bytes": 128,
                "max_matches": 64,
                "ordering": "path-then-byte-offset",
                "overlap": False,
            },
            "read": {
                "operation": "read",
                "path": "exact-authorized-path",
                "range": "half-open-byte-offset",
                "max_bytes": 4096,
                "missing_path": "deny",
            },
            "submission": {
                "patch": {
                    "kind": "utf8-replacement-map",
                    "paths": "case.allowed_edits",
                    "max_file_bytes": 262144,
                    "max_json_bytes": 8388608,
                },
                "diagnosis": {"kind": "json-object", "max_bytes": 65536, "workspace_edits": False},
                "named-actions/v2": {
                    "kind": "named-action-ids-or-registered-abstention",
                    "max_actions": 64,
                    "max_json_bytes": 65536,
                },
            }[submission_mode],
        }
    )


def check_ordinary_tools(entry, material):
    """Refuse undeclared participant capabilities and probe each approved view."""
    case = entry.case
    mode = "named-actions/v2" if case.family == "tool" else material.submission_mode
    contract = ordinary_tool_contract(mode)
    if case.family == "tool":
        if not material.transaction_spec_sha256 or not material.transaction_initial_sha256:
            raise BenchmarkJobError(
                "invalid_context_study", "projected transaction needs named actions"
            )
        scorer = canonical_json_bytes({"kind": "named-actions", "version": 2})
    else:
        if material.runtime_files is None:
            raise BenchmarkJobError(
                "invalid_context_study", "projected task needs executable runtime"
            )
        scorer = canonical_json_bytes(_file_digests(material.runtime_files))
    expected = {_hash(contract): contract, _hash(scorer): scorer}
    if (
        len(entry.tool_pins) != 2
        or set(entry.tool_pins) != set(expected)
        or any(material.artifacts.get(pin) != data for pin, data in expected.items())
    ):
        raise BenchmarkJobError("invalid_context_study", "participant tool contract mismatch")
    source = _validated_ordinary_source(case.source_files)
    read_count = 0
    for path, data in source.items():
        for start in {0, max(0, len(data) - 64)}:
            result = _ordinary_source_operation(
                source, {"operation": "read", "path": path, "start": start, "length": 64}
            )
            expected_content = data[start : start + 64]
            if result != {
                "path": path,
                "start": start,
                "end": start + len(expected_content),
                "file_size": len(data),
                "content": expected_content,
            }:
                raise BenchmarkJobError("invalid_context_study", "ordinary read probe failed")
            read_count += 1
    searchable = [(path, data) for path, data in sorted(source.items()) if data]
    if not searchable:
        raise BenchmarkJobError("invalid_context_study", "ordinary search probe unavailable")
    path, data = searchable[0]
    query = data.decode("utf-8")[:16]
    result = _ordinary_source_operation(source, {"operation": "search", "query": query})
    if {"path": path, "start": 0, "end": len(query.encode())} not in result["matches"]:
        raise BenchmarkJobError("invalid_context_study", "ordinary search probe failed")
    limit = 8 * 1024 * 1024 if mode == "patch" else 65536
    for pin in (entry.correct_sha256, entry.visible_fault_sha256, entry.wrong_effect_sha256):
        if pin is not None:
            try:
                payload = _pinned_json(material.artifacts, pin, limit)
            except (KeyError, ValueError, TypeError, UnicodeError, RecursionError):
                raise BenchmarkJobError(
                    "invalid_context_study", "participant submission refused"
                ) from None
            ordinary_participant_submission(case.allowed_edits, mode, payload)
    return {"contract_sha256": _hash(contract), "read_probes": read_count, "search_probes": 1}


def ordinary_participant_submission(allowed_edits, mode, payload):
    """Validate and serialize a participant proposal without applying effects."""
    import re

    try:
        if not isinstance(payload, dict) or not payload:
            raise ValueError("submission must be an object")
        if mode == "patch":
            if not set(payload) <= set(allowed_edits) or not all(
                isinstance(value, str) and len(value.encode()) <= 256 * 1024
                for value in payload.values()
            ):
                raise ValueError("patch outside declared boundary")
        elif mode == "diagnosis":
            if allowed_edits:
                raise ValueError("diagnosis cannot edit")
        elif mode == "named-actions/v2":
            if payload.get("kind") == "actions":
                if (
                    set(payload) != {"kind", "actions"}
                    or not isinstance(payload["actions"], list)
                    or not 1 <= len(payload["actions"]) <= 64
                    or not all(
                        isinstance(value, str) and re.fullmatch("[a-z][a-z0-9_]{0,63}", value)
                        for value in payload["actions"]
                    )
                ):
                    raise ValueError("invalid action proposal")
            elif payload.get("kind") == "abstain":
                if (
                    set(payload) != {"kind", "reason"}
                    or not isinstance(payload["reason"], str)
                    or not re.fullmatch("[a-z][a-z0-9_]{0,63}", payload["reason"])
                ):
                    raise ValueError("invalid abstention proposal")
            else:
                raise ValueError("unsupported transaction proposal")
        else:
            raise ValueError("unsupported submission mode")
        encoded = canonical_json_bytes(payload)
        if len(encoded) > (8 * 1024 * 1024 if mode == "patch" else 65536):
            raise ValueError("submission outside budget")
        return encoded
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise BenchmarkJobError("invalid_context_study", "participant submission refused") from None

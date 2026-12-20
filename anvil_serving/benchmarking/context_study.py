"""Offline registration and scoring for the repository-context experiment.

The fixture owner supplies reviewed, materialized files and Git provenance.
Only trusted in-process inventory admission resolves local Git history and
runs fixture controls. Re-freeze against the approved digest before execution.
Only the summary may leave the scorer.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import asdict, dataclass, fields, replace
from typing import Mapping, Sequence

from ..context.export import canonical, digest
from ..context.search import Excerpt
from .jobs import BenchmarkJobError, canonical_json_bytes

_STAGES = {"calibration": 6, "decision": 60, "replication": 60}
_ARMS = ("U", "A", "B", "O")
_ATTEMPTS = 3
# Bound the exact variable part of Result.wire, checked on every prepared grant.
ORACLE_ENVELOPE_BYTES = 256
_LIMITS = {"input_tokens": 16_384, "output_tokens": 32_768, "reads": 6, "seconds": 600}


@dataclass(frozen=True)
class EvidenceRange:
    path: str
    start: int
    end: int
    sha256: str


@dataclass(frozen=True)
class StudyCase:
    """Private owner registration. Byte offsets are half-open.

    change_id groups related fixes and backports. related_revisions identifies
    other inputs in the same change family, not the entire Git ancestry.
    solution_blobs includes every answer-bearing file, including patch text.
    """

    task_id: str
    split: str
    family: str
    difficulty: str
    repository: str
    revision: str
    related_revisions: tuple[str, ...]
    fix_revision: str
    change_id: str
    prompt_sha256: str
    source_files: Mapping[str, bytes]
    evidence: tuple[EvidenceRange, ...]
    allowed_edits: tuple[str, ...]
    expected_state_sha256: str
    hidden_checks: tuple[str, ...]
    solution_blobs: tuple[str, ...]
    answerable: bool = True


def _require(condition: object, message: str) -> None:
    if not condition:
        raise BenchmarkJobError("invalid_context_study", message)


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _pin(value: str, *, git: bool = False) -> None:
    _require(
        isinstance(value, str)
        and len(value) in ((40, 64) if git else (64,))
        and re.fullmatch("[0-9a-f]+", value)
        and value.strip("0"),
        "invalid content pin",
    )


def oracle_ranges(case: StudyCase):
    """Coalesce touching or overlapping full lines, then split without dropping bytes."""
    ranges = []
    for label in sorted(case.evidence, key=lambda label: (label.path, label.start, label.end)):
        data = case.source_files[label.path]
        start = data.rfind(b"\n", 0, label.start) + 1
        end = data.find(b"\n", label.end - 1) + 1 or len(data)
        if ranges and ranges[-1][0] == label.path and start <= ranges[-1][2]:
            _, start, previous_end = ranges.pop()
            end = max(end, previous_end)
        _require(len(ranges) < 6, "oracle excerpt limits exceeded")
        ranges.append((label.path, start, end))

    excerpts = []
    for path, start, end in ranges:
        data = case.source_files[path]
        while start < end:
            stop = end if end - start <= 4096 else data.rfind(b"\n", start, start + 4096) + 1
            _require(stop > start and len(excerpts) < 6, "oracle excerpt limits exceeded")
            excerpts.append((path, start, stop))
            start = stop
    return excerpts


def _source_manifest(case: StudyCase, protected: set[str]) -> dict[str, str]:
    files = case.source_files
    _require(0 < len(files) <= 2000, "invalid file count")
    manifest = {}
    seen = set()
    total = 0
    for path, content in files.items():
        _require(
            isinstance(path, str)
            and len(path.encode()) <= 256
            and all(part not in {"", ".", ".."} for part in path.split("/"))
            and not re.search(r"[\x00-\x1f\x7f\\:]", path)
            and path.casefold() not in seen,
            "invalid or ambiguous source label",
        )
        seen.add(path.casefold())
        _require(
            isinstance(content, bytes) and len(content) <= 256 * 1024 and b"\0" not in content,
            "invalid source bytes",
        )
        total += len(content)
        _require(total <= 32 * 1024 * 1024, "source collection too large")
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            raise BenchmarkJobError("invalid_context_study", "non-UTF-8 source") from None
        manifest[path] = hashlib.sha256(content).hexdigest()
        _require(manifest[path] not in protected, "protected fixture in eligible tree")
    _require(all(path in files for path in case.allowed_edits), "edit outside input tree")
    _require(case.family in ("tool", "debug") or case.allowed_edits, "missing edit boundary")
    _require(bool(case.evidence) is case.answerable, "evidence labels must match answerability")
    for label in case.evidence:
        content = files.get(label.path, b"")
        _require(
            type(label.start) is int
            and type(label.end) is int
            and 0 <= label.start < label.end <= len(content),
            "invalid evidence range",
        )
        excerpt = content[label.start : label.end]
        _require(hashlib.sha256(excerpt).hexdigest() == label.sha256, "evidence hash mismatch")
        _require(label.sha256 not in protected, "protected fixture in evidence")
        try:
            excerpt.decode("utf-8")
        except UnicodeDecodeError:
            raise BenchmarkJobError("invalid_context_study", "invalid UTF-8 boundary") from None
    # Reserve the envelope (grant pin, epoch, expiry and nonce) in Result.wire.
    records = []
    for path, start, end in oracle_ranges(case):
        chunk = files[path][start:end]
        records.append(asdict(Excerpt(path, start, end, chunk.decode(), digest(chunk), "0" * 64)))
    _require(len(canonical(records)) + ORACLE_ENVELOPE_BYTES <= 32768, "oracle wire limit exceeded")
    return manifest


def freeze_study(cases: Sequence[StudyCase], *, controls_sha256: str) -> dict:
    """Bind the owner-labelled corpus and a digest of the pinned run controls.

    The controls digest covers model, runtime, harness, tool schemas, sampler,
    template, policy, tokenizer and cache protocol. This check detects declared
    lineage conflicts and exact blob reuse. The fixture owner must independently
    exclude semantic leakage, such as a solution rewritten in documentation.
    """
    _pin(controls_sha256)
    _require(len(cases) == sum(_STAGES.values()), "unexpected study size")
    _require(Counter(c.split for c in cases) == _STAGES, "wrong split sizes")
    for split in ("decision", "replication"):
        group = [c for c in cases if c.split == split]
        _require(len({c.repository for c in group}) >= 3, "insufficient repository diversity")
        _require(
            Counter(c.family for c in group) == {"edit": 20, "debug": 20, "tool": 20},
            "unbalanced task families",
        )

    # Collect all protected pins first, including those in later holdouts.
    protected: set[str] = set()
    solutions: set[str] = set()
    inputs: dict[str, str] = {}
    for name in ("task_id", "change_id", "prompt_sha256", "fix_revision"):
        _require(len({getattr(c, name) for c in cases}) == len(cases), "reused study identity")
    for case in cases:
        _require(case.family in ("edit", "debug", "tool"), "invalid task family")
        for value in (case.repository, case.task_id, case.change_id, case.difficulty):
            _require(isinstance(value, str) and value.strip(), "missing owner label")
        _require(case.hidden_checks and case.solution_blobs, "missing private fixture pins")
        for items in (case.allowed_edits, case.hidden_checks, case.solution_blobs, case.evidence):
            _require(len(set(items)) == len(items), "duplicate fixture entry")
        for pin in (
            case.prompt_sha256,
            case.expected_state_sha256,
            *case.hidden_checks,
            *case.solution_blobs,
        ):
            _pin(pin)
        _require(solutions.isdisjoint(case.solution_blobs), "overlapping solution")
        solutions.update(case.solution_blobs)
        protected.update(case.hidden_checks)
        protected.update(case.solution_blobs)
        _pin(case.fix_revision, git=True)
        for revision in (case.revision, *case.related_revisions):
            _pin(revision, git=True)
            _require(
                inputs.setdefault(revision, case.split) == case.split, "related revision overlap"
            )
    _require(inputs.keys().isdisjoint(c.fix_revision for c in cases), "solution revision in inputs")

    registrations = {}
    tree_splits: dict[str, str] = {}
    for case in cases:
        _require(case.prompt_sha256 not in protected, "protected prompt")
        record = {
            f.name: getattr(case, f.name)
            for f in fields(case)
            if f.name not in ("source_files", "evidence")
        }
        tree = _digest(_source_manifest(case, protected))
        _require(tree_splits.setdefault(tree, case.split) == case.split, "input tree overlap")
        record["tree_sha256"] = tree
        record["evidence"] = [asdict(item) for item in case.evidence]
        registrations[case.task_id] = _digest(record)

    stages = {}
    for split, size in _STAGES.items():
        trajectories = size * len(_ARMS) * _ATTEMPTS
        stages[split] = {
            "tasks": size,
            "max_trajectories": trajectories,
            "max_output_tokens": trajectories * _LIMITS["output_tokens"],
            "requires": {
                "calibration": "authorized_preflight",
                "decision": "calibration_passed",
                "replication": "decision_passed",
            }[split],
        }
    total = sum(s["max_trajectories"] for s in stages.values())
    plan = {
        "schema": "anvil-serving.context-study/v1",
        "controls_sha256": controls_sha256,
        "arms": list(_ARMS),
        "attempts_per_arm": _ATTEMPTS,
        "limits": dict(_LIMITS),
        "stages": stages,
        "max_trajectories": total,
        "max_input_tokens": total * _LIMITS["input_tokens"],
        "max_output_tokens": total * _LIMITS["output_tokens"],
        "max_wall_seconds_serial": total * _LIMITS["seconds"],
        "paid_api_allowed": False,
        "decision": "hold",
        "requests_sent": 0,
    }
    return {**plan, "study_sha256": _digest([plan, registrations])}


def score_attempt(
    *,
    case: StudyCase,
    arm: str,
    retrieval: str,
    visible_passed: bool,
    hidden_results: Mapping[str, bool],
) -> dict:
    """Score a completed attempt from independent checks, including retrieval failures."""
    _require(arm in _ARMS, "unknown study arm")
    if retrieval in ("missing", "denied"):
        reason = retrieval
    elif arm in ("B", "O") and retrieval != "applied":
        reason = "missing"
    elif arm in ("U", "A") and retrieval != "not_requested":
        reason = "unexpected_retrieval"
    elif visible_passed is not True:
        reason = "visible_failed"
    else:
        complete = bool(case.hidden_checks) and hidden_results.keys() == set(case.hidden_checks)
        passed = complete and all(value is True for value in hidden_results.values())
        reason = "passed" if passed else "hidden_failed"
    return {"counted": True, "solved": reason == "passed", "reason": reason}


@dataclass(frozen=True)
class InventoryEntry:
    """Private registration metadata; provenance and execution need independent review."""

    case: StudyCase
    issue_family: str
    source_permission_sha256: str
    history_review_sha256: str
    tool_pins: tuple[str, ...]
    test_pins: tuple[str, ...]
    correct_sha256: str
    visible_fault_sha256: str
    wrong_effect_sha256: str | None = None


def _snapshot_inventory(entries, verify):
    """Capture all nested caller-owned input before any validation or digesting."""
    from pathlib import Path
    from types import MappingProxyType
    from .context_inventory import (
        OfflineCaseMaterial,
        OfflineInventoryVerifier,
        _FrozenFiles,
        _projection_flag,
    )

    _require(type(verify) is OfflineInventoryVerifier, "unsupported inventory verifier")
    try:

        def snapshot_entry(entry):
            if type(entry) is not InventoryEntry or type(entry.case) is not StudyCase:
                raise TypeError("unsupported registration")
            labels = tuple(entry.case.evidence)
            if any(
                type(label) is not EvidenceRange
                or type(label.path) is not str
                or type(label.sha256) is not str
                or type(label.start) is not int
                or type(label.end) is not int
                for label in labels
            ):
                raise TypeError("unsupported evidence range")
            return replace(
                entry,
                case=replace(
                    entry.case,
                    source_files=_FrozenFiles(entry.case.source_files),
                    related_revisions=tuple(entry.case.related_revisions),
                    evidence=tuple(replace(label) for label in labels),
                    allowed_edits=tuple(entry.case.allowed_edits),
                    hidden_checks=tuple(entry.case.hidden_checks),
                    solution_blobs=tuple(entry.case.solution_blobs),
                ),
                tool_pins=tuple(entry.tool_pins),
                test_pins=tuple(entry.test_pins),
            )

        frozen_entries = tuple(snapshot_entry(entry) for entry in entries)
        materials = {
            key: OfflineCaseMaterial(
                repository=Path(material.repository).resolve(strict=True),
                artifacts=MappingProxyType(dict(material.artifacts)),
                visible_checks=tuple(material.visible_checks),
                prompt=material.prompt,
                synthetic_tool_sha256=material.synthetic_tool_sha256,
                runtime_files=(
                    _FrozenFiles(material.runtime_files)
                    if material.runtime_files is not None
                    else None
                ),
                sandbox_sha256=material.sandbox_sha256,
                runtime_executable=material.runtime_executable,
                source_projection=_projection_flag(material.source_projection),
                submission_mode=material.submission_mode,
                transaction_initial_sha256=material.transaction_initial_sha256,
                transaction_spec_sha256=material.transaction_spec_sha256,
            )
            for key, material in dict(verify.materials).items()
        }
        _require(
            all(
                isinstance(data, bytes)
                for material in materials.values()
                for data in material.artifacts.values()
            ),
            "invalid artifact bytes",
        )
        _require(
            all(isinstance(material.prompt, bytes) for material in materials.values()),
            "invalid prompt bytes",
        )
        snapshot_verifier = OfflineInventoryVerifier(
            MappingProxyType(materials),
            approved_permissions=verify.approved_permissions,
            reviewed_histories=verify.reviewed_histories,
        )
        return frozen_entries, snapshot_verifier
    except (TypeError, AttributeError, ValueError, RuntimeError, OSError):
        raise BenchmarkJobError("invalid_context_study", "invalid inventory snapshot") from None


def validate_inventory(entries: Sequence[InventoryEntry], *, verify) -> dict:
    entries, verify = _snapshot_inventory(entries, verify)
    return _validate_inventory_snapshot(entries, verify=verify)


def _validate_inventory_snapshot(entries: Sequence[InventoryEntry], *, verify) -> dict:
    """Validate private registrations using an independently supplied offline verifier.

    The bounded offline verifier checks pinned declarative artifacts, source
    snapshots and controls. Independent review owns provenance and permissions.
    Trusted pinned checks may execute inside the isolated repository adapter.
    This is not authorization to inspect or run a real repository.
    """
    from .context_inventory import OfflineInventoryVerifier, _file_digests

    _require(type(verify) is OfflineInventoryVerifier, "unsupported inventory verifier")
    splits = {"development", "calibration", "decision", "replication", "negative"}
    _require({entry.case.split for entry in entries} == splits, "missing inventory split")
    families: dict[str, str] = {}
    task_ids: set[str] = set()
    protected = set()
    input_revisions: dict[str, str] = {}
    fix_revisions: set[str] = set()
    identities: dict[tuple[str, str], str] = {}
    for entry in entries:
        case = entry.case
        _require(case.task_id not in task_ids, "duplicate task")
        task_ids.add(case.task_id)
        for kind, values in (
            ("change", (case.change_id,)),
            ("fix", (case.fix_revision,)),
            ("prompt", (case.prompt_sha256,)),
            ("solution", case.solution_blobs),
        ):
            for value in values:
                _require(
                    identities.setdefault((kind, value), case.split) == case.split,
                    f"{kind} overlap across splits",
                )
        _pin(case.fix_revision, git=True)
        fix_revisions.add(case.fix_revision)
        for revision in (case.revision, *case.related_revisions):
            _pin(revision, git=True)
            _require(
                input_revisions.setdefault(revision, case.split) == case.split, "revision overlap"
            )
        _require(
            isinstance(entry.issue_family, str)
            and entry.issue_family
            and entry.issue_family == entry.issue_family.strip(),
            "invalid issue family",
        )
        _require(
            families.setdefault(entry.issue_family, case.split) == case.split,
            "issue family overlap",
        )
        _require(entry.tool_pins and entry.test_pins, "missing tool or test pins")
        for pin in (
            entry.source_permission_sha256,
            entry.history_review_sha256,
            *entry.tool_pins,
            *entry.test_pins,
            entry.correct_sha256,
            entry.visible_fault_sha256,
            *case.hidden_checks,
            *case.solution_blobs,
        ):
            _pin(pin)
        if case.family == "tool":
            _require(entry.wrong_effect_sha256 is not None, "missing wrong effect control")
        if entry.wrong_effect_sha256 is not None:
            _pin(entry.wrong_effect_sha256)
        protected.update(case.hidden_checks)
        protected.update(case.solution_blobs)
        protected.update((entry.correct_sha256, entry.visible_fault_sha256))
        if entry.wrong_effect_sha256:
            protected.add(entry.wrong_effect_sha256)
    _require(input_revisions.keys().isdisjoint(fix_revisions), "solution revision in inputs")
    from .context_inventory import ProtectedArtifactScanner, _strict_json

    private_artifacts: dict[str, bytes] = {}
    patch_artifacts: dict[str, bytes] = {}
    deletion_targets: dict[str, set[tuple[str, str]]] = {}
    for entry in entries:
        try:
            artifacts = verify.materials[entry.case.task_id].artifacts
            proposals = (entry.correct_sha256, entry.visible_fault_sha256)
            if entry.wrong_effect_sha256 is not None:
                proposals += (entry.wrong_effect_sha256,)
            for pin in (*entry.case.hidden_checks, *entry.case.solution_blobs, *proposals):
                data = artifacts[pin]
                _require(
                    isinstance(data, bytes) and hashlib.sha256(data).hexdigest() == pin,
                    "altered private artifact",
                )
                private_artifacts[pin] = data
            material = verify.materials[entry.case.task_id]
            if material.transaction_spec_sha256:
                specification = artifacts[material.transaction_spec_sha256]
                _require(
                    hashlib.sha256(specification).hexdigest() == material.transaction_spec_sha256,
                    "altered transaction specification",
                )
                private_artifacts[material.transaction_spec_sha256] = specification
                protected.add(material.transaction_spec_sha256)
            if material.runtime_files is not None and material.submission_mode == "patch":
                for pin in proposals:
                    _require(
                        len(private_artifacts[pin]) <= 8 * 1024 * 1024, "oversized patch control"
                    )
                    try:
                        replacements = _strict_json(private_artifacts[pin])
                    except (ValueError, RecursionError):
                        raise BenchmarkJobError(
                            "invalid_context_study", "invalid patch controls"
                        ) from None
                    _require(isinstance(replacements, dict), "invalid patch controls")
                    for path, text in replacements.items():
                        _require(isinstance(text, str), "invalid patch control bytes")
                        replacement = text.encode()
                        if replacement and replacement != entry.case.source_files.get(path):
                            replacement_pin = hashlib.sha256(replacement).hexdigest()
                            protected.add(replacement_pin)
                            patch_artifacts[replacement_pin] = replacement
                            if replacement in entry.case.source_files.get(path, b""):
                                deletion_targets.setdefault(replacement_pin, set()).add(
                                    (entry.case.task_id, path)
                                )
        except (KeyError, AttributeError, TypeError, ValueError, RecursionError):
            raise BenchmarkJobError("invalid_context_study", "missing private artifact") from None
    private_scanner = ProtectedArtifactScanner(private_artifacts)
    patch_scanner = ProtectedArtifactScanner(patch_artifacts)
    tree_splits: dict[str, str] = {}
    for entry in entries:
        _require(protected.isdisjoint(entry.test_pins), "protected visible check")
        _require(
            protected.isdisjoint(verify.materials[entry.case.task_id].visible_checks),
            "protected visible check",
        )
        private_scanner.reject(entry.case.source_files)
        patch_scanner.reject(
            entry.case.source_files, deletion_targets=deletion_targets, task_id=entry.case.task_id
        )
        _require(entry.case.prompt_sha256 not in protected, "protected prompt")
        prompt = verify.materials[entry.case.task_id].prompt
        _require(
            isinstance(prompt, bytes)
            and 0 < len(prompt) <= 65536
            and hashlib.sha256(prompt).hexdigest() == entry.case.prompt_sha256,
            "invalid prompt bytes",
        )
        private_scanner.reject({"prompt": prompt})
        patch_scanner.reject({"prompt": prompt})
        tree = _digest(_file_digests(entry.case.source_files))
        _require(
            tree_splits.setdefault(tree, entry.case.split) == entry.case.split, "input tree overlap"
        )

        case = entry.case
        _require(case.family in ("edit", "debug", "tool"), "invalid task family")
        _require(
            all(
                isinstance(v, str) and v.strip()
                for v in (case.task_id, case.repository, case.change_id, case.difficulty)
            ),
            "missing owner label",
        )
        _require(case.hidden_checks and case.solution_blobs, "missing private fixture pins")
        _pin(case.revision, git=True)
        _pin(case.fix_revision, git=True)
        _require(case.revision != case.fix_revision, "input is fix revision")
        _pin(case.prompt_sha256)
        _require(case.prompt_sha256 not in protected, "protected prompt")
        _pin(case.expected_state_sha256)
        _require(case.expected_state_sha256 == entry.correct_sha256, "state control mismatch")
        _source_manifest(case, protected)
        _require(verify.verify_entry(entry), "independent verification failed")
    records = []
    for entry in sorted(entries, key=lambda item: item.case.task_id):
        case = entry.case
        case_record = {
            field.name: getattr(case, field.name)
            for field in fields(case)
            if field.name not in ("source_files", "evidence")
        }
        case_record["source_files"] = _file_digests(case.source_files)
        case_record["evidence"] = [asdict(label) for label in case.evidence]
        entry_record = {
            field.name: getattr(entry, field.name)
            for field in fields(entry)
            if field.name != "case"
        }
        records.append(
            {
                "case": case_record,
                "entry": entry_record,
                "control_outcome": verify.outcomes[case.task_id],
            }
        )
    return {
        "schema": "context-study-inventory/v1",
        "entries": len(entries),
        "inventory_sha256": _digest(records),
        "control_outcomes": dict(verify.outcomes),
        "status": "validated_offline",
        "pilot_ready": False,
    }


def freeze_inventory(entries: Sequence[InventoryEntry], *, verify, controls_sha256: str) -> dict:
    """Apply the complete decision-study size and balance gate after admission."""
    entries, verify = _snapshot_inventory(entries, verify)
    inventory = _validate_inventory_snapshot(entries, verify=verify)
    cases = [entry.case for entry in entries if entry.case.split in _STAGES]
    study = freeze_study(cases, controls_sha256=controls_sha256)
    return {
        **inventory,
        "study_sha256": study["study_sha256"],
        "freeze_sha256": _digest([inventory["inventory_sha256"], study["study_sha256"]]),
        "pilot_ready": False,
    }

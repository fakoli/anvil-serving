"""Offline study controls. Synthetic metadata exercises the protocol, never a live corpus."""

import hashlib
import json
import socket
from dataclasses import replace

import pytest

from anvil_serving.benchmarking.context_study import (
    EvidenceRange,
    StudyCase,
    freeze_study,
    score_attempt,
)
from anvil_serving.benchmarking.jobs import BenchmarkJobError


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def make_case(index, split):
    source = f"tick_ms = {index + 1}\n".encode()
    return StudyCase(
        task_id=f"task-{index}",
        split=split,
        family=("edit", "debug", "tool")[index % 3],
        difficulty=("easy", "medium", "hard")[(index // 3) % 3],
        repository=f"repo-{(index // 9) % 3}",
        revision=digest(f"base-{index}")[:40],
        related_revisions=(digest(f"parent-{index}")[:40],),
        fix_revision=digest(f"fixed-{index}")[:40],
        change_id=f"change-{index}",
        prompt_sha256=digest(f"request-{index}"),
        source_files={"src/clock.py": source},
        evidence=(
            EvidenceRange("src/clock.py", 0, len(source), hashlib.sha256(source).hexdigest()),
        ),
        allowed_edits=("src/clock.py",) if index % 3 != 2 else (),
        expected_state_sha256=digest(f"result-{index}"),
        hidden_checks=(digest(f"hidden-{index}"),),
        solution_blobs=(digest(f"solution-{index}"),),
    )


@pytest.fixture
def corpus():
    return [
        make_case(i, split)
        for i, split in enumerate(["calibration"] * 6 + ["decision"] * 60 + ["replication"] * 60)
    ]


def preview(cases):
    return freeze_study(cases, controls_sha256=digest("pinned controls"))


def test_freeze_offline_and_content_bound(corpus, monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("Unexpected network request")

    monkeypatch.setattr(socket, "socket", no_network)
    result = preview(corpus)
    assert result == preview(corpus[::-1])
    assert result["arms"] == ["U", "A", "B", "O"]
    assert result["attempts_per_arm"] == 3
    assert result["max_trajectories"] == 1512
    assert result["max_output_tokens"] == 49_545_216
    assert result["stages"]["decision"]["max_output_tokens"] == 23_592_960
    assert result["stages"]["calibration"]["tasks"] == 6
    assert result["decision"] == "hold" and result["requests_sent"] == 0
    assert result["stages"]["replication"]["requires"] == "decision_passed"
    serialized = json.dumps(result)
    assert "src/clock.py" not in serialized and digest("hidden-1") not in serialized
    assert "tick_ms" not in serialized
    corpus[0] = replace(corpus[0], prompt_sha256=digest("different prompt"))
    assert result["study_sha256"] != preview(corpus)["study_sha256"]


@pytest.mark.parametrize(
    "field",
    [
        "task_id",
        "change_id",
        "fix_revision",
        "revision",
        "related_revisions",
        "prompt_sha256",
        "solution_blobs",
    ],
)
def test_overlap_across_calibration_and_replication(corpus, field):
    corpus[-1] = replace(corpus[-1], **{field: getattr(corpus[0], field)})
    with pytest.raises(BenchmarkJobError):
        preview(corpus)


def test_future_revision_and_cross_case_hidden_blob(corpus):
    original = corpus[2]
    corpus[2] = replace(original, related_revisions=(corpus[67].fix_revision,))
    with pytest.raises(BenchmarkJobError, match="solution"):
        preview(corpus)
    for leak in (b"hidden-90", b"solution-90"):
        corpus[2] = replace(original, source_files={**original.source_files, "innocent.txt": leak})
        with pytest.raises(BenchmarkJobError, match="protected"):
            preview(corpus)


@pytest.mark.parametrize(
    "changes",
    [
        {"revision": "main"},
        {"fix_revision": "abcdef0"},
        {"hidden_checks": ()},
        {"solution_blobs": ()},
        {"prompt_sha256": "unversioned"},
        {"family": "invalid"},
        {"allowed_edits": ("../secret",)},
        {"evidence": ()},
        {"evidence": (EvidenceRange("src/clock.py", 0, 999, digest("bad")),)},
        {"evidence": (EvidenceRange("src/clock.py", 0, 1, digest("wrong")),)},
        {"evidence": (EvidenceRange("other", 0, 1, digest("t")),)},
    ],
)
def test_reject_unpinned_or_invalid_inputs(corpus, changes):
    corpus[0] = replace(corpus[0], **changes)
    with pytest.raises(BenchmarkJobError):
        preview(corpus)


def test_dataset_shape(corpus):
    for bad in (
        corpus[:-1],
        [replace(c, repository="single") for c in corpus],
        [replace(c, family="debug", allowed_edits=("src/clock.py",)) for c in corpus],
    ):
        with pytest.raises(BenchmarkJobError):
            preview(bad)


def test_visible_success_cannot_replace_the_independent_oracle():
    checks = {digest(str(x)): (x, y) for x, y in [(1, 1), (250, 1), (501, 3)]}
    case = replace(make_case(0, "calibration"), hidden_checks=tuple(checks))

    # Two possible implementations satisfy the example. Only one implements the contract.
    def good(ms):
        return (ms + 249) // 250

    def visible_only(ms):
        return ms // 100

    def grade(implementation, retrieval):
        return score_attempt(
            arm="B",
            retrieval=retrieval,
            visible_passed=implementation(251) == 2,
            case=case,
            hidden_results={pin: implementation(x) == y for pin, (x, y) in checks.items()},
        )

    assert grade(good, "applied") == {"counted": True, "solved": True, "reason": "passed"}
    assert grade(visible_only, "applied")["reason"] == "hidden_failed"
    for status in ("missing", "denied"):
        assert grade(good, status) == {"counted": True, "solved": False, "reason": status}
    assert not score_attempt(
        arm="O", retrieval="applied", visible_passed=True, case=case, hidden_results={}
    )["solved"]


def test_hidden_results_must_exactly_match_independent_registration(corpus):
    case = replace(corpus[0], hidden_checks=(digest("one"), digest("two")))
    valid = {k: True for k in case.hidden_checks}

    def score(results, arm="A", retrieval="not_requested", visible=True):
        return score_attempt(
            case=case, arm=arm, retrieval=retrieval, visible_passed=visible, hidden_results=results
        )

    assert score(valid)["solved"]
    assert not score({digest("one"): True})["solved"]
    assert not score({**valid, digest("three"): True})["solved"]
    assert not score({**valid, digest("two"): 1})["solved"]
    assert not score(valid, arm="U", retrieval="applied")["solved"]
    assert not score(valid, arm="B")["solved"]
    assert not score(valid, visible=False)["solved"]


def test_unanswerable_tasks_are_explicit_and_counted(corpus):
    corpus[0] = replace(corpus[0], evidence=(), answerable=False)
    assert preview(corpus)["stages"]["calibration"]["tasks"] == 6
    assert score_attempt(
        case=corpus[0], arm="B", retrieval="missing", visible_passed=False, hidden_results={}
    )["counted"]


def test_protected_content_cannot_be_relabelled_as_prompt_or_excerpt(corpus):
    current = corpus[0]
    corpus[0] = replace(current, prompt_sha256=corpus[1].hidden_checks[0])
    with pytest.raises(BenchmarkJobError, match="protected"):
        preview(corpus)
    corpus[0] = replace(
        current,
        source_files={"src/clock.py": b"hidden-1\n"},
        evidence=(EvidenceRange("src/clock.py", 0, 8, digest("hidden-1")),),
    )
    with pytest.raises(BenchmarkJobError, match="protected"):
        preview(corpus)


def test_digest_binds_eligible_tree_and_pinned_controls(corpus):
    original = preview(corpus)["study_sha256"]
    assert freeze_study(corpus, controls_sha256=digest("different"))["study_sha256"] != original
    corpus[0] = replace(corpus[0], source_files={**corpus[0].source_files, "more": b"data"})
    assert preview(corpus)["study_sha256"] != original


def test_invalid_labels_and_pins(corpus):
    for changes in (
        {"hidden_checks": (digest("one"),) * 2},
        {"allowed_edits": ("src/clock.py",) * 2},
        {"revision": "0" * 40},
        {"source_files": {"a": b"\xff"}},
        {"source_files": {"../test": b"invalid"}},
        {"source_files": {"A": b"alpha", "a": b"beta"}},
    ):
        with pytest.raises(BenchmarkJobError):
            preview([replace(corpus[0], **changes), *corpus[1:]])


def test_copying_an_input_tree_to_a_new_revision_does_not_bypass_holdout(corpus):
    source = corpus[0]
    corpus[66] = replace(corpus[66], source_files=source.source_files, evidence=source.evidence)
    with pytest.raises(BenchmarkJobError, match="tree overlap"):
        preview(corpus)

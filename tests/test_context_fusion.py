from dataclasses import replace
from fractions import Fraction

import pytest

from anvil_serving.context import fusion, providers
from anvil_serving.context.export import ContextError
from tests.test_context_authority import authorized


def offer(indices, *, mutation=None):
    def provider(catalog, revision, generation, check):
        candidates = []
        for index in indices:
            source = catalog[index]
            item = providers.Candidate(
                source.file_id, revision, generation, source.blob, 0, 5, "same\n", "fixture/v1"
            )
            candidates.append(replace(item, **mutation) if mutation else item)
        return providers.CandidateBatch("fixture", "v1", len(candidates), False, candidates)

    return provider


def test_rank_dedup_ties_contributions_and_disabled(tmp_path):
    _, permit, _, _ = authorized(tmp_path, {"a.py": b"same\n", "b.py": b"same\n"})
    baseline = object()
    assert fusion.fuse(permit, baseline, None) is baseline
    result = fusion.fuse(
        permit, baseline, [("first", offer([0, 0, 1])), ("second", offer([1, 0]))], enabled=True
    )
    assert len(result.ranking) == 2
    assert [row.evidence.label for row in result.ranking] == ["a.py", "b.py"]
    assert all(row.score == Fraction(1, 61) + Fraction(1, 62) for row in result.ranking)
    assert [len(order) for _, order in result.list_order] == [3, 2]
    assert all(len(row.contributions) == 2 for row in result.ranking)
    assert all(
        sum((c.score for c in row.contributions), Fraction()) == row.score for row in result.ranking
    )


def test_invalid_and_overloaded_lists(tmp_path):
    _, permit, _, _ = authorized(tmp_path, {"a.py": b"same\n"})
    for lists in ([], [("a", offer([]))] * 2, [("a", offer([]))] * 5):
        with pytest.raises(ContextError):
            fusion.fuse(permit, None, lists, enabled=True)
    with pytest.raises(ContextError, match="invalid_candidate"):
        fusion.fuse(
            permit, None, [("a", offer([0], mutation={"file_id": "foreign"}))], enabled=True
        )
    with pytest.raises(ContextError):
        fusion.fuse(permit, None, [("a", offer([0] * 65))], enabled=True)


def test_edges_are_one_hop_and_checked(tmp_path):
    _, permit, _, _ = authorized(
        tmp_path, {"a.py": b"same\n", "b.py": b"same\n", "c.py": b"same\n"}
    )
    result = fusion.fuse(permit, None, [("first", offer([0]))], enabled=True)
    source = result.ranking[0].evidence.span_id
    captured = []

    def capture(catalog, revision, generation, check):
        for s in catalog:
            captured.append(
                providers.Candidate(
                    s.file_id, revision, generation, s.blob, 0, 5, "same\n", "graph/v1"
                )
            )
        return providers.CandidateBatch("fixture", "v1", 0, False, [])

    providers.hydrate(permit, capture)
    expanded = fusion.expand_neighbors(
        permit, result, [fusion.Edge(source, "definition", captured[1])]
    )
    assert len(expanded.ranking) == 2
    assert len(expanded.added_edges) == 1
    with pytest.raises(ContextError, match="ambiguous_edge"):
        fusion.expand_neighbors(
            permit,
            result,
            [
                fusion.Edge(source, "shadow", captured[1]),
                fusion.Edge(source, "shadow", captured[2]),
            ],
        )
    with pytest.raises(ContextError, match="invalid_candidate"):
        fusion.expand_neighbors(
            permit,
            result,
            [fusion.Edge(source, "foreign", replace(captured[1], file_id="foreign"))],
        )
    with pytest.raises(ContextError, match="invalid_edges"):
        fusion.expand_neighbors(permit, result, [fusion.Edge("missing", "symbol", captured[1])])


def test_edges_fanout_cycles_empty_and_forged_sources(tmp_path):
    files = {f"{index}.py": b"same\n" for index in range(8)}
    _, permit, _, _ = authorized(tmp_path, files)
    result = fusion.fuse(permit, None, [("one", offer([0]))], enabled=True)
    source = result.ranking[0].evidence.span_id
    captured = []

    def capture(catalog, revision, generation, check):
        captured.extend(
            providers.Candidate(
                item.file_id, revision, generation, item.blob, 0, 5, "same\n", "graph/v1"
            )
            for item in catalog
        )
        return providers.CandidateBatch("fixture", "v1", 0, False, [])

    providers.hydrate(permit, capture)
    assert fusion.expand_neighbors(permit, result, []).ranking == result.ranking
    cycle = fusion.expand_neighbors(permit, result, [fusion.Edge(source, "self", captured[0])])
    assert cycle.ranking == result.ranking and cycle.added_edges == ()
    edges = [fusion.Edge(source, f"target_{i}", captured[i]) for i in range(1, 8)]
    expanded = fusion.expand_neighbors(permit, result, edges)
    assert len(expanded.added_edges) == fusion.FANOUT
    with pytest.raises(ContextError, match="invalid_edges"):
        fusion.expand_neighbors(permit, expanded, [])
    with pytest.raises(ContextError, match="invalid_edges"):
        fusion.expand_neighbors(permit, result, edges * 10)
    forged_evidence = replace(result.ranking[0].evidence, label="foreign.py")
    forged = replace(result, ranking=(replace(result.ranking[0], evidence=forged_evidence),))
    with pytest.raises(ContextError):
        fusion.expand_neighbors(permit, forged, [])


def test_revoke_and_bad_target_generation(tmp_path):
    authority, permit, _, _ = authorized(tmp_path, {"a.py": b"same\n"})
    result = fusion.fuse(permit, None, [("one", offer([0]))], enabled=True)
    source = result.ranking[0].evidence.span_id
    captured = []

    def capture(catalog, revision, generation, check):
        s = catalog[0]
        captured.append(
            providers.Candidate(s.file_id, revision, generation, s.blob, 0, 5, "same\n", "graph/v1")
        )
        return providers.CandidateBatch("fixture", "v1", 0, False, [])

    providers.hydrate(permit, capture)
    with pytest.raises(ContextError, match="invalid_candidate"):
        fusion.expand_neighbors(
            permit,
            result,
            [fusion.Edge(source, "target", replace(captured[0], generation="stale"))],
        )
    authority.replace(None)
    with pytest.raises(ContextError, match="denied"):
        fusion.expand_neighbors(permit, result, [])


def test_native_v1_v4_pair_and_baseline_parity(tmp_path):
    authority, permit, _, _ = authorized(
        tmp_path,
        {"a.py": b"def needle():\n    return 1\n", "b.py": b"needle = 2\n"},
    )
    authority._field_index = True
    authority.replace(None)
    authority.replace(permit.grant)
    permit = authority.bind(permit.grant.caller, permit.grant.destination, permit.grant.collection)
    native_v1 = providers.native_candidates(permit, "needle", strategy="v1")
    native_v4 = providers.native_candidates(permit, "needle", strategy="v4")
    lists = [
        ("v1", fusion.native_list(permit, "needle", strategy="v1")),
        ("v4", fusion.native_list(permit, "needle", strategy="v4")),
    ]
    assert fusion.fuse(permit, native_v1, lists) is native_v1
    result = fusion.fuse(permit, native_v1, lists, enabled=True)
    assert dict(result.list_order) == {
        "v1": tuple(e.span_id for e in native_v1.evidence),
        "v4": tuple(e.span_id for e in native_v4.evidence),
    }
    assert {row.evidence.label for row in result.ranking} == {
        e.label for e in native_v1.evidence
    } | {e.label for e in native_v4.evidence}
    for row in result.ranking:
        assert {c.source for c in row.contributions} == {
            name for name, order in result.list_order if row.evidence.span_id in order
        }


@pytest.mark.parametrize("reason", ["cancelled", "deadline"])
def test_native_list_preserves_abort_at_every_check(tmp_path, monkeypatch, reason):
    _, permit, _, _ = authorized(tmp_path)
    lists = [("native", fusion.native_list(permit, "clock"))]
    now = 0.0
    checks = 0
    abort_at = None
    monkeypatch.setattr(fusion.time, "monotonic", lambda: now)

    def cancelled():
        nonlocal checks, now
        checks += 1
        if checks == abort_at:
            if reason == "cancelled":
                return True
            now = 1.0
        return False

    fusion.fuse(permit, None, lists, enabled=True, cancelled=cancelled)
    for abort_at in range(1, checks + 1):
        checks = 0
        now = 0.0
        with pytest.raises(ContextError, match=f"^{reason}$"):
            fusion.fuse(permit, None, lists, enabled=True, cancelled=cancelled)


def test_rounded_deadline_never_exceeds_provider_timeout(tmp_path, monkeypatch):
    import math

    _, permit, _, _ = authorized(tmp_path)
    # Adding 250 ms rounds up at this clock reading.
    monkeypatch.setattr(fusion.time, "monotonic", lambda: math.nextafter(1.0, 0.0))
    assert providers.native_search(permit, "clock").evidence
    lists = [("native", fusion.native_list(permit, "clock"))]
    assert fusion.fuse(permit, None, lists, enabled=True).ranking


def test_expansion_does_not_retain_original_sources(tmp_path):
    import gc
    import weakref

    _, permit, _, _ = authorized(tmp_path, {"a.py": b"same\n"})
    result = fusion.fuse(permit, None, [("one", offer([0]))], enabled=True)
    ref = weakref.ref(result)
    fusion.expand_neighbors(permit, result, [])
    del result
    gc.collect()
    assert ref() is None


def test_expansion_preserves_only_original_rank_metadata(tmp_path):
    _, permit, _, _ = authorized(tmp_path, {"a.py": b"same\n", "b.py": b"same\n"})
    result = fusion.fuse(permit, None, [("one", offer([0, 1]))], enabled=True)
    first, second = result.ranking
    contribution = replace(first.contributions[0], provenance="other/v2")
    for changed in (
        replace(result, ranking=(replace(first, score=Fraction(2)), second)),
        replace(result, ranking=(replace(first, contributions=(contribution,)), second)),
        replace(result, ranking=None),
        replace(result, ranking=(first, first)),
        replace(result, ranking=(second, first)),
        replace(result, list_order=()),
        replace(result, list_saturated=(("one", True),)),
    ):
        with pytest.raises(ContextError, match="^invalid_edges$"):
            fusion.expand_neighbors(permit, changed, [])
    for _ in range(2):
        assert fusion.expand_neighbors(permit, result, []) == result


@pytest.mark.parametrize("query", [providers.native_search, providers.native_candidates])
def test_native_queries_reject_malformed_hints(tmp_path, query):
    _, permit, _, _ = authorized(tmp_path)
    for hints in (None, iter(["clock"]), "clock", [1], (b"clock",)):
        with pytest.raises(ContextError, match="^invalid_query$"):
            query(permit, "clock", hints=hints)
    assert query(permit, "clock", hints=["clock"]).evidence

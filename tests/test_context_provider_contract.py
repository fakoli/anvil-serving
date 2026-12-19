from dataclasses import replace

import pytest

from anvil_serving.context import providers
from anvil_serving.context.export import ContextError
from tests.test_context_authority import authorized


def test_hydration_binds_source_and_limits_untrusted_iteration(tmp_path):
    _, permit, _, _ = authorized(tmp_path)

    # Read the actual first byte from the authorized owner view.
    first = permit.evaluate(lambda files: next(iter(sorted(files.items())))[1][:1].decode())

    def candidate(catalog, revision, generation, check):
        source = catalog[0]
        return providers.Candidate(
            source.file_id, revision, generation, source.blob, 0, 1, first, "test/v1"
        )

    result = providers.hydrate(permit, lambda *args: [candidate(*args)])
    assert len(result) == 1 and result[0].text == first
    for mutation in (
        {"file_id": "foreign"},
        {"revision": "wrong"},
        {"text": "wrong"},
        {"blob": "wrong"},
    ):
        with pytest.raises(ContextError, match="invalid_candidate"):
            providers.hydrate(permit, lambda *args: [replace(candidate(*args), **mutation)])

    seen = []

    def unbounded(*args):
        while True:
            seen.append(1)
            yield candidate(*args)

    with pytest.raises(ContextError, match="candidate_overflow"):
        providers.hydrate(permit, unbounded, limit=2)
    assert len(seen) == 3


@pytest.mark.parametrize("strategy", ["v1", "v4"])
def test_native_wrapper_preserves_existing_output(tmp_path, strategy):
    from anvil_serving.context import search

    authority, permit, _, snapshot = authorized(
        tmp_path,
        {
            "core.py": b"def clock():\n    return 'needle'\n",
            "readme.md": b"# Clock\nSee core.py for needle.\n",
            "archive.txt": b"old needle\n",
        },
    )
    if strategy == "v4":
        authority._field_index = True
        authority.replace(None)
        authority.replace(permit.grant)
        permit = authority.bind(
            permit.grant.caller, permit.grant.destination, permit.grant.collection
        )
    baseline = search.search(permit, "needle clock", strategy=strategy)
    wrapped = providers.native_search(permit, "needle clock", strategy=strategy)
    assert (wrapped.candidates, wrapped.saturated) == (baseline.candidates, baseline.saturated)
    assert [(e.label, e.start, e.end, e.text) for e in wrapped.evidence] == [
        (e.label, e.start, e.end, e.text) for e in baseline.records
    ]


def test_invalid_utf8_boundary_revocation_and_deadline(tmp_path):
    import time

    authority, permit, _, _ = authorized(tmp_path, {"core.py": "é\n".encode()})

    def split(catalog, revision, generation, check):
        source = catalog[0]
        return [
            providers.Candidate(source.file_id, revision, generation, source.blob, 1, 2, "", "fake")
        ]

    with pytest.raises(ContextError, match="invalid_candidate"):
        providers.hydrate(permit, split)

    def slow(*args):
        time.sleep(0.02)
        return []

    with pytest.raises(ContextError, match="deadline"):
        providers.hydrate(permit, slow, timeout=0.005)
    with pytest.raises(ContextError, match="cancelled"):
        providers.hydrate(permit, slow, cancelled=lambda: True)

    def revoke(*args):
        authority.replace(None)
        return []

    with pytest.raises(ContextError, match="denied"):
        providers.hydrate(permit, revoke)


def test_distinct_sources_have_distinct_span_ids_and_malformed_values_fail(tmp_path):
    _, permit, _, _ = authorized(tmp_path, {"a.py": b"same\n", "b.py": b"same\n"})

    def both(catalog, revision, generation, check):
        return [
            providers.Candidate(s.file_id, revision, generation, s.blob, 0, 5, "same\n", "fake/v1")
            for s in catalog
        ]

    result = providers.hydrate(permit, both)
    assert len({item.span_id for item in result}) == 2
    for mutation in ({"file_id": []}, {"provenance": "private text\n"}):
        with pytest.raises(ContextError, match="invalid_candidate"):
            providers.hydrate(permit, lambda *args: [replace(both(*args)[0], **mutation)])
    for timeout in (True, float("nan"), float("inf"), "1"):
        with pytest.raises(ContextError, match="invalid_provider_request"):
            providers.hydrate(permit, both, timeout=timeout)


@pytest.mark.parametrize("strategy", ["v1", "v4"])
def test_native_candidates_are_ordered_before_packing(tmp_path, strategy):
    from anvil_serving.context import search

    authority, permit, _, _ = authorized(
        tmp_path, {"a.py": b"def needle():\n    pass\n", "b.py": b"needle = 2\n"}
    )
    if strategy == "v4":
        authority._field_index = True
        authority.replace(None)
        authority.replace(permit.grant)
        permit = authority.bind(
            permit.grant.caller, permit.grant.destination, permit.grant.collection
        )
    terms = search._validate_query("needle", (), strategy)
    expected = permit.evaluate_indexed(
        lambda files, index: search._rank_candidates(
            files, index, terms, "needle", strategy, lambda: None
        )[0]
    )
    result = providers.native_candidates(permit, "needle", strategy=strategy)
    assert [(e.label, e.start, e.end) for e in result.evidence] == [row[-3:] for row in expected]

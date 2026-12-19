from dataclasses import replace

import pytest

from anvil_serving.context import providers
from anvil_serving.context.export import ContextError
from tests.test_context_authority import authorized


def batch(provider, count):
    return lambda *args: providers.CandidateBatch("fake", "v1", count, False, provider(*args))


def test_hydration_binds_source_and_limits_untrusted_iteration(tmp_path):
    _, permit, _, _ = authorized(tmp_path)

    # Read the actual first byte from the authorized owner view.
    first = permit.evaluate(lambda files: next(iter(sorted(files.items())))[1][:1].decode())

    def candidate(catalog, revision, generation, check):
        source = catalog[0]
        return providers.Candidate(
            source.file_id, revision, generation, source.blob, 0, 1, first, "test/v1"
        )

    result = providers.hydrate(permit, batch(lambda *args: [candidate(*args)], 1))
    assert len(result.evidence) == 1 and result.evidence[0].text == first
    for mutation in (
        {"file_id": "foreign"},
        {"revision": "wrong"},
        {"text": "wrong"},
        {"blob": "wrong"},
    ):
        with pytest.raises(ContextError, match="invalid_candidate"):
            providers.hydrate(
                permit, batch(lambda *args: [replace(candidate(*args), **mutation)], 1)
            )

    seen = []

    def unbounded(*args):
        while True:
            seen.append(1)
            yield candidate(*args)

    with pytest.raises(ContextError, match="candidate_overflow"):
        providers.hydrate(permit, batch(unbounded, 2), limit=2)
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
    assert (wrapped.ranked_candidates, wrapped.saturated) == (
        baseline.candidates,
        baseline.saturated,
    )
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
        providers.hydrate(permit, batch(split, 1))

    def slow(*args):
        time.sleep(0.02)
        return []

    with pytest.raises(ContextError, match="deadline"):
        providers.hydrate(permit, batch(slow, 0), timeout=0.005)
    with pytest.raises(ContextError, match="cancelled"):
        providers.hydrate(permit, batch(slow, 0), cancelled=lambda: True)

    def revoke(*args):
        authority.replace(None)
        return []

    with pytest.raises(ContextError, match="denied"):
        providers.hydrate(permit, batch(revoke, 0))


def test_distinct_sources_have_distinct_span_ids_and_malformed_values_fail(tmp_path):
    _, permit, _, _ = authorized(tmp_path, {"a.py": b"same\n", "b.py": b"same\n"})

    def both(catalog, revision, generation, check):
        return [
            providers.Candidate(s.file_id, revision, generation, s.blob, 0, 5, "same\n", "fake/v1")
            for s in catalog
        ]

    result = providers.hydrate(permit, batch(both, 2))
    assert len({item.span_id for item in result.evidence}) == 2
    for mutation in ({"file_id": []}, {"provenance": "private text\n"}):
        with pytest.raises(ContextError, match="invalid_candidate"):
            providers.hydrate(permit, batch(lambda *args: [replace(both(*args)[0], **mutation)], 1))
    for timeout in (True, float("nan"), float("inf"), "1"):
        with pytest.raises(ContextError, match="invalid_provider_request"):
            providers.hydrate(permit, batch(both, 2), timeout=timeout)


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


def test_provider_metadata_is_bounded_and_consistent(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    for provider, version, count, saturated in (
        ("bad name", "v1", 0, False),
        ("fake", "v1\n", 0, False),
        ("fake", "v1", 1, False),
        ("fake", "v1", 0, 1),
    ):
        with pytest.raises(ContextError, match="invalid_provider_result"):
            providers.hydrate(
                permit,
                lambda *args: providers.CandidateBatch(provider, version, count, saturated, []),
            )
    result = providers.hydrate(
        permit, lambda *args: providers.CandidateBatch("fake", "v1", 0, True, [])
    )
    assert (result.provider, result.version, result.candidates, result.saturated) == (
        "fake",
        "v1",
        0,
        True,
    )


@pytest.mark.parametrize("container", [None, "text", b"text", bytearray(b"text")])
def test_invalid_containers_fail_with_safe_reason(tmp_path, container):
    _, permit, _, _ = authorized(tmp_path)
    with pytest.raises(ContextError, match="^invalid_provider_result$"):
        providers.hydrate(
            permit, lambda *args: providers.CandidateBatch("fake", "v1", 0, False, container)
        )


def test_provider_iterator_fault_is_sanitized(tmp_path):
    _, permit, _, _ = authorized(tmp_path)

    def broken():
        raise RuntimeError("private provider payload")
        yield

    with pytest.raises(ContextError, match="^invalid_provider_result$") as error:
        providers.hydrate(
            permit, lambda *args: providers.CandidateBatch("fake", "v1", 0, False, broken())
        )
    assert error.value.__cause__ is None


def test_catalog_deadline_checked_before_dispatch_even_when_empty(tmp_path, monkeypatch):
    _, permit, _, _ = authorized(tmp_path)
    called = []

    class EmptyPermit:
        grant = permit.grant

        def evaluate(self, operation):
            return operation({})

    ticks = iter([0.0, 0.0, 0.1, 0.3])
    monkeypatch.setattr(providers.time, "monotonic", lambda: next(ticks))
    with pytest.raises(ContextError, match="^deadline$"):
        providers.hydrate(EmptyPermit(), lambda *args: called.append(True), timeout=0.25)
    assert called == []


def test_private_deadline_cannot_extend_timeout(tmp_path, monkeypatch):
    _, permit, _, _ = authorized(tmp_path)
    ticks = iter([0.0, 0.0, 0.1, 0.2, 0.3])
    monkeypatch.setattr(providers.time, "monotonic", lambda: next(ticks))
    with pytest.raises(ContextError, match="^deadline$"):
        providers.hydrate(
            permit, lambda *args: pytest.fail("late provider call"), timeout=0.25, _deadline=999
        )


def test_huge_timeout_is_invalid(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    for value in (10**400,):
        with pytest.raises(ContextError, match="invalid_provider_request"):
            providers.hydrate(permit, lambda *args: None, timeout=value)
        with pytest.raises(ContextError, match="invalid_provider_request"):
            providers.hydrate(permit, lambda *args: None, _deadline=value)


@pytest.mark.parametrize("site", ["provider", "iter", "next"])
@pytest.mark.parametrize("reason", ["private payload", "denied", "deadline", "cancelled"])
def test_provider_context_error_is_never_trusted(tmp_path, site, reason):
    _, permit, _, _ = authorized(tmp_path)

    def fail():
        try:
            raise RuntimeError("private cause")
        except RuntimeError as exc:
            raise ContextError(reason) from exc

    class BadIterator:
        def __iter__(self):
            if site == "iter":
                fail()
            return self

        def __next__(self):
            fail()

    def bad_provider(*args):
        if site == "provider":
            fail()
        return providers.CandidateBatch("fake", "v1", 0, False, BadIterator())

    with pytest.raises(ContextError, match="^invalid_provider_result$") as error:
        providers.hydrate(permit, bad_provider)
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__


@pytest.mark.parametrize("reason", ["cancelled", "deadline"])
@pytest.mark.parametrize("site", ["provider", "iter", "next"])
def test_real_check_abort_in_provider(tmp_path, monkeypatch, reason, site):
    _, permit, _, _ = authorized(tmp_path)
    state = {"cancelled": False, "time": 0.0}
    monkeypatch.setattr(providers.time, "monotonic", lambda: state["time"])

    def abort(check):
        if reason == "cancelled":
            state["cancelled"] = True
        else:
            state["time"] = 1.0
        check()

    class Iterator:
        def __init__(self, check):
            self.check = check

        def __iter__(self):
            if site == "iter":
                abort(self.check)
            return self

        def __next__(self):
            abort(self.check)

    def provider(catalog, revision, generation, check):
        if site == "provider":
            abort(check)
        return providers.CandidateBatch("fake", "v1", 0, False, Iterator(check))

    with pytest.raises(ContextError, match=f"^{reason}$") as error:
        providers.hydrate(permit, provider, cancelled=lambda: state["cancelled"])
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__

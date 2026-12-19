import concurrent.futures

import pytest

from anvil_serving.context import providers
from anvil_serving.context.evidence import ReadSession
from anvil_serving.context.export import ContextError
from tests.test_context_authority import authorized


def setup_session(tmp_path):
    data = ("preamble é\n# Same\nold\n# Same\nlate_key=42\n").encode()
    authority, permit, now, _ = authorized(tmp_path, {"active.md": data, "archive.md": b"old\n"})

    def offer(catalog, revision, generation, check):
        source = next(s for s in catalog if s.blob == providers.digest(data))
        return providers.CandidateBatch(
            "test",
            "v1",
            1,
            False,
            [
                providers.Candidate(
                    source.file_id,
                    revision,
                    generation,
                    source.blob,
                    0,
                    len("preamble é\n".encode()),
                    "preamble é\n",
                    "test/v1",
                )
            ],
        )

    evidence = providers.hydrate(permit, offer).evidence[0]
    session = ReadSession(permit, reads=2, tokens=100, count=lambda text: len(text))
    return authority, permit, now, session, session.describe(evidence), data


def test_section_ranges_and_exact_reads(tmp_path):
    _, _, _, session, item, data = setup_session(tmp_path)
    assert item.file_size == len(data) and not item.complete
    assert [row[0] for row in item.sections] == ["preamble", "section 2", "section 3"]
    result = session.read(item.handle, section=2)
    assert result.text == "# Same\nlate_key=42\n"
    assert result.section_complete and not result.complete
    assert result.remaining_reads == 1 and result.remaining_tokens == 100 - len(result.text)
    assert data[result.start : result.end].decode() == result.text
    with pytest.raises(ContextError):
        session.read(item.handle, start=1, end=4)


def test_isolation_expiry_and_revocation(tmp_path):
    authority, permit, now, session, item, _ = setup_session(tmp_path)
    other = ReadSession(permit, reads=1, tokens=100, count=len)
    with pytest.raises(ContextError):
        other.read(item.handle, section=1)
    with pytest.raises(ContextError):
        session.read("forged", section=1)
    now[0] = 200
    with pytest.raises(ContextError):
        session.read(item.handle, section=1)
    now[0] = 100
    authority.replace(None)
    with pytest.raises(ContextError):
        session.read(item.handle, section=1)


def test_concurrent_reads_share_budget(tmp_path):
    _, _, _, session, item, _ = setup_session(tmp_path)

    def read():
        try:
            return session.read(item.handle, section=1)
        except ContextError:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: read(), range(3)))
    assert sum(result is not None for result in results) == 2


def test_changed_generation_and_close_deny_handles(tmp_path):
    authority, permit, _, session, item, _ = setup_session(tmp_path)
    authority.replace(permit.grant)
    with pytest.raises(ContextError, match="denied"):
        session.read(item.handle, section=1)
    fresh = authority.bind(permit.grant.caller, permit.grant.destination, permit.grant.collection)
    another = ReadSession(fresh, reads=1, tokens=100, count=len)
    another.close()
    with pytest.raises(ContextError, match="denied"):
        another.read(item.handle, section=1)


def test_revocation_during_count_discards_result(tmp_path):
    authority, permit, _, _, item, _ = setup_session(tmp_path)

    def revoke(text):
        authority.replace(None)
        return len(text)

    session = ReadSession(permit, reads=1, tokens=100, count=revoke)
    result = providers.native_search(permit, "late_key")
    described = session.describe(result.evidence[0])
    with pytest.raises(ContextError, match="denied"):
        session.read(described.handle, section=1)


def test_closed_malformed_and_zero_cost_rejected(tmp_path):
    from dataclasses import replace

    _, permit, _, session, item, _ = setup_session(tmp_path)
    evidence = providers.native_search(permit, "late_key").evidence[0]
    with pytest.raises(ContextError):
        session.read([], section=1)
    with pytest.raises(ContextError):
        session.describe(replace(evidence, label=[]))
    zero = ReadSession(permit, reads=1, tokens=100, count=lambda _: 0)
    handle = zero.describe(evidence).handle
    with pytest.raises(ContextError, match="budget_exceeded"):
        zero.read(handle, section=1)
    session.close()
    with pytest.raises(ContextError):
        session.describe(evidence)
    with pytest.raises(ContextError):
        session.read(item.handle, section=1)


def test_metadata_does_not_expand_unread_headers(tmp_path):
    secret = "private_body_value"
    data = f"preamble {secret}\n# {secret}\nbody\n# {secret}\nmore\n".encode()
    _, permit, _, _ = authorized(tmp_path, {"active.md": data})
    evidence = providers.native_search(permit, "body").evidence[0]
    item = ReadSession(permit, reads=1, tokens=100, count=len).describe(evidence)
    assert secret not in repr(item.sections)


@pytest.mark.parametrize(
    ("start_marker", "end_marker", "complete"),
    [
        (b"preamble", b"# One", True),
        (b"preamble", b"last", False),
        (b"body", None, False),
        (b"# One", b"# Two", True),
        (b"# One", None, True),
    ],
)
def test_all_intersected_sections_must_be_complete(tmp_path, start_marker, end_marker, complete):
    data = b"preamble\n# One\nbody\n# Two\nfirst\nlast\n"
    authority, permit, _, _ = authorized(tmp_path, {"active.md": data})
    start = data.index(start_marker)
    end = data.index(end_marker) if end_marker is not None else len(data)

    def offer(catalog, revision, generation, check):
        source = catalog[0]
        candidate = providers.Candidate(
            source.file_id,
            revision,
            generation,
            source.blob,
            start,
            end,
            data[start:end].decode(),
            "test/v1",
        )
        return providers.CandidateBatch("test", "v1", 1, False, [candidate])

    evidence = providers.hydrate(permit, offer).evidence[0]
    session = ReadSession(permit, reads=1, tokens=100, count=len)
    described = session.describe(evidence)
    assert described.section_complete is complete
    assert session.read(described.handle, start=start, end=end).section_complete is complete
    authority.replace(permit.grant)
    with pytest.raises(ContextError, match="denied"):
        session.describe(evidence)


@pytest.mark.parametrize(
    ("start", "end", "valid"),
    [(7, 18, False), (0, 18, False), (7, 26, False), (0, 26, True), (26, 35, True)],
)
def test_describe_requires_complete_lines(tmp_path, start, end, valid):
    data = b"prefix late_key=42 suffix\nlast line"
    _, permit, _, _ = authorized(tmp_path, {"active.txt": data})

    def offer(catalog, revision, generation, check):
        source = catalog[0]
        candidate = providers.Candidate(
            source.file_id,
            revision,
            generation,
            source.blob,
            start,
            end,
            data[start:end].decode(),
            "test/v1",
        )
        return providers.CandidateBatch("test", "v1", 1, False, [candidate])

    evidence = providers.hydrate(permit, offer).evidence[0]
    session = ReadSession(permit, reads=1, tokens=100, count=len)
    if valid:
        result = session.describe(evidence)
        assert (result.start, result.end, result.text) == (start, end, data[start:end].decode())
    else:
        with pytest.raises(ContextError, match="invalid_evidence"):
            session.describe(evidence)

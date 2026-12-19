from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from anvil_serving.context.export import ContextError, Snapshot
from anvil_serving.context.search import search
from tests.test_context_authority import authorized


def test_digest_and_index_are_reused_only_for_one_view(tmp_path, monkeypatch):
    auth, permit, _, snapshot = authorized(tmp_path)
    assert search(permit, "other").status == "missing"
    assert set(auth._index.postings) == {b"def", b"clock"}
    with monkeypatch.context() as m:

        def unexpected(*args):
            pytest.fail("search re-read manifest or rebuilt index")

        m.setattr(Snapshot, "manifest", property(unexpected))
        m.setattr(type(auth._index), "__init__", unexpected)
        for _ in range(2):
            assert search(permit, "clock").status == "matched"
    assert replace(snapshot, epoch=2).sha256 != snapshot.sha256
    other = replace(permit.grant, labels=frozenset({"secret.py"}))
    auth.replace(other)
    with pytest.raises(ContextError, match="denied"):
        search(permit, "clock")
    current = auth.bind(other.caller, other.destination, other.collection)
    assert search(current, "clock").status == "missing"
    assert search(current, "other").records[0].label == "secret.py"
    auth.replace(None)
    assert auth._index is None


def test_revoke_during_build_cannot_republish(tmp_path, monkeypatch):
    auth, permit, _, _ = authorized(tmp_path)
    index_type = type(auth._index)
    auth.replace(None)
    original = index_type.__init__
    building, release = Event(), Event()

    def delayed(self, files, cancelled):
        building.set()
        assert release.wait(3)
        original(self, files, cancelled)

    monkeypatch.setattr(index_type, "__init__", delayed)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(auth.replace, permit.grant)
        assert building.wait(3)
        auth.replace(None)
        release.set()
        with pytest.raises(ContextError, match="denied"):
            future.result(timeout=3)
    assert auth._index is None
    assert not auth._owner._readers


def test_index_ranks_path_definition_repetition_and_boundaries(tmp_path):
    symbols = [f"token{i}" for i in range(32)]
    files = {
        "paths/clock.py": b"# path only\nclock clock\n",
        "test_calls.py": b"clock()\n",
        "last.py": b"def clock(): pass\n" + b"clock " * 800 + b"\nclock",
        "clock.py": b"z" * 4096 + b"\n",
        "many.py": " ".join("def " + s for s in symbols).encode(),
    }
    auth, permit, _, _ = authorized(tmp_path, files)
    ranked = sorted(auth._index.rank({b"clock"}, lambda: None))
    assert [r[4] for r in ranked] == [
        "last.py",
        "test_calls.py",
        "last.py",
        "paths/clock.py",
        "paths/clock.py",
    ]
    assert [r[:3] for r in ranked] == [
        (-1, -1, -1),
        (0, -1, -1),
        (0, -1, -1),
        (0, -1, -1),
        (0, -1, 0),
    ]
    assert next(auth._index.rank({s.encode() for s in symbols}, lambda: None))[:3] == (-1, -32, -32)
    with ThreadPoolExecutor(2) as pool:
        results = list(
            pool.map(lambda q: search(permit, q).records[0].label, ["clock", "token3"] * 10)
        )
    assert results == ["last.py", "many.py"] * 10


def test_revoke_during_lookup_discards_results(tmp_path):
    auth, permit, _, _ = authorized(tmp_path)
    calls = 0

    def cancel():
        nonlocal calls
        calls += 1
        if calls == 3:
            auth.replace(None)
        return False

    with pytest.raises(ContextError, match="denied"):
        search(permit, "clock", cancelled=cancel)
    assert not auth._owner._readers


@pytest.mark.parametrize("limit", ["_MAX_LINES", "_MAX_TERMS", "_MAX_POSTINGS"])
def test_index_overflow_fails_closed(tmp_path, monkeypatch, limit):
    auth, permit, _, _ = authorized(tmp_path)
    auth.replace(None)
    monkeypatch.setattr("anvil_serving.context.index." + limit, 0)
    with pytest.raises(ContextError, match="index_too_large"):
        auth.replace(permit.grant)
    with pytest.raises(ContextError, match="denied"):
        search(permit, "clock")
    assert auth._index is None and not auth._owner._readers


def test_concurrent_grant_replacement_is_bounded(tmp_path, monkeypatch):
    auth, permit, _, _ = authorized(tmp_path)
    index_type = type(auth._index)
    auth.replace(None)
    original = index_type.__init__
    building, release = Event(), Event()
    builders = []

    def delayed(self, files, cancelled):
        builders.append(self)
        building.set()
        assert release.wait(3)
        original(self, files, cancelled)

    monkeypatch.setattr(index_type, "__init__", delayed)
    with ThreadPoolExecutor(4) as pool:
        pending = pool.submit(auth.replace, permit.grant)
        assert building.wait(3)
        try:
            others = [pool.submit(auth.replace, permit.grant) for _ in range(8)]
            for other in others:
                with pytest.raises(ContextError, match="index_busy"):
                    other.result(timeout=2)
        finally:
            release.set()
        with pytest.raises(ContextError, match="denied"):
            pending.result(timeout=3)
    assert len(builders) == 1 and not builders[0].postings
    assert auth._index is None and not auth._owner._readers
    auth.replace(permit.grant)
    assert auth._index is not None

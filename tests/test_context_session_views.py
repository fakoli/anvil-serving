"""Synthetic session views over the same published owner. No checkout access."""

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from anvil_serving.context.client import READ
from anvil_serving.context.evidence import ReadSession
from anvil_serving.context.export import ContextError
from anvil_serving.context.generations import Generations
from anvil_serving.context.owner import ContextOwner
from anvil_serving.context.providers import native_candidates, native_search
from anvil_serving.context.session import SyntheticOverlay, session_view
from anvil_serving.context_harness import ToolBroker
from tests.test_context_generations import POSIX_STORAGE, publish, view
from tests.test_context_two_clients import (
    DATA,
    LOCAL,
    REVISION,
    approved,
    assistant,
    call,
    connected,
    recorder,
    run_chat,
    run_pi,
)

EDIT = DATA.replace(b"line two", b"session_canary").replace(b"42", b"73")
PEER = {"peer_uid": 1, "peer_pid": 2}


def private(owner, changes=None, *, worktree="tree-a", peer=PEER):
    overlay = SyntheticOverlay(owner, worktree=worktree, **peer)
    revision = overlay.approve_synthetic({"guide.md": EDIT} if changes is None else changes)
    return dict(worktree=worktree, overlay=overlay), revision


def search(client, question="needle"):
    result = client.apply(assistant(call(question=question)))[0]
    client.continuation()
    return json.loads(result["content"])


@LOCAL
@pytest.mark.parametrize("runner", [run_chat, run_pi])
@pytest.mark.parametrize("edited", [False, True])
def test_recorded_freshness_through_both_clients(tmp_path, runner, edited):
    binary = os.getenv("CONTEXT_TEST_PI")
    if runner is run_pi and not binary:
        pytest.skip("opt in with isolated Pi 1.10.0")
    broker = ToolBroker()
    peer = dict(peer_uid=os.getuid(), peer_pid=os.getpid())
    with approved() as owner:
        options, revision = private(owner, peer=peer) if edited else ({}, None)
        with (
            connected(broker, owner, **options) as client,
            connected(broker, owner) as other,
            recorder() as (port, captures),
        ):
            if runner is run_pi:
                runner(client, port, tmp_path, binary)
            else:
                runner(client, port)
            assert len(captures) == 3
            first, last = [
                json.loads(m["content"]) for m in captures[-1]["messages"] if m["role"] == "tool"
            ]
            for result in (first, last):
                assert result["revision"] == REVISION and result["epoch"] == 1
                assert result["coverage"] == ("synthetic-overlay" if edited else "committed-only")
                assert result["edit_revision"] == revision
                record = result["records"][0]
                assert record["origin"] == ("synthetic-overlay" if edited else "committed")
                assert record["file_size"] == len(EDIT if edited else DATA)
            assert ("session_canary" in first["records"][0]["text"]) is edited
            assert last["records"][0]["text"] == "# Current\nlimit=" + (
                "73\n" if edited else "42\n"
            )
            assert last["records"][0]["section_complete"]
            ordinary = search(other, "session_canary")
            assert ordinary["status"] == "missing" and not ordinary["records"]
            assert ordinary["coverage"] == "committed-only" and ordinary["edit_revision"] is None
            assert "session_canary" not in str(ordinary)


def test_whole_file_shadow_and_deletion_precede_every_candidate_and_read():
    files = {
        "guide.md": DATA + b"retired_word\n",
        "obsolete.md": b"removed_word\n",
        "links.md": b"connections guide.md obsolete.md\n",
    }
    with approved(files, labels=tuple(files)) as owner:
        changes = {"guide.md": EDIT, "obsolete.md": None}
        options, revision = private(owner, changes)
        changes.clear()  # A mutable caller-owned map cannot change the approved bytes.
        with (
            session_view(owner, owner.grant, **PEER) as shared,
            session_view(owner, owner.grant, **PEER, **options) as scoped,
        ):
            assert scoped.edit_revision == revision and revision
            assert scoped.grant.labels == {"guide.md", "links.md"}
            assert scoped.grant.manifest != shared.grant.manifest
            assert scoped.evaluate(dict) == {"guide.md": EDIT, "links.md": files["links.md"]}
            assert native_search(shared, "removed_word").evidence
            assert not native_search(shared, "session_canary").evidence
            for strategy in ("v1", "v4"):
                for candidate in (native_search, native_candidates):
                    # The link text survives, but the deleted target contributes no path hit.
                    mentions = candidate(scoped, "obsolete", strategy=strategy)
                    assert (
                        mentions.ranked_candidates
                        if candidate is native_search
                        else mentions.candidates
                    ) == 1
                    assert "obsolete.md" not in {item.label for item in mentions.evidence}
                    for term in ("retired_word", "removed_word"):
                        matches = candidate(scoped, term, strategy=strategy)
                        assert not matches.evidence and not matches.ranked_candidates
            links = native_search(scoped, "connections", strategy="v4").evidence
            assert {item.label for item in links} == {"links.md", "guide.md"}
            assert scoped.origin("links.md") == "committed"
            assert scoped.origin("guide.md") == "synthetic-overlay"
            with pytest.raises(ContextError, match="denied"):
                scoped.origin("obsolete.md")
            reader = ReadSession(scoped, reads=2, tokens=4096, count=len)
            # Even identical spans of unchanged files belong to a different view.
            with pytest.raises(ContextError, match="invalid_evidence"):
                reader.describe(native_search(shared, "connections").evidence[0])
            edit = reader.describe(native_search(scoped, "session_canary").evidence[0])
            assert reader.read(edit.handle, start=0, end=len(EDIT)).text.encode() == EDIT
        with pytest.raises(ContextError, match="denied"):
            reader.read(edit.handle, section=1)
        with pytest.raises(ContextError, match="denied"):
            scoped.evaluate(dict)
        with pytest.raises(ContextError, match="denied"):
            scoped.origin("guide.md")
        with pytest.raises(ContextError, match="denied"):
            with session_view(owner, owner.grant, **PEER, **options):
                pytest.fail("reused session")


@LOCAL
def test_disjoint_overlays_foreign_handle_and_session():
    broker = ToolBroker()
    peer = dict(peer_uid=os.getuid(), peer_pid=os.getpid())
    with approved() as owner:
        a, first = private(owner, peer=peer)
        b, second = private(owner, {"guide.md": b"needle second\n"}, worktree="tree-b", peer=peer)
        assert first != second
        with connected(broker, owner, **a) as left, connected(broker, owner, **b) as right:
            handle = search(left)["records"][0]["handle"]
            assert search(right)["records"][0]["text"] == "needle second\n"
            with pytest.raises(ContextError, match="denied"):
                right.apply(assistant(call("r", READ, handle=handle, section=0)))
            left._path = right._path
            with pytest.raises(ContextError, match="disconnected"):
                left.apply(assistant(call("r", READ, handle=handle, section=0)))


def test_all_deleted_stays_empty_and_never_falls_back():
    with approved() as owner:
        opts, _ = private(owner, {"guide.md": None})
        with session_view(owner, owner.grant, **PEER, **opts) as scoped:
            assert scoped.evaluate(dict) == {}
            for strategy in ("v1", "v4"):
                assert not native_search(scoped, "guide needle", strategy=strategy).evidence


def test_unapproved_or_wrong_scope_cannot_open():
    with approved() as owner, approved() as foreign:
        unapproved = SyntheticOverlay(owner, worktree="tree-a", **PEER)
        options, _ = private(owner)
        for target, kwargs in [
            (owner, dict(overlay=unapproved, worktree="tree-a")),
            (owner, dict(overlay="unknown")),
            (owner, dict(overlay=False)),
            (owner, dict(overlay=options["overlay"])),
            (owner, options | dict(worktree="tree-b")),
            (owner, options | dict(peer_uid=3)),
            (owner, options | dict(peer_pid=4)),
            (foreign, options),
        ]:
            with pytest.raises(ContextError, match="denied"):
                with session_view(target, target.grant, **(PEER | kwargs)):
                    pytest.fail("opened wrong session")
        with session_view(owner, owner.grant, **PEER, **options) as scoped:
            assert scoped.evaluate(dict) == {"guide.md": EDIT}


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"other.md": EDIT},
        {"hidden": None},
        {"guide.md": bytearray(b"mutable")},
        {"guide.md": b"\xff"},
        {"guide.md": b"binary\0file"},
        {"guide.md": b"-----BEGIN PRIVATE KEY-----"},
        {"guide.md": b"unsafe <|im_start|>"},
        {"guide.md": b"x" * 262145},
    ],
    ids=[
        "empty",
        "foreign",
        "delete",
        "mutable",
        "encoding",
        "binary",
        "secret",
        "control",
        "size",
    ],
)
def test_reject_unreviewable_or_excess_source(changes):
    with approved() as owner, pytest.raises(ContextError):
        private(owner, changes)


def test_caller_clear_during_size_check_cannot_seal_an_empty_overlay(monkeypatch):
    from anvil_serving.context import session

    changes = {"guide.md": EDIT}

    def clear_after_size(value):
        size = len(value)
        if isinstance(value, dict) and value == changes:
            changes.clear()  # Simulate a writer immediately after observing the size.
        return size

    with approved() as owner:
        with monkeypatch.context() as patch:
            patch.setattr(session, "len", clear_after_size, raising=False)
            options, _ = private(owner, changes)
        assert not changes
        with session_view(owner, owner.grant, **PEER, **options) as scoped:
            assert scoped.evaluate(dict) == {"guide.md": EDIT}


def test_total_quota_includes_unchanged_files():
    files = {f"{number}.md": b" " * 262144 for number in range(32)}
    files["guide.md"] = b""
    with approved(files, labels=tuple(files)) as owner, pytest.raises(ContextError, match="quota"):
        private(owner)


def test_two_simultaneous_edits_only_one_approval_and_one_binding():
    with approved() as owner, ThreadPoolExecutor(max_workers=2) as workers:
        overlay = SyntheticOverlay(owner, worktree="tree", **PEER)
        barrier = threading.Barrier(2, timeout=2)

        def approve(data):
            barrier.wait()
            try:
                return overlay.approve_synthetic({"guide.md": data}), data
            except ContextError as exc:
                assert str(exc) == "edit_conflict"

        def consume(_):
            barrier.wait()
            try:
                with session_view(
                    owner, owner.grant, worktree="tree", overlay=overlay, **PEER
                ) as scoped:
                    return scoped.edit_revision, scoped.evaluate(dict)["guide.md"]
            except ContextError as exc:
                assert str(exc) == "denied"

        (winner,) = filter(None, workers.map(approve, (EDIT, b"second\n")))
        (granted,) = filter(None, workers.map(consume, range(2)))
        assert granted == winner
        with pytest.raises(ContextError, match="edit_conflict"):
            overlay.approve_synthetic({"guide.md": EDIT})


@POSIX_STORAGE
def test_exact_generation_pinning_revocation_and_private_storage(tmp_path, caplog, capsys):
    current = ["a" * 40]
    with closing(
        Generations(lambda: current[0], clock=lambda: 1, directory=tmp_path / "owner")
    ) as store:
        store.tick()
        snapshot, grant = view(current[0], 1, DATA)
        publish(store, snapshot, grant, approved_sha256=snapshot.sha256)
        owner = ContextOwner(store, grant)
        options, _ = private(owner, {"code.py": EDIT})
        stale, _ = private(owner, {"code.py": EDIT})

        def stored():
            return {
                p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()
            }

        before = stored()
        with session_view(owner, grant, **options, **PEER) as old:
            assert native_search(old, "session_canary").evidence
            assert stored() == before
            assert store._active.snapshot.files["code.py"] == DATA
            assert b"session_canary" not in store._active.index.postings
            current[0] = "b" * 40
            store.hint()
            store.tick()
            assert store.status()["pending_review"]
            with pytest.raises(ContextError, match="revision_conflict"):
                with session_view(owner, grant, **stale, **PEER):
                    pytest.fail("fresh session with old base")
            assert old.evaluate(dict)["code.py"] == EDIT
            newer, next_grant = view(current[0], 2, b"replacement\n")
            publish(store, newer, next_grant, approved_sha256=newer.sha256)
            updated = ContextOwner(store, next_grant)
            with pytest.raises(ContextError, match="denied"):
                with session_view(updated, next_grant, **stale, **PEER):
                    pytest.fail("stale overlay on new generation")
            with session_view(updated, next_grant, **PEER) as fresh:
                assert fresh.evaluate(dict)["code.py"] == b"replacement\n"
                assert old.evaluate(dict)["code.py"] == EDIT
            with pytest.raises(ContextError, match="denied"):
                old.evaluate(lambda files: (store.revoke(), files))
        assert "session_canary" not in str(store.status()) + caplog.text + str(capsys.readouterr())
        assert all(
            b"session_canary" not in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()
        )


@LOCAL
@pytest.mark.parametrize("revoke_at", ["release", "continuation"])
def test_revoke_before_release_or_continuation(revoke_at):
    with approved() as owner:
        options, _ = private(owner, peer=dict(peer_uid=os.getuid(), peer_pid=os.getpid()))

        def count(text):
            if revoke_at == "release":
                owner.generations.revoke()
            return len(text)

        with connected(ToolBroker(), owner, count=count, **options) as client:
            with pytest.raises(ContextError, match="denied"):
                client.apply(assistant(call()))
                if revoke_at == "release":
                    pytest.fail("released revoked data")
                owner.generations.revoke()
                client.continuation()


@pytest.mark.parametrize("cause", ["expiry", "policy", "revocation"])
def test_invalidated_base_rejects_approval_and_releases_no_new_bytes(cause):
    state = {"now": 1, "policy": None}
    revision = "c" * 40
    with closing(
        Generations(
            lambda: revision, clock=lambda: state["now"], observe_policy=lambda: state["policy"]
        )
    ) as store:
        store.tick()
        snapshot, grant = view(revision, 1, DATA)
        publish(store, snapshot, grant, approved_sha256=snapshot.sha256)
        owner = ContextOwner(store, grant)
        proposed = SyntheticOverlay(owner, worktree="tree", **PEER)
        options, _ = private(owner, {"code.py": EDIT})
        with session_view(owner, grant, **PEER, **options) as scoped:
            if cause == "expiry":
                state["now"] = grant.expires
            elif cause == "policy":
                state["policy"] = 2
            else:
                store.revoke()
            with pytest.raises(ContextError, match="denied"):
                proposed.approve_synthetic({"code.py": EDIT})
            with pytest.raises(ContextError, match="denied"):
                native_search(scoped, "session_canary")

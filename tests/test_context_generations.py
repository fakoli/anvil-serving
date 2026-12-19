import pytest

from anvil_serving.context.authority import Caller, Destination, Grant
from anvil_serving.context.export import ContextError, Snapshot
from anvil_serving.context.generations import Generations
from anvil_serving.context.search import search


CALLER = Caller("owner", "client", True)
DESTINATION = Destination("alias", "route", "context-local", "model", "template", "tokenizer")


def view(revision, epoch, data):
    snapshot = Snapshot("project", revision, epoch, "context-local", {"code.py": data})
    grant = Grant(
        CALLER,
        DESTINATION,
        "project",
        revision,
        snapshot.sha256,
        epoch,
        frozenset({"code.py"}),
        1000,
    )
    return snapshot, grant


def test_coalescing_reconciliation_and_pinned_readers():
    ref = ["a" * 40]
    calls = []
    now = [0]

    def observe():
        calls.append(1)
        return ref[0]

    owner = Generations(observe, clock=lambda: 1, monotonic=lambda: now[0])
    owner.tick()
    owner.hint()
    owner.hint()
    owner.tick()
    owner.tick()
    assert len(calls) == 2
    first, grant = view(ref[0], 1, b"def old_symbol():\n    pass\n")
    owner.publish(first, grant, approved_sha256=first.sha256)
    old = owner.bind(CALLER, DESTINATION, "project", ref[0])
    ref[0] = "b" * 40
    now[0] = 60
    owner.tick()
    assert owner.status()["pending_review"]
    second, next_grant = view(ref[0], 2, b"def new_symbol():\n    pass\n")
    owner.publish(second, next_grant, approved_sha256=second.sha256)
    assert search(old, "old_symbol").records
    with owner.bind(CALLER, DESTINATION, "project", ref[0]) as current:
        assert search(current, "new_symbol").records
    third, third_grant = view(ref[0], 3, b"def third():\n    pass\n")
    with pytest.raises(ContextError, match="retirement_pending"):
        owner.publish(third, third_grant, approved_sha256=third.sha256)
    old.close()
    owner.publish(third, third_grant, approved_sha256=third.sha256)


def test_changed_ref_and_revocation_prevent_disclosure():
    ref = ["a" * 40]
    owner = Generations(lambda: ref[0], clock=lambda: 1)
    owner.tick()
    first, grant = view(ref[0], 1, b"source\n")
    ref[0] = "b" * 40
    with pytest.raises(ContextError, match="revision_conflict"):
        owner.publish(first, grant, approved_sha256=first.sha256)
    owner.tick()
    second, grant = view(ref[0], 2, b"source\n")
    owner.publish(second, grant, approved_sha256=second.sha256)
    lease = owner.bind(CALLER, DESTINATION, "project", ref[0])
    with pytest.raises(ContextError, match="denied"):
        lease.evaluate(lambda files: owner.revoke())
    lease.close()


def test_revoke_keeps_draining_readers_bounded():
    ref = "a" * 40
    owner = Generations(lambda: ref, clock=lambda: 1)
    owner.tick()
    snapshot, grant = view(ref, 1, b"source\n")
    owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
    lease = owner.bind(CALLER, DESTINATION, "project", ref)
    owner.revoke()
    next_snapshot, next_grant = view(ref, 2, b"new source\n")
    with pytest.raises(ContextError, match="retirement_pending"):
        owner.publish(next_snapshot, next_grant, approved_sha256=next_snapshot.sha256)
    lease.close()
    owner.publish(next_snapshot, next_grant, approved_sha256=next_snapshot.sha256)

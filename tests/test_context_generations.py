import os

import pytest

from anvil_serving.context.authority import Caller, Destination, Grant
from anvil_serving.context.export import ContextError, Snapshot
from anvil_serving.context.generations import Generations
from anvil_serving.context.search import search


POSIX_STORAGE = pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "O_NOFOLLOW"), reason="durable storage requires POSIX"
)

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


@POSIX_STORAGE
def test_durable_restart_rejects_replay_and_corrupt_receipt(tmp_path):
    ref = "a" * 40
    directory = tmp_path / "state"
    owner = Generations(lambda: ref, clock=lambda: 1, directory=directory)
    owner.tick()
    snapshot, grant = view(ref, 1, b"source\n")
    owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
    with pytest.raises(ContextError, match="storage_unavailable"):
        Generations(lambda: ref, directory=directory)
    owner.close()
    (directory / "staging-abcdefgh").mkdir()
    (directory / "staging-abcdefgh" / "partial").write_bytes(b"partial")
    recovered = Generations(lambda: ref, clock=lambda: 1, directory=directory)
    recovered.tick()
    assert recovered.status()["active"] is None
    assert not list(directory.glob("staging-*"))
    with pytest.raises(ContextError, match="stale_epoch"):
        recovered.publish(snapshot, grant, approved_sha256=snapshot.sha256)
    recovered.close()
    (directory / "receipt.json").write_bytes(b"broken")
    with pytest.raises(ContextError, match="storage_unavailable"):
        Generations(lambda: ref, directory=directory)


@pytest.mark.parametrize("fault", ["ref", "policy", "cancel", "disk", "corrupt"])
@POSIX_STORAGE
def test_interrupted_build_preserves_authorized_previous(tmp_path, monkeypatch, fault):
    import anvil_serving.context.generations as module

    ref, policy = ["a" * 40], [1]
    owner = Generations(
        lambda: ref[0],
        clock=lambda: 1,
        directory=tmp_path / "state",
        observe_policy=lambda: policy[0],
    )
    owner.tick()
    first, grant = view(ref[0], 1, b"old\n")
    owner.publish(first, grant, approved_sha256=first.sha256)
    lease = owner.bind(CALLER, DESTINATION, "project", ref[0])
    second, next_grant = view(ref[0], 2, b"new\n")
    original_index = module.LexicalIndex
    original_write = owner._write

    def interrupted(files, cancelled):
        if fault == "ref":
            ref[0] = "b" * 40
        elif fault == "policy":
            policy[0] = 2
        elif fault == "cancel":
            owner.cancel()
        return original_index(files, cancelled)

    def failing_write(path, data):
        if fault == "disk":
            raise OSError(28, "full disk")
        original_write(path, b"corrupt" if fault == "corrupt" and path.name.isdigit() else data)

    monkeypatch.setattr(module, "LexicalIndex", interrupted)
    monkeypatch.setattr(owner, "_write", failing_write)
    with pytest.raises(ContextError):
        owner.publish(second, next_grant, approved_sha256=second.sha256)
    assert not list((tmp_path / "state").glob("staging-*"))
    if fault == "policy":
        with pytest.raises(ContextError, match="denied"):
            lease.check()
    else:
        assert lease.evaluate(dict) == {"code.py": b"old\n"}
    lease.close()
    owner.close()


@POSIX_STORAGE
def test_quota_and_draining_generation_disk_bound(tmp_path):
    ref = "a" * 40
    owner = Generations(lambda: ref, clock=lambda: 1, directory=tmp_path / "state")
    owner.tick()
    first, grant = view(ref, 1, b"old\n")
    owner.publish(first, grant, approved_sha256=first.sha256)
    lease = owner.bind(CALLER, DESTINATION, "project", ref)
    second, grant = view(ref, 2, b"new\n")
    owner.publish(second, grant, approved_sha256=second.sha256)
    assert len(list((tmp_path / "state").glob("generation-*"))) == 2
    third, grant = view(ref, 3, b"third\n")
    with pytest.raises(ContextError, match="retirement_pending"):
        owner.publish(third, grant, approved_sha256=third.sha256)
    lease.close()
    owner._quota_bytes = 1
    with pytest.raises(ContextError, match="quota_exceeded"):
        owner.publish(third, grant, approved_sha256=third.sha256)
    assert len(list((tmp_path / "state").glob("generation-*"))) == 1
    owner.close()


@POSIX_STORAGE
def test_revocation_during_blocked_read_and_build(tmp_path, monkeypatch):
    import threading
    import anvil_serving.context.generations as module

    owner = Generations(lambda: "a" * 40, clock=lambda: 1, directory=tmp_path / "state")
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"old\n")
    owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
    lease = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    entered, resume = threading.Event(), threading.Event()
    errors = []

    def blocked(files):
        entered.set()
        assert resume.wait(2)
        return files

    def read():
        try:
            lease.evaluate(blocked)
        except ContextError as error:
            errors.append(str(error))

    worker = threading.Thread(target=read)
    worker.start()
    assert entered.wait(2)
    owner.revoke()
    resume.set()
    worker.join(2)
    assert errors == ["denied"]
    lease.close()
    entered.clear()
    resume.clear()
    original = module.LexicalIndex

    def blocked_index(files, cancelled):
        entered.set()
        assert resume.wait(2)
        return original(files, cancelled)

    monkeypatch.setattr(module, "LexicalIndex", blocked_index)
    snapshot, grant = view("a" * 40, 2, b"new\n")

    def build():
        try:
            owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
        except ContextError as error:
            errors.append(str(error))

    worker = threading.Thread(target=build)
    worker.start()
    assert entered.wait(2)
    owner.revoke()
    resume.set()
    worker.join(2)
    assert errors == ["denied", "denied"]
    assert owner.status()["active"] is None
    owner.close()


@POSIX_STORAGE
def test_100_seeded_git_transitions_against_clean_rebuild(tmp_path):
    import random
    import subprocess
    from anvil_serving.context.authority import Authority
    from anvil_serving.context.export import Collection, candidate_snapshot
    from anvil_serving.context.generations import git_ref_observer

    repository = tmp_path / "repository"
    repository.mkdir()

    def git(*args):
        return (
            subprocess.check_output(
                ["git", "-c", "user.name=Example", "-c", "user.email=example@example.test", *args],
                cwd=repository,
            )
            .decode()
            .strip()
        )

    git("init", "-q")
    (repository / "anchor.py").write_text("def anchor():\n    return 1\n")
    git("add", ".")
    git("commit", "-qm", "initial")
    initial = git("rev-parse", "HEAD")
    now = [0]
    observer = git_ref_observer(repository)
    owner = Generations(
        observer,
        clock=lambda: 1,
        monotonic=lambda: now[0],
        directory=tmp_path / "state",
        field_index=True,
    )
    randomizer = random.Random(90210)
    operations = ["add", "edit", "delete", "rename", "reset"] * 20
    randomizer.shuffle(operations)
    for step, operation in enumerate(operations, 1):
        paths = sorted(repository.glob("file*.py"))
        if operation == "reset":
            git("reset", "--hard", initial)
        elif operation == "delete" and paths:
            paths[0].unlink()
        elif operation == "rename" and paths:
            paths[0].rename(repository / f"file_renamed_{step}.py")
        else:
            target = paths[0] if operation == "edit" and paths else repository / f"file_{step}.py"
            target.write_text(f"def symbol_{step}():\n    return {randomizer.randrange(1000)}\n")
        git("add", "-A")
        git("commit", "--allow-empty", "-qm", f"transition {step}")
        # One third of events are missed; periodic reconciliation is authoritative.
        if step % 3:
            owner.hint()
            owner.hint()
        now[0] += 60
        revision = owner.tick()
        names = git("ls-tree", "-r", "--name-only", "HEAD").splitlines()
        snapshot = candidate_snapshot(
            repository,
            collection="project",
            revision=revision,
            epoch=step,
            destination="context-local",
            paths=names,
        )
        grant = Grant(
            CALLER, DESTINATION, "project", revision, snapshot.sha256, step, frozenset(names), 1000
        )
        owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
        # Independent legacy authority builds directly from freshly read Git blobs.
        rebuilt = candidate_snapshot(
            repository,
            collection="project",
            revision=revision,
            epoch=step,
            destination="context-local",
            paths=names,
        )
        authority = Authority(
            Collection(tmp_path / f"oracle-{step}", "project"), clock=lambda: 1, field_index=True
        )
        authority.activate(rebuilt, grant, approved_sha256=rebuilt.sha256)
        oracle = authority.bind(CALLER, DESTINATION, "project")
        with owner.bind(CALLER, DESTINATION, "project", revision) as current:
            assert current.evaluate(dict) == oracle.evaluate(dict)
            for query in ("anchor", f"symbol_{step}", "missing"):
                for version in ("v1", "v4"):
                    assert (
                        search(current, query, strategy=version).records
                        == search(oracle, query, strategy=version).records
                    )
        assert len(list((tmp_path / "state").glob("generation-*"))) == 1
        if step % 10 == 0:
            owner.close()
            owner = Generations(
                observer,
                clock=lambda: 1,
                monotonic=lambda: now[0],
                directory=tmp_path / "state",
                field_index=True,
            )
            owner.tick()
            with pytest.raises(ContextError, match="stale_epoch"):
                owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
    owner.close()


@POSIX_STORAGE
def test_storage_ownership_and_symlinks_preserve_unrelated_files(tmp_path):
    directory = tmp_path / "unowned"
    directory.mkdir(mode=0o700)
    unrelated = directory / "generation-123"
    unrelated.mkdir()
    (unrelated / "keep").write_bytes(b"unrelated")
    with pytest.raises(ContextError, match="unowned_storage"):
        Generations(lambda: "a" * 40, directory=directory)
    assert (unrelated / "keep").read_bytes() == b"unrelated"
    directory = tmp_path / "owned"
    owner = Generations(lambda: "a" * 40, directory=directory)
    owner.close()
    unrelated = directory / "generation-not-owned"
    unrelated.mkdir()
    (unrelated / "keep").write_bytes(b"unrelated")
    owner = Generations(lambda: "a" * 40, directory=directory)
    owner.close()
    assert (unrelated / "keep").read_bytes() == b"unrelated"
    target = tmp_path / "target"
    target.write_bytes(b"keep")
    (directory / "receipt.json").unlink()
    (directory / "receipt.json").symlink_to(target)
    with pytest.raises(ContextError, match="storage_unavailable"):
        Generations(lambda: "a" * 40, directory=directory)
    assert target.read_bytes() == b"keep"
    (directory / "receipt.json").unlink()
    (directory / "owner.lock").unlink()
    (directory / "owner.lock").symlink_to(target)
    with pytest.raises(ContextError, match="unsafe_storage"):
        Generations(lambda: "a" * 40, directory=directory)
    assert target.read_bytes() == b"keep"


@POSIX_STORAGE
def test_broader_snapshot_is_not_materialized(tmp_path):
    from dataclasses import replace

    snapshot = Snapshot(
        "project", "a" * 40, 1, "context-local", {"code.py": b"allowed", "other.py": b"not granted"}
    )
    _, grant = view("a" * 40, 1, b"allowed")
    grant = replace(grant, manifest=snapshot.sha256)
    owner = Generations(lambda: "a" * 40, clock=lambda: 1, directory=tmp_path / "state")
    owner.tick()
    with pytest.raises(ContextError, match="scope_mismatch"):
        owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
    assert not list((tmp_path / "state").glob("generation-*"))
    owner.close()


def test_old_revoked_permit_cannot_revoke_new_policy():
    policy = [1]
    owner = Generations(lambda: "a" * 40, clock=lambda: 1, observe_policy=lambda: policy[0])
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"old")
    owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
    old = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    policy[0] = 2
    owner.hint()
    owner.tick()
    old.close()
    snapshot, grant = view("a" * 40, 2, b"new")
    owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
    with pytest.raises(ContextError, match="denied"):
        old.check()
    with owner.bind(CALLER, DESTINATION, "project", "a" * 40) as current:
        assert current.evaluate(dict) == {"code.py": b"new"}
        with pytest.raises(ContextError, match="denied"):
            current.evaluate(lambda files: current.close())
    owner.close()


def test_unsupported_durable_platform_is_typed_before_filesystem_access(tmp_path, monkeypatch):
    import anvil_serving.context.generations as module

    directory = tmp_path / "never-created"
    with monkeypatch.context() as patch:
        patch.setattr(module.os, "name", "nt")
        with pytest.raises(ContextError, match="storage_unavailable"):
            Generations(lambda: "a" * 40, directory=directory)
        # In-memory mode has no POSIX requirement.
        owner = Generations(lambda: "a" * 40, clock=lambda: 1)
        owner.tick()
        snapshot, grant = view("a" * 40, 1, b"source")
        owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
        owner.close()
    assert not directory.exists()
    with monkeypatch.context() as patch:
        patch.delattr(module.os, "O_NOFOLLOW", raising=False)
        with pytest.raises(ContextError, match="storage_unavailable"):
            Generations(lambda: "a" * 40, directory=directory)
    assert not directory.exists()


@POSIX_STORAGE
def test_missing_posix_lock_module_is_typed(tmp_path, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "fcntl", None)
    with pytest.raises(ContextError, match="storage_unavailable"):
        Generations(lambda: "a" * 40, directory=tmp_path / "never-created")
    assert not (tmp_path / "never-created").exists()


@POSIX_STORAGE
@pytest.mark.parametrize("damage", ["missing", "corrupt", "dangling"])
def test_lost_receipt_never_reinitializes_or_deletes_orphans(tmp_path, damage):
    directory = tmp_path / "state"
    owner = Generations(lambda: "a" * 40, clock=lambda: 1, directory=directory)
    owner.tick()
    snapshot, grant = view("a" * 40, 7, b"source")
    owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
    # Simulate process termination without clean shutdown, releasing its OS lock.
    owner._directory_lock.close()
    receipt = directory / "receipt.json"
    receipt.unlink()
    if damage == "corrupt":
        receipt.write_bytes(b"corrupt")
        receipt.chmod(0o600)
    elif damage == "dangling":
        receipt.symlink_to(tmp_path / "missing-target")
    for _ in range(2):
        with pytest.raises(ContextError, match="storage_unavailable"):
            Generations(lambda: "a" * 40, clock=lambda: 1, directory=directory)
        assert (directory / "generation-7" / "0").read_bytes() == b"source"
    # No replacement receipt or lower epoch was written on either failed restart.
    assert not receipt.exists() if damage != "corrupt" else receipt.read_bytes() == b"corrupt"


@POSIX_STORAGE
@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("cleanup_error", [PermissionError, FileNotFoundError])
def test_cleanup_failure_after_publication_or_reader_close_is_retryable(
    tmp_path, monkeypatch, pinned, cleanup_error
):
    import anvil_serving.context.generations as module

    owner = Generations(lambda: "a" * 40, clock=lambda: 1, directory=tmp_path / "state")
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"old")
    owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
    lease = owner.bind(CALLER, DESTINATION, "project", "a" * 40) if pinned else None
    original = module.shutil.rmtree

    def fail_old(path):
        if path.name == "generation-1":
            raise cleanup_error("injected cleanup failure")
        return original(path)

    monkeypatch.setattr(module.shutil, "rmtree", fail_old)
    snapshot, grant = view("a" * 40, 2, b"new")
    # A committed publish must return success even when retired cleanup fails.
    owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
    if lease:
        lease.close()
        lease.close()
        with pytest.raises(ContextError, match="denied"):
            lease.check()
    assert owner.status()["failure"] == "cleanup_pending"
    assert owner.status()["retired"] == 1
    with owner.bind(CALLER, DESTINATION, "project", "a" * 40) as current:
        assert current.evaluate(dict) == {"code.py": b"new"}
    third, third_grant = view("a" * 40, 3, b"third")
    with pytest.raises(ContextError, match="retirement_pending"):
        owner.publish(third, third_grant, approved_sha256=third.sha256)
    monkeypatch.setattr(module.shutil, "rmtree", original)
    # Reconciliation retries even when no new ref notification is due.
    owner.tick()
    assert owner.status()["retired"] == 0
    assert owner.status()["failure"] is None
    owner.publish(third, third_grant, approved_sha256=third.sha256)
    owner.close()


@POSIX_STORAGE
def test_revocation_denies_all_readers_before_failed_cleanup(tmp_path, monkeypatch):
    import anvil_serving.context.generations as module

    owner = Generations(lambda: "a" * 40, clock=lambda: 1, directory=tmp_path / "state")
    owner.tick()
    first, grant = view("a" * 40, 1, b"old")
    owner.publish(first, grant, approved_sha256=first.sha256)
    old = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    second, grant = view("a" * 40, 2, b"new")
    owner.publish(second, grant, approved_sha256=second.sha256)
    original = module.shutil.rmtree

    def failed_cleanup(path):
        assert owner.status()["active"] is None
        assert all(generation.revoked for generation in owner._retired)
        raise OSError("injected cleanup failure")

    monkeypatch.setattr(module.shutil, "rmtree", failed_cleanup)
    owner.revoke()
    with pytest.raises(ContextError, match="denied"):
        owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    with pytest.raises(ContextError, match="denied"):
        old.evaluate(dict)
    with pytest.raises(ContextError, match="denied"):
        with old:
            pytest.fail("revoked permit entered")
    assert old._generation.readers == 0
    assert owner.status()["retired"] == 2
    assert owner.status()["failure"] == "cleanup_pending"
    monkeypatch.setattr(module.shutil, "rmtree", original)
    owner.tick()
    assert owner.status()["retired"] == 0
    owner.close()


@pytest.mark.parametrize("cause", ["expiry", "policy", "revoke"])
def test_failed_permit_enter_releases_reader(cause):
    now, policy = [1], [1]
    owner = Generations(lambda: "a" * 40, clock=lambda: now[0], observe_policy=lambda: policy[0])
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"source")
    owner.publish(snapshot, grant, approved_sha256=snapshot.sha256)
    permit = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    if cause == "expiry":
        now[0] = 1001
    elif cause == "policy":
        policy[0] = 2
    else:
        owner.revoke()
    with pytest.raises(ContextError, match="denied"):
        with permit:
            pytest.fail("invalid permit entered")
    assert permit._generation.readers == 0
    owner.close()


@POSIX_STORAGE
@pytest.mark.parametrize("target", ["directory", "lock", "receipt"])
def test_posix_permissions_remain_required(tmp_path, target):
    directory = tmp_path / "state"
    owner = Generations(lambda: "a" * 40, directory=directory)
    owner.close()
    path = (
        directory
        if target == "directory"
        else directory / ("owner.lock" if target == "lock" else "receipt.json")
    )
    path.chmod(0o777 if target == "directory" else 0o644)
    with pytest.raises(ContextError, match="unsafe_storage|storage_unavailable"):
        Generations(lambda: "a" * 40, directory=directory)


@POSIX_STORAGE
def test_failed_stage_cleanup_does_not_replace_active_generation(tmp_path, monkeypatch):
    import anvil_serving.context.generations as module

    owner = Generations(lambda: "a" * 40, clock=lambda: 1, directory=tmp_path / "state")
    owner.tick()
    first, grant = view("a" * 40, 1, b"old")
    owner.publish(first, grant, approved_sha256=first.sha256)
    old = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    original = module.shutil.rmtree

    def fail_stage(path):
        if path.name.startswith("staging-"):
            raise PermissionError("injected cleanup failure")
        return original(path)

    def cancel_build(files, cancelled):
        owner.cancel()
        raise ContextError("cancelled")

    monkeypatch.setattr(module.shutil, "rmtree", fail_stage)
    monkeypatch.setattr(module, "LexicalIndex", cancel_build)
    second, grant = view("a" * 40, 2, b"new")
    with pytest.raises(ContextError, match="storage_unavailable"):
        owner.publish(second, grant, approved_sha256=second.sha256)
    assert old.evaluate(dict) == {"code.py": b"old"}
    assert not owner.status()["building"]
    assert list((tmp_path / "state").glob("staging-*"))
    old.close()
    owner.close()
    monkeypatch.setattr(module.shutil, "rmtree", original)
    recovered = Generations(lambda: "a" * 40, clock=lambda: 1, directory=tmp_path / "state")
    recovered.tick()
    assert not list((tmp_path / "state").glob("staging-*"))
    with pytest.raises(ContextError, match="stale_epoch"):
        recovered.publish(second, grant, approved_sha256=second.sha256)
    recovered.close()

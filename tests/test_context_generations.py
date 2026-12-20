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


def publish(owner, snapshot, grant, *, approved_sha256):
    approval = owner.approve(
        snapshot, grant, approved_sha256=approved_sha256, expected_policy=owner._read_policy()
    )
    return owner.publish(snapshot, grant, approved_sha256=approved_sha256, approval=approval)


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
    publish(owner, first, grant, approved_sha256=first.sha256)
    old = owner.bind(CALLER, DESTINATION, "project", ref[0])
    ref[0] = "b" * 40
    now[0] = 60
    owner.tick()
    assert owner.status()["pending_review"]
    second, next_grant = view(ref[0], 2, b"def new_symbol():\n    pass\n")
    publish(owner, second, next_grant, approved_sha256=second.sha256)
    assert search(old, "old_symbol").records
    with owner.bind(CALLER, DESTINATION, "project", ref[0]) as current:
        assert search(current, "new_symbol").records
    third, third_grant = view(ref[0], 3, b"def third():\n    pass\n")
    with pytest.raises(ContextError, match="retirement_pending"):
        publish(owner, third, third_grant, approved_sha256=third.sha256)
    old.close()
    publish(owner, third, third_grant, approved_sha256=third.sha256)


def test_changed_ref_and_revocation_prevent_disclosure():
    ref = ["a" * 40]
    owner = Generations(lambda: ref[0], clock=lambda: 1)
    owner.tick()
    first, grant = view(ref[0], 1, b"source\n")
    ref[0] = "b" * 40
    with pytest.raises(ContextError, match="revision_conflict"):
        publish(owner, first, grant, approved_sha256=first.sha256)
    owner.tick()
    second, grant = view(ref[0], 2, b"source\n")
    publish(owner, second, grant, approved_sha256=second.sha256)
    lease = owner.bind(CALLER, DESTINATION, "project", ref[0])
    with pytest.raises(ContextError, match="denied"):
        lease.evaluate(lambda files: owner.revoke())
    lease.close()


def test_revoke_keeps_draining_readers_bounded():
    ref = "a" * 40
    owner = Generations(lambda: ref, clock=lambda: 1)
    owner.tick()
    snapshot, grant = view(ref, 1, b"source\n")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    lease = owner.bind(CALLER, DESTINATION, "project", ref)
    owner.revoke()
    next_snapshot, next_grant = view(ref, 2, b"new source\n")
    publish(owner, next_snapshot, next_grant, approved_sha256=next_snapshot.sha256)
    with pytest.raises(ContextError, match="denied"):
        lease.check()
    lease.close()


@POSIX_STORAGE
def test_durable_restart_rejects_replay_and_corrupt_receipt(tmp_path):
    ref = "a" * 40
    directory = tmp_path / "state"
    owner = Generations(lambda: ref, clock=lambda: 1, directory=directory)
    owner.tick()
    snapshot, grant = view(ref, 1, b"source\n")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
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
        publish(recovered, snapshot, grant, approved_sha256=snapshot.sha256)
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
    publish(owner, first, grant, approved_sha256=first.sha256)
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
        publish(owner, second, next_grant, approved_sha256=second.sha256)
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
    publish(owner, first, grant, approved_sha256=first.sha256)
    lease = owner.bind(CALLER, DESTINATION, "project", ref)
    second, grant = view(ref, 2, b"new\n")
    publish(owner, second, grant, approved_sha256=second.sha256)
    assert len(list((tmp_path / "state").glob("generation-*"))) == 2
    third, grant = view(ref, 3, b"third\n")
    with pytest.raises(ContextError, match="retirement_pending"):
        publish(owner, third, grant, approved_sha256=third.sha256)
    lease.close()
    owner._quota_bytes = 1
    with pytest.raises(ContextError, match="quota_exceeded"):
        publish(owner, third, grant, approved_sha256=third.sha256)
    assert len(list((tmp_path / "state").glob("generation-*"))) == 1
    owner.close()


@POSIX_STORAGE
def test_revocation_during_blocked_read_and_build(tmp_path, monkeypatch):
    import threading
    import anvil_serving.context.generations as module

    owner = Generations(lambda: "a" * 40, clock=lambda: 1, directory=tmp_path / "state")
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"old\n")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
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
            publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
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
    operations = ["add", "edit", "delete", "rename", "reset"] * 24
    real_ref_transitions = 0
    previous_revision = initial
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
        if operation != "reset":
            git("commit", "--allow-empty", "-qm", f"transition {step}")
        # One third of events are missed; periodic reconciliation is authoritative.
        if step % 3:
            owner.hint()
            owner.hint()
        now[0] += 60
        revision = owner.tick()
        real_ref_transitions += int(revision != previous_revision)
        previous_revision = revision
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
        publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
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
                publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    assert real_ref_transitions >= 100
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
        publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    assert not list((tmp_path / "state").glob("generation-*"))
    owner.close()


def test_old_revoked_permit_cannot_revoke_new_policy():
    policy = [1]
    owner = Generations(lambda: "a" * 40, clock=lambda: 1, observe_policy=lambda: policy[0])
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"old")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    old = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    policy[0] = 2
    owner.hint()
    owner.tick()
    old.close()
    snapshot, grant = view("a" * 40, 2, b"new")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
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
        publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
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
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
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
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    lease = owner.bind(CALLER, DESTINATION, "project", "a" * 40) if pinned else None
    original = module.shutil.rmtree

    def fail_old(path):
        if path.name == "generation-1":
            raise cleanup_error("injected cleanup failure")
        return original(path)

    monkeypatch.setattr(module.shutil, "rmtree", fail_old)
    snapshot, grant = view("a" * 40, 2, b"new")
    # A committed publish must return success even when retired cleanup fails.
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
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
        publish(owner, third, third_grant, approved_sha256=third.sha256)
    monkeypatch.setattr(module.shutil, "rmtree", original)
    # Reconciliation retries even when no new ref notification is due.
    owner.tick()
    assert owner.status()["retired"] == 0
    assert owner.status()["failure"] is None
    publish(owner, third, third_grant, approved_sha256=third.sha256)
    owner.close()


@POSIX_STORAGE
def test_revocation_denies_all_readers_before_failed_cleanup(tmp_path, monkeypatch):
    import anvil_serving.context.generations as module

    owner = Generations(lambda: "a" * 40, clock=lambda: 1, directory=tmp_path / "state")
    owner.tick()
    first, grant = view("a" * 40, 1, b"old")
    publish(owner, first, grant, approved_sha256=first.sha256)
    old = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    second, grant = view("a" * 40, 2, b"new")
    publish(owner, second, grant, approved_sha256=second.sha256)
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
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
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
    publish(owner, first, grant, approved_sha256=first.sha256)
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
        publish(owner, second, grant, approved_sha256=second.sha256)
    assert old.evaluate(dict) == {"code.py": b"old"}
    assert not owner.status()["building"]
    assert owner.status()["failure"] == "storage_unavailable"
    assert list((tmp_path / "state").glob("staging-*"))
    old.close()
    owner.close()
    monkeypatch.setattr(module.shutil, "rmtree", original)
    recovered = Generations(lambda: "a" * 40, clock=lambda: 1, directory=tmp_path / "state")
    recovered.tick()
    assert not list((tmp_path / "state").glob("staging-*"))
    with pytest.raises(ContextError, match="stale_epoch"):
        publish(recovered, second, grant, approved_sha256=second.sha256)
    recovered.close()


@POSIX_STORAGE
def test_delayed_first_open_cannot_reset_epoch(tmp_path, monkeypatch):
    import fcntl
    import threading

    entered, resume = threading.Event(), threading.Event()
    original = fcntl.flock
    results = []

    def delayed_flock(*args):
        if threading.current_thread().name == "delayed-owner":
            entered.set()
            assert resume.wait(3)
        return original(*args)

    monkeypatch.setattr(fcntl, "flock", delayed_flock)
    directory = tmp_path / "state"

    def delayed_open():
        owner = Generations(lambda: "a" * 40, clock=lambda: 1, directory=directory)
        results.append(owner.status()["epoch"])
        owner.close()

    thread = threading.Thread(target=delayed_open, name="delayed-owner")
    thread.start()
    assert entered.wait(3)
    owner = Generations(lambda: "a" * 40, clock=lambda: 1, directory=directory)
    owner.tick()
    snapshot, grant = view("a" * 40, 7, b"source")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    owner.close()
    resume.set()
    thread.join(3)
    assert not thread.is_alive()
    assert results == [7]


@POSIX_STORAGE
@pytest.mark.parametrize("name", ["owner.json", "owner.lock", "receipt.json", "receipt.tmp"])
def test_fifo_metadata_denied_without_blocking(tmp_path, name):
    import time

    directory = tmp_path / "state"
    owner = Generations(lambda: "a" * 40, clock=lambda: 1, directory=directory)
    owner.tick()
    if name != "receipt.tmp":
        owner.close()
    path = directory / name
    path.unlink(missing_ok=True)
    os.mkfifo(path, 0o600)
    started = time.monotonic()
    with pytest.raises(ContextError):
        if name == "receipt.tmp":
            snapshot, grant = view("a" * 40, 1, b"source")
            publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
        else:
            Generations(lambda: "a" * 40, directory=directory)
    assert time.monotonic() - started < 1
    if name == "receipt.tmp":
        assert owner.status()["failure"] == "storage_unavailable"
        owner.close()


@POSIX_STORAGE
@pytest.mark.parametrize("transition", ["policy", "revoke", "restart"])
def test_unused_approval_cannot_cross_authorization_fence(tmp_path, transition):
    policy = ["P1"]
    directory = tmp_path / "state"
    owner = Generations(
        lambda: "a" * 40, clock=lambda: 1, directory=directory, observe_policy=lambda: policy[0]
    )
    owner.tick()
    snapshot, grant = view("a" * 40, 100, b"source")
    approval = owner.approve(snapshot, grant, approved_sha256=snapshot.sha256, expected_policy="P1")
    if transition == "policy":
        policy[0] = "P2"
        owner.hint()
        owner.tick()
    elif transition == "revoke":
        owner.revoke()
    else:
        owner.close()
        owner = Generations(
            lambda: "a" * 40, clock=lambda: 1, directory=directory, observe_policy=lambda: policy[0]
        )
        owner.tick()
    with pytest.raises(
        ContextError, match="policy_conflict" if transition == "policy" else "approval_stale"
    ):
        owner.publish(snapshot, grant, approved_sha256=snapshot.sha256, approval=approval)
    # A genuinely new owner approval is allowed, including after restart.
    fresh = owner.approve(
        snapshot, grant, approved_sha256=snapshot.sha256, expected_policy=policy[0]
    )
    owner.publish(snapshot, grant, approved_sha256=snapshot.sha256, approval=fresh)
    owner.close()


def test_observer_failure_revokes_policy_before_git_and_blocks_stale_binds():
    ref, policy = ["a" * 40], ["P1"]
    owner = Generations(lambda: ref[0], clock=lambda: 1, observe_policy=lambda: policy[0])
    owner.tick()
    snapshot, grant = view(ref[0], 1, b"source")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    old = owner.bind(CALLER, DESTINATION, "project", ref[0])
    ref[0] = "b" * 40
    owner.hint()
    owner.tick()
    with pytest.raises(ContextError, match="revision_conflict"):
        owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    assert old.evaluate(dict) == {"code.py": b"source"}
    policy[0], ref[0] = "P2", None
    owner.hint()
    with pytest.raises(ContextError, match="observation_failed"):
        owner.tick()
    assert owner.status()["failure"] == "observation_failed"
    assert owner.status()["pending_review"]
    with pytest.raises(ContextError):
        old.check()
    with pytest.raises(ContextError):
        owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    old.close()
    owner.close()


def test_expired_unclosed_leases_do_not_block_fresh_generation():
    from dataclasses import replace

    now = [1]
    owner = Generations(lambda: "a" * 40, clock=lambda: now[0])
    owner.tick()
    first, grant = view("a" * 40, 1, b"old")
    publish(owner, first, grant, approved_sha256=first.sha256)
    old = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    second, grant = view("a" * 40, 2, b"next")
    publish(owner, second, grant, approved_sha256=second.sha256)
    current = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    with pytest.raises(AttributeError):
        current.grant = replace(grant, expires=10000)
    now[0] = 1001
    owner.tick()
    assert owner.status()["retired"] == 0
    for permit in (old, current):
        with pytest.raises(ContextError):
            permit.check()
    third, grant = view("a" * 40, 3, b"fresh")
    grant = replace(grant, expires=2000)
    publish(owner, third, grant, approved_sha256=third.sha256)
    old.close()
    current.close()
    owner.close()


def test_close_during_callback_preserves_operation_pin():
    import threading

    owner = Generations(lambda: "a" * 40, clock=lambda: 1)
    owner.tick()
    first, grant = view("a" * 40, 1, b"old")
    publish(owner, first, grant, approved_sha256=first.sha256)
    old = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    entered, resume = threading.Event(), threading.Event()
    errors = []

    def operation(files):
        entered.set()
        assert resume.wait(3)
        return files

    def read():
        try:
            old.evaluate(operation)
        except ContextError as error:
            errors.append(str(error))

    thread = threading.Thread(target=read)
    thread.start()
    assert entered.wait(3)
    old.close()
    second, grant = view("a" * 40, 2, b"new")
    publish(owner, second, grant, approved_sha256=second.sha256)
    third, grant = view("a" * 40, 3, b"third")
    with pytest.raises(ContextError, match="retirement_pending"):
        publish(owner, third, grant, approved_sha256=third.sha256)
    resume.set()
    thread.join(3)
    assert errors == ["denied"]
    publish(owner, third, grant, approved_sha256=third.sha256)
    owner.close()


@pytest.mark.parametrize("boundary", ["approve", "publish", "permit"])
def test_observed_policy_aba_invalidates_old_approval(boundary):
    policy = ["P1"]
    owner = Generations(lambda: "a" * 40, clock=lambda: 1, observe_policy=lambda: policy[0])
    owner.tick()
    first, grant = view("a" * 40, 1, b"old")
    publish(owner, first, grant, approved_sha256=first.sha256)
    permit = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    next_view, next_grant = view("a" * 40, 100, b"next")
    approval = owner.approve(
        next_view, next_grant, approved_sha256=next_view.sha256, expected_policy="P1"
    )
    policy[0] = "P2"
    with pytest.raises(ContextError):
        if boundary == "approve":
            owner.approve(
                next_view, next_grant, approved_sha256=next_view.sha256, expected_policy="P1"
            )
        elif boundary == "publish":
            owner.publish(
                next_view, next_grant, approved_sha256=next_view.sha256, approval=approval
            )
        else:
            permit.check()
    policy[0] = "P1"
    with pytest.raises(ContextError, match="approval_stale"):
        owner.publish(next_view, next_grant, approved_sha256=next_view.sha256, approval=approval)
    permit.close()
    owner.close()


@pytest.mark.parametrize("epoch", [-1, 0, 2**63, 10**250])
def test_approval_epoch_is_bounded(epoch):
    owner = Generations(lambda: "a" * 40, clock=lambda: 1)
    snapshot, grant = view("a" * 40, epoch, b"source")
    with pytest.raises(ContextError, match="denied"):
        owner.approve(snapshot, grant, approved_sha256=snapshot.sha256, expected_policy=None)
    with pytest.raises(ContextError, match="denied"):
        owner.approve(None, object(), approved_sha256="bad", expected_policy=None)


@POSIX_STORAGE
@pytest.mark.parametrize("fault", ["cancel", "staging_disk", "corrupt", "receipt_disk", "restart"])
def test_fault_results_and_recovery_match_fresh_git_oracle(tmp_path, monkeypatch, fault):
    import subprocess
    import anvil_serving.context.generations as module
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
    (repository / "code.py").write_text("def anchor():\n    return 1\n")
    git("add", ".")
    git("commit", "-qm", "first")
    first_revision = git("rev-parse", "HEAD")
    observer = git_ref_observer(repository)
    owner = Generations(observer, clock=lambda: 1, directory=tmp_path / "state", field_index=True)
    owner.tick()

    def reviewed(epoch):
        snapshot = candidate_snapshot(
            repository,
            collection="project",
            revision=observer(),
            epoch=epoch,
            destination="context-local",
            paths=["code.py"],
        )
        grant = Grant(
            CALLER,
            DESTINATION,
            "project",
            snapshot.revision,
            snapshot.sha256,
            epoch,
            frozenset(snapshot.files),
            1000,
        )
        return snapshot, grant

    oracle_number = 0

    def compare(permit, snapshot, grant):
        nonlocal oracle_number
        oracle_number += 1
        rebuilt = candidate_snapshot(
            repository,
            collection="project",
            revision=snapshot.revision,
            epoch=snapshot.epoch,
            destination="context-local",
            paths=["code.py"],
        )
        assert rebuilt.manifest == snapshot.manifest
        assert permit._generation.snapshot.manifest == rebuilt.manifest
        authority = Authority(
            Collection(tmp_path / f"oracle-{oracle_number}", "project"),
            clock=lambda: 1,
            field_index=True,
        )
        authority.activate(rebuilt, grant, approved_sha256=rebuilt.sha256)
        oracle = authority.bind(CALLER, DESTINATION, "project")
        assert permit.evaluate(dict) == oracle.evaluate(dict)
        for query in ("anchor", "next_symbol", "missing"):
            for strategy in ("v1", "v4"):
                assert (
                    search(permit, query, strategy=strategy).records
                    == search(oracle, query, strategy=strategy).records
                )

            def ranks(files, index):
                return (
                    sorted(index.rank({query.encode()}, lambda: None)),
                    sorted(index.fields.rank(index, query.encode(), lambda: None)),
                )

            assert permit.evaluate_indexed(ranks) == oracle.evaluate_indexed(ranks)

    first, first_grant = reviewed(1)
    publish(owner, first, first_grant, approved_sha256=first.sha256)
    old = owner.bind(CALLER, DESTINATION, "project", first.revision)
    compare(old, first, first_grant)
    (repository / "code.py").write_text("def next_symbol():\n    return 2\n")
    git("add", ".")
    git("commit", "-qm", "second")
    owner.hint()
    owner.tick()
    second, grant = reviewed(2)
    with monkeypatch.context() as patch:
        original_write, original_index = owner._write, module.LexicalIndex

        def write(path, data):
            if (fault == "staging_disk" and path.name.isdigit()) or (
                fault == "receipt_disk" and path.name == "receipt.tmp"
            ):
                raise OSError(28, "injected disk full")
            original_write(path, b"corrupt" if fault == "corrupt" and path.name.isdigit() else data)

        def index(files, cancelled):
            if fault == "cancel":
                owner.cancel()
            return original_index(files, cancelled)

        patch.setattr(owner, "_write", write)
        patch.setattr(module, "LexicalIndex", index)
        if fault != "restart":
            with pytest.raises(ContextError):
                publish(owner, second, grant, approved_sha256=second.sha256)
            assert owner.status()["failure"] is not None
            compare(old, first, first_grant)
    old.close()
    # Fresh process lifetime requires fresh explicit approval; no stale bytes are reused.
    owner.close()
    owner = Generations(observer, clock=lambda: 1, directory=tmp_path / "state", field_index=True)
    owner.tick()
    second, grant = reviewed(3)
    publish(owner, second, grant, approved_sha256=second.sha256)
    with owner.bind(CALLER, DESTINATION, "project", second.revision) as current:
        compare(current, second, grant)
    # Reset the ref to the actual previously seen commit, without making a new commit.
    git("reset", "--hard", first_revision)
    owner.hint()
    owner.tick()
    reset, grant = reviewed(4)
    assert reset.revision == first.revision
    publish(owner, reset, grant, approved_sha256=reset.sha256)
    with owner.bind(CALLER, DESTINATION, "project", reset.revision) as current:
        compare(current, reset, grant)
    owner.close()


def test_ref_error_at_activation_blocks_new_leases(monkeypatch):
    import anvil_serving.context.generations as module

    ref = ["a" * 40]
    owner = Generations(lambda: ref[0], clock=lambda: 1)
    owner.tick()
    first, grant = view(ref[0], 1, b"old")
    publish(owner, first, grant, approved_sha256=first.sha256)
    old = owner.bind(CALLER, DESTINATION, "project", ref[0])
    original = module.LexicalIndex

    def disappear(files, cancelled):
        index = original(files, cancelled)
        ref[0] = None
        return index

    monkeypatch.setattr(module, "LexicalIndex", disappear)
    next_view, grant = view("a" * 40, 2, b"new")
    with pytest.raises(ContextError, match="observation_failed"):
        publish(owner, next_view, grant, approved_sha256=next_view.sha256)
    assert owner.status()["pending_review"]
    assert owner.status()["failure"] == "observation_failed"
    with pytest.raises(ContextError, match="revision_conflict"):
        owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    assert old.evaluate(dict) == {"code.py": b"old"}
    old.close()
    owner.close()


@POSIX_STORAGE
@pytest.mark.parametrize("boundary", ["before_receipt", "before_rename", "before_activation"])
def test_policy_conflict_at_each_publication_boundary(tmp_path, monkeypatch, boundary):
    import anvil_serving.context.generations as module

    policy = ["P1"]
    owner = Generations(
        lambda: "a" * 40,
        clock=lambda: 1,
        directory=tmp_path / "state",
        observe_policy=lambda: policy[0],
    )
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"source")
    approval = owner.approve(snapshot, grant, approved_sha256=snapshot.sha256, expected_policy="P1")
    original_quota, original_index, original_sync = (
        owner._storage_bytes,
        module.LexicalIndex,
        owner._sync_directory,
    )

    def quota():
        result = original_quota()
        if boundary == "before_receipt":
            policy[0] = "P2"
        return result

    def index(files, cancelled):
        result = original_index(files, cancelled)
        if boundary == "before_rename":
            policy[0] = "P2"
        return result

    def sync(path):
        original_sync(path)
        if boundary == "before_activation" and (path / "generation-1").exists():
            policy[0] = "P2"

    monkeypatch.setattr(owner, "_storage_bytes", quota)
    monkeypatch.setattr(module, "LexicalIndex", index)
    monkeypatch.setattr(owner, "_sync_directory", sync)
    with pytest.raises(ContextError, match="policy_conflict"):
        owner.publish(snapshot, grant, approved_sha256=snapshot.sha256, approval=approval)
    assert owner.status()["epoch"] == (0 if boundary == "before_receipt" else 1)
    assert owner.status()["failure"] == "policy_conflict"
    assert owner.status()["active"] is None
    assert not list((tmp_path / "state").glob("generation-*"))
    assert not list((tmp_path / "state").glob("staging-*"))
    owner.close()


@POSIX_STORAGE
@pytest.mark.parametrize("kind", ["file", "dangling", "permission"])
def test_bad_storage_directory_is_typed(tmp_path, monkeypatch, kind):
    from pathlib import Path

    directory = tmp_path / "state"
    if kind == "file":
        directory.write_bytes(b"keep")
    elif kind == "dangling":
        directory.symlink_to(tmp_path / "missing", target_is_directory=True)
    else:

        def deny(*args, **kwargs):
            raise PermissionError("private-path-must-not-leak")

        monkeypatch.setattr(Path, "mkdir", deny)
    with pytest.raises(ContextError, match="^storage_unavailable$"):
        Generations(lambda: "a" * 40, directory=directory)


@POSIX_STORAGE
def test_quota_never_follows_links_and_reports_stat_faults(tmp_path, monkeypatch):
    import anvil_serving.context.generations as module

    directory = tmp_path / "state"
    owner = Generations(lambda: "a" * 40, clock=lambda: 1, directory=directory, quota_bytes=8192)
    owner.tick()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "huge").write_bytes(b"x" * 16384)
    (directory / "outside-file").symlink_to(outside / "huge")
    (directory / "outside-directory").symlink_to(outside, target_is_directory=True)
    snapshot, grant = view("a" * 40, 1, b"source")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    original = module.os.stat

    def failed_stat(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and path == "owner.json":
            assert kwargs["follow_symlinks"] is False
            raise PermissionError("private-path-must-not-leak")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(module.os, "stat", failed_stat)
    second, grant = view("a" * 40, 2, b"new")
    with pytest.raises(ContextError, match="^storage_unavailable$"):
        publish(owner, second, grant, approved_sha256=second.sha256)
    assert owner.status()["failure"] == "storage_unavailable"
    assert owner.status()["epoch"] == 1
    monkeypatch.setattr(module.os, "stat", original)
    owner.close()


@pytest.mark.parametrize(
    "invalid", [False, True, 0, -1, 10**400, float("nan"), float("inf"), "bad"]
)
def test_invalid_clock_cannot_escape_or_preserve_authority(invalid):
    now = [1]
    owner = Generations(lambda: "a" * 40, clock=lambda: now[0])
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"source")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    lease = owner.bind(CALLER, DESTINATION, "project", "a" * 40)

    def operation(files):
        now[0] = invalid
        return files

    with pytest.raises(ContextError, match="invalid_clock|denied"):
        lease.evaluate(operation)
    assert owner.status()["active"] is None
    assert owner.status()["retired"] == 0
    lease.close()
    owner.revoke()
    owner.close()


@POSIX_STORAGE
def test_ref_change_before_receipt_does_not_consume_epoch(tmp_path, monkeypatch):
    ref = ["a" * 40]
    owner = Generations(lambda: ref[0], clock=lambda: 1, directory=tmp_path / "state")
    owner.tick()
    snapshot, grant = view(ref[0], 1, b"source")
    approval = owner.approve(snapshot, grant, approved_sha256=snapshot.sha256, expected_policy=None)
    original = owner._storage_bytes

    def changed_ref():
        used = original()
        ref[0] = "b" * 40
        return used

    monkeypatch.setattr(owner, "_storage_bytes", changed_ref)
    with pytest.raises(ContextError, match="revision_conflict"):
        owner.publish(snapshot, grant, approved_sha256=snapshot.sha256, approval=approval)
    assert owner.status()["epoch"] == 0
    assert owner.status()["observed"] == ref[0]
    assert owner.status()["failure"] == "revision_conflict"
    owner.close()


def test_policy_change_during_ref_resolution_prevents_receipt(monkeypatch):
    policy = ["P1"]
    owner = Generations(lambda: "a" * 40, clock=lambda: 1, observe_policy=lambda: policy[0])
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"source")
    approval = owner.approve(snapshot, grant, approved_sha256=snapshot.sha256, expected_policy="P1")

    def observe():
        policy[0] = "P2"
        return "a" * 40

    monkeypatch.setattr(owner, "_observe_ref", observe)
    with pytest.raises(ContextError, match="policy_conflict"):
        owner.publish(snapshot, grant, approved_sha256=snapshot.sha256, approval=approval)
    assert owner.status()["epoch"] == 0
    assert owner.status()["active"] is None
    owner.close()


@pytest.mark.parametrize(
    "boundary",
    [
        "check",
        "pre_evaluate",
        "post_evaluate",
        "bind_reclaim",
        "bind_validate",
        "approve_first",
        "approve_final",
        "publish_first",
        "publish_receipt",
        "publish_stage",
        "publish_activate",
        "publish_cleanup",
        "reclaim",
        "monotonic",
    ],
)
@pytest.mark.parametrize("fault", ["nan", "exception"])
def test_one_shot_clock_fault_permanently_invalidates_authority(boundary, fault):
    pending = [None]
    samples = [0]

    def clock():
        samples[0] += 1
        if pending[0] is not None:
            if pending[0] == 0:
                pending[0] = None
                if fault == "exception":
                    raise RuntimeError("untrusted clock diagnostic")
                return float("nan")
            pending[0] -= 1
        return 1

    owner = Generations(lambda: "a" * 40, clock=clock)
    owner.tick()
    first, grant = view("a" * 40, 1, b"old")
    publish(owner, first, grant, approved_sha256=first.sha256)
    old = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    second, grant = view("a" * 40, 2, b"current")
    publish(owner, second, grant, approved_sha256=second.sha256)
    current = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    future, future_grant = view("a" * 40, 100, b"future")
    approval = owner.approve(
        future, future_grant, approved_sha256=future.sha256, expected_policy=None
    )
    # Publication must have no draining reader to reach its receipt validation.
    if boundary.startswith("publish"):
        old.close()
    pending[0] = 1 if boundary in ("bind_validate", "approve_final") else 0
    publication_samples = {
        "publish_receipt": 2,
        "publish_stage": 4,
        "publish_activate": 9,
        "publish_cleanup": 10,
    }
    if boundary in publication_samples:
        pending[0] = publication_samples[boundary]
    before = samples[0]
    if boundary == "reclaim":
        owner.tick()  # Cleanup intentionally absorbs the fault after invalidation.
    elif boundary == "publish_cleanup":
        # The committed generation is immediately revoked by the cleanup clock fault.
        owner.publish(future, future_grant, approved_sha256=future.sha256, approval=approval)
    else:
        with pytest.raises(ContextError):
            if boundary == "check":
                current.check()
            elif boundary == "pre_evaluate":
                current.evaluate(lambda files: pytest.fail("callback ran after invalid sample"))
            elif boundary == "post_evaluate":
                pending[0] = None

                def operation(files):
                    pending[0] = 0
                    return files

                current.evaluate(operation)
            elif boundary.startswith("bind"):
                owner.bind(CALLER, DESTINATION, "project", "a" * 40)
            elif boundary.startswith("approve"):
                owner.approve(
                    future, future_grant, approved_sha256=future.sha256, expected_policy=None
                )
            elif boundary.startswith("publish"):
                owner.publish(
                    future, future_grant, approved_sha256=future.sha256, approval=approval
                )
            else:
                pending[0] = None
                owner._monotonic = lambda: float("nan")
                owner.tick()
    assert pending[0] is None
    assert samples[0] - before <= 12  # No recursive validation/revocation resampling.
    assert owner.status()["active"] is None
    assert current._generation.revoked
    if not old._closed:
        assert old._generation.revoked
    for permit in (old, current):
        with pytest.raises(ContextError, match="denied"):
            permit.evaluate(dict)
    with pytest.raises(ContextError, match="approval_stale"):
        owner.publish(future, future_grant, approved_sha256=future.sha256, approval=approval)
    # Good subsequent time does not resurrect grants; a fresh approval is required.
    old.close()
    current.close()
    future, future_grant = view("a" * 40, 101, b"freshly approved")
    fresh = owner.approve(future, future_grant, approved_sha256=future.sha256, expected_policy=None)
    owner.publish(future, future_grant, approved_sha256=future.sha256, approval=fresh)
    owner.close()


def test_transient_invalid_clock_preserves_closed_inflight_operation_pin():
    import threading

    bad = [False]
    calls = [0]

    def clock():
        calls[0] += 1
        if bad[0]:
            bad[0] = False
            return float("nan")
        return 1

    owner = Generations(lambda: "a" * 40, clock=clock)
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"source")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    lease = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    entered, resume = threading.Event(), threading.Event()
    errors = []

    def operation(files):
        entered.set()
        assert resume.wait(3)
        return files

    def read():
        try:
            lease.evaluate(operation)
        except ContextError as error:
            errors.append(str(error))

    worker = threading.Thread(target=read)
    worker.start()
    assert entered.wait(3)
    lease.close()
    bad[0] = True
    before = calls[0]
    owner.tick()
    assert calls[0] == before + 1
    assert owner.status()["active"] is None
    assert owner.status()["retired"] == 1
    assert lease._generation.operations == 1
    assert lease._generation.snapshot is not None
    resume.set()
    worker.join(3)
    assert not worker.is_alive()
    assert errors == ["denied"]
    assert owner.status()["retired"] == 0
    assert lease._generation.snapshot is None
    owner.close()


@pytest.mark.parametrize("fault", ["invalid_clock", "expired", "policy"])
def test_cleanup_cannot_release_prepared_stale_result(fault):
    from collections import deque

    samples = deque()
    policy = ["P1"]

    def clock():
        sample = samples.popleft() if samples else 1
        if sample == "change_policy":
            policy[0] = "P2"
            return 1
        return sample

    owner = Generations(lambda: "a" * 40, clock=clock, observe_policy=lambda: policy[0])
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"source")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    permit = owner.bind(CALLER, DESTINATION, "project", "a" * 40)

    def prepare(files):
        samples.extend(
            [
                1,
                float("nan")
                if fault == "invalid_clock"
                else 1001
                if fault == "expired"
                else "change_policy",
            ]
        )
        return files

    with pytest.raises(ContextError):
        permit.evaluate(prepare)
    assert not samples
    assert permit._generation.operations == 0
    permit.close()
    owner.close()


def test_policy_change_observed_in_cleanup_prevents_release(monkeypatch):
    policy = ["P1"]
    owner = Generations(lambda: "a" * 40, clock=lambda: 1, observe_policy=lambda: policy[0])
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"source")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    permit = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    original = owner._reclaim_retired

    def cleanup():
        original()
        policy[0] = "P2"

    monkeypatch.setattr(owner, "_reclaim_retired", cleanup)
    with pytest.raises(ContextError, match="denied"):
        permit.evaluate(dict)
    assert permit._generation.operations == 0
    monkeypatch.setattr(owner, "_reclaim_retired", original)
    permit.close()
    owner.close()


@POSIX_STORAGE
def test_ref_change_during_final_policy_sample_prevents_activation(tmp_path, monkeypatch):
    ref = ["a" * 40]
    owner = Generations(lambda: ref[0], clock=lambda: 1, directory=tmp_path / "state")
    owner.tick()
    snapshot, grant = view(ref[0], 1, b"source")
    approval = owner.approve(snapshot, grant, approved_sha256=snapshot.sha256, expected_policy=None)
    original = owner._validate_publication
    boundaries = [0]

    def validate(*args, **kwargs):
        boundaries[0] += 1
        if boundaries[0] == 4:  # Last validation, after the generation rename/sync.
            calls = [0]

            def policy():
                calls[0] += 1
                if calls[0] == 2:
                    ref[0] = "b" * 40
                return None

            owner._observe_policy = policy
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, "_validate_publication", validate)
    with pytest.raises(ContextError, match="revision_conflict"):
        owner.publish(snapshot, grant, approved_sha256=snapshot.sha256, approval=approval)
    assert owner.status()["active"] is None
    assert owner.status()["observed"] == "b" * 40
    with pytest.raises(ContextError):
        owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    owner.close()


@pytest.mark.parametrize("error", [ValueError, KeyboardInterrupt])
def test_callback_exception_releases_operation_pin(error):
    owner = Generations(lambda: "a" * 40, clock=lambda: 1)
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"source")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    permit = owner.bind(CALLER, DESTINATION, "project", "a" * 40)

    def operation(files):
        permit.close()
        raise error("callback stopped")

    with pytest.raises(error):
        permit.evaluate(operation)
    assert permit._generation.operations == 0
    second, grant = view("a" * 40, 2, b"new")
    publish(owner, second, grant, approved_sha256=second.sha256)
    assert owner.status()["retired"] == 0
    owner.close()


def test_expiry_during_final_policy_observer_denies_release():
    now = [1]
    owner = Generations(lambda: "a" * 40, clock=lambda: now[0])
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"source")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    permit = owner.bind(CALLER, DESTINATION, "project", "a" * 40)

    def prepare(files):
        def slow_policy():
            now[0] = 1001
            return None

        owner._observe_policy = slow_policy
        return files

    with pytest.raises(ContextError, match="denied"):
        permit.evaluate(prepare)
    assert permit._generation.operations == 0
    permit.close()
    owner.close()


def test_expiry_during_final_ref_observer_denies_activation(monkeypatch):
    now = [1]
    owner = Generations(lambda: "a" * 40, clock=lambda: now[0])
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"source")
    approval = owner.approve(snapshot, grant, approved_sha256=snapshot.sha256, expected_policy=None)
    original = owner._validate_publication
    boundaries = [0]

    def validate(*args, **kwargs):
        boundaries[0] += 1
        if boundaries[0] == 4:
            refs = [0]

            def ref():
                refs[0] += 1
                if refs[0] == 2:
                    now[0] = 1001
                return "a" * 40

            owner._observe_ref = ref
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, "_validate_publication", validate)
    with pytest.raises(ContextError, match="denied"):
        owner.publish(snapshot, grant, approved_sha256=snapshot.sha256, approval=approval)
    assert owner.status()["active"] is None
    owner.close()


def test_wall_clock_correction_cannot_revive_expired_grant_or_approval():
    now = [1]
    owner = Generations(lambda: "a" * 40, clock=lambda: now[0])
    owner.tick()
    snapshot, grant = view("a" * 40, 1, b"source")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    permit = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    candidate, candidate_grant = view("a" * 40, 2, b"candidate")
    approval = owner.approve(
        candidate, candidate_grant, approved_sha256=candidate.sha256, expected_policy=None
    )
    now[0] = 1001
    with pytest.raises(ContextError, match="denied"):
        permit.check()
    now[0] = 999
    # Deliberately do not tick/reclaim between the expired sample and retry.
    with pytest.raises(ContextError, match="denied"):
        permit.evaluate(dict)
    with pytest.raises(ContextError, match="denied"):
        owner.publish(
            candidate, candidate_grant, approved_sha256=candidate.sha256, approval=approval
        )
    with pytest.raises(ContextError, match="denied"):
        owner.approve(
            candidate, candidate_grant, approved_sha256=candidate.sha256, expected_policy=None
        )
    assert owner._wall_clock_high_water == 1001
    permit.close()
    owner.close()
    # The high-water mark is owner-lifetime state, not a persisted time oracle.
    restarted = Generations(lambda: "a" * 40, clock=lambda: now[0])
    restarted.tick()
    with pytest.raises(ContextError, match="approval_stale"):
        restarted.publish(
            candidate, candidate_grant, approved_sha256=candidate.sha256, approval=approval
        )
    fresh = restarted.approve(
        candidate, candidate_grant, approved_sha256=candidate.sha256, expected_policy=None
    )
    restarted.publish(candidate, candidate_grant, approved_sha256=candidate.sha256, approval=fresh)
    restarted.close()


def test_clock_correction_during_build_cannot_revive_staged_approval(monkeypatch):
    import anvil_serving.context.generations as module

    now = [1]
    owner = Generations(lambda: "a" * 40, clock=lambda: now[0])
    owner.tick()
    first, grant = view("a" * 40, 1, b"old")
    publish(owner, first, grant, approved_sha256=first.sha256)
    permit = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    next_view, next_grant = view("a" * 40, 2, b"staged")
    approval = owner.approve(
        next_view, next_grant, approved_sha256=next_view.sha256, expected_policy=None
    )
    original = module.LexicalIndex

    def build(files, cancelled):
        result = original(files, cancelled)
        now[0] = 1001
        with pytest.raises(ContextError, match="denied"):
            permit.check()
        now[0] = 999
        return result

    monkeypatch.setattr(module, "LexicalIndex", build)
    with pytest.raises(ContextError, match="denied"):
        owner.publish(next_view, next_grant, approved_sha256=next_view.sha256, approval=approval)
    assert owner._active.grant.epoch == 1
    assert not owner.status()["building"]
    with pytest.raises(ContextError, match="denied"):
        permit.evaluate(dict)
    permit.close()
    owner.close()


def test_high_water_ignores_monotonic_and_invalid_samples():
    now, monotonic = [1], [1000000]
    owner = Generations(lambda: "a" * 40, clock=lambda: now[0], monotonic=lambda: monotonic[0])
    owner.tick()
    assert owner._wall_clock_high_water == 1
    snapshot, grant = view("a" * 40, 1, b"source")
    publish(owner, snapshot, grant, approved_sha256=snapshot.sha256)
    permit = owner.bind(CALLER, DESTINATION, "project", "a" * 40)
    assert permit.evaluate(dict) == {"code.py": b"source"}
    now[0] = float("inf")
    with pytest.raises(ContextError, match="invalid_clock"):
        permit.check()
    assert owner._wall_clock_high_water == 1
    now[0] = 2
    permit.close()
    fresh_view, fresh_grant = view("a" * 40, 2, b"fresh")
    publish(owner, fresh_view, fresh_grant, approved_sha256=fresh_view.sha256)
    assert owner._wall_clock_high_water == 2
    owner.close()


@POSIX_STORAGE
@pytest.mark.parametrize("boundary", [1, 2, 3, 4])
def test_request_cancellation_at_publication_fences(tmp_path, monkeypatch, boundary):
    directory = tmp_path / "state"
    revision = "a" * 40
    owner = Generations(lambda: revision, clock=lambda: 1, directory=directory)
    owner.tick()
    first, grant = view(revision, 1, b"old")
    publish(owner, first, grant, approved_sha256=first.sha256)
    second, candidate = view(revision, 2, b"new")
    approval = owner.approve(second, candidate, approved_sha256=second.sha256, expected_policy=None)
    validate = owner._validate_publication
    visits = 0

    def count(*args, **kwargs):
        nonlocal visits
        visits += 1
        validate(*args, **kwargs)

    monkeypatch.setattr(owner, "_validate_publication", count)
    with pytest.raises(ContextError, match="^cancelled$"):
        owner.publish(
            second,
            candidate,
            approved_sha256=second.sha256,
            approval=approval,
            cancelled=lambda: visits == boundary,
        )
    assert visits == boundary
    assert owner.status()["epoch"] == (1 if boundary == 1 else 2)
    assert not owner.status()["building"]
    assert not list(directory.glob("staging-*"))
    assert not (directory / "generation-2").exists()
    with owner.bind(CALLER, DESTINATION, "project", revision) as active:
        assert active.evaluate(dict) == {"code.py": b"old"}
    owner.close()


@pytest.mark.parametrize("fault", ["changed", "unavailable"])
def test_cancelled_request_cannot_mask_observed_policy_fault(fault):
    policy = ["original"]
    revision = "a" * 40
    owner = Generations(lambda: revision, clock=lambda: 1, observe_policy=lambda: policy[0])
    owner.tick()
    first, grant = view(revision, 1, b"old")
    publish(owner, first, grant, approved_sha256=first.sha256)
    second, candidate = view(revision, 2, b"new")
    approval = owner.approve(
        second, candidate, approved_sha256=second.sha256, expected_policy="original"
    )
    policy[0] = "changed" if fault == "changed" else object()
    reason = "policy_conflict" if fault == "changed" else "observation_failed"
    with pytest.raises(ContextError, match=reason):
        owner.publish(
            second,
            candidate,
            approved_sha256=second.sha256,
            approval=approval,
            cancelled=lambda: True,
        )
    assert owner.status()["active"] is None
    assert owner.status()["epoch"] == 1
    owner.close()

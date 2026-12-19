import json
import subprocess
from dataclasses import replace

import pytest

from anvil_serving.context.export import Collection, ContextError, digest, preview


@pytest.fixture
def repo(tmp_path):
    def git(*args):
        return (
            subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=tmp_path)
            .decode()
            .strip()
        )

    git("init", "-q")
    for path, data in {
        "clock.py": b"safe\n",
        "bad": b"\0",
        "oversized_blob": b"a" * 262145,
    }.items():
        (tmp_path / path).write_bytes(data)
    git("add", "-A")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "test")
    # Create the collision in the pinned Git tree even on case-insensitive disks.
    git(
        "-c",
        "core.ignorecase=false",
        "update-index",
        "--add",
        "--cacheinfo",
        "100644",
        git("rev-parse", "HEAD:clock.py"),
        "Clock.py",
    )
    git("update-index", "--add", "--cacheinfo", "120000", git("rev-parse", "HEAD:clock.py"), "link")
    git("update-index", "--add", "--cacheinfo", "160000", git("rev-parse", "HEAD"), "sub")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.test",
        "commit",
        "-qm",
        "submodule",
    )
    revision = git("rev-parse", "HEAD")
    assert {"Clock.py", "clock.py"} <= set(git("ls-tree", "--name-only", revision).splitlines())
    (tmp_path / "clock.py").write_text("not the approved content")

    def make(names=("clock.py",), epoch=1):
        return preview(
            tmp_path,
            collection="clock",
            revision=revision,
            destination="local",
            epoch=epoch,
            reviewed={n: digest(b"\0" if n == "bad" else b"safe\n") for n in names},
        )

    return make


def test_pinned(repo):
    first = repo()
    assert first.files["clock.py"] == b"safe\n"
    assert first.manifest == repo().manifest
    assert json.loads(first.manifest)["records"][0]["lines"] == 1
    with pytest.raises(TypeError):
        first.files["clock.py"] = b"other"


def test_exclusions(repo):
    for names in [
        ("link",),
        ("sub",),
        ("oversized_blob",),
        ("bad",),
        ("/clock.py",),
        ("../clock.py",),
        ("Clock.py", "clock.py"),
        ("generated/file",),
        (".hidden",),
        ("missing",),
    ]:
        with pytest.raises(ContextError) as exc:
            repo(names)
        assert names[0] not in str(exc.value)


def test_owner_lifecycle(repo, tmp_path, monkeypatch):
    owner = Collection(tmp_path / "state", "clock")
    first, second, third = [repo(epoch=i) for i in range(1, 4)]
    owner.activate(first, approved_sha256=first.sha256)
    with pytest.raises(ContextError):
        owner.activate(
            replace(second, files={"clock.py": b"changed"}), approved_sha256=second.sha256
        )
    with monkeypatch.context() as m:

        def fail(*args):
            raise OSError()

        m.setattr("os.replace", fail)
        with pytest.raises(OSError):
            owner.activate(second, approved_sha256=second.sha256)
    with owner.read() as reader:
        assert reader.epoch == 1
        owner.activate(second, approved_sha256=second.sha256)
        with owner.read() as active:
            assert active.epoch == 2 and reader.epoch == 1
        with pytest.raises(ContextError, match="retirement"):
            owner.activate(third, approved_sha256=third.sha256)
    owner.activate(third, approved_sha256=third.sha256)
    owner.deactivate()
    with pytest.raises(ContextError, match="inactive"), owner.read():
        pass
    restarted = Collection(tmp_path / "state", "clock")
    with pytest.raises(ContextError, match="approval"):
        restarted.activate(third, approved_sha256=third.sha256)

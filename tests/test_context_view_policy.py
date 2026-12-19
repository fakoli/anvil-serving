"""Bounded Git preflight for reviewed context views."""

import pytest

from anvil_serving.context import export
from tests.test_context_export import repo as repo_fixture  # noqa: F401, F811


def test_preflight_rejects_all_sizes_before_reading_any_blob(repo_fixture, monkeypatch):  # noqa: F811
    calls = []
    original = export._git

    def record(root, *args, **kwargs):
        calls.append(args)
        return original(root, *args, **kwargs)

    monkeypatch.setattr(export, "_git", record)
    with pytest.raises(export.ContextError, match="export_too_large"):
        repo_fixture(("clock.py", "oversized_blob"))
    assert any("--batch-check" in args for args in calls)
    assert not any("--batch" in args for args in calls)


def test_explicit_grant_binds_owner_and_scope_before_activation(tmp_path, monkeypatch):
    import subprocess
    import time
    from dataclasses import replace

    from anvil_serving.context.authority import Caller, Destination, Grant
    from anvil_serving.context_harness import LocalContextTool, prepare_candidate

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path).decode().strip()

    git("init", "-q")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "source.py").write_text("needle safe\n")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=x@example.test", "commit", "-qm", "fixture")
    revision = git("rev-parse", "HEAD")
    candidate = prepare_candidate(
        tmp_path,
        collection="test",
        revision=revision,
        epoch=1,
        paths=["pkg/source.py"],
        package="pkg",
    )
    assert candidate["file_count"] == 1 and candidate["byte_count"] == 12
    assert candidate == prepare_candidate(
        tmp_path,
        collection="test",
        revision=revision,
        epoch=1,
        paths=["pkg/source.py"],
        package="pkg",
    )
    caller = Caller("owner-local", "explicit-tool", True)
    destination = Destination("local", "local", "context-local", "local", "local", "local")
    grant = Grant(
        caller,
        destination,
        "test",
        revision,
        candidate["manifest"],
        1,
        frozenset({"pkg/source.py"}),
        time.time() + 60,
    )
    arguments = dict(
        root=tmp_path,
        collection="test",
        revision=revision,
        epoch=1,
        reviewed=candidate["reviewed"],
        approved_manifest=candidate["manifest"],
        package="pkg",
    )
    snapshot = export.preview(
        tmp_path,
        collection="test",
        revision=revision,
        epoch=1,
        destination="context-local",
        reviewed=candidate["reviewed"],
        scope="pkg",
    )
    owner = export.Collection(tmp_path / "state", "test")
    with pytest.raises(export.ContextError, match="denied"):
        owner.activate(snapshot, approved_sha256=snapshot.sha256)
    with pytest.raises(export.ContextError, match="denied"):
        LocalContextTool(**arguments)
    with LocalContextTool(**arguments, grant=grant) as tool:
        assert "needle safe" in tool.invoke(tool_call_id="one", question="needle")["content"]
    bad_grants = [
        replace(grant, caller=Caller("owner-local", "explicit-tool", False)),
        replace(grant, caller=Caller("owner-local", "explicit-tool", 1)),
        replace(grant, destination=replace(destination, endpoint="wrong")),
        replace(grant, manifest="0" * 64),
        replace(grant, epoch=2),
        replace(grant, labels=frozenset({"secret"})),
        replace(grant, expires=0),
        replace(grant, expires=10**400),
    ]
    monkeypatch.setattr(
        "anvil_serving.context_harness.preview",
        lambda *a, **k: pytest.fail("unauthorized source read"),
    )
    with pytest.raises(export.ContextError, match="denied"):
        LocalContextTool(**dict(arguments, reviewed=None), grant=grant)
    for bad in bad_grants:
        with pytest.raises(export.ContextError, match="denied"):
            LocalContextTool(**arguments, grant=bad)


def test_explicit_cli_approval_and_denial(tmp_path, capsys):
    import json
    import subprocess
    import time

    from anvil_serving.context_harness import main

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "pkg" / "nested").mkdir(parents=True)
    (repo / "pkg" / "nested" / "note.txt").write_text("needle content\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=x@example.test",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=repo,
        check=True,
    )
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    specfile = tmp_path / "spec"
    specfile.write_text(
        json.dumps(
            dict(
                root=str(repo),
                collection="test",
                revision=revision,
                epoch=1,
                package="pkg/nested",
                paths=["pkg/nested/note.txt"],
            )
        )
    )
    specfile.chmod(0o600)
    assert main(["--spec", str(specfile)]) == 0
    candidate = json.loads(capsys.readouterr().out)["candidate"]
    preview_spec = json.loads(specfile.read_text())
    specfile.write_text(json.dumps(dict(preview_spec, package=None)))
    assert main(["--spec", str(specfile)]) == 1
    assert json.loads(capsys.readouterr().out)["candidate"] is None
    approval = dict(
        principal="owner-local",
        client="explicit-tool",
        destination="context-local",
        collection="test",
        revision=revision,
        manifest=candidate["manifest"],
        epoch=1,
        labels=["pkg/nested/note.txt"],
        expires=time.time() + 60,
    )
    spec = dict(
        root=str(repo),
        collection="test",
        revision=revision,
        epoch=1,
        package="pkg/nested",
        reviewed=candidate["reviewed"],
        approved_manifest=candidate["manifest"],
        approval=approval,
    )
    specfile.write_text(json.dumps(spec))
    assert main(["--spec", str(specfile), "--question", "needle"]) == 0
    assert "needle content" in capsys.readouterr().out
    downgrade = {key: value for key, value in spec.items() if key not in {"approval", "package"}}
    specfile.write_text(json.dumps(downgrade))
    assert main(["--spec", str(specfile), "--question", "needle"]) == 1
    assert capsys.readouterr().out == ""
    invalid_package = dict(spec, package=None)
    specfile.write_text(json.dumps(invalid_package))
    assert main(["--spec", str(specfile), "--question", "needle"]) == 1
    assert capsys.readouterr().out == ""
    approval["client"] = "inference-only"
    specfile.write_text(json.dumps(spec))
    assert main(["--spec", str(specfile), "--question", "needle"]) == 1
    result = capsys.readouterr()
    assert result.out == "" and result.err == "Context lookup failed (denied)\n"
    spec["approval"] = None
    specfile.write_text(json.dumps(spec))
    assert main(["--spec", str(specfile), "--question", "needle"]) == 1
    assert capsys.readouterr().out == ""


def test_package_preview_rejected_has_no_approvable_manifest(tmp_path, capsys):
    import json

    from anvil_serving.context_harness import main

    spec = tmp_path / "spec"
    spec.write_text(
        json.dumps(
            dict(
                root=str(tmp_path),
                collection="test",
                revision="a" * 40,
                epoch=1,
                package="pkg/../private",
                paths=["pkg/../private/a"],
            )
        )
    )
    spec.chmod(0o600)
    assert main(["--spec", str(spec)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result == {"approved": False, "candidate": None, "exclusion_reasons": ["invalid_export"]}


def test_candidate_rejects_malformed_paths(tmp_path):
    from anvil_serving.context_harness import prepare_candidate

    for paths in (None, 3, [None]):
        with pytest.raises(export.ContextError, match="invalid_export"):
            prepare_candidate(
                tmp_path, collection="test", revision="a" * 40, epoch=1, package="pkg", paths=paths
            )


def test_failed_activation_cannot_deactivate_newer_owner_and_revocation_does_not_wait(
    tmp_path, monkeypatch
):
    import threading
    import time

    from anvil_serving.context import authority as auth

    owner = export.Collection(tmp_path, "test")
    first = export.Snapshot("test", "a" * 40, 1, "context-local", {"pkg/a": b"first"}, "pkg")
    second = export.Snapshot("test", "a" * 40, 2, "context-local", {"pkg/a": b"second"}, "pkg")
    caller = auth.Caller("owner-local", "explicit-tool", True)
    destination = auth.Destination("local", "local", "context-local", "local", "local", "local")

    def grant(snapshot):
        return auth.Grant(
            caller,
            destination,
            "test",
            snapshot.revision,
            snapshot.sha256,
            snapshot.epoch,
            frozenset(snapshot.files),
            time.time() + 60,
        )

    first_authority = auth.Authority(owner)
    second_authority = auth.Authority(owner)
    entered = threading.Event()
    release = threading.Event()
    original = auth.LexicalIndex

    def blocking_index(files, cancelled):
        if files["pkg/a"] == b"first":
            entered.set()
            assert release.wait(5)
        return original(files, cancelled)

    monkeypatch.setattr(auth, "LexicalIndex", blocking_index)
    failures = []

    def activate(authority, snapshot):
        try:
            authority.activate(snapshot, grant(snapshot), approved_sha256=snapshot.sha256)
        except Exception as exc:
            failures.append(exc)

    thread_a = threading.Thread(target=activate, args=(first_authority, first))
    thread_b = threading.Thread(target=activate, args=(second_authority, second))
    thread_a.start()
    assert entered.wait(5)
    thread_b.start()
    first_authority.replace(None)
    release.set()
    thread_a.join(5)
    thread_b.join(5)
    assert not thread_a.is_alive() and not thread_b.is_alive()
    assert len(failures) == 1 and isinstance(failures[0], export.ContextError)
    permit = second_authority.bind(caller, destination, "test")
    assert permit.evaluate(lambda files: files["pkg/a"]) == b"second"


def test_rollback_preserves_a_newer_direct_collection_activation(tmp_path, monkeypatch):
    import time
    from anvil_serving.context import authority as auth

    owner = export.Collection(tmp_path, "test")
    first = export.Snapshot("test", "a" * 40, 1, "context-local", {"pkg/a": b"first"}, "pkg")
    second = export.Snapshot("test", "a" * 40, 2, "context-local", {"pkg/a": b"second"})
    caller = auth.Caller("owner-local", "explicit-tool", True)
    destination = auth.Destination("local", "local", "context-local", "local", "local", "local")
    grant = auth.Grant(
        caller,
        destination,
        "test",
        first.revision,
        first.sha256,
        1,
        frozenset(first.files),
        time.time() + 60,
    )
    authority = auth.Authority(owner)

    def replace_after_new_owner(*args, **kwargs):
        owner.activate(second, approved_sha256=second.sha256)
        raise export.ContextError("denied")

    monkeypatch.setattr(authority, "replace", replace_after_new_owner)
    with pytest.raises(export.ContextError):
        authority.activate(first, grant, approved_sha256=first.sha256)
    with owner.read() as current:
        assert current is second


def test_nested_repository_hash_and_ambiguous_paths_are_refused(tmp_path):
    import subprocess

    def git(directory, *args):
        return (
            subprocess.check_output(["git", *args], cwd=directory, stderr=subprocess.DEVNULL)
            .decode()
            .strip()
        )

    git(tmp_path, "init", "-q")
    nested = tmp_path / "nested"
    nested.mkdir()
    git(nested, "init", "-q")
    (nested / "source.txt").write_text("nested")
    git(nested, "add", ".")
    git(
        nested,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=x@example.test",
        "commit",
        "-qm",
        "nested",
    )
    (tmp_path / "file.txt").write_text("safe")
    git(tmp_path, "add", ".")
    git(
        tmp_path,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=x@example.test",
        "commit",
        "-qm",
        "outer",
    )
    revision = git(tmp_path, "rev-parse", "HEAD")

    def check(reviewed):
        return export.preview(
            tmp_path,
            collection="test",
            revision=revision,
            epoch=1,
            destination="context-local",
            reviewed=reviewed,
        )

    with pytest.raises(export.ContextError, match="unreviewed_content"):
        check({"file.txt": "0" * 64})
    with pytest.raises(export.ContextError, match="invalid_tree_entry"):
        check({"nested/source.txt": export.digest(b"nested")})
    for names in (("file.txt", "FILE.txt"), ("ｆile.txt",), ("../file.txt",), (".hidden",)):
        with pytest.raises(export.ContextError, match="excluded_source"):
            check({name: "0" * 64 for name in names})


def test_revocation_between_owner_activation_and_index_build_cannot_restore_grant(
    tmp_path, monkeypatch
):
    import threading
    import time
    from anvil_serving.context import authority as auth

    owner = export.Collection(tmp_path, "test")
    snapshot = export.Snapshot("test", "a" * 40, 1, "context-local", {"pkg/a": b"data"}, "pkg")
    caller = auth.Caller("owner-local", "explicit-tool", True)
    destination = auth.Destination("local", "local", "context-local", "local", "local", "local")
    grant = auth.Grant(
        caller,
        destination,
        "test",
        snapshot.revision,
        snapshot.sha256,
        1,
        frozenset(snapshot.files),
        time.time() + 60,
    )
    authority = auth.Authority(owner)
    ready, resume = threading.Event(), threading.Event()
    original = owner.activate

    def delayed(*args, **kwargs):
        version = original(*args, **kwargs)
        ready.set()
        assert resume.wait(5)
        return version

    monkeypatch.setattr(owner, "activate", delayed)
    failures = []

    def activate():
        try:
            authority.activate(snapshot, grant, approved_sha256=snapshot.sha256)
        except export.ContextError as exc:
            failures.append(str(exc))

    thread = threading.Thread(target=activate)
    thread.start()
    assert ready.wait(5)
    authority.replace(None)
    resume.set()
    thread.join(5)
    assert not thread.is_alive() and failures == ["denied"]
    with pytest.raises(export.ContextError):
        authority.bind(caller, destination, "test")


def test_other_authority_adopting_snapshot_survives_failed_activation(tmp_path, monkeypatch):
    import threading
    import time
    from anvil_serving.context import authority as auth

    owner = export.Collection(tmp_path, "test")
    snapshot = export.Snapshot("test", "a" * 40, 1, "context-local", {"pkg/a": b"data"}, "pkg")
    caller = auth.Caller("owner-local", "explicit-tool", True)
    destination = auth.Destination("local", "local", "context-local", "local", "local", "local")
    grant = auth.Grant(
        caller,
        destination,
        "test",
        snapshot.revision,
        snapshot.sha256,
        1,
        frozenset(snapshot.files),
        time.time() + 60,
    )
    first, second = auth.Authority(owner), auth.Authority(owner)
    entered, release = threading.Event(), threading.Event()
    original = auth.LexicalIndex

    def delayed(files, cancelled):
        if threading.current_thread().name == "first-activation":
            entered.set()
            assert release.wait(5)
        return original(files, cancelled)

    monkeypatch.setattr(auth, "LexicalIndex", delayed)
    failures = []

    def activate():
        try:
            first.activate(snapshot, grant, approved_sha256=snapshot.sha256)
        except export.ContextError as exc:
            failures.append(str(exc))

    thread = threading.Thread(target=activate, name="first-activation")
    thread.start()
    assert entered.wait(5)
    second.replace(grant)
    first.replace(None)
    release.set()
    thread.join(5)
    assert not thread.is_alive() and failures == ["denied"]
    assert (
        second.bind(caller, destination, "test").evaluate(lambda files: files["pkg/a"]) == b"data"
    )


def test_competing_grant_is_rejected_without_queue_and_cannot_outlive_revoke(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from tests.test_context_authority import authorized

    authority, permit, _, _ = authorized(tmp_path)
    authority.replace(None)
    from anvil_serving.context.index import LexicalIndex

    index_type = LexicalIndex
    original = index_type.__init__
    entered, release = Event(), Event()

    def delayed(self, files, cancelled):
        entered.set()
        assert release.wait(3)
        original(self, files, cancelled)

    monkeypatch.setattr(index_type, "__init__", delayed)
    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(authority.replace, permit.grant)
        assert entered.wait(3)
        rival = pool.submit(authority.replace, permit.grant)
        try:
            with pytest.raises(export.ContextError, match="index_busy"):
                rival.result(timeout=2)
            authority.replace(None)
        finally:
            release.set()
        with pytest.raises(export.ContextError, match="denied"):
            pending.result(timeout=3)
    with pytest.raises(export.ContextError, match="denied"):
        authority.bind(permit.grant.caller, permit.grant.destination, permit.grant.collection)

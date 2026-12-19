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
    ]
    monkeypatch.setattr(
        "anvil_serving.context_harness.preview",
        lambda *a, **k: pytest.fail("unauthorized source read"),
    )
    for bad in bad_grants:
        with pytest.raises(export.ContextError, match="denied"):
            LocalContextTool(**arguments, grant=bad)


def test_protected_spec_reads_open_descriptor_after_path_swap(tmp_path, monkeypatch):
    import os

    from anvil_serving.context_harness import _read_spec

    target = tmp_path / "spec"
    replacement = tmp_path / "replacement"
    target.write_text('{"approved": true}')
    replacement.write_text('{"approved": false}')
    target.chmod(0o600)
    replacement.chmod(0o600)
    original = os.fstat

    def swap(fd):
        metadata = original(fd)
        replacement.replace(target)
        return metadata

    monkeypatch.setattr(os, "fstat", swap)
    assert _read_spec(target) == {"approved": True}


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

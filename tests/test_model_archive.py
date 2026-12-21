"""The provider owns acquisition. Anvil owns admission and verification."""
import hashlib
import json
import sys
from types import SimpleNamespace

import pytest

from anvil_serving import model_pull_native as native
from anvil_serving import models


def test_archive_inspect_apply_and_independent_verification(tmp_path, monkeypatch):
    rev = "a" * 40
    repo = "org/model"
    oid = hashlib.sha256(b"test").hexdigest()
    metadata = dict(id=repo, sha=rev, siblings=[
        dict(rfilename="weights", size=4, lfs=dict(sha256=oid, size=4)),
        dict(rfilename="skip", size=20, blobId="b" * 40),
    ])
    calls = []

    def provider(argv, *, env, stdout, **kwargs):
        assert "HF_TOKEN" not in env and "PRIVATE_VALUE" not in env
        assert argv[2:5] == [repo, "--revision", rev]
        assert argv[-2:] == ["--exclude", "skip"]
        calls.append(argv[1])
        if argv[1] == "inspect":
            assert "--cache-dir" not in argv
            stdout.write(json.dumps(metadata).encode())
        else:
            expected = json.dumps([["weights", 4, oid]]).encode()
            assert env["ANVIL_ARCHIVE_SELECTION_SHA256"] == hashlib.sha256(expected).hexdigest()
            snapshot = tmp_path / "hub" / "models--org--model" / "snapshots" / rev
            snapshot.mkdir(parents=True, exist_ok=True)
            (snapshot / "weights").write_bytes(content)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(native.subprocess, "run", provider)
    opts = dict(archive=True, no_token=True, headroom_bytes=0, exclude="skip",
                _open=lambda *a, **k: pytest.fail("unexpected Hub request"),
                _environ={"ANVIL_MODEL_ARCHIVE_CLIENT": sys.executable, "PRIVATE_VALUE": "private"})
    cache = str(tmp_path / "hub")
    report = native.pull(repo, rev, cache, dry_run=True, **opts)
    assert report["transport"] == "archive" and report["inventory"]["selected_bytes"] == 4
    assert calls == ["inspect"] and not list(tmp_path.iterdir())
    content = b"test"
    assert native.pull(repo, rev, cache, **opts)["status"] == "verified"
    assert calls == ["inspect", "inspect", "download"]
    (tmp_path / "hub" / "models--org--model" / "snapshots" / rev / "weights").unlink()
    content = b"oops"
    assert native.pull(repo, rev, cache, **opts)["status"] == "verification_failed"
    metadata["id"] = "other/repo"
    with pytest.raises(native.NativePullError, match="repository"):
        native.pull(repo, rev, cache, **opts)
    assert calls[-1] == "inspect"


def test_archive_requires_operator_client_and_explicit_native_mode(tmp_path):
    assert models.pull_main(["org/model", "--archive", "--dry-run"]) == 2
    with pytest.raises(native.NativePullError, match="ANVIL_MODEL_ARCHIVE_CLIENT"):
        native.pull("org/model", "a" * 40, str(tmp_path), archive=True,
                    no_token=True, dry_run=True, _environ={})

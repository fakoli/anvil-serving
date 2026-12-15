"""The local host and login, protected files and policy must all agree."""

import json
import os

import pytest

from anvil_serving.memory import owner_config as config
from anvil_serving.memory.store import StoreError


def test_ordinary_client_cannot_open_owner_files(monkeypatch):
    monkeypatch.setattr(config.os, "geteuid", lambda: 2001, raising=False)
    monkeypatch.setattr(config, "_private_file", lambda *_: pytest.fail("read before root check"))
    with pytest.raises(StoreError, match="verified serving owner"):
        config.load_owner()


@pytest.mark.parametrize("override", [
    {"owner_uid": 1002}, {"machine_sha256": "2" * 64}, {"schema": "old"},
    {"origin": "file:///untrusted"}, {"actor": "someone"}, {"owner_uid": True},
])
def test_selector_rejects_unverified_identity_before_opening_state(monkeypatch, override):
    selector = {"schema": "anvil-memory-owner/v1", "owner_uid": 1001, "machine_sha256": "1" * 64,
                "origin": "http://127.0.0.1:9010", "reader_gid": 123, "policy": {},
                "auth_file": "/protected/auth", **override}
    monkeypatch.setattr(config, "_management_identity", lambda: (1001, "1" * 64))
    monkeypatch.setattr(config, "_private_file", lambda _: json.dumps(selector).encode())
    monkeypatch.setattr(config, "_store", lambda *_: pytest.fail("opened policy"))
    with pytest.raises(StoreError, match="verified serving owner"):
        config.load_owner()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_unsafe_management_ancestry_is_refused(tmp_path):
    path = tmp_path / "owner.json"
    path.write_bytes(b"{}")
    path.chmod(0o600)
    tmp_path.chmod(0o777)
    try:
        with pytest.raises(StoreError):
            config._private_file(path)
    finally:
        tmp_path.chmod(0o700)


def test_no_raw_backend_paths_or_accidental_output(monkeypatch):
    calls = []
    def get(url, **options):
        calls.append((url, options["method"]))
        raise RuntimeError("sensitive diagnostic")
    monkeypatch.setattr(config.memory_backend, "request", get)
    monkeypatch.setattr(config, "_service_key", lambda *_: os.urandom(16).hex().encode("ascii"))
    for path in ("/banks/private/documents", "/banks/../config", "/banks/b/config?override=1",
                 "/banks/b/stats?refresh=true", "https://example.test"):
        with pytest.raises(StoreError) as exc:
            config._metadata("http://127.0.0.1:9010", None, path, 1001)
        assert "sensitive" not in str(exc.value)
    assert calls == [("http://127.0.0.1:9010/v1/default/banks/b/stats?refresh=true", "GET")]


@pytest.mark.skipif(config.sys.platform != "linux", reason="Linux sudo provenance")
@pytest.mark.parametrize("elevation", [None, "1002", "1001"])
def test_matching_login_uid_alone_is_not_trusted(monkeypatch, elevation):
    monkeypatch.setattr(config.os, "getppid", os.getpid)
    if elevation is None:
        monkeypatch.delenv("SUDO_UID", raising=False)
    else:
        monkeypatch.setenv("SUDO_UID", elevation)
    with pytest.raises((StoreError, OSError)):
        config._verified_invoker(1001)

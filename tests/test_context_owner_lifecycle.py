"""Transport checks use socketpairs only; no managed or live services."""

import os
import socket
import struct
import time

import pytest

from anvil_serving.context.export import ContextError
from anvil_serving.context.transport import (
    REQUEST_LIMIT,
    peer_credentials,
    receive_frame,
    require_peer,
    send_frame,
)


POSIX_STORAGE = pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "O_NOFOLLOW"), reason="private storage requires POSIX"
)


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux peer credentials required")
def test_peer_credentials_preserve_unsigned_identity():
    class Peer:
        def getsockopt(self, level, option, size):
            return struct.pack("iII", 123, 2**31, 2**32 - 2)

    assert peer_credentials(Peer()) == (123, 2**31, 2**32 - 2)
    assert require_peer(Peer(), uid=2**31, pid=123) == 123


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux peer credentials required")
def test_peer_identity_and_single_frame():
    left, right = socket.socketpair()
    with left, right:
        assert peer_credentials(left)[:2] == (os.getpid(), os.getuid())
        require_peer(left, uid=os.getuid(), pid=os.getpid())
        with pytest.raises(ContextError, match="denied"):
            require_peer(left, uid=os.getuid() + 1)
        deadline = time.monotonic() + 1
        send_frame(left, {"version": 1}, REQUEST_LIMIT, deadline)
        assert receive_frame(right, REQUEST_LIMIT, deadline) == {"version": 1}


@pytest.mark.parametrize("body", [b'{"x":1,"x":2}', b"{}{}"])
def test_reject_duplicate_keys_and_frames(body):
    left, right = socket.socketpair()
    with left, right:
        left.sendall(struct.pack("!I", len(body)) + body)
        left.shutdown(socket.SHUT_WR)
        with pytest.raises(ContextError, match="invalid_frame"):
            receive_frame(right, REQUEST_LIMIT, time.monotonic() + 1)


def test_oversized_and_timeout():
    left, right = socket.socketpair()
    with left, right:
        left.sendall(struct.pack("!I", REQUEST_LIMIT + 1))
        with pytest.raises(ContextError, match="invalid_frame"):
            receive_frame(right, REQUEST_LIMIT, time.monotonic() + 1)
    left, right = socket.socketpair()
    with left, right:
        with pytest.raises(ContextError, match="timeout"):
            receive_frame(right, REQUEST_LIMIT, time.monotonic() + 0.01)


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux peer credentials required")
def test_client_exchange_on_real_unix_socket(tmp_path):
    import threading
    from anvil_serving.context.transport import RESPONSE_LIMIT, exchange, receive_request

    path = tmp_path / "owner.sock"
    errors = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        os.chmod(path, 0o600)
        listener.listen(1)

        def server():
            try:
                connection, _ = listener.accept()
                with connection:
                    deadline = time.monotonic() + 0.25
                    request = receive_request(
                        connection, peer_uid=os.getuid(), peer_pid=os.getpid(), deadline=deadline
                    )
                    send_frame(
                        connection,
                        {
                            "version": 1,
                            "nonce": request["nonce"],
                            "payload": {"echo": request["payload"]["query"]},
                        },
                        RESPONSE_LIMIT,
                        deadline,
                    )
            except Exception as error:
                errors.append(error)

        worker = threading.Thread(target=server)
        worker.start()
        assert exchange(
            path, {"query": "synthetic"}, owner_uid=os.getuid(), owner_pid=os.getpid()
        ) == {"echo": "synthetic"}
        worker.join(timeout=1)
        assert not worker.is_alive()
        assert not errors


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux peer credentials required")
def test_client_rejects_wrong_nonce(tmp_path):
    import threading
    from anvil_serving.context.transport import RESPONSE_LIMIT, exchange

    path = tmp_path / "owner.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        os.chmod(path, 0o600)
        listener.listen(1)

        def server():
            connection, _ = listener.accept()
            with connection:
                deadline = time.monotonic() + 1
                receive_frame(connection, REQUEST_LIMIT, deadline)
                send_frame(
                    connection,
                    {"version": 1, "nonce": "0" * 32, "payload": {}},
                    RESPONSE_LIMIT,
                    deadline,
                )

        worker = threading.Thread(target=server)
        worker.start()
        with pytest.raises(ContextError, match="invalid_frame"):
            exchange(path, {}, owner_uid=os.getuid(), owner_pid=os.getpid())
        worker.join(timeout=1)
        assert not worker.is_alive()


def test_disconnect_before_complete_frame():
    left, right = socket.socketpair()
    with left, right:
        left.sendall(struct.pack("!I", 10) + b"{}")
        left.close()
        with pytest.raises(ContextError, match="disconnected"):
            receive_frame(right, REQUEST_LIMIT, time.monotonic() + 1)


@POSIX_STORAGE
def test_owner_uses_generation_grant_and_revocation(tmp_path, monkeypatch):
    from anvil_serving.context.authority import Caller, Destination, Grant
    from anvil_serving.context.export import Snapshot
    from anvil_serving.context.generations import Generations
    from anvil_serving.context.owner import ContextOwner

    revision = "a" * 40
    caller = Caller("owner", "client", True)
    destination = Destination("alias", "route", "context-local", "model", "template", "tokenizer")
    snapshot = Snapshot(
        "project", revision, 1, "context-local", {"code.py": b"def example():\n    pass\n"}
    )
    grant = Grant(
        caller,
        destination,
        "project",
        revision,
        snapshot.sha256,
        1,
        frozenset(snapshot.files),
        1000,
    )
    generations = Generations(lambda: revision, clock=lambda: 1, directory=tmp_path / "state")
    generations.tick()
    approval = generations.approve(
        snapshot, grant, approved_sha256=snapshot.sha256, expected_policy=None
    )
    generations.publish(snapshot, grant, approved_sha256=snapshot.sha256, approval=approval)
    owner = ContextOwner(generations, grant)
    from anvil_serving.context.transport import RESPONSE_LIMIT

    left, right = socket.socketpair()
    with left, right:
        deadline = time.monotonic() + 1
        owner.serve_lookup(left, {"nonce": "a" * 32, "payload": {"query": "example"}}, deadline)
        assert receive_frame(right, RESPONSE_LIMIT, deadline)["payload"]["records"]
    from anvil_serving.context import owner as owner_module

    original_search = owner_module.search

    def slow_search(*args, **kwargs):
        result = original_search(*args, **kwargs)
        time.sleep(0.02)
        return result

    monkeypatch.setattr(owner_module, "search", slow_search)
    left, right = socket.socketpair()
    with left, right:
        with pytest.raises(ContextError, match="cancelled"):
            owner.serve_lookup(
                left, {"nonce": "a" * 32, "payload": {"query": "example"}}, time.monotonic() + 0.01
            )
        right.settimeout(0.01)
        with pytest.raises(TimeoutError):
            right.recv(1)
    monkeypatch.setattr(owner_module, "search", original_search)
    left, right = socket.socketpair()
    with left, right:
        with pytest.raises(ContextError, match="cancelled"):
            owner.serve_lookup(
                left,
                {"nonce": "a" * 32, "payload": {"query": "example"}},
                time.monotonic() + 1,
                cancelled=lambda: True,
            )
        with pytest.raises(ContextError, match="invalid_query"):
            owner.serve_lookup(
                left,
                {"nonce": "a" * 32, "payload": {"query": "example", "caller": "other"}},
                time.monotonic() + 1,
            )
        generations.revoke()
        with pytest.raises(ContextError, match="denied"):
            owner.serve_lookup(
                left, {"nonce": "a" * 32, "payload": {"query": "example"}}, time.monotonic() + 1
            )
    generations.close()


@POSIX_STORAGE
def test_protected_config_rejects_unsafe_modes_and_symlink(tmp_path):
    from anvil_serving.context.owner import read_protected_config

    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    config = private / "config.json"
    config.write_text('{"version":1}')
    config.chmod(0o600)
    assert read_protected_config(config)[0] == {"version": 1}
    config.chmod(0o644)
    with pytest.raises(ContextError, match="unsafe_config"):
        read_protected_config(config)
    config.chmod(0o600)
    link = private / "link"
    link.symlink_to(config)
    with pytest.raises(ContextError, match="unsafe_config"):
        read_protected_config(link)
    config.write_text('{"version":1,"version":2}')
    with pytest.raises(ContextError, match="unsafe_config"):
        read_protected_config(config)


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX peer identity required")
def test_configured_view_requires_exact_review(tmp_path):
    import hashlib
    import subprocess
    from anvil_serving.context.export import preview
    from anvil_serving.context.owner import configured_view

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Synthetic"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "synthetic@example.test"], check=True
    )
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "code.py").write_text("def example():\n    pass\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "pkg/code.py"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "fixture"], check=True)
    revision = subprocess.check_output(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True
    ).strip()
    reviewed = {
        "pkg/code.py": hashlib.sha256((tmp_path / "pkg" / "code.py").read_bytes()).hexdigest()
    }
    snapshot = preview(
        tmp_path,
        collection="project",
        revision=revision,
        epoch=1,
        destination="context-local",
        reviewed=reviewed,
        scope="pkg",
    )
    config = {
        "version": 1,
        "package": "pkg",
        "root": str(tmp_path),
        "ref": "HEAD",
        "collection": "project",
        "revision": revision,
        "epoch": 1,
        "destination": {
            "alias": "alias",
            "route_revision": "route",
            "endpoint": "context-local",
            "model_revision": "model",
            "template": "template",
            "tokenizer": "tokenizer",
        },
        "caller": {"principal": "owner", "client": "client"},
        "reviewed": reviewed,
        "manifest": snapshot.sha256,
        "expires": time.time() + 60,
        "peer_uid": os.getuid(),
        "peer_pid": os.getpid(),
    }
    from anvil_serving.context_harness import prepare_candidate

    candidate = prepare_candidate(
        str(tmp_path),
        collection="project",
        revision=revision,
        epoch=1,
        paths=["pkg/code.py"],
        package="pkg",
    )
    assert candidate["manifest"] == snapshot.sha256
    assert configured_view(config)[0].sha256 == candidate["manifest"]
    unscoped = prepare_candidate(
        tmp_path, collection="project", revision=revision, epoch=1, paths=["pkg/code.py"]
    )
    with pytest.raises(ContextError, match="invalid_config"):
        configured_view({**config, "package": None, "manifest": unscoped["manifest"]})
    for invalid_ref in (123, "main", "refs/invalid space"):
        with pytest.raises(ContextError, match="invalid_config"):
            configured_view({**config, "ref": invalid_ref})
    with pytest.raises(ContextError, match="invalid_config"):
        configured_view({**config, "root": 42})
    for uid in (0, 2**31, 2**32 - 2):
        assert configured_view({**config, "peer_uid": uid})[0].sha256 == snapshot.sha256
    for invalid_uid in (-1, False, True, 2**32 - 1, 2**32, 2**40):
        with pytest.raises(ContextError, match="invalid_config"):
            configured_view({**config, "peer_uid": invalid_uid})
    for invalid in (0, 2**40):
        with pytest.raises(ContextError, match="invalid_config"):
            configured_view({**config, "peer_pid": invalid})
    with pytest.raises(ContextError, match="invalid_config"):
        configured_view({**config, "caller": {"principal": 42, "client": "client"}})
    config["manifest"] = "0" * 64
    with pytest.raises(ContextError, match="approval_mismatch"):
        configured_view(config)


@POSIX_STORAGE
def test_launch_abort_escalates_only_after_grace_period(tmp_path, monkeypatch):
    import subprocess
    from unittest.mock import Mock

    from anvil_serving.context.owner import launch_worker

    config = tmp_path / "config.json"
    config.write_text("{}")
    config.chmod(0o600)
    process = Mock()
    process.poll.return_value = None
    process.wait.side_effect = [subprocess.TimeoutExpired("worker", 5), 0]
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: process)
    with pytest.raises(ContextError, match="startup_failed"):
        launch_worker(config, tmp_path)
    assert [call[0] for call in process.method_calls] == ["wait", "kill", "wait"]
    assert all(call.kwargs.get("timeout", 0) > 0 for call in process.wait.call_args_list)


@pytest.mark.skipif(
    not hasattr(socket, "SO_PEERCRED")
    or not hasattr(os, "pidfd_open")
    or not os.path.isdir("/proc/self/fd"),
    reason="Linux pidfd and proc required",
)
def test_real_worker_restart_denies_replay(tmp_path, monkeypatch):
    import hashlib
    import json
    import subprocess
    from anvil_serving.context.export import preview
    from anvil_serving.context.owner import control, launch_worker
    from anvil_serving.context.transport import exchange

    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Synthetic"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "synthetic@example.test"], check=True
    )
    (root / "code.py").write_text("def example():\n    pass\n")
    subprocess.run(["git", "-C", str(root), "add", "code.py"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "fixture"], check=True)
    revision = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    reviewed = {"code.py": hashlib.sha256((root / "code.py").read_bytes()).hexdigest()}
    snapshot = preview(
        root,
        collection="project",
        revision=revision,
        epoch=1,
        destination="context-local",
        reviewed=reviewed,
    )
    config = {
        "version": 1,
        "root": str(root),
        "ref": "HEAD",
        "collection": "project",
        "revision": revision,
        "epoch": 1,
        "destination": {
            "alias": "alias",
            "route_revision": "route",
            "endpoint": "context-local",
            "model_revision": "model",
            "template": "template",
            "tokenizer": "tokenizer",
        },
        "caller": {"principal": "owner", "client": "client"},
        "reviewed": reviewed,
        "manifest": snapshot.sha256,
        "expires": time.time() + 60,
        "peer_uid": os.getuid(),
        "peer_pid": os.getpid(),
    }
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    config_path = private / "config.json"
    config_path.write_text(json.dumps(config))
    config_path.chmod(0o600)
    state = private / "state"
    state.mkdir(mode=0o700)

    # Exercise launcher cleanup after the worker has bound both sockets.
    def failed_acknowledgement(connection, data):
        assert data == b"A" and (state / "custody.json").exists()
        raise BrokenPipeError()

    with monkeypatch.context() as patch:
        patch.setattr(socket.socket, "sendall", failed_acknowledgement)
        with pytest.raises(ContextError, match="startup_failed"):
            launch_worker(config_path, state)
    assert not (state / "control.sock").exists()
    assert not (state / "data.sock").exists()
    assert not (state / "custody.json").exists()

    pid = None
    try:
        import sys
        from pathlib import Path

        source_root = Path(__file__).resolve().parents[1]
        environment = {"PATH": os.defpath, "PYTHONPATH": str(source_root), "LANG": "C.UTF-8"}
        parent_socket, child_socket = socket.socketpair()
        aborted = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "anvil_serving.context.owner",
                "--worker",
                str(config_path),
                str(state),
                str(child_socket.fileno()),
            ],
            cwd=source_root,
            env=environment,
            pass_fds=(child_socket.fileno(),),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        child_socket.close()
        parent_socket.settimeout(5)
        assert parent_socket.recv(1) == b"R"
        parent_socket.close()
        assert aborted.wait(timeout=5) != 0
        assert not (state / "control.sock").exists()
        assert not (state / "data.sock").exists()
        assert not (state / "custody.json").exists()
        foreign = state / "control.sock"
        foreign.write_text("unowned")
        with pytest.raises(ContextError, match="startup_failed"):
            launch_worker(config_path, state)
        assert foreign.read_text() == "unowned"
        foreign.unlink()
        command = [
            sys.executable,
            "-c",
            "from anvil_serving.cli import main; import sys; sys.exit(main(sys.argv[1:]))",
            "router",
            "context-owner",
            "start",
            "--config",
            str(config_path),
            "--directory",
            str(state),
        ]
        preview_command = command.copy()
        preview_command[5] = "preview"
        preview_result = subprocess.run(
            preview_command, env=environment, capture_output=True, text=True, check=True
        )
        preview_output = json.loads(preview_result.stdout)
        assert preview_output["manifest"] == snapshot.sha256
        assert preview_output["destination"]["endpoint"] == "context-local"
        assert preview_output["labels"] == ["code.py"]
        preview_start = subprocess.run(
            command, env=environment, capture_output=True, text=True, check=True
        )
        assert json.loads(preview_start.stdout)["applied"] is False
        launched = subprocess.run(
            command + ["--confirm"], env=environment, capture_output=True, text=True, check=True
        )
        pid = json.loads(launched.stdout)["pid"]
        assert control(state, "inspect", config_path)["active"] is None
        assert control(state, "refresh", config_path)["active"] == revision
        stalled = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            stalled.connect(str(state / "control.sock"))
            from anvil_serving.context.transport import _read

            _read(stalled, 32, time.monotonic() + 1)
            inspected = control(state, "inspect", config_path)
            assert inspected["active"] == revision
            assert inspected["last_verification"] is not None
            assert inspected["generation_age"] >= 0
            assert exchange(
                state / "data.sock", {"query": "example"}, owner_uid=os.getuid(), owner_pid=pid
            )["records"]
        finally:
            stalled.close()
        from anvil_serving.context.transport import _read

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as first:
            first.connect(str(state / "control.sock"))
            old_challenge = _read(first, 32, time.monotonic() + 1).decode()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as second:
            second.connect(str(state / "control.sock"))
            deadline = time.monotonic() + 1
            new_challenge = _read(second, 32, deadline).decode()
            assert new_challenge != old_challenge
            send_frame(
                second,
                {"version": 1, "nonce": old_challenge, "payload": {}},
                REQUEST_LIMIT,
                deadline,
            )
            with pytest.raises(ContextError):
                receive_frame(second, REQUEST_LIMIT, deadline)
        assert control(state, "inspect", config_path)["active"] == revision
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as malformed:
            malformed.connect(str(state / "control.sock"))
            deadline = time.monotonic() + 1
            challenge = _read(malformed, 32, deadline).decode()
            identity = hashlib.sha256(os.fsencode(os.path.abspath(config_path))).hexdigest()
            send_frame(
                malformed,
                {
                    "version": 1,
                    "nonce": challenge,
                    "payload": {
                        "action": [],
                        "config_path_sha256": identity,
                        "config_sha256": None,
                    },
                },
                REQUEST_LIMIT,
                deadline,
            )
            from anvil_serving.context.transport import RESPONSE_LIMIT

            assert (
                receive_frame(malformed, RESPONSE_LIMIT, deadline)["payload"]["error"] == "denied"
            )
        assert control(state, "inspect", config_path)["active"] == revision
        with pytest.raises(ContextError, match="stale_epoch"):
            control(state, "refresh", config_path)
        assert exchange(
            state / "data.sock", {"query": "example"}, owner_uid=os.getuid(), owner_pid=pid
        )["records"]
        descriptors = f"/proc/{pid}/fd"
        baseline_descriptors = len(os.listdir(descriptors))
        assert os.readlink(f"{descriptors}/1") == "/dev/null"
        assert os.readlink(f"{descriptors}/2") == "/dev/null"
        for _ in range(10):
            assert exchange(
                state / "data.sock", {"query": "example"}, owner_uid=os.getuid(), owner_pid=pid
            )["records"]
        for _ in range(100):
            if len(os.listdir(descriptors)) <= baseline_descriptors:
                break
            time.sleep(0.01)
        assert len(os.listdir(descriptors)) <= baseline_descriptors
        other_config = private / "other.json"
        other_config.write_text(config_path.read_text())
        other_config.chmod(0o600)
        with pytest.raises(ContextError):
            control(state, "revoke", other_config)
        assert control(state, "inspect", config_path)["active"] == revision
        occupied = [socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) for _ in range(2)]
        try:
            for connection in occupied:
                connection.connect(str(state / "data.sock"))
            time.sleep(0.03)
            assert exchange(
                state / "data.sock", {"query": "example"}, owner_uid=os.getuid(), owner_pid=pid
            ) == {"error": "busy"}
        finally:
            for connection in occupied:
                connection.close()
        time.sleep(0.03)
        assert exchange(
            state / "data.sock", {"query": "example"}, owner_uid=os.getuid(), owner_pid=pid
        )["records"]
        child_code = "from anvil_serving.context.transport import exchange; import sys; exchange(sys.argv[1], {'query':'example'}, owner_uid=int(sys.argv[2]), owner_pid=int(sys.argv[3]))"
        wrong_peer = subprocess.run(
            [
                sys.executable,
                "-c",
                child_code,
                str(state / "data.sock"),
                str(os.getuid()),
                str(pid),
            ],
            env=environment,
            capture_output=True,
            text=True,
        )
        assert wrong_peer.returncode != 0
        assert "def example" not in wrong_peer.stdout + wrong_peer.stderr
        from anvil_serving.context.transport import RESPONSE_LIMIT

        for attempt in range(2):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.connect(str(state / "data.sock"))
                deadline = time.monotonic() + 0.25
                send_frame(
                    connection,
                    {"version": 1, "nonce": "c" * 32, "payload": {"query": "example"}},
                    REQUEST_LIMIT,
                    deadline,
                )
                if attempt == 0:
                    assert receive_frame(connection, RESPONSE_LIMIT, deadline)["payload"]["records"]
                else:
                    with pytest.raises(ContextError):
                        receive_frame(connection, RESPONSE_LIMIT, deadline)
        changed = dict(config)
        changed["destination"] = {**config["destination"], "route_revision": "changed"}
        config_path.write_text(json.dumps(changed))
        config_path.write_text(json.dumps(config))
        for _ in range(60):
            if control(state, "inspect", config_path)["active"] is None:
                break
            time.sleep(0.05)
        assert control(state, "inspect", config_path)["active"] is None
        with pytest.raises(ContextError):
            exchange(
                state / "data.sock", {"query": "example"}, owner_uid=os.getuid(), owner_pid=pid
            )
        assert control(state, "revoke", config_path)["active"] is None
        with pytest.raises(ContextError, match="stale_epoch"):
            control(state, "refresh", config_path)
        stalled_shutdown = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            stalled_shutdown.connect(str(state / "control.sock"))
            _read(stalled_shutdown, 32, time.monotonic() + 1)
            started = time.monotonic()
            control(state, "suspend", config_path)
            assert time.monotonic() - started < 3
        finally:
            stalled_shutdown.close()
        cleanup_command = command.copy()
        cleanup_command[5] = "cleanup"
        stopped = subprocess.run(
            cleanup_command + ["--confirm"],
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(stopped.stdout)["epoch_receipt_retained"] is True
        for _ in range(100):
            if not (state / "custody.json").exists():
                break
            time.sleep(0.01)
        pid = launch_worker(config_path, state)["pid"]
        assert control(state, "inspect", config_path)["active"] is None
        with pytest.raises(ContextError, match="stale_epoch"):
            control(state, "refresh", config_path)
        assert control(state, "inspect", config_path)["active"] is None
        import select
        import signal

        descriptor = os.pidfd_open(pid, 0)
        try:
            os.kill(pid, signal.SIGKILL)
            poller = select.poll()
            poller.register(descriptor, select.POLLIN)
            assert poller.poll(5000)
        finally:
            os.close(descriptor)
        assert (state / "custody.json").exists()
        pid = launch_worker(config_path, state)["pid"]
        assert control(state, "inspect", config_path)["active"] is None
        with pytest.raises(ContextError, match="stale_epoch"):
            control(state, "refresh", config_path)
        peer = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=environment,
        )
        try:
            config["epoch"] = 2
            config["peer_pid"] = peer.pid
            config["expires"] = time.time() + 60
            config["manifest"] = preview(
                root,
                collection="project",
                revision=revision,
                epoch=2,
                destination="context-local",
                reviewed=reviewed,
            ).sha256
            config_path.write_text(json.dumps(config))
            assert control(state, "refresh", config_path)["active"] == revision
            descriptors_before = len(os.listdir(f"/proc/{pid}/fd"))
            peer.stdin.close()
            peer.wait(timeout=5)
            for _ in range(60):
                if control(state, "inspect", config_path)["active"] is None:
                    break
                time.sleep(0.05)
            assert control(state, "inspect", config_path)["active"] is None
            assert len(os.listdir(f"/proc/{pid}/fd")) < descriptors_before
        finally:
            if peer.poll() is None:
                peer.terminate()
                peer.wait(timeout=5)
        config["epoch"] = 3
        config["peer_pid"] = os.getpid()
        config["expires"] = time.time() + 3
        config["manifest"] = preview(
            root,
            collection="project",
            revision=revision,
            epoch=3,
            destination="context-local",
            reviewed=reviewed,
        ).sha256
        config_path.write_text(json.dumps(config))
        assert control(state, "refresh", config_path)["active"] == revision
        for _ in range(120):
            if control(state, "inspect", config_path)["active"] is None:
                break
            time.sleep(0.05)
        inactive = control(state, "inspect", config_path)
        assert inactive["active"] is None
        assert inactive["generation_age"] is None
        assert inactive["last_verification"] is not None
        config["peer_pid"] = 2**40
        config_path.write_text(json.dumps(config))
        with pytest.raises(ContextError, match="invalid_config"):
            control(state, "refresh", config_path)
        assert control(state, "inspect", config_path)["active"] is None
        config["peer_pid"] = os.getpid()
        config_path.write_text(json.dumps(config))
        for name in ("staging-abcdefgh", "generation-999"):
            leftover = state / "generations" / name
            leftover.mkdir()
            with pytest.raises(ContextError, match="cleanup_pending"):
                control(state, "cleanup", config_path)
            assert leftover.is_dir()
            for _ in range(100):
                if not os.path.exists(f"/proc/{pid}"):
                    break
                time.sleep(0.01)
            assert not os.path.exists(f"/proc/{pid}")
            leftover.rmdir()
            pid = launch_worker(config_path, state)["pid"]
        (state / "generations" / "receipt.json").unlink()
        with pytest.raises(ContextError, match="cleanup_pending"):
            control(state, "cleanup", config_path)
        assert not (state / "custody.json").exists()
    finally:
        if (state / "custody.json").exists():
            control(state, "cleanup", config_path)


def test_reject_second_framed_message():
    left, right = socket.socketpair()
    with left, right:
        frame = struct.pack("!I", 2) + b"{}"
        left.sendall(frame + frame)
        left.shutdown(socket.SHUT_WR)
        with pytest.raises(ContextError, match="invalid_frame"):
            receive_frame(right, REQUEST_LIMIT, time.monotonic() + 1)


def test_response_size_bound():
    from anvil_serving.context.transport import RESPONSE_LIMIT

    left, right = socket.socketpair()
    with left, right:
        with pytest.raises(ContextError, match="invalid_frame"):
            send_frame(left, {"data": "x" * RESPONSE_LIMIT}, RESPONSE_LIMIT, time.monotonic() + 1)


def test_generation_binding_denies_old_owner_before_search(monkeypatch):
    from contextlib import contextmanager
    from anvil_serving.context import owner as module

    class Permit:
        grant = object()

    class Generations:
        @contextmanager
        def bind(self, *args):
            yield Permit()

    from types import SimpleNamespace

    old_grant = SimpleNamespace(
        caller="caller", destination="destination", collection="collection", revision="revision"
    )
    old_owner = module.ContextOwner(Generations(), old_grant)
    called = []
    monkeypatch.setattr(module, "search", lambda *a, **k: called.append(True))
    left, right = socket.socketpair()
    with left, right, pytest.raises(ContextError, match="denied"):
        old_owner.serve_lookup(
            left, {"nonce": "a" * 32, "payload": {"query": "x"}}, time.monotonic() + 1
        )
    assert not called


def test_envelope_budget_trims_verified_tail(monkeypatch):
    import json
    import threading
    from contextlib import contextmanager
    from anvil_serving.context import owner as module
    from anvil_serving.context.transport import RESPONSE_LIMIT

    from types import SimpleNamespace

    grant = SimpleNamespace(
        caller="caller", destination="destination", collection="collection", revision="revision"
    )

    class Permit:
        def __init__(self):
            self.grant = grant

        def check(self):
            pass

    class Generations:
        _lock = threading.RLock()

        @contextmanager
        def bind(self, *args):
            yield Permit()

    class Result:
        def wire(self):
            return json.dumps({"nonce": "0" * 32, "records": ["x" * 32700]}).encode()

    monkeypatch.setattr(module, "search", lambda *a, **k: Result())
    owner = module.ContextOwner(Generations(), grant)
    left, right = socket.socketpair()
    with left, right:
        deadline = time.monotonic() + 1
        owner.serve_lookup(left, {"nonce": "a" * 32, "payload": {"query": "x"}}, deadline)
        assert receive_frame(right, RESPONSE_LIMIT, deadline)["payload"]["records"] == []


def test_frame_parse_after_deadline_is_rejected(monkeypatch):
    from anvil_serving.context import transport

    original = transport.json.loads

    def slow_parse(*args, **kwargs):
        result = original(*args, **kwargs)
        time.sleep(0.02)
        return result

    monkeypatch.setattr(transport.json, "loads", slow_parse)
    left, right = socket.socketpair()
    with left, right:
        deadline = time.monotonic() + 0.01
        send_frame(left, {"value": 1}, REQUEST_LIMIT, deadline)
        with pytest.raises(ContextError, match="timeout"):
            receive_frame(right, REQUEST_LIMIT, deadline)


def test_data_nonce_capacity_is_bounded():
    from anvil_serving.context.owner import DataNonces

    nonces = DataNonces(limit=1)
    nonces.claim("first")
    with pytest.raises(ContextError, match="denied"):
        nonces.claim("first")
    with pytest.raises(ContextError, match="denied"):
        nonces.claim("second")


@pytest.mark.parametrize("action", ["inspect", "start", "cleanup"])
def test_missing_owner_identity_returns_typed_error(tmp_path, monkeypatch, capsys, action):
    from anvil_serving.context.owner import dispatch

    monkeypatch.delattr(os, "getuid", raising=False)
    args = [action, "--directory", str(tmp_path), "--config", str(tmp_path / "config"), "--confirm"]
    assert dispatch(args) == 1
    assert capsys.readouterr().out.strip() == '{"error": "unsafe_storage"}'


@POSIX_STORAGE
def test_stopped_cleanup_rejects_unreclaimed_artifacts(tmp_path):
    from anvil_serving.context.owner import cleanup_stopped

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    lock = state / "service.lock"
    lock.touch(mode=0o600)
    generations = state / "generations"
    generations.mkdir(mode=0o700)
    receipt = generations / "receipt.json"
    receipt.write_text('{"epoch":0,"manifest":null}')
    receipt.chmod(0o600)
    assert cleanup_stopped(state)["epoch_receipt_retained"]
    (generations / "staging-abcdefgh").mkdir()
    with pytest.raises(ContextError, match="cleanup_pending"):
        cleanup_stopped(state)


def test_handoff_checks_authority_after_serialization(monkeypatch):
    import threading
    from contextlib import contextmanager
    from types import SimpleNamespace
    from anvil_serving.context import owner as module

    grant = SimpleNamespace(caller="c", destination="d", collection="v", revision="r")
    state = {"valid": True}

    class Permit:
        def __init__(self):
            self.grant = grant

        def check(self):
            if not state["valid"]:
                raise ContextError("denied")

    class Generations:
        _lock = threading.RLock()

        @contextmanager
        def bind(self, *args):
            yield Permit()

    class Result:
        def wire(self):
            state["valid"] = False
            return b'{"records":["source"]}'

    monkeypatch.setattr(module, "search", lambda *args, **kwargs: Result())
    left, right = socket.socketpair()
    with left, right:
        with pytest.raises(ContextError, match="denied"):
            module.ContextOwner(Generations(), grant).serve_lookup(
                left, {"nonce": "a" * 32, "payload": {"query": "x"}}, time.monotonic() + 1
            )
        right.settimeout(0.01)
        with pytest.raises(TimeoutError):
            right.recv(1)


@pytest.mark.skipif(
    not hasattr(os, "fork") or not hasattr(os, "pidfd_open") or not hasattr(socket, "SO_PEERCRED"),
    reason="Linux process and peer APIs required",
)
def test_disconnect_and_revoke_during_paused_refresh(tmp_path, monkeypatch):
    import hashlib
    import json
    import select
    import subprocess
    import threading
    from anvil_serving.context import owner
    from anvil_serving.context.export import preview

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Synthetic"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "synthetic@example.test"], check=True
    )
    (repo / "pkg").mkdir()
    (repo / "pkg" / "code.py").write_text("def example():\n    pass\n")
    subprocess.run(["git", "-C", str(repo), "add", "pkg/code.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "fixture"], check=True)
    revision = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    reviewed = {"pkg/code.py": hashlib.sha256((repo / "pkg" / "code.py").read_bytes()).hexdigest()}
    snapshot = preview(
        repo,
        collection="project",
        revision=revision,
        epoch=1,
        destination="context-local",
        reviewed=reviewed,
        scope="pkg",
    )
    config = {
        "version": 1,
        "package": "pkg",
        "root": str(repo),
        "ref": "HEAD",
        "collection": "project",
        "revision": revision,
        "epoch": 1,
        "destination": {
            "alias": "alias",
            "route_revision": "route",
            "endpoint": "context-local",
            "model_revision": "model",
            "template": "template",
            "tokenizer": "tokenizer",
        },
        "caller": {"principal": "owner", "client": "client"},
        "reviewed": reviewed,
        "manifest": snapshot.sha256,
        "expires": time.time() + 60,
        "peer_uid": os.getuid(),
        "peer_pid": os.getpid(),
    }
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    state = private / "state"
    state.mkdir(mode=0o700)
    path = private / "config.json"
    path.write_text(json.dumps(config))
    path.chmod(0o600)
    parent_socket, child_socket = socket.socketpair()
    ready_read, ready_write = os.pipe()
    release_read, release_write = os.pipe()
    child = os.fork()
    if child == 0:
        try:
            parent_socket.close()
            os.close(ready_read)
            os.close(release_write)
            from anvil_serving.context import transport

            receive_request = transport.receive_request

            def pause_data(connection, **kwargs):
                if kwargs["peer_pid"] is not None:
                    os.write(ready_write, b"D")
                    connection.settimeout(5)
                    connection.recv(1)
                    raise ContextError("disconnected")
                return receive_request(connection, **kwargs)

            transport.receive_request = pause_data
            original = owner.configured_view
            count = [0]

            def paused(value):
                count[0] += 1
                if count[0] in (2, 3):
                    os.write(ready_write, b"R")
                    os.read(release_read, 1)
                return original(value)

            owner.configured_view = paused
            owner._worker(str(path), str(state), child_socket.detach())
            os._exit(0)
        except BaseException:
            os._exit(1)
    child_socket.close()
    os.close(ready_write)
    os.close(release_read)
    errors = []
    thread = None
    try:
        parent_socket.settimeout(5)
        assert parent_socket.recv(1) == b"R"
        parent_socket.sendall(b"A")
        assert owner.control(state, "refresh", path)["active"] == revision
        # Disconnect a refresh of the unchanged declaration during validation.
        from anvil_serving.context import transport

        def disconnect(connection, *args):
            assert select.select([ready_read], [], [], 5)[0]
            assert os.read(ready_read, 1) == b"R"
            connection.close()
            os.write(release_write, b"X")
            raise ContextError("disconnected")

        with monkeypatch.context() as patch:
            patch.setattr(transport, "receive_frame", disconnect)
            with pytest.raises(ContextError, match="disconnected"):
                owner.control(state, "refresh", path)
        for _ in range(100):
            status = owner.control(state, "inspect", path)
            if not status["building"]:
                break
            time.sleep(0.01)
        assert not status["building"]
        assert status["active"] == revision
        assert status["failure"] is None

        # Both lookup slots and the bounded busy responder can stall independently.
        occupied = [socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) for _ in range(3)]
        try:
            for connection in occupied:
                connection.connect(str(state / "data.sock"))
                assert select.select([ready_read], [], [], 5)[0]
                assert os.read(ready_read, 1) == b"D"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as overflow:
                overflow.settimeout(1)
                overflow.connect(str(state / "data.sock"))
                assert overflow.recv(1) == b""
            assert owner.control(state, "inspect", path)["active"] == revision
        finally:
            for connection in occupied:
                connection.close()
        config["epoch"] = 2
        config["manifest"] = preview(
            repo,
            collection="project",
            revision=revision,
            epoch=2,
            destination="context-local",
            reviewed=reviewed,
            scope="pkg",
        ).sha256
        path.write_text(json.dumps(config))

        def refresh():
            try:
                owner.control(state, "refresh", path)
            except ContextError as error:
                errors.append(str(error))

        thread = threading.Thread(target=refresh)
        thread.start()
        assert select.select([ready_read], [], [], 5)[0]
        assert os.read(ready_read, 1) == b"R"
        assert owner.control(state, "inspect", path)["building"] is True
        assert owner.control(state, "revoke", path)["active"] is None
        os.write(release_write, b"X")
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert errors
        assert owner.control(state, "inspect", path)["active"] is None
        owner.control(state, "cleanup", path)
    finally:
        parent_socket.close()
        os.close(ready_read)
        os.close(release_write)
        if thread is not None:
            thread.join(timeout=5)
        if (state / "custody.json").exists():
            try:
                owner.control(state, "cleanup", path)
            except ContextError:
                import signal

                os.kill(child, signal.SIGKILL)
        os.waitpid(child, 0)


@pytest.mark.parametrize(
    "scenario", ["cancelled", "lost_generation", "late_cancellation", "cancelled_during_status"]
)
def test_post_publish_swap_fails_closed(scenario):
    import threading
    from types import SimpleNamespace
    from anvil_serving.context.owner import finish_publication

    grant = object()
    stopped = False

    class Validator:
        def _check(self, grant, snapshot):
            pass

    class Generations:
        _lock = threading.RLock()
        _validator = Validator()

        def __init__(self):
            self._active = SimpleNamespace(grant=grant, snapshot=object())

        def _current_policy(self):
            if scenario == "lost_generation":
                self._active = None

        def _reclaim_retired(self):
            pass

        def revoke(self):
            self._active = None

        def status(self):
            nonlocal stopped
            stopped = scenario == "cancelled_during_status"
            return {"active": "unexpected"}

    generations = Generations()
    old_read, old_write = os.pipe()
    new_read, new_write = os.pipe()
    owners = [(None, 0, 0, old_read)]
    calls = []

    def valid():
        calls.append(1)
        return (
            not stopped
            and scenario != "cancelled"
            and not (scenario == "late_cancellation" and len(calls) == 2)
        )

    try:
        with pytest.raises(ContextError, match="cancelled"):
            finish_publication(
                generations,
                grant,
                owners,
                (None, 0, 0, new_read),
                threading.RLock(),
                threading.Lock(),
                valid,
                [None],
            )
        assert generations._active is None
        assert owners[0] is None
        with pytest.raises(OSError):
            os.fstat(old_read)
    finally:
        os.close(old_write)
        os.close(new_read)
        os.close(new_write)

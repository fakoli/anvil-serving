"""In-process core of the experimental owner.

Authority is supplied by trusted operator code. No caller-supplied principal,
root, grant, destination or revision is accepted by the lookup surface.
"""

from __future__ import annotations

import json
import time

from .export import ContextError
from .search import search


class DataNonces:
    """Bound data-plane replay state independently of lifecycle control."""

    def __init__(self, limit=65536):
        import threading

        self._limit = limit
        self._seen = set()
        self._lock = threading.Lock()

    def claim(self, nonce):
        with self._lock:
            if nonce in self._seen or len(self._seen) >= self._limit:
                raise ContextError("denied")
            self._seen.add(nonce)


class ContextOwner:
    def __init__(self, generations, grant):
        self.generations = generations
        self.grant = grant

    def serve_lookup(self, connection, request, deadline, *, cancelled=lambda: False):
        """Run native search and hand off its result while its grant is pinned."""
        from .transport import RESPONSE_LIMIT, encode_frame, send_encoded_frame

        payload = request["payload"]
        if (
            not isinstance(payload, dict)
            or set(payload) != {"query"}
            or not isinstance(payload["query"], str)
        ):
            raise ContextError("invalid_query")

        def operation():
            if cancelled() or time.monotonic() >= deadline:
                raise ContextError("cancelled")
            with self.generations.bind(
                self.grant.caller,
                self.grant.destination,
                self.grant.collection,
                self.grant.revision,
            ) as permit:
                if permit.grant != self.grant:
                    raise ContextError("denied")
                result = search(permit, payload["query"], _deadline=deadline, cancelled=cancelled)
                response = json.loads(result.wire())
                response.pop("nonce", None)
                while True:
                    try:
                        frame = encode_frame(
                            {"version": 1, "nonce": request["nonce"], "payload": response},
                            RESPONSE_LIMIT,
                        )
                        break
                    except ContextError as error:
                        if str(error) != "invalid_frame" or not response["records"]:
                            raise
                        response["records"].pop()
                with self.generations._lock:
                    permit.check()
                    if cancelled() or time.monotonic() >= deadline:
                        raise ContextError("cancelled")
                    send_encoded_frame(connection, frame, deadline)

        return operation()


def finish_publication(
    generations,
    grant,
    current_owner,
    owner_entry,
    authority_lock,
    threads_lock,
    valid,
    verification_time,
):
    """Atomically validate the published generation and expose its peer binding."""
    import os

    with authority_lock, generations._lock:
        try:
            generations._current_policy()
            generations._reclaim_retired()
            if not valid():
                raise ContextError("cancelled")
            generation = generations._active
            if generation is None or generation.grant != grant:
                raise ContextError("cancelled")
            generations._validator._check(grant, generation.snapshot)
            verified_at = time.time()
            response = generations.status()
            with threads_lock:
                if not valid():
                    raise ContextError("cancelled")
                old = current_owner[0]
                current_owner[0] = owner_entry
                if old is not None:
                    try:
                        os.close(old[3])
                    except OSError:
                        pass
            verification_time[0] = verified_at
            return response
        except BaseException:
            active = generations._active
            if active is not None and active.grant == grant:
                generations.revoke()
            with threads_lock:
                old = current_owner[0]
                current_owner[0] = None
                if old is not None:
                    os.close(old[3])
            raise


def _read_protected_config(path):
    """Read one stable private file and return its policy fingerprint."""
    import hashlib
    import os
    import stat
    from pathlib import Path

    path = Path(path)
    if not path.is_absolute() or not hasattr(os, "O_NOFOLLOW"):
        raise ContextError("unsafe_config")
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ContextError("unsafe_config")
            descriptor = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
            try:
                info = os.fstat(descriptor)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                ):
                    raise ContextError("unsafe_config")
                data = b""
                while len(data) <= 65536:
                    chunk = os.read(descriptor, 65537 - len(data))
                    if not chunk:
                        break
                    data += chunk
                if len(data) > 65536:
                    raise ContextError("unsafe_config")
                final_info = os.fstat(descriptor)
                path_info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)

                def identity(item):
                    return (
                        item.st_dev,
                        item.st_ino,
                        item.st_mode,
                        item.st_uid,
                        item.st_gid,
                        item.st_size,
                        item.st_mtime_ns,
                        item.st_ctime_ns,
                    )

                if identity(info) != identity(final_info) or identity(info) != identity(path_info):
                    raise ContextError("unsafe_config")
                fingerprint = hashlib.sha256(
                    data + b"\0" + repr(identity(info)).encode()
                ).hexdigest()
            finally:
                os.close(descriptor)
        finally:
            os.close(directory)
    except OSError:
        raise ContextError("unsafe_config") from None
    try:
        from .transport import _pairs

        value = json.loads(
            data,
            object_pairs_hook=_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
        )
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ContextError("unsafe_config") from None
    if not isinstance(value, dict):
        raise ContextError("unsafe_config")
    return value, data, fingerprint


def read_protected_config(path):
    """Read bounded operator configuration from a private owner-controlled directory."""
    value, data, _ = _read_protected_config(path)
    return value, data


def configured_view(config):
    """Build a candidate only from a strict protected operator declaration."""
    from pathlib import Path
    from .authority import Authority, Caller, Destination, Grant
    from .export import preview
    import re

    expected = {
        "version",
        "root",
        "ref",
        "collection",
        "revision",
        "epoch",
        "destination",
        "caller",
        "reviewed",
        "manifest",
        "expires",
        "peer_uid",
        "peer_pid",
    }
    if (
        set(config) not in (expected, expected | {"package"})
        or ("package" in config and not isinstance(config["package"], str))
        or type(config["version"]) is not int
        or config["version"] != 1
    ):
        raise ContextError("invalid_config")
    if (
        not isinstance(config["root"], str)
        or not Path(config["root"]).is_absolute()
        or not isinstance(config["ref"], str)
        or (config["ref"] != "HEAD" and not re.fullmatch(r"refs/[A-Za-z0-9_./-]+", config["ref"]))
        or not isinstance(config["caller"], dict)
        or set(config["caller"]) != {"principal", "client"}
        or not isinstance(config["destination"], dict)
        or set(config["destination"])
        != {"alias", "route_revision", "endpoint", "model_revision", "template", "tokenizer"}
        or type(config["peer_uid"]) is not int
        or not 0 <= config["peer_uid"] < 2**32 - 1
        or any(not isinstance(value, str) or not value for value in config["caller"].values())
        or any(not isinstance(value, str) or not value for value in config["destination"].values())
        or type(config["peer_pid"]) is not int
        or not 0 < config["peer_pid"] <= 2**31 - 1
    ):
        raise ContextError("invalid_config")
    try:
        caller = Caller(**config["caller"], scoped_context_read=True)
        destination = Destination(**config["destination"])
        snapshot = preview(
            Path(config["root"]),
            collection=config["collection"],
            revision=config["revision"],
            epoch=config["epoch"],
            destination=destination.endpoint,
            reviewed=config["reviewed"],
            scope=config.get("package"),
        )
        grant = Grant(
            caller,
            destination,
            config["collection"],
            config["revision"],
            config["manifest"],
            config["epoch"],
            frozenset(config["reviewed"]),
            config["expires"],
        )
    except ContextError:
        raise
    except (TypeError, ValueError, KeyError):
        raise ContextError("invalid_config") from None
    if snapshot.sha256 != grant.manifest:
        raise ContextError("approval_mismatch")
    try:
        Authority(None)._check(grant, snapshot)
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise ContextError("denied") from None
    return snapshot, grant


def _private_directory(path):
    import os
    import stat
    from pathlib import Path

    path = Path(path)
    if not path.is_absolute() or not hasattr(os, "getuid") or not hasattr(os, "O_NOFOLLOW"):
        raise ContextError("unsafe_storage")
    try:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ContextError("unsafe_storage")
    except OSError:
        raise ContextError("unsafe_storage") from None
    return path


def launch_worker(config_path, directory):
    """Start an owned worker with a parent/child startup handshake.

    The child exits if its launcher disappears before accepting custody.
    """
    import os
    import socket
    import subprocess
    import sys
    import threading

    directory = _private_directory(directory)
    read_protected_config(config_path)
    parent, child = socket.socketpair()
    process = None
    try:
        environment = {
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
        }
        source_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "anvil_serving.context.owner",
                "--worker",
                str(config_path),
                str(directory),
                str(child.fileno()),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=environment,
            cwd=source_root,
            close_fds=True,
            pass_fds=(child.fileno(),),
            start_new_session=True,
        )
        child.close()
        parent.settimeout(10)
        if parent.recv(1) != b"R":
            raise ContextError("startup_failed")
        threading.Thread(target=process.wait, daemon=True).start()
        parent.sendall(b"A")
        return {"pid": process.pid, "started": True, "applied": True}
    except BaseException as error:
        # EOF releases an unacknowledged worker through its owned-path cleanup.
        parent.close()
        if process is not None:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    raise ContextError("shutdown_pending") from None
        if isinstance(error, (OSError, ContextError, RuntimeError)):
            raise ContextError("startup_failed") from None
        raise
    finally:
        parent.close()
        child.close()


def _worker(config_path, directory, handshake_descriptor):
    """Own one experimental local view until explicitly suspended."""
    import fcntl
    import hashlib
    import os
    import select
    import socket
    import stat
    import threading
    from pathlib import Path

    from .generations import Generations, git_ref_observer
    from .transport import RESPONSE_LIMIT, receive_request, send_frame

    directory = _private_directory(directory)
    config, _ = read_protected_config(config_path)
    initial_root, initial_ref = config.get("root"), config.get("ref")
    import re

    if (
        not isinstance(initial_root, str)
        or not Path(initial_root).is_absolute()
        or not isinstance(initial_ref, str)
        or (initial_ref != "HEAD" and not re.fullmatch(r"refs/[A-Za-z0-9_./-]+", initial_ref))
    ):
        raise ContextError("invalid_config")
    observer = git_ref_observer(Path(initial_root), initial_ref)

    def policy():
        current, _, fingerprint = _read_protected_config(config_path)
        if current.get("root") != initial_root or current.get("ref") != initial_ref:
            raise ContextError("invalid_config")
        return fingerprint

    lock_descriptor = os.open(
        directory / "service.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
    )
    lock_info = os.fstat(lock_descriptor)
    if (
        not stat.S_ISREG(lock_info.st_mode)
        or lock_info.st_uid != os.getuid()
        or lock_info.st_mode & 0o077
    ):
        os.close(lock_descriptor)
        raise ContextError("unsafe_storage")
    fcntl.flock(lock_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    control_path, data_path = directory / "control.sock", directory / "data.sock"
    custody_path = directory / "custody.json"
    listeners = []
    owned_paths = {}
    generations = None
    threads = set()
    control_connections = set()
    reconcile_thread = None
    threads_lock = threading.Lock()
    slots = threading.BoundedSemaphore(2)
    busy_slot = threading.Lock()
    control_slots = threading.BoundedSemaphore(4)
    refresh_slot = threading.Lock()
    authority_lock = threading.RLock()
    authority_version = [0]
    verification_time = [None]
    closing = threading.Event()
    current_owner = [None]
    data_nonces = DataNonces()
    handshake = socket.socket(fileno=handshake_descriptor)
    try:
        # A crashed predecessor can leave sockets. Reclaim only sockets whose
        # exact inodes were durably recorded by that worker under this lock.
        if custody_path.exists() or custody_path.is_symlink():
            custody_info = custody_path.lstat()
            old_custody, _ = read_protected_config(custody_path)
            if (
                set(old_custody) != {"schema", "pid", "sockets"}
                or old_custody["schema"] != "context-owner-custody/v1"
                or type(old_custody["pid"]) is not int
                or old_custody["pid"] <= 0
                or not isinstance(old_custody["sockets"], dict)
                or set(old_custody["sockets"]) != {"control.sock", "data.sock"}
            ):
                raise ContextError("unsafe_storage")
            stale = []
            for path in (control_path, data_path):
                expected = old_custody["sockets"][path.name]
                if (
                    not isinstance(expected, list)
                    or len(expected) != 2
                    or any(type(value) is not int or value < 0 for value in expected)
                ):
                    raise ContextError("unsafe_storage")
                if path.exists() or path.is_symlink():
                    info = path.lstat()
                    if (
                        not stat.S_ISSOCK(info.st_mode)
                        or info.st_uid != os.getuid()
                        or [info.st_dev, info.st_ino] != expected
                    ):
                        raise ContextError("unsafe_storage")
                    stale.append((path, (info.st_dev, info.st_ino)))
            for path, identity in stale:
                info = path.lstat()
                if (info.st_dev, info.st_ino) != identity:
                    raise ContextError("unsafe_storage")
            fresh_custody = custody_path.lstat()
            if (fresh_custody.st_dev, fresh_custody.st_ino) != (
                custody_info.st_dev,
                custody_info.st_ino,
            ):
                raise ContextError("unsafe_storage")
            for path, _ in stale:
                path.unlink()
            custody_path.unlink()
        for path in (control_path, data_path):
            if path.exists() or path.is_symlink():
                raise ContextError("unsafe_storage")
        generations = Generations(
            observer, directory=directory / "generations", observe_policy=policy
        )
        generations.tick()
        for path in (control_path, data_path):
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listeners.append(listener)
            listener.bind(str(path))
            info = path.lstat()
            owned_paths[path] = (info.st_dev, info.st_ino)
            os.chmod(path, 0o600)
            listener.listen(2)
            listener.setblocking(False)
        descriptor = os.open(
            custody_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        custody_info = os.fstat(descriptor)
        owned_paths[custody_path] = (custody_info.st_dev, custody_info.st_ino)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(
                {
                    "schema": "context-owner-custody/v1",
                    "pid": os.getpid(),
                    "sockets": {
                        path.name: list(owned_paths[path]) for path in (control_path, data_path)
                    },
                },
                stream,
            )
            stream.flush()
            os.fsync(stream.fileno())
        handshake.settimeout(10)
        handshake.sendall(b"R")
        if handshake.recv(1) != b"A":
            raise ContextError("startup_aborted")
        handshake.close()

        def data_request(connection, slot):
            peer_descriptor = None
            try:
                with connection:
                    deadline = time.monotonic() + 0.25
                    with threads_lock:
                        active = current_owner[0]
                        if active is None:
                            raise ContextError("denied")
                        peer_descriptor = os.dup(active[3])
                    uid, pid = active[1], active[2]
                    request = receive_request(
                        connection, peer_uid=uid, peer_pid=pid, deadline=deadline
                    )
                    data_nonces.claim(request["nonce"])
                    if slot is busy_slot:
                        send_frame(
                            connection,
                            {
                                "version": 1,
                                "nonce": request["nonce"],
                                "payload": {"error": "busy"},
                            },
                            RESPONSE_LIMIT,
                            deadline,
                        )
                        return
                    poller = select.poll()
                    poller.register(connection, select.POLLHUP | select.POLLERR | select.POLLNVAL)
                    peer_poller = select.poll()
                    peer_poller.register(
                        peer_descriptor, select.POLLIN | select.POLLHUP | select.POLLERR
                    )
                    active[0].serve_lookup(
                        connection,
                        request,
                        deadline,
                        cancelled=lambda: (
                            closing.is_set() or bool(poller.poll(0)) or bool(peer_poller.poll(0))
                        ),
                    )
            except (ContextError, OSError):
                pass
            finally:
                if peer_descriptor is not None:
                    os.close(peer_descriptor)
                slot.release()
                with threads_lock:
                    threads.discard(threading.current_thread())

        def control_request(connection):
            with connection:
                deadline = time.monotonic() + 10
                import secrets
                from .transport import require_peer

                require_peer(connection, uid=os.getuid())
                challenge = secrets.token_hex(16)
                connection.settimeout(max(0.001, deadline - time.monotonic()))
                connection.sendall(challenge.encode("ascii"))
                request = receive_request(
                    connection,
                    peer_uid=os.getuid(),
                    peer_pid=None,
                    deadline=min(deadline, time.monotonic() + 1.0),
                )
                if request["nonce"] != challenge:
                    raise ContextError("denied")
                try:
                    payload = request["payload"]
                    if (
                        set(payload) != {"action", "config_path_sha256", "config_sha256"}
                        or payload["config_path_sha256"]
                        != hashlib.sha256(os.fsencode(os.path.abspath(config_path))).hexdigest()
                    ):
                        raise ContextError("denied")
                    action = payload["action"]
                    if not isinstance(action, str):
                        raise ContextError("denied")
                    if action != "refresh" and payload["config_sha256"] is not None:
                        raise ContextError("denied")
                    if action == "inspect":
                        response = generations.status()
                        response["building"] = response["building"] or refresh_slot.locked()
                        response["last_verification"] = verification_time[0]
                        response["generation_age"] = (
                            None
                            if response["active"] is None or verification_time[0] is None
                            else max(0, time.time() - verification_time[0])
                        )
                    elif action == "refresh":
                        with authority_lock:
                            if not refresh_slot.acquire(blocking=False):
                                raise ContextError("busy")
                            refresh_version = authority_version[0]
                        try:
                            disconnect = select.poll()
                            disconnect.register(
                                connection, select.POLLHUP | select.POLLERR | select.POLLNVAL
                            )
                            selected, content, expected = _read_protected_config(config_path)
                            if payload["config_sha256"] != hashlib.sha256(content).hexdigest():
                                raise ContextError("denied")
                            snapshot, grant = configured_view(selected)
                            if not hasattr(os, "pidfd_open"):
                                raise ContextError("peer_unavailable")
                            peer_descriptor = os.pidfd_open(selected["peer_pid"], 0)
                            try:
                                peer_poller = select.poll()
                                peer_poller.register(
                                    peer_descriptor, select.POLLIN | select.POLLHUP | select.POLLERR
                                )
                                if peer_poller.poll(0):
                                    raise ContextError("denied")

                                def refresh_cancelled():
                                    return (
                                        closing.is_set()
                                        or authority_version[0] != refresh_version
                                        or time.monotonic() >= deadline
                                        or bool(disconnect.poll(0))
                                        or bool(peer_poller.poll(0))
                                    )

                                generations.hint()
                                generations.tick()
                                with authority_lock:
                                    if refresh_cancelled():
                                        raise ContextError("cancelled")
                                    approval = generations.approve(
                                        snapshot,
                                        grant,
                                        approved_sha256=selected["manifest"],
                                        expected_policy=expected,
                                    )
                                generations.publish(
                                    snapshot,
                                    grant,
                                    approved_sha256=selected["manifest"],
                                    approval=approval,
                                    cancelled=refresh_cancelled,
                                )
                                response = finish_publication(
                                    generations,
                                    grant,
                                    current_owner,
                                    (
                                        ContextOwner(generations, grant),
                                        selected["peer_uid"],
                                        selected["peer_pid"],
                                        peer_descriptor,
                                    ),
                                    authority_lock,
                                    threads_lock,
                                    lambda: not refresh_cancelled(),
                                    verification_time,
                                )
                                peer_descriptor = None
                            finally:
                                if peer_descriptor is not None:
                                    os.close(peer_descriptor)
                        finally:
                            refresh_slot.release()
                    elif action in {"revoke", "suspend", "cleanup"}:
                        with authority_lock:
                            authority_version[0] += 1
                            generations.revoke()
                            with threads_lock:
                                old = current_owner[0]
                                current_owner[0] = None
                                if old is not None:
                                    os.close(old[3])
                        response = generations.status()
                        if action in {"suspend", "cleanup"}:
                            if action == "suspend" and (
                                response["retired"]
                                or response["building"]
                                or response["failure"] == "cleanup_pending"
                            ):
                                raise ContextError("cleanup_pending")
                            with threads_lock:
                                control_connections.discard(connection)
                            closing.set()
                    else:
                        raise ContextError("denied")
                except ContextError as error:
                    import re

                    reason = str(error)
                    response = {
                        "error": reason
                        if re.fullmatch(r"[a-z_]{1,64}", reason)
                        else "owner_unavailable"
                    }
                except OSError:
                    response = {"error": "owner_unavailable"}
                send_frame(
                    connection,
                    {"version": 1, "nonce": request["nonce"], "payload": response},
                    RESPONSE_LIMIT,
                    deadline,
                )

        def invalidate_owner():
            with authority_lock:
                authority_version[0] += 1
                generations.revoke()
                with threads_lock:
                    old = current_owner[0]
                    current_owner[0] = None
                    if old is not None:
                        os.close(old[3])

        def retire_inactive():
            with generations._lock, threads_lock:
                generations._current_policy()
                generations._reclaim_retired()
                active = current_owner[0]
                generation = generations._active
                if active is None:
                    return
                peer_poll = select.poll()
                peer_poll.register(active[3], select.POLLIN | select.POLLHUP | select.POLLERR)
                peer_gone = bool(peer_poll.poll(0))
                if generation is None or generation.grant != active[0].grant or peer_gone:
                    if generation is not None and generation.grant == active[0].grant and peer_gone:
                        generations.revoke()
                    current_owner[0] = None
                    os.close(active[3])

        def reconcile():
            while not closing.wait(40):
                try:
                    generations.hint()
                    generations.tick()
                except ContextError:
                    invalidate_owner()

        reconcile_thread = threading.Thread(target=reconcile)
        reconcile_thread.start()
        while not closing.is_set():
            try:
                generations.tick()
            except ContextError:
                invalidate_owner()
            try:
                retire_inactive()
            except ContextError:
                invalidate_owner()
            readable, _, _ = select.select(listeners, [], [], 1)
            for listener in readable:
                try:
                    connection, _ = listener.accept()
                except (BlockingIOError, ConnectionAbortedError, InterruptedError):
                    continue
                if listener is listeners[0]:
                    if not control_slots.acquire(blocking=False):
                        connection.close()
                        continue

                    def run_control(conn):
                        try:
                            control_request(conn)
                        except (ContextError, OSError):
                            conn.close()
                        finally:
                            control_slots.release()
                            with threads_lock:
                                control_connections.discard(conn)
                                threads.discard(threading.current_thread())

                    thread = threading.Thread(target=run_control, args=(connection,))
                    with threads_lock:
                        control_connections.add(connection)
                        threads.add(thread)
                    thread.start()
                else:
                    # One bounded responder can report saturation without blocking
                    # control acceptance or consuming a retrieval slot.
                    slot = slots
                    if not slot.acquire(blocking=False):
                        slot = busy_slot
                        if not slot.acquire(blocking=False):
                            connection.close()
                            continue
                    thread = threading.Thread(target=data_request, args=(connection, slot))
                    with threads_lock:
                        threads.add(thread)
                    thread.start()
    finally:
        closing.set()
        with threads_lock:
            old = current_owner[0]
            current_owner[0] = None
            if old is not None:
                os.close(old[3])
        for listener in listeners:
            listener.close()
        if reconcile_thread is not None:
            reconcile_thread.join()
        with threads_lock:
            active_threads = tuple(threads)
            active_controls = tuple(control_connections)
        for conn in active_controls:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for thread in active_threads:
            thread.join()
        try:
            if generations is not None:
                generations.close()
        finally:
            try:
                for path, identity in owned_paths.items():
                    try:
                        info = path.lstat()
                        if (info.st_dev, info.st_ino) == identity:
                            path.unlink()
                    except FileNotFoundError:
                        pass
            finally:
                handshake.close()
                os.close(lock_descriptor)


def control(directory, action, config_path):
    import hashlib
    import os
    import select
    import socket
    import stat
    from .transport import REQUEST_LIMIT, RESPONSE_LIMIT, receive_frame, require_peer, send_frame

    directory = _private_directory(directory)
    custody, _ = read_protected_config(directory / "custody.json")
    if (
        set(custody) != {"schema", "pid", "sockets"}
        or custody["schema"] != "context-owner-custody/v1"
        or type(custody["pid"]) is not int
        or custody["pid"] <= 0
        or not isinstance(custody["sockets"], dict)
        or set(custody["sockets"]) != {"control.sock", "data.sock"}
    ):
        raise ContextError("unsafe_storage")
    expected = custody["sockets"]["control.sock"]
    if (
        not isinstance(expected, list)
        or len(expected) != 2
        or any(type(value) is not int or value < 0 for value in expected)
    ):
        raise ContextError("unsafe_storage")
    path = directory / "control.sock"

    def check_socket():
        info = path.lstat()
        if (
            not stat.S_ISSOCK(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or [info.st_dev, info.st_ino] != expected
        ):
            raise ContextError("unsafe_storage")

    if not hasattr(os, "pidfd_open"):
        raise ContextError("peer_unavailable")
    path_digest = hashlib.sha256(os.fsencode(os.path.abspath(config_path))).hexdigest()
    config_digest = (
        hashlib.sha256(read_protected_config(config_path)[1]).hexdigest()
        if action == "refresh"
        else None
    )
    deadline = time.monotonic() + 10
    descriptor = None
    try:
        descriptor = os.pidfd_open(custody["pid"], 0)
        poller = select.poll()
        poller.register(descriptor, select.POLLIN | select.POLLHUP | select.POLLERR)
        if poller.poll(0):
            raise ContextError("unavailable")
        check_socket()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(10)
            connection.connect(str(path))
            require_peer(connection, uid=os.getuid(), pid=custody["pid"])
            check_socket()
            if poller.poll(0):
                raise ContextError("unavailable")
            from .transport import _read

            nonce = _read(connection, 32, deadline).decode("ascii")
            send_frame(
                connection,
                {
                    "version": 1,
                    "nonce": nonce,
                    "payload": {
                        "action": action,
                        "config_path_sha256": path_digest,
                        "config_sha256": config_digest,
                    },
                },
                REQUEST_LIMIT,
                deadline,
            )
            response = receive_frame(connection, RESPONSE_LIMIT, deadline)
        if (
            set(response) != {"version", "nonce", "payload"}
            or type(response["version"]) is not int
            or response["version"] != 1
            or response["nonce"] != nonce
        ):
            raise ContextError("invalid_frame")
        if isinstance(response["payload"], dict) and set(response["payload"]) == {"error"}:
            raise ContextError(response["payload"]["error"])
        if action in {"suspend", "cleanup"}:
            remaining = max(0, int((deadline - time.monotonic()) * 1000))
            if not poller.poll(remaining):
                raise ContextError("shutdown_pending")
            if action == "cleanup":
                return cleanup_stopped(directory)
        return response["payload"]
    except OSError:
        raise ContextError("unavailable") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def cleanup_stopped(directory):
    """Confirm a fully stopped owner while retaining its anti-replay receipt."""
    import os
    import stat

    directory = _private_directory(directory)
    import fcntl

    try:
        descriptor = os.open(directory / "service.lock", os.O_RDWR | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ContextError("unsafe_storage")
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for name in ("control.sock", "data.sock", "custody.json"):
                path = directory / name
                if path.exists() or path.is_symlink():
                    raise ContextError("cleanup_pending")
            from .generations import Generations
            import re

            generation_directory = _private_directory(directory / "generations")
            try:
                receipt = json.loads(
                    Generations._read_private(generation_directory / "receipt.json")
                )
                epoch, manifest = receipt["epoch"], receipt["manifest"]
                if (
                    set(receipt) != {"epoch", "manifest"}
                    or type(epoch) is not int
                    or epoch < 0
                    or (epoch == 0 and manifest is not None)
                    or (
                        epoch > 0
                        and (
                            not isinstance(manifest, str)
                            or not re.fullmatch(r"[0-9a-f]{64}", manifest)
                        )
                    )
                ):
                    raise ValueError()
                if any(
                    path.name.startswith(("generation-", "staging-"))
                    for path in generation_directory.iterdir()
                ):
                    raise ValueError()
            except (KeyError, TypeError, ValueError, OSError, ContextError):
                raise ContextError("cleanup_pending") from None
            return {"applied": True, "stopped": True, "epoch_receipt_retained": True}
        finally:
            os.close(descriptor)
    except OSError:
        raise ContextError("cleanup_pending") from None


def dispatch(argv=None):
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description="Manage the experimental local context owner")
    parser.add_argument(
        "action", choices=("preview", "start", "inspect", "refresh", "suspend", "revoke", "cleanup")
    )
    parser.add_argument("--config", required=True)
    parser.add_argument("--directory", required=True)
    parser.add_argument("--confirm", action="store_true")
    args = parser.parse_args(argv)
    config_path, directory = Path(args.config).absolute(), Path(args.directory).absolute()
    try:
        if args.action == "preview":
            config, _ = read_protected_config(config_path)
            snapshot, grant = configured_view(config)
            output = {
                "applied": False,
                "revision": snapshot.revision,
                "package": snapshot.scope,
                "manifest": snapshot.sha256,
                "destination": vars(grant.destination),
                "labels": sorted(snapshot.files),
                "files": len(snapshot.files),
                "bytes": sum(map(len, snapshot.files.values())),
            }
        elif args.action == "inspect":
            output = control(directory, "inspect", config_path)
        elif not args.confirm:
            output = {"applied": False, "action": args.action}
        elif args.action == "start":
            output = launch_worker(config_path, directory)
        elif args.action == "cleanup" and not (directory / "custody.json").exists():
            output = cleanup_stopped(directory)
        else:
            output = control(directory, args.action, config_path)
        print(json.dumps(output, sort_keys=True))
        return 0
    except ContextError as error:
        import re

        reason = str(error)
        print(
            json.dumps(
                {"error": reason if re.fullmatch(r"[a-z_]{1,64}", reason) else "owner_unavailable"}
            )
        )
        return 1
    except (OSError, ValueError):
        print(json.dumps({"error": "owner_unavailable"}))
        return 1


if __name__ == "__main__":
    import sys

    if len(sys.argv) == 5 and sys.argv[1] == "--worker":
        try:
            _worker(sys.argv[2], sys.argv[3], int(sys.argv[4]))
        except Exception:
            sys.exit(1)
    else:
        sys.exit(dispatch())

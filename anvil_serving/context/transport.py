"""Strict, single-exchange Linux local transport for the experimental owner.

Authentication and operation authority remain with the owner. This module only
checks kernel peer credentials and framing. A connection carries one frame in
each direction; half-closing the write side makes trailing frames detectable.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import struct
import time

from .export import ContextError, canonical

REQUEST_LIMIT = 8192
RESPONSE_LIMIT = 32768
DEADLINE_SECONDS = 0.250


def peer_credentials(connection):
    if not hasattr(socket, "SO_PEERCRED"):
        raise ContextError("peer_unavailable")
    try:
        return struct.unpack(
            "iII", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
    except (OSError, struct.error):
        raise ContextError("peer_unavailable") from None


def require_peer(connection, *, uid, pid=None):
    peer_pid, peer_uid, _ = peer_credentials(connection)
    if peer_uid != uid or (pid is not None and peer_pid != pid):
        raise ContextError("denied")
    return peer_pid


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _read(connection, size, deadline):
    result = bytearray()
    while len(result) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ContextError("timeout")
        connection.settimeout(remaining)
        try:
            chunk = connection.recv(size - len(result))
        except TimeoutError:
            raise ContextError("timeout") from None
        except OSError:
            raise ContextError("disconnected") from None
        if not chunk:
            raise ContextError("disconnected")
        result.extend(chunk)
    return bytes(result)


def receive_frame(connection, limit, deadline):
    length = struct.unpack("!I", _read(connection, 4, deadline))[0]
    if length == 0 or length > limit:
        raise ContextError("invalid_frame")
    data = _read(connection, length, deadline)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ContextError("timeout")
    connection.settimeout(remaining)
    try:
        trailing = connection.recv(1)
    except TimeoutError:
        raise ContextError("timeout") from None
    except OSError:
        raise ContextError("disconnected") from None
    if trailing:
        raise ContextError("invalid_frame")
    try:
        value = json.loads(
            data,
            object_pairs_hook=_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
        )
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ContextError("invalid_frame") from None
    if time.monotonic() >= deadline:
        raise ContextError("timeout")
    if not isinstance(value, dict):
        raise ContextError("invalid_frame")
    return value


def encode_frame(value, limit):
    try:
        data = canonical(value)
    except (TypeError, ValueError, RecursionError):
        raise ContextError("invalid_frame") from None
    if not data or len(data) > limit:
        raise ContextError("invalid_frame")
    return struct.pack("!I", len(data)) + data


def send_encoded_frame(connection, frame, deadline):
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ContextError("timeout")
        connection.settimeout(remaining)
        connection.sendall(frame)
        connection.shutdown(socket.SHUT_WR)
    except TimeoutError:
        raise ContextError("timeout") from None
    except OSError:
        raise ContextError("disconnected") from None


def send_frame(connection, value, limit, deadline):
    send_encoded_frame(connection, encode_frame(value, limit), deadline)


def request_envelope(payload, nonce):
    """The v1 request limit covers this entire canonical JSON object."""
    return {"version": 1, "nonce": nonce, "payload": payload}


def exchange(path, payload, *, owner_uid, owner_pid):
    """Perform one correlated request; callers cannot provide the nonce."""
    if type(owner_pid) is not int or owner_pid <= 0:
        raise ContextError("denied")
    import stat
    from pathlib import Path

    path = Path(path)

    def socket_identity():
        directory_info = path.parent.lstat()
        info = path.lstat()
        if (
            not stat.S_ISDIR(directory_info.st_mode)
            or directory_info.st_uid != owner_uid
            or directory_info.st_mode & 0o077
            or not stat.S_ISSOCK(info.st_mode)
            or info.st_uid != owner_uid
            or info.st_mode & 0o077
        ):
            raise ContextError("denied")
        return info.st_dev, info.st_ino

    try:
        identity = socket_identity()
    except OSError:
        raise ContextError("unavailable") from None
    nonce = secrets.token_hex(16)
    deadline = time.monotonic() + DEADLINE_SECONDS
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        try:
            connection.settimeout(DEADLINE_SECONDS)
            connection.connect(os.fspath(path))
            require_peer(connection, uid=owner_uid, pid=owner_pid)
            if socket_identity() != identity:
                raise ContextError("denied")
            send_frame(connection, request_envelope(payload, nonce), REQUEST_LIMIT, deadline)
            response = receive_frame(connection, RESPONSE_LIMIT, deadline)
        except TimeoutError:
            raise ContextError("timeout") from None
        except OSError:
            raise ContextError("unavailable") from None
    if (
        set(response) != {"version", "nonce", "payload"}
        or type(response["version"]) is not int
        or response["version"] != 1
        or response["nonce"] != nonce
    ):
        raise ContextError("invalid_frame")
    return response["payload"]


def receive_request(connection, *, peer_uid, peer_pid, deadline):
    """Check the OS peer and the full v1 request before dispatch."""
    import re

    require_peer(connection, uid=peer_uid, pid=peer_pid)
    request = receive_frame(connection, REQUEST_LIMIT, deadline)
    if (
        set(request) != {"version", "nonce", "payload"}
        or type(request["version"]) is not int
        or request["version"] != 1
        or not isinstance(request["nonce"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", request["nonce"])
        or not isinstance(request["payload"], dict)
    ):
        raise ContextError("invalid_frame")
    return request

"""Opt-in Tailscale Serve ingress for device keys. Never trust TCP headers."""
from __future__ import annotations

from dataclasses import dataclass
import errno
import ipaddress
import os
from pathlib import Path, PurePosixPath
import re
import socket
import socketserver
import stat
import struct
import sys
from types import MappingProxyType
from typing import Mapping

from ..observability.dashboard.contracts import strict_json


_TAILNET_IPV4 = ipaddress.IPv4Network("100.64.0.0/10")
_TAILNET_IPV6 = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")


def forwarded_device_id(headers) -> str | None:
    """Read the node address overwritten by Serve, after Serve admission."""
    values = headers.get_all("X-Forwarded-For") or []
    if len(values) != 1 or len(values[0]) > 45 or "%" in values[0]:
        return None
    try:
        address = ipaddress.ip_address(values[0])
    except ValueError:
        return None
    if address not in _TAILNET_IPV4 and address not in _TAILNET_IPV6:
        return None
    return str(address)


@dataclass(frozen=True)
class Requirement:
    login: str | None
    capability: str | None
    category: str = "device"

    def allows(self, headers) -> bool:
        if self.login is not None and headers.get_all("Tailscale-User-Login") != [self.login]:
            return False
        if self.capability is None:
            return True
        values = headers.get_all("Tailscale-App-Capabilities") or []
        if len(values) != 1 or len(values[0]) > 8192:
            return False
        try:
            grants = strict_json(values[0].encode("ascii"))
        except ValueError:
            return False
        # Dedicated capability names only. Never treat a parameterized grant
        # (e.g. another resource's role) as unconditional permission.
        return type(grants) is dict and grants.get(self.capability) == [{}]


@dataclass(frozen=True)
class ServePolicy:
    socket_path: str
    keys: Mapping[str, Requirement]

    def allows(self, key_id, connection, headers):
        requirement = self.keys.get(key_id)
        return requirement is not None and _root_peer(connection) and requirement.allows(headers)


def parse_policy(raw) -> ServePolicy:
    if type(raw) is not dict or set(raw) != {"socket", "keys"}:
        raise ValueError
    path, entries = raw["socket"], raw["keys"]
    if (type(path) is not str or not path.startswith("/") or ".." in PurePosixPath(path).parts
            or not path.endswith(".sock") or not path.isprintable() or len(path.encode()) > 107
            or type(entries) is not dict or not 1 <= len(entries) <= 1024):
        raise ValueError
    keys = {}
    for key_id, entry in entries.items():
        if (not re.fullmatch(r"key_ts_[0-9a-f]{16}", key_id) or type(entry) is not dict
                or not ({"login", "capability"} & entry.keys())
                or set(entry) - {"login", "capability", "category"}):
            raise ValueError
        category = entry.get("category", "device")
        if category not in ("device", "bot"):
            raise ValueError
        login, capability = entry.get("login"), entry.get("capability")
        if "login" in entry and (type(login) is not str or not re.fullmatch(r"[!-~]{1,254}", login)
                                 or "," in login or login.startswith("=?")):
            raise ValueError
        if "capability" in entry and (type(capability) is not str or len(capability) > 256
                or not re.fullmatch(r"[a-z0-9.-]+/[a-zA-Z0-9._/-]+", capability)):
            raise ValueError
        keys[key_id] = Requirement(login, capability, category)
    return ServePolicy(path, MappingProxyType(keys))


def _root_peer(connection: socket.socket) -> bool:
    if sys.platform != "linux" or connection.family != socket.AF_UNIX:
        return False
    try:
        credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
        return struct.unpack("iII", credentials)[1] == 0
    except (OSError, struct.error):
        return False


def ingress_path(policy, *, reclaim=False) -> Path:
    """Refuse a Serve socket path this router cannot bind.

    A killed router leaves its socket behind. ``reclaim`` removes one only
    after a connect attempt proves that nothing listens on it.
    """
    from .keys import _secure_directory

    if sys.platform != "linux" or not hasattr(socket, "SO_PEERCRED"):
        raise ValueError("Tailscale ingress requires Linux peer credentials")
    path = Path(policy.socket_path)
    _secure_directory(path.parent, create=False)
    try:
        found = os.lstat(path)
    except FileNotFoundError:
        return path
    if not stat.S_ISSOCK(found.st_mode):
        raise ValueError("Tailscale ingress path is occupied by a file that is not a socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        code = probe.connect_ex(str(path))
    if code != errno.ECONNREFUSED:
        raise ValueError("Tailscale ingress socket has a live listener" if code == 0
                         else "Tailscale ingress socket probe failed: " + os.strerror(code))
    if reclaim:
        # ponytail: lockless. The managed owner lock or the TCP listener already
        # serializes routers; add a directory lock if two can share only this path.
        try:
            if os.path.samestat(found, os.lstat(path)):
                path.unlink()
        except FileNotFoundError:
            pass
    return path


def bind_ingress(policy, router):
    """Use the same HTTP handler, request accounting and drain as the TCP listener."""
    path = ingress_path(policy, reclaim=True)
    listener = socketserver.UnixStreamServer(str(path), router.RequestHandlerClass, bind_and_activate=False)
    identity = None

    def close():
        nonlocal identity
        listener.server_close()
        owned, identity = identity, None
        try:
            if owned is not None and os.path.samestat(owned, path.lstat()):
                path.unlink()
        except FileNotFoundError:
            pass

    try:
        listener.process_request = router.process_request
        listener.server_bind()
        identity = path.lstat()
        listener.server_activate()
    except BaseException:
        close()
        raise
    return listener, close

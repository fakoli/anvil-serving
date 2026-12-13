"""Load the installed management-host identity and metadata-only transport."""

from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import sys

from ..connect import memory_backend
from .lifecycle import _store
from .store import StoreError, _decode, _read

_SELECTOR = Path("/etc/anvil-serving/memory.json")
_METADATA_PATH = re.compile(
    r"/banks/[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}/"
    r"(?:config|stats\?refresh=true|operations\?status=(?:pending|processing|failed)&limit=1)"
)


def _private_file(path):
    if not path.is_absolute() or ".." in path.parts:
        raise StoreError("invalid management path")
    for parent in path.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise StoreError("untrusted management directory")
    return _read(path, None, mode=0o600)


def _verified_invoker(login_uid):
    # Only a direct, owner-only sudo rule may launch this entry point.
    # Neither an inherited audit login UID nor a caller-set variable suffices.
    parent = Path("/proc") / str(os.getppid())
    broker = Path("/usr/bin/sudo")
    info = broker.stat()
    if (not 0 < login_uid < 2**32 - 1 or os.environ.get("SUDO_UID") != str(login_uid)
            or info.st_uid != 0 or info.st_mode & 0o022 or parent.stat().st_uid != 0
            or not (parent / "exe").samefile(broker)):
        raise StoreError("owner elevation required")


def _management_identity():
    if sys.platform != "linux" or os.geteuid() != 0:
        raise StoreError("management host root access required")
    # The login UID is established at session entry and survives sudo.
    uid = int(Path("/proc/self/loginuid").read_text(encoding="ascii"))
    host = Path("/etc/machine-id").read_text(encoding="ascii").strip()
    _verified_invoker(uid)
    if not re.fullmatch("[0-9a-f]{32}", host):
        raise StoreError("management identity unavailable")
    return uid, sha256(host.encode("ascii")).hexdigest()


def _service_key(path, owner_uid):
    """Read the serving owner's existing protected key without copying it."""
    if not path.is_absolute() or ".." in path.parts:
        raise StoreError("invalid service key path")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory = os.open("/", flags | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
            info = os.fstat(directory)
            if info.st_uid not in {0, owner_uid} or info.st_mode & 0o022:
                raise StoreError("unsafe service directory")
        fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or not 0 < info.st_size <= 8192):
                raise StoreError("unsafe service key")
            raw = os.read(fd, 8193)
            if len(raw) != info.st_size:
                raise StoreError("service key changed")
            return raw
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def _metadata(origin, auth_file, path, owner_uid):
    if not _METADATA_PATH.fullmatch(path):
        raise StoreError("unsupported bank metadata")
    try:
        token = _service_key(auth_file, owner_uid).decode("ascii").strip()
        if not re.fullmatch(r"[!-~]{1,8192}", token):
            raise ValueError
        raw = memory_backend.request(
            origin + "/v1/default" + path, method="GET", data=None,
            headers={"Authorization": "Bearer " + token}, timeout=3, max_bytes=262144,
        )
        result = _decode(raw)
        if type(result) is not dict:
            raise ValueError
        return result
    except Exception:
        raise StoreError("bank metadata unavailable") from None


def load_owner():
    """Only the installed owner on the declared host may open this authority."""
    try:
        uid, host = _management_identity()
        config = _decode(_private_file(_SELECTOR))
        fields = {"schema", "owner_uid", "machine_sha256", "policy", "reader_gid", "origin", "auth_file"}
        if (type(config) is not dict or set(config) != fields
                or config["schema"] != "anvil-memory-owner/v1"
                or type(config["owner_uid"]) is not int or config["owner_uid"] != uid
                or config["machine_sha256"] != host):
            raise ValueError
        origin = memory_backend.origin(config["origin"]).rstrip("/")
        auth_file = Path(config["auth_file"])
        store, actor = _store(config)
        store._root()
        store._actor(actor, store._document())
        return store, actor, lambda path: _metadata(origin, auth_file, path, uid)
    except Exception:
        raise StoreError("verified serving owner on the management host required") from None

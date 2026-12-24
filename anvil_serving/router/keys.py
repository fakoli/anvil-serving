"""Bounded, local device credentials for the router front door.

The database contains only SHA-256 token digests.  The one-time plaintext
token returned by :meth:`KeyStore.create` is deliberately never retained.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import subprocess
import stat
import threading
from collections import deque
import sys
import time
import unicodedata
import weakref
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .identity import CallerSnapshot

from ..control_plane import bootstrap_shim
from ..control_plane.mcp import auth_file
from .. import operator_config


_KEY_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_WRITER_WAIT_SECONDS = 1.0  # how long one writer queues behind others before refusing
_ROUTER_WRITER_WAIT_SECONDS = 5.0  # owned-router group-commit writer wait budget
_ROUTER_BATCH_MAX = 64
_MAX_KEYS = 1024
_MAX_AUDIT = 10_000
_MAX_WAL_BYTES = 64 * 1024**2
_WAL_CHECKPOINT_BYTES = 4 * 1024**2
_SUPPORTED_VERSIONS = (1, 2, 3, 4, 5)
_POST_PATHS = frozenset({
    "/v1/chat/completions", "/v1/messages", "/v1/responses",
    "/v1/embeddings", "/v1/rerank",
    "/v1/memory", "/v1/memory/mcp",
    # Audio grants are route-bound: the key's model grant names the audio route id (ADR-0048).
    "/v1/audio/transcriptions", "/v1/audio/speech",
})
_MODELS_PATH = "/v1/models"
_VOICES_PATH = "/v1/audio/voices"
_REALTIME_PATH = "/v1/realtime"  # GET WebSocket upgrade (ADR-0050); also needs the route id as a model grant
_EXACT_CASE_PATHS = frozenset({
    "/v1/embeddings", "/v1/rerank",
    "/v1/audio/transcriptions", "/v1/audio/speech",
    _REALTIME_PATH,
})
_CATALOG_PATHS = frozenset({_MODELS_PATH, "/v1/models/capabilities", "/v1/router/status"})

# POSIX close() releases every same-process SQLite lock on that inode. Share
# verifier handles, not trust decisions, until all managed connections close.
_verifier_lock = threading.RLock()
_verifier_connections = 0
_verifier_inodes: dict[tuple[int, int], int] = {}
_verifier_fds: set[int] = set()
# ponytail: 256 process-wide retained verifier FDs; partition by store if measured
# multi-store overlap needs more. Exhaustion refuses new opens, never drops locks.
_MAX_VERIFIER_FDS = 256
_verifier_unavailable = False


def _verifier_after_fork():
    global _verifier_lock, _verifier_connections, _verifier_unavailable
    # An inherited SQLite connection cannot be used safely after fork. A child
    # forked during live SQL must exec before opening this store again.
    _verifier_unavailable = _verifier_unavailable or bool(_verifier_connections)
    _verifier_lock = threading.RLock()
    _verifier_connections = 0
    descriptors = tuple(_verifier_fds)
    _verifier_fds.clear()
    _verifier_inodes.clear()
    for descriptor in descriptors:
        try:
            os.close(descriptor)
        except OSError:
            _verifier_unavailable = True


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_verifier_after_fork)


@contextmanager
def _verifier_epoch():
    global _verifier_connections, _verifier_unavailable
    if os.name != 'posix':
        yield
        return
    with _verifier_lock:
        if _verifier_unavailable:
            raise KeyStoreError('credential verifier requires a fresh process')
        _verifier_connections += 1
    try:
        yield
    finally:
        with _verifier_lock:
            _verifier_connections -= 1
            if not _verifier_connections:
                primary_error = sys.exc_info()[0] is not None
                descriptors = tuple(_verifier_fds)
                _verifier_fds.clear()
                _verifier_inodes.clear()
                close_error = None
                for descriptor in descriptors:
                    try:
                        os.close(descriptor)
                    except OSError as exc:
                        close_error = exc
                        _verifier_unavailable = True
                if close_error is not None and not primary_error:
                    raise KeyStoreError('credential verifier cleanup failed') from close_error


def _close_verifier(descriptor):
    with _verifier_lock:
        if descriptor not in _verifier_fds:
            os.close(descriptor)


def _acquire_verifier_lease() -> bool:
    """Increment _verifier_connections for a persistent pooled SQLite connection."""
    global _verifier_connections
    if os.name != 'posix':
        return False
    with _verifier_lock:
        if _verifier_unavailable:
            raise KeyStoreError('credential verifier requires a fresh process')
        _verifier_connections += 1
        return True


def _release_verifier_lease(held: bool) -> None:
    """Release a persistent pooled SQLite connection's verifier lease after conn.close()."""
    global _verifier_connections, _verifier_unavailable
    if not held or os.name != 'posix':
        return
    with _verifier_lock:
        _verifier_connections -= 1
        if not _verifier_connections:
            descriptors = tuple(_verifier_fds)
            _verifier_fds.clear()
            _verifier_inodes.clear()
            for descriptor in descriptors:
                try:
                    os.close(descriptor)
                except OSError:
                    _verifier_unavailable = True


def _release_proof(proof: dict) -> None:
    global _verifier_unavailable
    for descriptor in proof['objects'].values():
        try:
            _close_verifier(descriptor)
        except OSError:
            _verifier_unavailable = True


def _finalize_pool_state(state: list[Any]) -> None:
    """Safety-net cleanup if a pooled KeyStore is garbage-collected without close_pool()."""
    for conn_idx, lease_idx in ((0, 1), (2, 3)):
        conn = state[conn_idx]
        lease = state[lease_idx]
        state[conn_idx] = None
        state[lease_idx] = False
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        _release_verifier_lease(lease)


_TAILSCALE_TOKEN = re.compile(r"ask_ts1_[A-Za-z0-9_-]{43}")


def _require_memory_grants(models, paths):
    if len(models) != 1 or not set(paths) <= {_MODELS_PATH, "/v1/memory", "/v1/memory/mcp"}:
        raise KeyStoreError("Tailscale keys require one alias and memory endpoints only")


def _token_digest(token: str, *, tailscale_bound: bool) -> bytes:
    # A pre-binding router hashes UTF-8 credentials directly. Keep bound keys
    # outside that domain so an image rollback cannot turn them into bearer keys.
    prefix = b"\xffanvil-tailscale-v1\x00" if tailscale_bound else b""
    return hashlib.sha256(prefix + token.encode("utf-8")).digest()


def _tailscale_key_id(verifier: bytes) -> str:
    return "key_ts_" + hashlib.sha256(verifier).hexdigest()[:16]


def _bound_store_path(config_path, verifier, models, *, container_paths=False):
    from .config import load_snapshot
    router, server, _ = load_snapshot(config_path, container_paths=container_paths)
    key_id = _tailscale_key_id(verifier)
    aliases = [route.alias for route in router.memory_routes if route.principal == key_id]
    if (not server.api_keys_path or server.tailscale is None or key_id not in server.tailscale.keys
            or len(aliases) != 1 or aliases != models):
        raise KeyStoreError("bound key requires its configured identity and exact fixed memory alias")
    return server.api_keys_path


def _prepared_verifier(path: str) -> bytes:
    raw = auth_file.read_private_auth_file(str(Path(path).expanduser().absolute()), max_bytes=128)
    token = raw.decode("ascii")
    token = token.removesuffix("\r\n" if token.endswith("\r\n") else "\n")
    if not _TAILSCALE_TOKEN.fullmatch(token):
        raise KeyStoreError("invalid prepared device key")
    return _token_digest(token, tailscale_bound=True)


class KeyStoreError(ValueError):
    """A safe, non-secret-bearing credential-store failure."""


@dataclass(frozen=True)
class Principal:
    """The public identity and closed grants associated with one device key."""

    key_id: str
    models: tuple[str, ...]
    paths: tuple[str, ...]
    owner: tuple[str, str, str] | None = None
    caller_snapshot: CallerSnapshot | None = None
    is_bot: bool = False
    verified_tailscale: object | None = field(default=None, compare=False, repr=False)
    memory_owner_recheck: object | None = field(default=None, compare=False, repr=False)
    verified_device_id: str | None = field(default=None, compare=False, repr=False)

    @property
    def category(self) -> str:
        """Router classification, independent of the accounting actor and key grants."""
        if self.is_bot:
            return "bot"
        if self.owner is not None:
            return "human"
        return "device"

    def allows_model(self, model: str, normalize: bool = True) -> bool:
        if not isinstance(model, str):
            return False
        if normalize:
            candidate = model.strip().lower()
            return any(candidate == granted.lower() for granted in self.models)
        return model in self.models

    def allows_path(self, method: str, path: str) -> bool:
        """Return whether this principal has the closed front-door grant."""
        if not isinstance(method, str) or not isinstance(path, str):
            return False
        clean = path.split("?", 1)[0]
        if method.upper() == "GET":
            if clean == _REALTIME_PATH:
                return _REALTIME_PATH in self.paths
            if clean == _VOICES_PATH:
                return "/v1/audio/speech" in self.paths
            return clean in _CATALOG_PATHS and _MODELS_PATH in self.paths
        return method.upper() == "POST" and clean in self.paths and clean in _POST_PATHS


def _is_windows() -> bool:
    return os.name == "nt"


def _audit_key_id(value: str | None) -> bool:
    return value is None or value == "_legacy" or (
        isinstance(value, str) and _KEY_ID_RE.fullmatch(value) is not None
    )


def _audit_method(value: str) -> str:
    value = value.upper()
    return value if value in {"GET", "POST"} else "[other]"


def _audit_path(value: str) -> str:
    value = value.split("?", 1)[0]
    return value if value in _POST_PATHS | _CATALOG_PATHS | {_REALTIME_PATH, _VOICES_PATH} else "[other]"


def _link_or_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(bootstrap_shim, "_FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _safe_ancestors(path: Path, *, _proof=None) -> None:
    """Reject lexical link/reparse substitutions without resolving them."""
    for candidate in (path, *path.parents):
        try:
            info = candidate.lstat()
        except OSError as exc:
            raise KeyStoreError("credential store path is unavailable") from exc
        if _link_or_reparse(info):
            raise KeyStoreError("credential store path is unsafe")
        if _proof is not None and stat.S_ISDIR(info.st_mode):
            original = _proof['ancestors'].setdefault(candidate, info)
            if not os.path.samestat(original, info):
                raise KeyStoreError("credential store ancestor changed")


def _windows_open_verification_file(path: Path) -> int:
    """Open a held non-following verifier handle without blocking SQLite writers."""
    import msvcrt
    import ctypes
    from ctypes import wintypes

    handle = operator_config._windows_file_handle(path, deny_writes=False)
    descriptor: int | None = None
    try:
        descriptor = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | getattr(os, "O_BINARY", 0))
        handle = None
        os.set_inheritable(descriptor, False)
        return descriptor
    except BaseException:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if handle is not None:
            close_handle = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle
            close_handle.argtypes = [wintypes.HANDLE]
            close_handle.restype = wintypes.BOOL
            close_handle(handle)
        raise


def _windows_leaf_absent(path: Path) -> bool:
    """Only ERROR_FILE_NOT_FOUND proves this named leaf absent, not its parent."""
    import ctypes
    from ctypes import wintypes

    get_attributes = ctypes.WinDLL("kernel32", use_last_error=True).GetFileAttributesW
    get_attributes.argtypes = [wintypes.LPCWSTR]
    get_attributes.restype = wintypes.DWORD
    return get_attributes(str(path)) == 0xFFFFFFFF and ctypes.get_last_error() == 2


def _windows_unlinked_sidecar(descriptor: int, path: Path) -> bool:
    """A held, deleted sidecar is not a retained recovery input."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class StandardInfo(ctypes.Structure):
        _fields_ = [("allocation", ctypes.c_longlong), ("size", ctypes.c_longlong),
                    ("links", wintypes.DWORD), ("delete_pending", ctypes.c_ubyte),
                    ("directory", ctypes.c_ubyte)]

    get_information = ctypes.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
    get_information.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    get_information.restype = wintypes.BOOL
    information = StandardInfo()
    if not get_information(msvcrt.get_osfhandle(descriptor), 1,
                           ctypes.byref(information), ctypes.sizeof(information)):
        return False
    return (information.links == 0 and information.delete_pending == 1
            and information.directory == 0 and _windows_leaf_absent(path))


def _windows_private_path(path: Path, *, directory: bool, header=False, _sidecar=False, _proof=None, _size=False):
    """Validate the held Windows object with the shared DACL policy."""
    try:
        retained = None if _proof is None else _proof['objects'].get(path)
        descriptor = retained if retained is not None else (
            bootstrap_shim._windows_open_prefix(str(path), directory=True)
            if directory else _windows_open_verification_file(path)
        )
        keep = False
        try:
            is_directory, _identity, links = bootstrap_shim._windows_handle_details_from_descriptor(descriptor)
            if is_directory != directory or (not directory and links != 1):
                if _sidecar and not directory and not is_directory and links == 0:
                    auth_file._require_windows_private_descriptor(descriptor)
                    if _windows_unlinked_sidecar(descriptor, path):
                        # Never accept the zero-link object. The sidecar caller
                        # must revalidate its parent and repeated leaf absence.
                        raise KeyStoreError("credential sidecar disappeared") from FileNotFoundError(
                            2, "credential sidecar disappeared", str(path))
                raise KeyStoreError("credential store path is unsafe")
            auth_file._require_windows_private_descriptor(descriptor)
            info = os.fstat(descriptor)
            try:
                current = path.lstat()
            except FileNotFoundError as exc:
                if _sidecar and _windows_unlinked_sidecar(descriptor, path):
                    raise KeyStoreError('credential sidecar disappeared') from exc
                raise KeyStoreError('credential store file changed') from None
            if not os.path.samestat(current, info):
                raise KeyStoreError('credential store file changed')
            if _proof is not None:
                _proof['objects'][path] = descriptor
                keep = True
            if header:
                os.lseek(descriptor, 0, os.SEEK_SET)
                return os.read(descriptor, 100)
            return info.st_size if _size else None
        finally:
            if not keep and retained is None:
                os.close(descriptor)
    except KeyStoreError:
        raise
    except (AttributeError, OSError, ValueError, auth_file.AuthFileError, operator_config.ConfigExportError):
        raise KeyStoreError("credential store path is not private") from None


def _posix_private_path(path: Path, *, directory: bool, header=False, _proof=None,
                        _parent_fd=None, _size=False, _ephemeral=False):
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    if directory:
        flags |= getattr(os, "O_DIRECTORY", 0)
    # The mutex covers acquisition, checking and retirement, never SQLite work.
    with _verifier_lock:
        try:
            listed = path.lstat() if _parent_fd is None else os.stat(path.name, dir_fd=_parent_fd, follow_symlinks=False)
            retained = None if _proof is None else _proof['objects'].get(path)
            shared = bool(_verifier_connections and not directory and not _ephemeral)
            descriptor = retained
            if descriptor is None and shared:
                descriptor = _verifier_inodes.get((listed.st_dev, listed.st_ino))
            if descriptor is None:
                if shared and len(_verifier_fds) >= _MAX_VERIFIER_FDS:
                    raise KeyStoreError('credential verifier capacity is exhausted')
                descriptor = os.open(path if _parent_fd is None else path.name, flags,
                                     dir_fd=_parent_fd)
                if shared:
                    # Retain even failed/raced opens: closing them can release a
                    # different connection's locks. Capacity bounds this failure path.
                    _verifier_fds.add(descriptor)
            keep = False
            try:
                info = os.fstat(descriptor)
                current = path.lstat() if _parent_fd is None else os.stat(path.name, dir_fd=_parent_fd, follow_symlinks=False)
                if (not os.path.samestat(listed, info) or not os.path.samestat(current, info)
                        or stat.S_ISDIR(info.st_mode) != directory or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077 or (not directory and info.st_nlink != 1)):
                    raise KeyStoreError("credential store path must be owner-only")
                if shared:
                    _verifier_inodes.setdefault((info.st_dev, info.st_ino), descriptor)
                if _proof is not None:
                    _proof['objects'][path] = descriptor
                    keep = True
                return os.pread(descriptor, 100, 0) if header else info.st_size if _size else None
            finally:
                if not keep and retained is None:
                    _close_verifier(descriptor)
        except KeyStoreError:
            raise
        except (AttributeError, OSError, ValueError) as exc:
            raise KeyStoreError("credential store path is unavailable") from exc

def _private_path(path: Path, *, directory: bool, header=False, _proof=None,
                  _parent_fd=None, _size=False, _sidecar=False, _ephemeral=False):
    if _parent_fd is None:
        _safe_ancestors(path, _proof=_proof)
    if _is_windows():
        return _windows_private_path(path, directory=directory, header=header, _sidecar=_sidecar,
                                     _proof=_proof, _size=_size)
    return _posix_private_path(path, directory=directory, header=header, _proof=_proof,
                               _parent_fd=_parent_fd, _size=_size, _ephemeral=_ephemeral)


def _private_created_descriptor(descriptor: int) -> None:
    try:
        info = os.fstat(descriptor)
        if _is_windows():
            is_directory, _identity, links = bootstrap_shim._windows_handle_details_from_descriptor(descriptor)
            if is_directory or links != 1:
                raise KeyStoreError("credential store file is unsafe")
            auth_file._require_windows_private_descriptor(descriptor)
        elif (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
              or info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise KeyStoreError("credential store file must be owner-only")
    except KeyStoreError:
        raise
    except (AttributeError, OSError, ValueError, auth_file.AuthFileError):
        raise KeyStoreError("credential store file is not private") from None


def _secure_directory(path: Path, *, create: bool, _proof=None) -> None:
    if create:
        # CPython's Windows ``mode=0o700`` adds an effective OWNER_RIGHTS ACE
        # even below a protected owner-only parent. Use the inherited DACL,
        # then validate the held directory descriptor below.
        path.mkdir(mode=0o777 if _is_windows() else 0o700, parents=True, exist_ok=True)
    try:
        info = path.lstat()
    except OSError as exc:
        raise KeyStoreError("credential store directory is unavailable") from exc
    if _link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise KeyStoreError("credential store directory is unsafe")
    _private_path(path, directory=True, _proof=_proof)


def _secure_database(path: Path, *, exists: bool, identity: os.stat_result | None = None, header=False,
                     _proof=None, _retain=True, _parent_checked=False, _size=False, _sidecar=False,
                     _ephemeral=False):
    if not _parent_checked:
        _secure_directory(path.parent, create=False, _proof=_proof)
    parent_fd = None if _proof is None or _is_windows() else _proof['objects'][path.parent]
    try:
        try:
            info = path.lstat() if parent_fd is None else os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError as exc:
            if exists:
                raise KeyStoreError("credential store is not initialized") from None
            if _sidecar and _is_windows():
                raise KeyStoreError("credential sidecar disappeared") from exc
            return
        except OSError as exc:
            raise KeyStoreError("credential store is unavailable") from exc
        if _link_or_reparse(info) or not stat.S_ISREG(info.st_mode):
            raise KeyStoreError("credential store file is unsafe")
        if identity is not None and not os.path.samestat(info, identity):
            raise KeyStoreError("credential store file changed during creation")
        return _private_path(path, directory=False, header=header, _proof=_proof if _retain else None,
                             _parent_fd=parent_fd, _size=_size, _sidecar=_sidecar, _ephemeral=_ephemeral)
    finally:
        if _proof is not None and not _parent_checked and not _is_windows():
            _secure_directory(path.parent, create=False, _proof=_proof)


def _secure_sidecars(path: Path, *, _proof=None) -> int:
    """Guard retained recovery inputs; tolerate only a proven absent leaf.

    SQLite legitimately removes transient journal/SHM files at close. Missing
    parents, unsafe retained objects and every other validation failure refuse.
    """
    _secure_directory(path.parent, create=False, _proof=_proof)
    parent = path.parent.lstat()
    wal_bytes = 0
    try:
        for suffix in ('-journal', '-wal', '-shm'):
            leaf = Path(str(path) + suffix)
            if (_proof is None or _is_windows()) and (_windows_leaf_absent(leaf) if _is_windows() else not os.path.lexists(leaf)):
                continue
            try:
                size = _secure_database(leaf, exists=False, _proof=_proof, _retain=False,
                                        _parent_checked=_proof is not None, _size=suffix == '-wal',
                                        _sidecar=True)
                if suffix == '-wal':
                    if _proof is not None:
                        wal_bytes = size or 0
                    else:
                        try:
                            wal_bytes = leaf.lstat().st_size
                        except FileNotFoundError:
                            pass
            except KeyStoreError as exc:
                cause = exc.__cause__
                filenames = {str(leaf)} if _proof is None else {str(leaf), leaf.name}
                def absent_leaf():
                    return _windows_leaf_absent(leaf) if _is_windows() else not os.path.lexists(leaf)
                if not (isinstance(cause, FileNotFoundError) and cause.filename in filenames
                        and absent_leaf()):
                    raise
                _secure_directory(path.parent, create=False, _proof=_proof)
                if not os.path.samestat(parent, path.parent.lstat()) or not absent_leaf():
                    raise KeyStoreError('credential sidecar changed') from exc
    finally:
        if _proof is not None and not _is_windows():
            _secure_directory(path.parent, create=False, _proof=_proof)
    return wal_bytes


def _wal_runtime() -> int:
    """Require the fixed linked library and real native no-close-checkpoint API."""
    version = sqlite3.sqlite_version_info
    flag = getattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE', None)
    if (version < (3, 51, 3) and version not in {(3, 44, 6), (3, 50, 7)}
            or type(flag) is not int or not hasattr(sqlite3.Connection, 'setconfig')
            or not hasattr(sqlite3.Connection, 'getconfig')):
        raise KeyStoreError('credential WAL runtime is unsupported')
    return flag


def _names_file(recorded, info) -> bool:
    """Compare a persisted ``[device, inode]`` identity with a live file.

    The kernel numbers block devices in probe order, so one filesystem can
    carry a different device number after any boot. Only the inode half
    identifies a file across boots; the device half is never compared alone.
    """
    return (type(recorded) is list and len(recorded) == 2
            and all(type(item) is int and item >= 0 for item in recorded)
            and recorded[1] == info.st_ino)


def _binding_names(binding, store, gate) -> bool:
    """True when a store binding names these store and gate files.

    Both inodes must match. The recorded device numbers count only up to
    renumbering: the two files share a device now exactly when they did at
    bind time. Any other disagreement is another file, not another boot.
    """
    return (_names_file(binding["store_identity"], store) and _names_file(binding["gate_identity"], gate)
            and (binding["store_identity"][0] == binding["gate_identity"][0]) == (store.st_dev == gate.st_dev))


def _storage_policy(path: Path, *, _proof=None):
    marker = Path(str(path) + '.sqlite-policy')
    if not os.path.lexists(marker):
        return None
    value = _private_json(marker, _proof=_proof)
    info = path.stat()
    if (type(value) is not dict or set(value) != {'schema', 'store_identity', 'journal_mode'}
            or value['schema'] != 'router-sqlite-policy/v1' or value['journal_mode'] != 'wal'
            or not _names_file(value['store_identity'], info)):
        raise KeyStoreError('credential storage policy differs')
    return value


def _database_wal(header) -> bool:
    if len(header) != 100 or header[:16] != b'SQLite format 3\x00' or header[18:20] not in (b'\x01\x01', b'\x02\x02'):
        raise KeyStoreError('credential store header is invalid')
    return header[18:20] == b'\x02\x02'


def _unlink_created(path: Path, created: os.stat_result) -> None:
    """Failure cleanup must never remove a competing replacement file."""
    try:
        current = path.lstat()
        if stat.S_ISREG(current.st_mode) and os.path.samestat(current, created):
            path.unlink()
    except OSError:
        pass



@contextmanager
def _staged_database(target: Path):
    """Keep SQLite writes in a fresh private directory on the target filesystem."""
    _secure_directory(target.parent, create=True)
    _secure_database(target, exists=False)
    if target.exists():
        raise KeyStoreError("credential store already exists")
    directory = target.parent / (".anvil-keys-" + secrets.token_hex(16))
    try:
        directory.mkdir(mode=0o777 if _is_windows() else 0o700)
    except OSError:
        raise KeyStoreError("credential store staging is unavailable") from None
    created = directory.lstat()
    try:
        _secure_directory(directory, create=False)
        yield directory / "database.sqlite3"
    finally:
        try:
            if os.path.samestat(directory.lstat(), created):
                directory.rmdir()
        except OSError:
            pass


def _publish_database(staged: Path, target: Path, created: os.stat_result) -> None:
    """Publish a completed snapshot atomically; never open the final path for writing."""
    _secure_database(staged, exists=True, identity=created)
    _secure_directory(target.parent, create=False)
    descriptor = os.open(staged, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not os.path.samestat(os.fstat(descriptor), created):
            raise KeyStoreError("credential store file changed during creation")
        _private_created_descriptor(descriptor)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    try:
        # Native create-if-absent, as in service installation. Rename/replace
        # would erase a newer database that appeared while SQLite was working.
        os.link(staged, target)
    except FileExistsError:
        raise KeyStoreError("credential store already exists") from None
    try:
        _unlink_created(staged, created)
        _secure_database(target, exists=True, identity=created)
        if not _is_windows():
            descriptor = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    except (KeyStoreError, OSError):
        _unlink_created(target, created)
        raise


def _stored_grants(models: object, paths: object) -> tuple[tuple[str, ...], tuple[str, ...]]:
    try:
        parsed_models = json.loads(models) if isinstance(models, str) else None
        parsed_paths = json.loads(paths) if isinstance(paths, str) else None
        return KeyStore._grants(parsed_models, parsed_paths)
    except (TypeError, ValueError, json.JSONDecodeError):
        raise KeyStoreError("credential store contains invalid grants") from None


def _private_json(path, *, _proof=None):
    if _proof is not None:
        _secure_directory(path.parent, create=False, _proof=_proof)
        try:
            _secure_database(path, exists=True, _proof=_proof, _parent_checked=True)
            descriptor = _proof['objects'][path]
            if _is_windows():
                os.lseek(descriptor, 0, os.SEEK_SET)
                raw = os.read(descriptor, 16385)
            else:
                raw = os.pread(descriptor, 16385, 0)
            _secure_database(path, exists=True, identity=os.fstat(descriptor),
                             _proof=_proof, _parent_checked=True)
            from ..observability.dashboard.contracts import strict_json
            if len(raw) > 16384:
                raise KeyStoreError("credential writer ownership is invalid")
            return strict_json(raw)
        finally:
            _secure_directory(path.parent, create=False, _proof=_proof)
    _secure_database(path, exists=True, _proof=_proof)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        _private_created_descriptor(descriptor)
        _secure_database(path, exists=True, identity=os.fstat(descriptor), _proof=_proof)
        raw = os.read(descriptor, 16385)
        from ..observability.dashboard.contracts import strict_json
        if len(raw) > 16384:
            raise KeyStoreError("credential writer ownership is invalid")
        return strict_json(raw)
    finally:
        os.close(descriptor)


def _validate_store_binding(binding, path, gate):
    """Require a binding that names this store and ``gate``, the gate file's stat result."""
    if (type(binding) is not dict or set(binding) != {"schema", "store_identity", "gate_identity", "state_path", "owner_id"}
            or binding["schema"] != "router-store-owner/v1"
            or type(binding["owner_id"]) is not str or not 1 <= len(binding["owner_id"]) <= 256
            or type(binding["state_path"]) is not str or not Path(binding["state_path"]).is_absolute()
            or any(type(binding[key]) is not list or len(binding[key]) != 2
                   or any(type(item) is not int or item < 0 for item in binding[key])
                   for key in ("store_identity", "gate_identity"))):
        raise KeyStoreError("credential writer ownership is invalid")
    _secure_database(path, exists=True)
    if not _binding_names(binding, path.stat(), gate):
        raise KeyStoreError("credential writer ownership changed")


def _bind_router_store(path, state_path, owner_id):
    """Only the verified native producer binds custody; CLI callers cannot mint it."""
    import fcntl
    path = Path(path).absolute()
    _secure_database(path, exists=True)
    gate = Path(str(path) + ".router-writers.lock")
    if os.path.lexists(gate):
        _secure_database(gate, exists=True)
    descriptor = os.open(gate, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        _private_created_descriptor(descriptor)
        identity = os.fstat(descriptor)
        _secure_database(gate, exists=True, identity=identity)
    finally:
        os.close(descriptor)
    store_identity = path.stat()
    binding = {"schema": "router-store-owner/v1", "owner_id": owner_id,
               "state_path": str(Path(state_path).absolute()),
               "store_identity": [store_identity.st_dev, store_identity.st_ino],
               "gate_identity": [identity.st_dev, identity.st_ino]}
    marker = Path(str(path) + ".router-owner")
    if os.path.lexists(marker):
        recorded = _private_json(marker)
        _validate_store_binding(recorded, path, identity)
        if any(recorded[key] != binding[key] for key in ("owner_id", "state_path")):
            raise KeyStoreError("credential writer ownership differs")
        if recorded != binding:
            # Same files under other device numbers: a boot renumbered the
            # device. Keep the recorded bytes; ledger records carry their digest.
            print("[anvil] event=store_binding_device_renumbered recorded_device=%d current_device=%d" % (
                recorded["store_identity"][0], store_identity.st_dev), file=sys.stderr, flush=True)
            binding = recorded
    else:
        descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            _private_created_descriptor(descriptor)
            with os.fdopen(descriptor, "w", encoding="utf-8") as out:
                descriptor = -1
                json.dump(binding, out, sort_keys=True, separators=(",", ":"), allow_nan=False)
                out.flush(); os.fsync(out.fileno())
            directory = os.open(marker.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if descriptor != -1:
                os.close(descriptor)
    if _private_json(marker) != binding:
        raise KeyStoreError("credential writer ownership differs")
    descriptor = os.open(gate, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        _private_created_descriptor(descriptor)
        if not os.path.samestat(identity, os.fstat(descriptor)):
            raise KeyStoreError("credential writer ownership changed")
        os.write(descriptor, b"router-managed-store/v1\n")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    def observe():
        _validate_store_binding(_private_json(marker), path, identity)
        if _private_json(marker) != binding:
            raise KeyStoreError("credential writer ownership changed")
        _secure_database(gate, exists=True, identity=identity)
        descriptor = os.open(gate, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            _private_created_descriptor(descriptor)
            if not os.path.samestat(identity, os.fstat(descriptor)):
                raise KeyStoreError("credential writer ownership changed")
            _secure_database(gate, exists=True, identity=identity)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 1, False
            return 0, False
        finally:
            os.close(descriptor)
    return observe


class _WriterConnection(sqlite3.Connection):
    """Apply one owned writer budget to each lock-acquiring statement."""

    writer_deadline: float | None = None

    def execute(self, sql, parameters=(), /):
        if self.writer_deadline is None:
            return super().execute(sql, parameters)
        # One original owner/FIFO deadline, without an unbounded native wait.
        # Always try immediately: available commit/rollback may finish expired.
        sqlite3.Connection.execute(self, "PRAGMA busy_timeout=0")
        while True:
            transaction_before = self.in_transaction
            try:
                return super().execute(sql, parameters)
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", None)
                ordinary_busy = (code == sqlite3.SQLITE_BUSY
                                 and (not transaction_before or sql == "COMMIT")
                                 and (not self.in_transaction or sql == "COMMIT"))
                recovery_busy = (code == sqlite3.SQLITE_BUSY_RECOVERY
                                 and not transaction_before and not self.in_transaction)
                if not (ordinary_busy or recovery_busy):
                    raise
                remaining = self.writer_deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(.001 if recovery_busy else .01, remaining))
                if time.monotonic() >= self.writer_deadline:
                    raise


class KeyStore:
    """A small SQLite-backed device-key store with fail-closed reads."""

    def __init__(self, path: str | os.PathLike[str], *, owner_check=None, _defer_open=False,
                 bot_key_ids: frozenset[str] = frozenset()) -> None:
        self._process_id = os.getpid()
        self._check_process()
        self.owner_check = owner_check
        self._bot_key_ids = frozenset(bot_key_ids)
        self._writer_condition = threading.Condition()
        self._writer_queue = deque()
        self._writer_context = threading.local()
        self._batch_cond = threading.Condition()
        self._batch_queue = deque()
        self._batch_leader_active = False
        self._pooled_writer_lock = threading.Lock()
        self._pooled_writer = None
        self._pooled_writer_meta = None
        self._pooled_writer_lease = False
        self._reader_lock = threading.Lock()
        self._pooled_reader = None
        self._pooled_reader_meta = None
        self._pooled_reader_lease = False
        self._pool_enabled = False
        self._pool_finalizer_state: list[Any] = [None, False, None, False]  # [writer, w_lease, reader, r_lease]
        weakref.finalize(self, _finalize_pool_state, self._pool_finalizer_state)
        self.path = Path(path).expanduser().absolute()
        _secure_database(self.path, exists=True)
        self.version = None
        if _defer_open:
            return  # Only the explicit offline conversion opens after both fences.
        try:
            with self._connect() as connection:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in _SUPPORTED_VERSIONS:
                raise KeyStoreError("credential store format is unsupported")
            self.version = version
        except sqlite3.Error as exc:
            raise KeyStoreError("credential store is unavailable") from exc

    def _check_process(self):
        if self._process_id != os.getpid() or _verifier_unavailable:
            raise KeyStoreError('credential store requires a fresh process')

    @classmethod
    def initialize(cls, path: str | os.PathLike[str]) -> "KeyStore":
        target = Path(path).expanduser().absolute()
        with _staged_database(target) as staged:
            created = None
            try:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                descriptor = os.open(staged, flags, 0o600)
                try:
                    created = os.fstat(descriptor)
                    _private_created_descriptor(descriptor)
                finally:
                    os.close(descriptor)
                _secure_database(staged, exists=True, identity=created)
                connection = sqlite3.connect(staged)
                try:
                    connection.executescript("""
                        PRAGMA journal_mode=DELETE;
                        PRAGMA user_version=1;
                        CREATE TABLE keys (
                            key_id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash BLOB NOT NULL,
                            models TEXT NOT NULL, paths TEXT NOT NULL, rpm INTEGER NOT NULL,
                            created_at INTEGER NOT NULL, expires_at INTEGER, revoked_at INTEGER
                        );
                        CREATE TABLE buckets (
                            key_id TEXT PRIMARY KEY, tokens REAL NOT NULL, updated_at REAL NOT NULL
                        );
                        CREATE TABLE audit (
                            id INTEGER PRIMARY KEY AUTOINCREMENT, recorded_at INTEGER NOT NULL,
                            key_id TEXT, request_id TEXT NOT NULL, method TEXT NOT NULL,
                            path TEXT NOT NULL, status INTEGER NOT NULL, elapsed_ms INTEGER NOT NULL
                        );
                        CREATE UNIQUE INDEX keys_token_hash ON keys(token_hash);
                        CREATE INDEX audit_key_id_id ON audit(key_id, id DESC);
                    """)
                finally:
                    connection.close()
                _secure_database(staged, exists=True, identity=created)
                _publish_database(staged, target, created)
                store = cls(target)
                _secure_database(target, exists=True, identity=created)
                store._created_identity = created
                return store
            except (KeyStoreError, OSError, sqlite3.Error) as exc:
                if created is not None:
                    _unlink_created(target, created)
                raise KeyStoreError("credential store could not be initialized") from exc
            finally:
                if created is not None:
                    _unlink_created(staged, created)

    @contextmanager
    def _ownership(self):
        """Own shared-store work before any writer wait or mutation.

        Ordinary reads keep their existing authentication/snapshot semantics.
        Storage ownership cannot be inherited as inference admission.
        """
        self._check_process()
        if getattr(self._writer_context, 'offline_custody', False):
            yield
            return
        owner = getattr(self, "_router_admission", None)
        if owner is None:
            with self._external_ownership():
                yield
            return
        from .admission import RouterAdmissionClosed
        try:
            permit = owner.acquire("maintenance", storage_only=True)
        except RouterAdmissionClosed:
            raise KeyStoreError("credential store is quiesced") from None
        try:
            with permit.bind():
                yield
        finally:
            permit.release()

    @contextmanager
    def _offline_custody(self, server, *, producer_descriptor=None, allow_retained=False, _wal_conversion=False):
        """Own protected storage with actual producer and writer exclusion.

        The operator separately holds legacy producers stopped. These fences
        exclude current native producers/admin writers; a flag is not that hold.
        """
        if (os.name != 'posix' or not server.router_owner_id
                or server.router_owner_roster != (server.router_owner_id,)
                or not server.admission_state_path
                or Path(server.api_keys_path).expanduser().absolute() != self.path
                or getattr(self._writer_context, 'offline_custody', False)):
            raise KeyStoreError('offline router custody is unavailable')
        import fcntl
        state = Path(server.admission_state_path + '.router').expanduser().absolute()
        _secure_directory(state.parent, create=False)
        producer = Path(str(state) + '.lock')
        gate = Path(str(self.path) + '.router-writers.lock')
        with ExitStack() as held:
            for path in (producer, gate):
                if os.path.lexists(path):
                    _secure_database(path, exists=True)
                if path == producer and producer_descriptor is not None:
                    fd = producer_descriptor
                else:
                    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                    held.callback(os.close, fd)
                _private_created_descriptor(fd)
                _secure_database(path, exists=True, identity=os.fstat(fd))
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise KeyStoreError('offline router custody is busy') from None
                if path == gate:
                    gate_identity, gate_bound = os.fstat(fd), bool(os.read(fd, 64))
            marker = Path(str(self.path) + '.router-owner')
            if allow_retained:
                if os.path.lexists(marker):
                    binding = _private_json(marker)
                    _validate_store_binding(binding, self.path, gate_identity)
                    if (binding['owner_id'] != server.router_owner_id
                            or binding['state_path'] != str(state)):
                        raise KeyStoreError('retained router ownership differs')
                    from .container_owner import closure
                    closure(self)  # Retained proof must include a valid durable closure.
                elif gate_bound:
                    raise KeyStoreError('retained router ownership is unavailable')
            elif gate_bound or os.path.lexists(state) or os.path.lexists(marker):
                raise KeyStoreError('retained router ownership requires transfer')
            self.close_pool()
            self._writer_context.offline_custody = True
            self._writer_context.wal_conversion = _wal_conversion
            try:
                with self._connect() as db:
                    self.version = db.execute('PRAGMA user_version').fetchone()[0]
                    if not allow_retained and self.version in (3, 4, 5) and db.execute('SELECT 1 FROM usage_runs LIMIT 1').fetchone():
                        raise KeyStoreError('retained router runs require owner reconciliation')
                yield
            finally:
                del self._writer_context.offline_custody
                del self._writer_context.wal_conversion

    @contextmanager
    def _external_ownership(self):
        """Standalone admin writers join the native producer's platform fence."""
        marker = Path(str(self.path) + ".router-owner")
        if os.name != "posix":
            if os.path.lexists(marker):
                raise KeyStoreError("credential writer ownership is unavailable")
            yield
            return
        import fcntl
        if (getattr(self._writer_context, 'native_reader_custody', None) is not None
                or getattr(self._writer_context, 'offline_custody', False)):
            raise KeyStoreError('credential writer custody is inconsistent')
        gate = Path(str(self.path) + ".router-writers.lock")
        previous = getattr(self._writer_context, 'external_reader_custody', None)
        if previous is not None:
            fd, gate_identity, store_identity, ancestors = previous
            if not os.path.samestat(os.fstat(fd), gate_identity):
                raise KeyStoreError('credential writer custody changed')
            _safe_ancestors(self.path, _proof=ancestors)
            _secure_database(gate, exists=True, identity=gate_identity)
            _secure_database(self.path, exists=True, identity=store_identity)
        if os.path.lexists(gate):
            _secure_database(gate, exists=True)
        descriptor = os.open(gate, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            _private_created_descriptor(descriptor)
            identity = os.fstat(descriptor)
            _secure_database(gate, exists=True, identity=identity)
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if not os.path.lexists(marker):
                if os.read(descriptor, 64):
                    raise KeyStoreError("credential writer ownership is unavailable")
            else:
                binding = _private_json(marker)
                _validate_store_binding(binding, self.path, identity)
                state = _private_json(Path(binding["state_path"]))
                if (type(state) is not dict or set(state) != {"schema", "owner_id", "closure"}
                        or state["schema"] != "router-admission/v1" or state["owner_id"] != binding["owner_id"]
                        or state["closure"] is not None):
                    raise KeyStoreError("credential store is quiesced")
            store_identity = self.path.stat()
            _secure_database(self.path, exists=True, identity=store_identity)
            ancestors = {'ancestors': {}}
            _safe_ancestors(self.path, _proof=ancestors)
            custody = (descriptor, identity, store_identity, ancestors)
            self._writer_context.external_reader_custody = custody
            # The shared lock stays held through the actual SQLite writer wait,
            # commit and cleanup. Closure persists before the owner probes zero.
            try:
                yield
            finally:
                if getattr(self._writer_context, 'external_reader_custody', None) is not custody:
                    raise KeyStoreError('credential writer custody changed')
                if previous is None:
                    del self._writer_context.external_reader_custody
                else:
                    self._writer_context.external_reader_custody = previous
        finally:
            os.close(descriptor)

    def _drop_pooled_writer_locked(self) -> None:
        conn = self._pooled_writer
        lease = self._pooled_writer_lease
        self._pooled_writer = None
        self._pooled_writer_meta = None
        self._pooled_writer_lease = False
        self._pool_finalizer_state[0] = None
        self._pool_finalizer_state[1] = False
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        _release_verifier_lease(lease)

    def _drop_pooled_reader_locked(self) -> None:
        conn = self._pooled_reader
        lease = self._pooled_reader_lease
        self._pooled_reader = None
        self._pooled_reader_meta = None
        self._pooled_reader_lease = False
        self._pool_finalizer_state[2] = None
        self._pool_finalizer_state[3] = False
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        _release_verifier_lease(lease)

    def close_pool(self) -> None:
        """Disable pooling and close any persistent owned-router writer/reader connections."""
        self._pool_enabled = False
        with self._pooled_writer_lock:
            self._drop_pooled_writer_locked()
        with self._reader_lock:
            self._drop_pooled_reader_locked()

    def _acquire_pooled_reader(self, proof: dict):
        """Return a custody-checked persistent query-only WAL connection, or None if unavailable/non-WAL."""
        if not self._pool_enabled:
            return None
        self._check_process()
        conn = self._pooled_reader
        meta = self._pooled_reader_meta
        if conn is not None and meta is not None:
            store_identity, policy = meta
            try:
                _secure_database(self.path, exists=True, identity=store_identity, _proof=proof)
                _secure_sidecars(self.path, _proof=proof)
                if _storage_policy(self.path, _proof=proof) != policy:
                    raise KeyStoreError("credential storage policy changed")
                return conn
            except KeyStoreError:
                self._drop_pooled_reader_locked()
                raise
            except OSError as exc:
                self._drop_pooled_reader_locked()
                raise KeyStoreError("credential store is unavailable") from exc

        lease = _acquire_verifier_lease()
        conn = None
        try:
            header = _secure_database(self.path, exists=True, header=True, _proof=proof)
            _secure_sidecars(self.path, _proof=proof)
            policy = _storage_policy(self.path, _proof=proof)
            wal = _database_wal(header)
            if wal != (policy is not None):
                raise KeyStoreError("credential storage requires offline conversion")
            if policy is None or not wal:
                _release_verifier_lease(lease)
                return None
            flag = _wal_runtime()
            store_identity = os.lstat(self.path)
            _secure_database(self.path, exists=True, identity=store_identity, _proof=proof)
            conn = sqlite3.connect(
                self.path,
                timeout=1.0,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.setconfig(flag, True)
            if conn.getconfig(flag) is not True:
                raise KeyStoreError("credential native checkpoint policy differs")
            conn.execute("PRAGMA busy_timeout=1000")
            conn.execute("PRAGMA query_only=ON")
            if conn.execute("PRAGMA user_version").fetchone()[0] not in _SUPPORTED_VERSIONS:
                raise KeyStoreError("credential store format is unsupported")
            _secure_database(self.path, exists=True, identity=store_identity, _proof=proof)
            _secure_sidecars(self.path, _proof=proof)
            if _storage_policy(self.path, _proof=proof) != policy:
                raise KeyStoreError("credential storage policy changed")
        except OSError as exc:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            _release_verifier_lease(lease)
            raise KeyStoreError("credential store is unavailable") from exc
        except BaseException:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            _release_verifier_lease(lease)
            raise
        self._pooled_reader = conn
        self._pooled_reader_meta = (store_identity, policy)
        self._pooled_reader_lease = lease
        self._pool_finalizer_state[2] = conn
        self._pool_finalizer_state[3] = lease
        return conn

    def run_read_tx(self, fn):
        """Execute ``fn(db)`` inside a read transaction, using the pooled WAL reader when active."""
        if self._can_use_router_pool():
            with self._reader_lock, _verifier_epoch():
                proof = {'objects': {}, 'ancestors': {}}
                try:
                    with self._reader_custody(_proof=proof):
                        connection = self._acquire_pooled_reader(proof)
                        if connection is not None:
                            prev_factory = connection.row_factory
                            try:
                                connection.execute("BEGIN")
                                try:
                                    return fn(connection)
                                finally:
                                    if connection.in_transaction:
                                        try:
                                            connection.execute("ROLLBACK")
                                        except Exception:
                                            self._drop_pooled_reader_locked()
                            except sqlite3.Error:
                                self._drop_pooled_reader_locked()
                                raise
                            finally:
                                if self._pooled_reader is connection:
                                    connection.row_factory = prev_factory
                finally:
                    primary_error = sys.exc_info()[0] is not None
                    close_error = None
                    for descriptor in proof['objects'].values():
                        try:
                            _close_verifier(descriptor)
                        except OSError as exc:
                            close_error = exc
                            global _verifier_unavailable
                            _verifier_unavailable = True
                    if close_error is not None and not primary_error:
                        raise KeyStoreError('credential verifier cleanup failed') from close_error
        with self._connect() as connection:
            connection.execute("BEGIN")
            try:
                return fn(connection)
            finally:
                if connection.in_transaction:
                    try:
                        connection.execute("ROLLBACK")
                    except Exception:
                        pass

    def _can_use_router_pool(self) -> bool:
        return (
            getattr(self, "_pool_enabled", False)
            and getattr(self, "_router_admission", None) is not None
            and not getattr(self._writer_context, "offline_custody", False)
            and getattr(self._writer_context, "external_reader_custody", None) is None
            and getattr(self._writer_context, "native_reader_custody", None) is None
            and type(self)._connect is KeyStore._connect
            and "_connect" not in self.__dict__
        )

    def _acquire_pooled_writer(self, deadline: float, proof: dict):
        """Return a custody-checked persistent WAL writer connection, or None if disabled/non-WAL."""
        if not self._pool_enabled:
            return None, 0
        self._check_process()
        conn = self._pooled_writer
        meta = self._pooled_writer_meta
        if conn is not None and meta is not None:
            store_identity, policy = meta
            try:
                _secure_database(self.path, exists=True, identity=store_identity, _proof=proof)
                wal_bytes = _secure_sidecars(self.path, _proof=proof)
                if _storage_policy(self.path, _proof=proof) != policy:
                    raise KeyStoreError("credential storage policy changed")
                if wal_bytes > _MAX_WAL_BYTES:
                    raise KeyStoreError("credential WAL capacity requires offline maintenance")
                conn.writer_deadline = deadline
                return conn, wal_bytes
            except KeyStoreError:
                self._drop_pooled_writer_locked()
                raise
            except OSError as exc:
                self._drop_pooled_writer_locked()
                raise KeyStoreError("credential store is unavailable") from exc

        lease = _acquire_verifier_lease()
        conn = None
        try:
            header = _secure_database(self.path, exists=True, header=True, _proof=proof)
            wal_bytes = _secure_sidecars(self.path, _proof=proof)
            policy = _storage_policy(self.path, _proof=proof)
            if policy is None or not _database_wal(header):
                _release_verifier_lease(lease)
                return None, wal_bytes
            if wal_bytes > _MAX_WAL_BYTES:
                raise KeyStoreError("credential WAL capacity requires offline maintenance")
            flag = _wal_runtime()
            remaining = max(0.05, deadline - time.monotonic())
            store_identity = os.lstat(self.path)
            _secure_database(self.path, exists=True, identity=store_identity, _proof=proof)
            conn = sqlite3.connect(
                self.path,
                timeout=remaining,
                isolation_level=None,
                factory=_WriterConnection,
                check_same_thread=False,
            )
            conn.writer_deadline = deadline
            conn.setconfig(flag, True)
            if conn.getconfig(flag) is not True:
                raise KeyStoreError("credential native checkpoint policy differs")
            conn.execute("PRAGMA busy_timeout=" + str(max(1, int(remaining * 1000))))
            conn.execute("PRAGMA synchronous=FULL")
            if (conn.execute("PRAGMA synchronous").fetchone() != (2,)
                    or conn.execute("PRAGMA wal_autocheckpoint").fetchone() != (1000,)):
                raise KeyStoreError("credential durability policy differs")
            if conn.execute("PRAGMA user_version").fetchone()[0] not in _SUPPORTED_VERSIONS:
                raise KeyStoreError("credential store format is unsupported")
            if conn.execute("PRAGMA journal_size_limit=0").fetchone() != (0,):
                raise KeyStoreError("credential WAL retention policy differs")
            _secure_database(self.path, exists=True, identity=store_identity, _proof=proof)
            _secure_sidecars(self.path, _proof=proof)
            if _storage_policy(self.path, _proof=proof) != policy:
                raise KeyStoreError("credential storage policy changed")
        except OSError as exc:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            _release_verifier_lease(lease)
            raise KeyStoreError("credential store is unavailable") from exc
        except BaseException:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            _release_verifier_lease(lease)
            raise
        self._pooled_writer = conn
        self._pooled_writer_meta = (store_identity, policy)
        self._pooled_writer_lease = lease
        self._pool_finalizer_state[0] = conn
        self._pool_finalizer_state[1] = lease
        return conn, wal_bytes

    def run_write_tx(self, fn):
        """Execute ``fn(db)`` inside a write transaction, using group commit in owned WAL mode."""
        if not self._can_use_router_pool():
            with self._write() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    result = fn(connection)
                    if connection.in_transaction:
                        connection.execute("COMMIT")
                    return result
                except BaseException:
                    if connection.in_transaction:
                        try:
                            connection.execute("ROLLBACK")
                        except Exception:
                            pass
                    raise

        with self._ownership():
            done = threading.Event()
            box: list[Any] = []
            state = [0]  # 0=pending, 1=dispatched, 2=cancelled
            item = (fn, done, box, state)
            deadline = time.monotonic() + _ROUTER_WRITER_WAIT_SECONDS
            batch = None

            with self._batch_cond:
                self._batch_queue.append(item)
                while not done.is_set():
                    if not self._batch_leader_active and state[0] == 0:
                        # Take the leader baton for ONE batch containing our own item,
                        # then hand off immediately so no request thread starves.
                        self._batch_leader_active = True
                        picked = []
                        while self._batch_queue and len(picked) < _ROUTER_BATCH_MAX:
                            queued = self._batch_queue.popleft()
                            if queued[3][0] == 2:
                                continue
                            queued[3][0] = 1
                            picked.append(queued)
                        if state[0] == 0:
                            try:
                                self._batch_queue.remove(item)
                            except ValueError:
                                pass
                            else:
                                state[0] = 1
                                picked.append(item)
                        batch = picked
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        if state[0] == 0:
                            state[0] = 2
                            try:
                                self._batch_queue.remove(item)
                            except ValueError:
                                pass
                            raise KeyStoreError("credential writer wait expired")
                        # Already dispatched to SQLite by the current leader; wait for
                        # its bounded commit/rollback rather than reporting a false error.
                        self._batch_cond.wait(timeout=0.05)
                        continue
                    self._batch_cond.wait(timeout=min(remaining, 0.05))

            if batch is not None:
                try:
                    self._execute_group_batch(batch)
                finally:
                    with self._batch_cond:
                        self._batch_leader_active = False
                        self._batch_cond.notify_all()

        status, payload = box[0]
        if status == "err":
            raise payload
        return payload

    def _execute_group_batch(self, batch: list[tuple[Any, threading.Event, list[Any], list[int]]]) -> None:
        non_wal = False
        try:
            deadline = time.monotonic() + _ROUTER_WRITER_WAIT_SECONDS
            ticket = object()
            with self._writer_condition:
                self._writer_queue.append(ticket)
                try:
                    while self._writer_queue[0] is not ticket:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise KeyStoreError("credential writer wait expired")
                        self._writer_condition.wait(remaining)
                except BaseException:
                    self._writer_queue.remove(ticket)
                    self._writer_condition.notify_all()
                    raise
            try:
                with self._pooled_writer_lock, _verifier_epoch():
                    proof = {'objects': {}, 'ancestors': {}}
                    try:
                        with self._reader_custody(_proof=proof):
                            conn, wal_bytes = self._acquire_pooled_writer(deadline, proof)
                            if conn is None:
                                non_wal = True
                            else:
                                outcomes: list[tuple[str, Any]] = []
                                conn.execute("BEGIN IMMEDIATE")
                                try:
                                    for idx, (fn, _done, _box, _state) in enumerate(batch):
                                        sp = f"anvil_gc_{idx}"
                                        conn.execute(f"SAVEPOINT {sp}")
                                        prev_factory = conn.row_factory
                                        try:
                                            res = fn(conn)
                                            conn.execute(f"RELEASE SAVEPOINT {sp}")
                                            outcomes.append(("ok", res))
                                        except BaseException as exc:
                                            try:
                                                conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                                                conn.execute(f"RELEASE SAVEPOINT {sp}")
                                            except Exception:
                                                raise exc
                                            outcomes.append(("err", exc))
                                        finally:
                                            conn.row_factory = prev_factory
                                    conn.execute("COMMIT")
                                except BaseException:
                                    if conn.in_transaction:
                                        try:
                                            conn.execute("ROLLBACK")
                                        except Exception:
                                            pass
                                    self._drop_pooled_writer_locked()
                                    raise
                                # Deliver committed outcomes immediately before passive WAL maintenance
                                # so a post-commit checkpoint error never misreports committed writes.
                                for (_fn, done, box, _state), outcome in zip(batch, outcomes):
                                    box.append(outcome)
                                    done.set()
                                if wal_bytes >= _WAL_CHECKPOINT_BYTES:
                                    try:
                                        conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                                    except sqlite3.Error:
                                        self._drop_pooled_writer_locked()
                    finally:
                        _release_proof(proof)
            finally:
                with self._writer_condition:
                    self._writer_queue.popleft()
                    self._writer_condition.notify_all()
            if non_wal:
                # Non-WAL or closed-pool store: execute each callback via standard _write()
                # outside _writer_condition and _writer_queue.
                for fn, done, box, _state in batch:
                    try:
                        with self._write() as db:
                            db.execute("BEGIN IMMEDIATE")
                            try:
                                res = fn(db)
                                if db.in_transaction:
                                    db.execute("COMMIT")
                            except BaseException:
                                if db.in_transaction:
                                    try:
                                        db.execute("ROLLBACK")
                                    except Exception:
                                        pass
                                raise
                        box.append(("ok", res))
                    except BaseException as exc:
                        box.append(("err", exc))
                    finally:
                        done.set()
        except BaseException as exc:
            for _fn, done, box, _state in batch:
                if not box:
                    box.append(("err", exc))
                    done.set()

    @contextmanager
    def _write(self):
        # SQLite's busy handler does not fairly order local connections. Queue
        # the producer's writers before connection setup too: its PRAGMAs can
        # otherwise starve behind another writer before BEGIN IMMEDIATE.
        with self._ownership():
            deadline = time.monotonic() + _WRITER_WAIT_SECONDS
            ticket = object()
            with self._writer_condition:
                self._writer_queue.append(ticket)
                try:
                    while self._writer_queue[0] is not ticket:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise KeyStoreError("credential writer wait expired")
                        self._writer_condition.wait(remaining)
                except BaseException:
                    self._writer_queue.remove(ticket)
                    self._writer_condition.notify_all()
                    raise
            self._writer_context.deadline = deadline
            try:
                with self._connect() as connection:
                    yield connection
            finally:
                del self._writer_context.deadline
                with self._writer_condition:
                    self._writer_queue.popleft()
                    self._writer_condition.notify_all()

    @contextmanager
    def _reader_custody(self, *, _proof=None):
        """Read leases exclude mode conversion without granting admission."""
        borrowed = getattr(self._writer_context, 'external_reader_custody', None)
        if borrowed is not None and (getattr(self._writer_context, 'offline_custody', False)
                                    or getattr(self._writer_context, 'native_reader_custody', None) is not None):
            raise KeyStoreError('credential reader custody is inconsistent')
        if os.name != 'posix' or getattr(self._writer_context, 'offline_custody', False):
            yield
            return
        gate = Path(str(self.path) + '.router-writers.lock')
        native = getattr(self._writer_context,'native_reader_custody',None)
        if native is not None:
            descriptor, gate_identity, store_identity = native
            if not os.path.samestat(os.fstat(descriptor),gate_identity):
                raise KeyStoreError('native reader custody changed')
            _secure_database(gate,exists=True,identity=gate_identity,_proof=_proof)
            _secure_database(self.path,exists=True,identity=store_identity,_proof=_proof)
            yield
            return
        import fcntl
        if not os.path.lexists(gate):
            if (borrowed is not None or os.path.lexists(Path(str(self.path) + '.sqlite-policy'))
                    or os.path.lexists(Path(str(self.path) + '.router-owner'))):
                raise KeyStoreError('credential reader custody unavailable')
            # Standalone DELETE snapshots stay immutable. Legacy unbound
            # consumers require the separate physical maintenance hold before
            # the offline owner creates the gate and opts into WAL.
            yield
            return
        _secure_database(gate, exists=True, _proof=_proof)
        if borrowed is None:
            descriptor = os.open(gate, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        else:
            descriptor, identity, store_identity, ancestors = borrowed
            if not os.path.samestat(os.fstat(descriptor), identity):
                raise KeyStoreError('credential reader custody changed')
            _safe_ancestors(self.path, _proof=ancestors)
            _secure_database(self.path, exists=True, identity=store_identity, _proof=_proof)
        try:
            _private_created_descriptor(descriptor)
            if borrowed is None:
                identity = os.fstat(descriptor)
            _secure_database(gate, exists=True, identity=identity, _proof=_proof)
            if borrowed is None:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise KeyStoreError('credential storage custody is busy') from None
            marker = Path(str(self.path) + '.router-owner')
            if os.path.lexists(marker):
                _validate_store_binding(_private_json(marker, _proof=_proof), self.path, identity)
            elif os.read(descriptor, 64):
                raise KeyStoreError('credential reader custody unavailable')
            try:
                yield
            finally:
                if borrowed is not None:
                    _safe_ancestors(self.path, _proof=ancestors)
                    _secure_database(gate, exists=True, identity=identity, _proof=_proof)
            if borrowed is None:
                _secure_database(gate, exists=True, identity=identity, _proof=_proof)
        finally:
            if borrowed is None:
                os.close(descriptor)

    @contextmanager
    def _connect(self):
        global _verifier_unavailable
        self._check_process()
        with _verifier_epoch():
            proof = {'objects': {}, 'ancestors': {}}
            try:
                with self._reader_custody(_proof=proof), self._open_connection(_proof=proof) as connection:
                    yield connection
            finally:
                if proof is not None:
                    primary_error = sys.exc_info()[0] is not None
                    close_error = None
                    for descriptor in proof['objects'].values():
                        try:
                            _close_verifier(descriptor)
                        except OSError as exc:
                            close_error = exc
                            _verifier_unavailable = True
                    if close_error is not None and not primary_error:
                        raise KeyStoreError('credential verifier cleanup failed') from close_error

    @contextmanager
    def _open_connection(self, *, _proof=None):
        header = _secure_database(self.path, exists=True, header=True, _proof=_proof)
        wal_bytes = _secure_sidecars(self.path, _proof=_proof)  # Before SQLite may recover a hot journal.
        policy = _storage_policy(self.path, _proof=_proof)
        converting = bool(getattr(self._writer_context, 'wal_conversion', False)
                          and getattr(self._writer_context, 'offline_custody', False))
        wal = _database_wal(header)
        if not converting and wal != (policy is not None):
            raise KeyStoreError('credential storage requires offline conversion')
        flag = _wal_runtime() if policy is not None or converting else None
        deadline = getattr(self._writer_context, "deadline", None)
        if (deadline is not None and policy is not None and wal_bytes > _MAX_WAL_BYTES
                and not getattr(self._writer_context, 'offline_custody', False)):
            # Refuse new owned mutations, preserving read/consistent backup and
            # the explicitly fenced maintenance checkpoint recovery path.
            raise KeyStoreError('credential WAL capacity requires offline maintenance')
        def remaining():
            value = 1.0 if deadline is None else deadline - time.monotonic()
            if value <= 0:
                raise KeyStoreError("credential writer wait expired")
            return value
        # SQLite opens the named path, not our descriptor. A replaced named
        # ancestor must refuse even when anchored leaf checks saw the old tree.
        if _proof is not None:
            _secure_database(self.path, exists=True, _proof=_proof)
        connection = sqlite3.connect(self.path, timeout=remaining(), isolation_level=None,
                                     factory=_WriterConnection)
        connection.writer_deadline = deadline
        try:
            if flag is not None:
                connection.setconfig(flag, True)
                if connection.getconfig(flag) is not True:
                    raise KeyStoreError('credential native checkpoint policy differs')
            def bound_wait():
                connection.execute("PRAGMA busy_timeout=" + str(max(1, int(remaining() * 1000))))
            bound_wait()
            connection.execute("PRAGMA synchronous=FULL")
            if flag is not None:
                if (connection.execute('PRAGMA synchronous').fetchone() != (2,)
                        or connection.execute('PRAGMA wal_autocheckpoint').fetchone() != (1000,)):
                    raise KeyStoreError('credential durability policy differs')
            bound_wait()
            if connection.execute("PRAGMA user_version").fetchone()[0] not in _SUPPORTED_VERSIONS:
                raise KeyStoreError("credential store format is unsupported")
            bound_wait()  # Queue/setup time cannot become a second SQLite wait.
            _secure_database(self.path, exists=True, _proof=_proof)
            _secure_sidecars(self.path, _proof=_proof)
            if _storage_policy(self.path, _proof=_proof) != policy:
                raise KeyStoreError('credential storage policy changed')
            if policy is not None and deadline is not None:
                # Short-lived connections with NO_CKPT_ON_CLOSE can keep
                # appending despite the default autocheckpoint setting. Recycle
                # committed frames before the independent hard capacity veto.
                if connection.execute('PRAGMA journal_size_limit=0').fetchone() != (0,):
                    raise KeyStoreError('credential WAL retention policy differs')
                if wal_bytes >= _WAL_CHECKPOINT_BYTES:
                    connection.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
                    remaining()  # Checkpoint time shares the original writer deadline.
                    _secure_database(self.path, exists=True, _proof=_proof)
                    _secure_sidecars(self.path, _proof=_proof)
                    if _storage_policy(self.path, _proof=_proof) != policy:
                        raise KeyStoreError('credential storage policy changed')
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _metadata(row: sqlite3.Row | tuple[Any, ...]) -> dict[str, Any]:
        key_id, name, models, paths, rpm, created_at, expires_at, revoked_at = row
        if (not isinstance(key_id, str) or _KEY_ID_RE.fullmatch(key_id) is None
                or not isinstance(name, str) or not name or len(name) > 128
                or type(rpm) is not int or isinstance(rpm, bool) or not 1 <= rpm <= 100_000
                or type(created_at) is not int or isinstance(created_at, bool) or created_at < 0
                or (expires_at is not None and (type(expires_at) is not int or isinstance(expires_at, bool)))
                or (revoked_at is not None and (type(revoked_at) is not int or isinstance(revoked_at, bool)))):
            raise KeyStoreError("credential store contains invalid key metadata")
        grants_models, grants_paths = _stored_grants(models, paths)
        return {
            "key_id": key_id, "name": name, "models": list(grants_models),
            "paths": list(grants_paths), "rpm": rpm, "created_at": created_at,
            "expires_at": expires_at, "revoked_at": revoked_at,
        }

    @staticmethod
    def _grants(
        models: list[str], paths: list[str], *, strict_case: bool = False
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        if not isinstance(models, list) or not models or len(models) > 64:
            raise KeyStoreError("at least one model grant is required")
        if any(
            not isinstance(model, str) or not model.strip() or len(model) > 128
            or "*" in model or any(unicodedata.category(char).startswith("C") for char in model)
            for model in models
        ):
            raise KeyStoreError("invalid model grants")
        granted_models = tuple(model.strip() for model in models)
        if len(set(granted_models)) != len(granted_models):
            raise KeyStoreError("model grants must be unique")
        usable = _POST_PATHS | {_REALTIME_PATH}
        if not isinstance(paths, list) or not paths or len(paths) > len(usable) + 1:
            raise KeyStoreError("at least one POST or realtime path grant is required")
        if any(not isinstance(path, str) for path in paths) or any(path not in usable | {_MODELS_PATH} for path in paths):
            raise KeyStoreError("invalid path grants")
        granted = tuple(dict.fromkeys(paths))
        if len(granted) != len(paths) or not any(path in usable for path in granted):
            raise KeyStoreError("at least one POST or realtime path grant is required")
        # Chat and memory aliases are matched case-insensitively on write paths;
        # stored rows stay readable via strict_case=False, and exact-case route
        # paths (purpose/audio/realtime) preserve case-sensitive uniqueness.
        if strict_case and not (set(granted) & _EXACT_CASE_PATHS):
            if len({model.lower() for model in granted_models}) != len(granted_models):
                raise KeyStoreError("model grants must be unique")
        return granted_models, tuple(dict.fromkeys((_MODELS_PATH, *granted)))

    def create(self, name: str, models: list[str], paths: list[str], rpm: int = 60,
               expires_days: int | None = None, *, owner=None, _secret=None,
               tailscale_verifier: bytes | None = None) -> tuple[dict[str, Any], str]:
        if tailscale_verifier is not None and (type(tailscale_verifier) is not bytes
                or len(tailscale_verifier) != 32 or owner is not None or _secret is not None):
            raise KeyStoreError("Tailscale binding requires a new device key")
        if (not isinstance(name, str) or not name.strip() or len(name) > 128
                or any(unicodedata.category(char).startswith("C") for char in name)):
            raise KeyStoreError("invalid key name")
        grants_models, grants_paths = self._grants(models, paths, strict_case=True)
        if tailscale_verifier is not None:
            _require_memory_grants(grants_models, grants_paths)
        if type(rpm) is not int or not 1 <= rpm <= 100_000:
            raise KeyStoreError("rpm must be an integer from 1 to 100000")
        if expires_days is not None and (type(expires_days) is not int or not 1 <= expires_days <= 3650):
            raise KeyStoreError("expires_days must be an integer from 1 to 3650")
        now = int(time.time())
        expires_at = now + expires_days * 86400 if expires_days is not None else None
        # Native onboarding durably saves its random token before this write,
        # so a lost pipe response can be recovered by normal authentication.
        if _secret is not None and (not isinstance(_secret, str) or re.fullmatch(r"ask_[A-Za-z0-9_-]{43}", _secret) is None):
            raise KeyStoreError("invalid protected onboarding credential")
        if tailscale_verifier is None:
            secret = _secret if _secret is not None else "ask_" + secrets.token_urlsafe(32)
            digest = _token_digest(secret, tailscale_bound=False)
        else:
            secret, digest = "", tailscale_verifier
        for _ in range(4 if tailscale_verifier is None else 1):
            key_id = "key_" + secrets.token_hex(8) if tailscale_verifier is None else _tailscale_key_id(digest)
            try:
                with self._write() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    if owner is not None:
                        from .connect_keys import authorize_creation
                        authorize_creation(connection, owner, grants_models, grants_paths, rpm, expires_days)
                    count = connection.execute("SELECT COUNT(*) FROM keys").fetchone()[0]
                    if count >= _MAX_KEYS:
                        connection.execute(
                            "DELETE FROM buckets WHERE key_id IN "
                            "(SELECT key_id FROM keys WHERE revoked_at IS NOT NULL OR expires_at <= ?)",
                            (now,),
                        )
                        connection.execute(
                            "DELETE FROM keys WHERE revoked_at IS NOT NULL OR expires_at <= ?", (now,)
                        )
                        count = connection.execute("SELECT COUNT(*) FROM keys").fetchone()[0]
                        if count >= _MAX_KEYS:
                            raise KeyStoreError("credential store key limit reached")
                    connection.execute(
                        "INSERT INTO keys VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                        (key_id, name.strip(), digest, json.dumps(grants_models), json.dumps(grants_paths), rpm, now, expires_at),
                    )
                    if owner is not None:
                        connection.execute("DELETE FROM connect_key_owners WHERE key_id NOT IN (SELECT key_id FROM keys) AND key_id NOT IN (SELECT key_id FROM audit)")
                        connection.execute("INSERT INTO connect_key_owners VALUES (?, ?, ?, ?, ?)", (key_id, *owner))
                    connection.execute("COMMIT")
                return ({"key_id": key_id, "name": name.strip(), "models": list(grants_models),
                         "paths": list(grants_paths), "rpm": rpm, "created_at": now,
                         "expires_at": expires_at, "revoked_at": None}, secret)
            except sqlite3.IntegrityError:
                continue
            except sqlite3.Error as exc:
                raise KeyStoreError("credential store is unavailable") from exc
        raise KeyStoreError("credential key allocation failed")

    @staticmethod
    def _bound_actor(connection, key_id):
        """Validate the current ordinary binding without serializing its grants."""
        from .identity import Actor
        binding = connection.execute("SELECT kind,owner_id,revision FROM key_owner_bindings WHERE key_id=?", (key_id,)).fetchone()
        return Actor("unattributed") if binding is None else Actor(*binding)

    def _caller_candidate(self, connection, key_id, now, *, snapshot=False):
        """Read authority together and build a bounded caller snapshot on request."""
        row = connection.execute(
            "SELECT key_id,name,models,paths,rpm,created_at,expires_at,revoked_at FROM keys WHERE key_id=?",
            (key_id,),
        ).fetchone()
        if row is None:
            return None
        metadata = self._metadata(row)
        if key_id.startswith("key_ts_"):
            _require_memory_grants(metadata["models"], metadata["paths"])
        if metadata["revoked_at"] is not None or (metadata["expires_at"] is not None and metadata["expires_at"] <= int(now)):
            return None
        policy = {name: tuple(metadata[name]) if name in {"models", "paths"} else metadata[name]
                  for name in ("models", "paths", "rpm", "created_at", "expires_at")}
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        owner = None
        if version in (2, 3, 4, 5):
            from .connect_keys import owned_account
            binding, account = owned_account(connection, key_id)
            if binding is not None:
                owner = binding[:3]
        is_bot = owner is None and key_id.startswith("key_ts_") and key_id in self._bot_key_ids
        if not snapshot:
            return Principal(key_id, policy["models"], policy["paths"], owner, is_bot=is_bot)
        from .identity import Actor, CallerSnapshot, EffectiveGrant, _digest, connect_reference
        if owner is not None:
            actor = Actor("human", binding[0], binding[3], binding[1], binding[2])
            grant = EffectiveGrant("connect", reference=connect_reference(*binding), revision=binding[3],
                owner=binding[0], generation=binding[1], epoch=binding[2], approval_revision=binding[3],
                account_models=tuple(account["models"]), account_paths=tuple(account["paths"]),
                account_rpm=account["rpm"], account_expires_days=account["expires_days"], **policy)
            return Principal(key_id, policy["models"], policy["paths"], owner,
                             CallerSnapshot(key_id, actor, grant, "owned_human"))
        actor = self._bound_actor(connection, key_id) if version in (3, 4, 5) else Actor("unattributed")
        grant = EffectiveGrant("key_policy", reference=key_id, policy_digest=_digest(policy), **policy)
        caller = CallerSnapshot(key_id, actor, grant, "unbound" if actor.kind == "unattributed" else "owned_" + actor.kind)
        return Principal(key_id, policy["models"], policy["paths"], owner, caller, is_bot=is_bot)

    def _workflow_candidate(self, key_id):
        """Read a current Connect memory grant in one local read transaction."""
        from .connect_keys import Denied
        try:
            with self._connect() as connection:
                connection.execute("BEGIN")
                principal = self._caller_candidate(connection, key_id, time.time(), snapshot=True)
                connection.execute("COMMIT")
        except (sqlite3.Error, Denied, ValueError, TypeError):
            raise KeyStoreError("workflow credential unavailable") from None
        if principal is None or principal.caller_snapshot is None or not principal.allows_path("POST", "/v1/memory/mcp"):
            raise KeyStoreError("workflow credential unavailable")
        human = (not principal.is_bot and principal.owner is not None
                 and principal.caller_snapshot.actor.kind == "human"
                 and principal.caller_snapshot.grant.kind == "connect" and principal.allows_model("memory.user"))
        bot = (principal.is_bot and principal.owner is None and principal.key_id.startswith("key_ts_")
               and principal.caller_snapshot.grant.kind == "key_policy"
               and any(model.lower().startswith("memory.") and model.lower() != "memory.imported" for model in principal.models))
        if not (human or bot):
            raise KeyStoreError("workflow credential unavailable")
        return principal

    @staticmethod
    def _workflow_digest(principal):
        from .identity import _digest
        return _digest(principal.caller_snapshot.to_dict())

    def workflow_binding(self, principal):
        """Bind an admitted human credential to its current local grant snapshot."""
        if (type(principal) is not Principal or type(principal.key_id) is not str
                or _KEY_ID_RE.fullmatch(principal.key_id) is None or len(principal.key_id) > 63):
            raise KeyStoreError("workflow credential unavailable")
        current = self._workflow_candidate(principal.key_id)
        if current.is_bot:
            raise KeyStoreError("workflow credential unavailable")
        if ((principal.owner, principal.models, principal.paths, principal.is_bot) !=
                (current.owner, current.models, current.paths, current.is_bot)
                or (principal.caller_snapshot is not None and principal.caller_snapshot != current.caller_snapshot)):
            raise KeyStoreError("workflow credential unavailable")
        return current.key_id + "." + self._workflow_digest(current)

    def workflow_author(self, binding):
        """Resolve only the exact still-current local snapshot; caller rechecks identity."""
        if type(binding) is not str or len(binding) > 128:
            raise KeyStoreError("workflow credential unavailable")
        match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]{0,62})\.([0-9a-f]{64})", binding)
        if match is None:
            raise KeyStoreError("workflow credential unavailable")
        principal = self._workflow_candidate(match.group(1))
        if principal.is_bot or not hmac.compare_digest(match.group(2), self._workflow_digest(principal)):
            raise KeyStoreError("workflow credential unavailable")
        return principal

    def workflow_bot_binding(self, principal, context):
        """Bind a verified bot key snapshot to its exact enrolled node and workflow."""
        from .identity import _digest
        if type(principal) is not Principal or type(context) is not dict or principal.caller_snapshot is None:
            raise KeyStoreError("workflow credential unavailable")
        current = self._workflow_candidate(principal.key_id)
        if (not current.is_bot or (principal.models, principal.paths, principal.is_bot) !=
                (current.models, current.paths, current.is_bot)
                or principal.caller_snapshot != current.caller_snapshot):
            raise KeyStoreError("workflow credential unavailable")
        return current.key_id + "." + _digest({"caller": current.caller_snapshot.to_dict(), "bot": context})

    def workflow_bot_author(self, binding, context):
        """Resolve the still-current bot key for an already witnessed binding."""
        from .identity import _digest
        if type(binding) is not str or type(context) is not dict:
            raise KeyStoreError("workflow credential unavailable")
        match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]{0,62})\.([0-9a-f]{64})", binding)
        if match is None:
            raise KeyStoreError("workflow credential unavailable")
        current = self._workflow_candidate(match.group(1))
        digest = _digest({"caller": current.caller_snapshot.to_dict(), "bot": context})
        if not current.is_bot or not hmac.compare_digest(match.group(2), digest):
            raise KeyStoreError("workflow credential unavailable")
        return current

    def bind_owner(self, key_id, kind, owner_id, expected_revision, *, dry_run=False):
        """Operator-only ordinary-key binding CAS; grants are unchanged."""
        from .identity import Actor
        if (not isinstance(key_id, str) or _KEY_ID_RE.fullmatch(key_id) is None
                or type(expected_revision) is not int or not 0 <= expected_revision < 2**53-1):
            raise KeyStoreError("invalid owner binding")
        if type(dry_run) is not bool:
            raise KeyStoreError("invalid owner binding")
        actor = Actor(kind, owner_id, expected_revision + 1)
        if actor.kind not in {"human", "service"}:
            raise KeyStoreError("invalid owner binding")
        try:
            with self._write() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute("PRAGMA user_version").fetchone()[0] not in (4, 5):
                    raise KeyStoreError("owner binding requires accounting migration")
                principal = self._caller_candidate(connection, key_id, time.time())
                if principal is None or principal.owner is not None or key_id.startswith("key_ts_"):
                    raise KeyStoreError("ordinary credential key is unavailable")
                current = self._bound_actor(connection, key_id).binding_revision or 0
                if current != expected_revision:
                    raise KeyStoreError("admission_policy_changed")
                if dry_run:
                    connection.execute("ROLLBACK")
                    return actor
                connection.execute("INSERT INTO key_owner_bindings VALUES (?,?,?,?) ON CONFLICT(key_id) DO UPDATE SET kind=excluded.kind,owner_id=excluded.owner_id,revision=excluded.revision",
                                   (key_id, kind, owner_id, actor.binding_revision))
                connection.execute("COMMIT")
            return actor
        except sqlite3.Error:
            raise KeyStoreError("owner binding is unavailable") from None

    def grant_models(self, key_id, models, expected, routable, *, dry_run=False):
        """Operator-only additive model grants on one live ordinary key.

        ``expected`` is the key's full current model list (compare-and-swap) and
        every added name must be in ``routable``. Paths, rate and expiry are
        unchanged. The result carries both policy digests because the store
        keeps only the current policy.
        """
        if (not isinstance(key_id, str) or _KEY_ID_RE.fullmatch(key_id) is None
                or not isinstance(models, list) or not models or not isinstance(expected, list)
                or not isinstance(routable, frozenset) or type(dry_run) is not bool):
            raise KeyStoreError("invalid model grant request")
        try:
            with self._write() as connection:
                connection.execute("BEGIN IMMEDIATE")
                now = time.time()  # One clock for both reads: a key cannot expire between them.
                before = self._caller_candidate(connection, key_id, now, snapshot=True)
                if before is None or before.owner is not None or key_id.startswith("key_ts_"):
                    raise KeyStoreError("ordinary credential key is unavailable")
                if list(before.models) != expected:
                    raise KeyStoreError("admission_policy_changed")
                granted, granted_paths = self._grants([*expected, *models], list(before.paths))
                added = granted[len(expected):]
                if not (set(granted_paths) & _EXACT_CASE_PATHS):
                    existing_lower = {model.lower() for model in expected}
                    added_lower = [model.lower() for model in added]
                    if len(set(added_lower)) != len(added_lower) or any(
                        name in existing_lower for name in added_lower
                    ):
                        raise KeyStoreError("model grants must be unique")
                if not routable.issuperset(added):
                    raise KeyStoreError("model grant is not routable")
                connection.execute("UPDATE keys SET models=? WHERE key_id=?", (json.dumps(granted), key_id))
                after = self._caller_candidate(connection, key_id, now, snapshot=True)
                connection.execute("ROLLBACK" if dry_run else "COMMIT")
        except sqlite3.Error:
            raise KeyStoreError("model grant is unavailable") from None
        return {"key_id": key_id, "dry_run": dry_run,
                "models_before": list(before.models), "models_after": list(after.models),
                "policy_digest_before": before.caller_snapshot.grant.policy_digest,
                "policy_digest_after": after.caller_snapshot.grant.policy_digest}

    def _authenticate_in_transaction(self, connection, token, *, snapshot=False, include_tailscale=False):
        """Read token and grants in the caller's already-owned transaction."""
        if type(snapshot) is not bool or type(include_tailscale) is not bool or not connection.in_transaction:
            raise KeyStoreError("invalid authentication request")
        if not isinstance(token, str) or not 40 <= len(token) <= 128:
            return None
        tailscale_bound = _TAILSCALE_TOKEN.fullmatch(token) is not None
        if tailscale_bound and not include_tailscale:
            return None
        digest = _token_digest(token, tailscale_bound=tailscale_bound)
        rows = connection.execute(
            "SELECT key_id, token_hash FROM keys WHERE token_hash = ? LIMIT 2", (digest,)
        ).fetchall()
        if not rows:
            return None
        if len(rows) != 1:
            raise KeyStoreError("credential store contains duplicate token hashes")
        key_id, stored = rows[0]
        if (not isinstance(key_id, str) or _KEY_ID_RE.fullmatch(key_id) is None
                or key_id.startswith("key_ts_") != tailscale_bound
                or not isinstance(stored, bytes) or len(stored) != 32 or not hmac.compare_digest(stored, digest)):
            raise KeyStoreError("credential store token index is invalid")
        from .connect_keys import Denied
        try:
            return self._caller_candidate(connection, key_id, time.time(), snapshot=snapshot)
        except Denied:
            return None

    def authenticate(self, token: str, *, check_owner=True, snapshot=False, include_tailscale=False) -> Principal | None:
        """Authenticate complete grants and optionally return a bounded caller snapshot."""
        if type(snapshot) is not bool or type(include_tailscale) is not bool:
            raise KeyStoreError("invalid authentication request")
        if not isinstance(token, str) or not 40 <= len(token) <= 128:
            return None
        try:
            used_pool = False
            if self._can_use_router_pool():
                with self._reader_lock, _verifier_epoch():
                    proof = {'objects': {}, 'ancestors': {}}
                    try:
                        with self._reader_custody(_proof=proof):
                            connection = self._acquire_pooled_reader(proof)
                            if connection is not None:
                                used_pool = True
                                try:
                                    connection.execute("BEGIN")
                                    try:
                                        principal = self._authenticate_in_transaction(
                                            connection, token, snapshot=snapshot, include_tailscale=include_tailscale)
                                    finally:
                                        if connection.in_transaction:
                                            connection.execute("COMMIT")
                                except sqlite3.Error:
                                    self._drop_pooled_reader_locked()
                                    raise
                    finally:
                        _release_proof(proof)
            if not used_pool:
                with self._connect() as connection:
                    connection.execute("BEGIN")
                    principal = self._authenticate_in_transaction(
                        connection, token, snapshot=snapshot, include_tailscale=include_tailscale)
                    connection.execute("COMMIT")
        except KeyStoreError:
            raise
        except sqlite3.Error as exc:
            raise KeyStoreError("credential store is unavailable") from exc
        if principal is not None and principal.owner is not None and check_owner:
            if self.owner_check is None or not self.owner_check(*principal.owner):
                return None
        return principal

    def admit(self, key_id: str | Principal, requested_path=None, requested_model=None, *, normalize=True, local_check=None):
        """Tracked admission freezes the exact locally admitted candidate after commit.

        key_id-only callers retain their existing integer rate-admission API.
        T008 moves the front door to the tracked path/model form.
        """
        from .identity import AdmissionDecision
        candidate = key_id if type(key_id) is Principal else None
        if candidate is not None:
            key_id = candidate.key_id
            if candidate.caller_snapshot is None:
                raise KeyStoreError("admission_policy_changed")
            if local_check is not None and not callable(local_check):
                raise KeyStoreError("invalid admission request")
            if type(normalize) is not bool:
                raise KeyStoreError("invalid admission request")
            # External account liveness is never atomic with local SQLite.
            if candidate.owner is not None and (self.owner_check is None or not self.owner_check(*candidate.owner)):
                raise KeyStoreError("credential key is unavailable")
        elif requested_path is not None or requested_model is not None or local_check is not None:
            raise KeyStoreError("tracked admission requires a principal")
        if not isinstance(key_id, str) or _KEY_ID_RE.fullmatch(key_id) is None:
            raise KeyStoreError("invalid credential key")

        def _do_admit(connection):
            # Lock contention may outlive the credential. Check authority
            # and refill rate buckets using the time we acquire the lock.
            now = time.time()
            admitted = None
            if candidate is not None:
                from .connect_keys import Denied
                try:
                    admitted = self._caller_candidate(connection, key_id, now, snapshot=True)
                except Denied:
                    raise KeyStoreError("admission_policy_changed") from None
                if admitted != candidate:
                    raise KeyStoreError("admission_policy_changed")
                method = "GET" if requested_path == _MODELS_PATH else "POST"
                if not admitted.allows_path(method, requested_path) or (
                        requested_model is not None and not admitted.allows_model(requested_model, normalize=normalize)):
                    raise KeyStoreError("credential access denied")
                if local_check is not None:
                    local_check(admitted.caller_snapshot, now)
            row = connection.execute(
                "SELECT rpm, revoked_at, expires_at FROM keys WHERE key_id = ?", (key_id,)
            ).fetchone()
            if row is None or row[1] is not None or (row[2] is not None and row[2] <= int(now)):
                raise KeyStoreError("credential key is unavailable")
            if connection.execute("PRAGMA user_version").fetchone()[0] in (2, 3, 4, 5):
                from .connect_keys import admit_owner
                retry = admit_owner(connection, key_id, now)
                if retry:
                    return AdmissionDecision(retry, None) if candidate is not None else retry
            rpm = row[0]
            if (type(rpm) is not int or isinstance(rpm, bool) or not 1 <= rpm <= 100_000
                    or (row[1] is not None and (type(row[1]) is not int or isinstance(row[1], bool)))
                    or (row[2] is not None and (type(row[2]) is not int or isinstance(row[2], bool)))):
                raise KeyStoreError("credential store contains invalid key metadata")
            bucket = connection.execute(
                "SELECT tokens, updated_at FROM buckets WHERE key_id = ?", (key_id,)
            ).fetchone()
            tokens, updated = (float(rpm), now) if bucket is None else bucket
            if (type(tokens) not in (int, float) or isinstance(tokens, bool)
                    or type(updated) not in (int, float) or isinstance(updated, bool)
                    or not math.isfinite(tokens) or not math.isfinite(updated)
                    or not 0 <= tokens <= rpm):
                raise KeyStoreError("credential store contains invalid rate state")
            observed_at = max(now, float(updated))
            tokens = min(float(rpm), float(tokens) + (observed_at - float(updated)) * rpm / 60.0)
            if tokens >= 1.0:
                tokens -= 1.0
                retry_after = 0
            else:
                retry_after = max(0, math.ceil(
                    observed_at - now + (1.0 - tokens) * 60.0 / rpm
                ))
            connection.execute(
                "INSERT INTO buckets(key_id, tokens, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key_id) DO UPDATE SET tokens=excluded.tokens, updated_at=excluded.updated_at",
                (key_id, tokens, observed_at),
            )
            if candidate is not None:
                return AdmissionDecision(retry_after, None if retry_after else admitted.caller_snapshot)
            return retry_after

        try:
            return self.run_write_tx(_do_admit)
        except KeyStoreError:
            raise
        except sqlite3.Error as exc:
            raise KeyStoreError("credential admission is unavailable") from exc

    def revoke(self, key_id: str) -> bool:
        if not isinstance(key_id, str) or _KEY_ID_RE.fullmatch(key_id) is None:
            raise KeyStoreError("invalid credential key")
        try:
            with self._write() as connection:
                cursor = connection.execute(
                    "UPDATE keys SET revoked_at = COALESCE(revoked_at, ?) WHERE key_id = ?",
                    (int(time.time()), key_id),
                )
                revoked = cursor.rowcount == 1
            return revoked
        except sqlite3.Error as exc:
            raise KeyStoreError("credential store is unavailable") from exc

    def list_keys(self) -> list[dict[str, Any]]:
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT key_id, name, models, paths, rpm, created_at, expires_at, revoked_at FROM keys ORDER BY created_at, key_id"
                ).fetchall()
            return [self._metadata(row) for row in rows]
        except (sqlite3.Error, json.JSONDecodeError, TypeError) as exc:
            raise KeyStoreError("credential store is unavailable") from exc

    def record(self, key_id: str | None, request_id: str | None, method: str, path: str,
               status: int, elapsed_ms: int) -> None:
        if not _audit_key_id(key_id):
            raise KeyStoreError("invalid credential key")
        if (request_id is not None and (not isinstance(request_id, str) or len(request_id) > 128)
                or not isinstance(method, str) or not isinstance(path, str)
                or type(status) is not int or not 100 <= status <= 599
                or type(elapsed_ms) is not int or not 0 <= elapsed_ms <= 86_400_000):
            raise KeyStoreError("invalid credential audit record")
        def _do_record(connection):
            connection.execute(
                "INSERT INTO audit(recorded_at, key_id, request_id, method, path, status, elapsed_ms) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (int(time.time()), key_id, request_id or "[none]", _audit_method(method), _audit_path(path), status, elapsed_ms),
            )
            connection.execute(
                "DELETE FROM audit WHERE id <= COALESCE((SELECT id FROM audit ORDER BY id DESC LIMIT 1 OFFSET ?), -1)",
                (_MAX_AUDIT,),
            )

        try:
            self.run_write_tx(_do_record)
        except sqlite3.Error as exc:
            raise KeyStoreError("credential audit is unavailable") from exc

    def usage(self, key_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if not _audit_key_id(key_id):
            raise KeyStoreError("invalid credential key")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise KeyStoreError("usage limit must be an integer from 1 to 1000")
        try:
            with self._connect() as connection:
                query = "SELECT recorded_at, key_id, request_id, method, path, status, elapsed_ms FROM audit"
                values: tuple[Any, ...] = ()
                if key_id is not None:
                    query += " WHERE key_id = ?"
                    values = (key_id,)
                rows = connection.execute(query + " ORDER BY id DESC LIMIT ?", (*values, limit)).fetchall()
            return [dict(zip(("recorded_at", "key_id", "request_id", "method", "path", "status", "elapsed_ms"), row)) for row in rows]
        except sqlite3.Error as exc:
            raise KeyStoreError("credential store is unavailable") from exc


class _Parser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        raise KeyStoreError("invalid router keys command arguments")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="anvil-serving router keys", allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True, parser_class=_Parser)
    prepare = actions.add_parser("prepare-tailscale", allow_abbrev=False)
    prepare.add_argument("--out", required=True, metavar="PATH")
    for action in ("init", "create", "list", "revoke", "usage", "bind", "grant", "backup", "restore", "migrate"):
        item = actions.add_parser(action, allow_abbrev=False)
        item.add_argument("--config", metavar="PATH")
        item.add_argument("--container", metavar="NAME")
        if action == 'migrate':
            item.add_argument('--backup-out', required=True, metavar='PATH')
            item.add_argument('--offline', action='store_true')
            item.add_argument('--confirm', action='store_true')
            item.add_argument('--compose', metavar='PATH')
            item.add_argument('--env-file', metavar='PATH')
            item.add_argument('--journal-mode', choices=('WAL',))
            item.add_argument('--maintenance-receipt', metavar='PATH')
        elif action == "create":
            item.add_argument("--compose", metavar="PATH")
            item.add_argument("--offline", action="store_true")
            item.add_argument("--confirm", action="store_true")
            item.add_argument("--name", required=True)
            item.add_argument("--model", action="append", required=True)
            item.add_argument("--path", action="append", required=True)
            item.add_argument("--rpm", type=int, default=60)
            item.add_argument("--expires-days", type=int)
            credential = item.add_mutually_exclusive_group(required=True)
            credential.add_argument("--prepared-tailscale", metavar="PATH")
            credential.add_argument("--out", metavar="PATH")
        elif action == "revoke":
            item.add_argument("--key-id", required=True)
        elif action == "bind":
            item.add_argument("--key-id", required=True)
            item.add_argument("--kind", choices=("human", "service"), required=True)
            item.add_argument("--owner-id", required=True)
            item.add_argument("--expected-revision", type=int, required=True)
            item.add_argument("--dry-run", action="store_true")
        elif action == "grant":
            item.add_argument("--key-id", required=True)
            item.add_argument("--model", action="append", required=True)
            item.add_argument("--expected-model", action="append", required=True)
            item.add_argument("--dry-run", action="store_true")
        elif action in {"backup", "restore"}:
            item.add_argument("--out", required=True, metavar="PATH")
            if action == "restore":
                item.add_argument("--snapshot", required=True, metavar="PATH")
        elif action == "usage":
            item.add_argument("--key-id")
            item.add_argument("--limit", type=int, default=50)
    return parser


def _store_from_config(config_path: str | None, *, initialize: bool) -> KeyStore:
    from .config import load_server_config
    from .serve import resolve_config_path
    server = load_server_config(resolve_config_path(config_path))
    path = getattr(server, "api_keys_path", None)
    if not isinstance(path, str) or not path:
        raise KeyStoreError("router credential store path is not configured")
    return KeyStore.initialize(path) if initialize else KeyStore(path)


def _routable_models(config_path: str) -> frozenset[str]:
    """Every name this boot config can route: chat aliases, purpose models, audio and realtime routes."""
    from .config import load
    router = load(config_path)
    return frozenset((*router.model_routes, *(item.model for item in router.purpose_models),
                      *(item.id for item in router.audio_routes),
                      *(item.id for item in router.realtime_routes)))


def _write_secret(path: str, secret: str) -> None:
    target = Path(path).expanduser().absolute()
    _secure_directory(target.parent, create=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(target, flags, 0o600)
    created = os.fstat(descriptor)
    try:
        _private_created_descriptor(descriptor)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            descriptor = -1
            output.write(secret + "\n")
    except BaseException:
        if descriptor != -1:
            os.close(descriptor)
        _unlink_created(target, created)
        raise


def dispatch(argv: list[str] | None = None) -> int:
    """Run the local credential CLI; stdout is always public JSON."""
    try:
        args = _parser().parse_args(argv)
        if args.action == "prepare-tailscale":
            secret = "ask_ts1_" + secrets.token_urlsafe(32)
            _write_secret(args.out, secret)
            print(json.dumps({"key_id": _tailscale_key_id(_token_digest(secret, tailscale_bound=True)),
                              "enrolled": False}))
            return 0
        if args.action == 'migrate':
            if not args.offline or not args.confirm or args.container:
                raise KeyStoreError('explicit offline migration is required')
            if args.compose:
                if args.config:
                    raise KeyStoreError('Compose migration uses its mounted router config')
                from ..router_manage import migrate_router_offline
                result = migrate_router_offline(args.compose, args.backup_out, env_file=args.env_file,
                                               journal_mode=args.journal_mode, maintenance_receipt=args.maintenance_receipt)
            else:
                if args.maintenance_receipt:
                    raise KeyStoreError('legacy receipt requires verified native Compose custody')
                result = _migrate_offline(args.config, args.backup_out, journal_mode=args.journal_mode)
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.action == 'create' and (args.compose or args.offline or args.confirm):
            if not args.compose or not args.offline or not args.confirm or args.container or args.config or args.prepared_tailscale:
                raise KeyStoreError('explicit Compose offline issuance is required')
            from ..router_manage import create_key_offline
            request = {k: getattr(args, k) for k in ('name', 'model', 'path', 'rpm', 'expires_days', 'out')}
            result = create_key_offline(args.compose, request)
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.container:
            from .key_container import dispatch_container
            return dispatch_container(args)
        if args.action == "init":
            store = _store_from_config(args.config, initialize=True)
            result: Any = {"initialized": True, "key_count": len(store.list_keys())}
        elif args.action == "create" and args.prepared_tailscale is not None:
            from .serve import resolve_config_path
            verifier = _prepared_verifier(args.prepared_tailscale)
            store = KeyStore(_bound_store_path(resolve_config_path(args.config), verifier, args.model))
            result, _ = store.create(args.name, args.model, args.path, args.rpm, args.expires_days,
                                     tailscale_verifier=verifier)
        elif args.action == "create":
            output = Path(args.out).expanduser().absolute()
            if os.path.lexists(output):
                raise KeyStoreError("credential output file already exists")
            store = _store_from_config(args.config, initialize=False)
            metadata, secret = store.create(args.name, args.model, args.path, args.rpm, args.expires_days)
            try:
                _write_secret(args.out, secret)
            except (KeyStoreError, OSError) as exc:
                try:
                    store.revoke(metadata["key_id"])
                except KeyStoreError:
                    pass
                raise KeyStoreError("credential output could not be written") from exc
            result = metadata
        elif args.action in {"backup", "restore"}:
            from .usage_store import UsageStore
            result = (UsageStore(_store_from_config(args.config, initialize=False)).backup(args.out)
                      if args.action == "backup" else UsageStore.restore(args.snapshot, args.out))
        else:
            store = _store_from_config(args.config, initialize=False)
            if args.action == "list":
                result = store.list_keys()
            elif args.action == "bind":
                actor = store.bind_owner(args.key_id, args.kind, args.owner_id, args.expected_revision,
                                         dry_run=args.dry_run)
                result = {"key_id": args.key_id, "actor": actor.to_dict(), "dry_run": args.dry_run}
            elif args.action == "grant":
                from .serve import resolve_config_path
                result = store.grant_models(args.key_id, args.model, args.expected_model,
                                            _routable_models(resolve_config_path(args.config)), dry_run=args.dry_run)
            elif args.action == "revoke":
                if not store.revoke(args.key_id):
                    raise KeyStoreError("credential key was not found")
                result = {"key_id": args.key_id, "revoked": True}
            else:
                result = store.usage(args.key_id, args.limit)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (KeyStoreError, OSError, sqlite3.Error, ValueError, RuntimeError, subprocess.SubprocessError):
        print("anvil-serving router keys: command failed", file=sys.stderr)
        return 2


def _migrate_offline(config_path, backup_out, *, journal_mode=None, _legacy_receipt=None, _managed_worker=False):
    from .config import load_server_config
    from .serve import resolve_config_path
    from .usage_store import UsageStore
    from ..serves import _switch_role_lock
    server = load_server_config(resolve_config_path(config_path))
    if _managed_worker:
        if not isinstance(server.api_keys_path, str):
            raise KeyStoreError('managed offline backup must share the credential store parent')
        backup_path = Path(backup_out)
        key_store_path = Path(server.api_keys_path)
        try:
            same_parent = backup_path.parent.resolve(strict=True) == key_store_path.parent.resolve(strict=True)
        except OSError:
            same_parent = False
        if not backup_path.is_absolute() or '..' in backup_path.parts or not same_parent:
            raise KeyStoreError('managed offline backup must share the credential store parent')
    if journal_mode not in {None, 'WAL'}:
        raise KeyStoreError('unsupported offline storage policy')
    if journal_mode == 'WAL':
        _wal_runtime()  # Refuse before any file SQL on an unsupported binary.
    store = KeyStore(server.api_keys_path, _defer_open=journal_mode == 'WAL')
    # The fixed Compose caller continuously owns the host lifecycle lock. Its
    # native worker needs only the independent real producer/writer exclusion,
    # not a second unrelated lock beneath a container-local HOME.
    from contextlib import nullcontext
    role = nullcontext() if _managed_worker else _switch_role_lock('promotion')
    with role, store._offline_custody(server, allow_retained=journal_mode == 'WAL',
                                                            _wal_conversion=journal_mode == 'WAL'):
        usage = UsageStore(store)
        if store.version in (3, 4, 5):
            with store._connect() as connection:
                retained = connection.execute('SELECT 1 FROM usage_runs LIMIT 1').fetchone()
            if retained:
                usage.owner_config = server
                usage.inactive_native_runs(usage._observed_owner(server.router_owner_id), domain_id=server.usage_domain_id)
        snapshot = usage.backup(backup_out)
        result = {**usage.migrate(), 'backup_schema_version': snapshot['schema_version'], 'offline': True}
        if _legacy_receipt is not None:
            from .maintenance import authorization, record_legacy
            authorization(_legacy_receipt['authorization'])  # Same bounded maintenance window.
            revision = hashlib.sha256(Path(resolve_config_path(config_path)).read_bytes()).hexdigest()
            record_legacy(store, _legacy_receipt, revision)
            result['legacy_receipt_sha256'] = hashlib.sha256(json.dumps(_legacy_receipt, sort_keys=True,
                separators=(',', ':'), allow_nan=False).encode()).hexdigest()
        if journal_mode == 'WAL':
            identity = store.path.stat()
            policy = {'schema': 'router-sqlite-policy/v1', 'store_identity': [identity.st_dev, identity.st_ino],
                      'journal_mode': 'wal'}
            marker = Path(str(store.path) + '.sqlite-policy')
            if not os.path.lexists(marker):
                _write_secret(str(marker), json.dumps(policy, sort_keys=True, separators=(',', ':')))
                descriptor = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    _private_created_descriptor(descriptor)
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                descriptor = os.open(marker.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            if _storage_policy(store.path) is None:  # Validated; an existing record may predate a renumbering.
                raise KeyStoreError('credential storage policy changed')
            # The permission record commits first. A crash before mode change
            # stays unavailable to normal readers; this fenced command can
            # finish it. Neither pending permission nor a flag opens admission.
            with store._write() as connection:
                if connection.execute('PRAGMA journal_mode=WAL').fetchone() != ('wal',):
                    raise KeyStoreError('credential WAL conversion refused')
                busy, frames, copied = connection.execute('PRAGMA wal_checkpoint(FULL)').fetchone()
                if busy or copied != frames:
                    raise KeyStoreError('credential checkpoint requires terminal readers')
                # FULL copies frames without shrinking the physical capacity guard.
                if (connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone() != (0, 0, 0)
                        or _secure_sidecars(store.path) != 0):
                    raise KeyStoreError('credential WAL truncation requires terminal readers')
            result['journal_mode'] = 'wal'
            result['checkpoint_frames'] = frames
        return result


def _create_offline(request):
    """Fixed issuance operation in the selected native store, never host SQL."""
    import select
    from .config import load_server_config
    from .usage_store import UsageStore
    from ..router_manage import DEFAULT_INSTALLED_CONFIG
    from ..observability.dashboard.contracts import strict_json
    from ..control_plane.mcp.auth_file import read_private_auth_file
    if type(request) is not dict or set(request) != {'name', 'model', 'path', 'rpm', 'expires_days', 'out'}:
        raise KeyStoreError('invalid offline issuance')
    raw = read_private_auth_file(DEFAULT_INSTALLED_CONFIG, max_bytes=2*1024**2)
    revision = hashlib.sha256(raw).hexdigest()
    digest = hashlib.sha256(json.dumps(request, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    server = load_server_config(DEFAULT_INSTALLED_CONFIG)
    store = KeyStore(server.api_keys_path)
    target = Path(request['out'])
    _secure_directory(target.parent, create=False)
    if not target.is_absolute() or os.path.lexists(target):
        raise KeyStoreError('credential output file already exists')
    with store._offline_custody(server, allow_retained=True):
        if store.version != 5:
            raise KeyStoreError('offline issuance requires accounting migration')
        usage = UsageStore(store)
        usage.owner_config = server
        usage.inactive_native_runs(usage._observed_owner(server.router_owner_id), domain_id=server.usage_domain_id)
        print(json.dumps({'pending_sha256': digest, 'run_id': revision}), flush=True)
        if not select.select([sys.stdin], [], [], 30)[0]:
            raise KeyStoreError('offline issuance timed out')
        acknowledgement = sys.stdin.buffer.readline(16385)
        if len(acknowledgement) > 16384 or strict_json(acknowledgement) != {'commit': digest}:
            raise KeyStoreError('offline issuance refused')
        if read_private_auth_file(DEFAULT_INSTALLED_CONFIG, max_bytes=2*1024**2) != raw:
            raise KeyStoreError('offline issuance config changed')
        metadata, secret = store.create(request['name'], request['model'], request['path'], request['rpm'], request['expires_days'])
        try:
            _write_secret(str(target), secret)
        except (KeyStoreError, OSError):
            store.revoke(metadata['key_id'])
            raise
        print(json.dumps({'finalized': 'keys', 'run_id': revision, 'result': metadata}), flush=True)


if __name__ == "__main__":
    raise SystemExit(dispatch())

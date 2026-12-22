"""Private, fail-closed persistence for deferred Hindsight retains.

The outbox deliberately does not retry a request after it has been handed to a
sender.  A process loss or uncertain sender result leaves that row stranded for
operator reconciliation.  This protects the no-duplicate promise of captured
memory writes while still allowing a maintenance coordinator to defer work
before it takes the inference model offline.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import threading
import time
from typing import Any, Mapping


_MAX_ENTRIES = 256
_MAX_PAYLOAD_BYTES = 128 * 1024
_BANK_MAX_LENGTH = 128


class MemoryOutboxError(RuntimeError):
    """A private outbox could not safely accept or read an entry."""


@dataclass(frozen=True, slots=True)
class DeferredRetain:
    """One claimed opaque retain payload, ready for a trusted sender."""

    entry_id: str
    bank: str
    body: dict[str, Any]


def private_outbox_path(server, config_path):
    """Reserve a distinct directory before changing the managed owner state."""
    from .config import ConfigError

    if os.name != "posix":
        raise ConfigError("managed memory deferral requires private POSIX storage")
    directory = Path(server.admission_state_path + ".retains")
    root = directory.resolve()
    for path in (config_path, server.api_keys_path, server.route_state_path, server.decision_log_path,
                 server.authorization_policy_path, server.admission_state_path):
        if path:
            target = Path(path).expanduser().resolve()
            if target.is_relative_to(root) or root.is_relative_to(target):
                raise ConfigError("memory outbox overlaps a configured router path")
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise ConfigError("memory outbox requires a dedicated directory")
    return directory / "outbox.sqlite3"


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _private_directory(path: Path, *, create=False) -> tuple[int, int]:
    if os.name != "posix":
        raise MemoryOutboxError("private POSIX storage is required")
    if not path.is_absolute():
        raise MemoryOutboxError("outbox path must be absolute")
    try:
        if path.resolve() != path:
            raise MemoryOutboxError("outbox directory must be canonical")
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        metadata = path.lstat()
    except OSError as error:
        raise MemoryOutboxError("outbox directory is unavailable") from error
    if (not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode)
            or getattr(metadata, "st_file_attributes", 0) & 0x400):
        raise MemoryOutboxError("outbox directory must be a real directory")
    if os.name == "posix":
        if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
            raise MemoryOutboxError("outbox directory must be owner-only")
    return metadata.st_dev, metadata.st_ino


def _private_regular_file(path: Path) -> tuple[int, int]:
    try:
        metadata = path.lstat()
    except OSError as error:
        raise MemoryOutboxError("outbox database is unavailable") from error
    return private_file_identity(metadata)


def private_file_identity(metadata: os.stat_result) -> tuple[int, int]:
    if (not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode)
            or getattr(metadata, "st_file_attributes", 0) & 0x400):
        raise MemoryOutboxError("outbox database must be a regular file")
    if os.name == "posix":
        if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_nlink != 1:
            raise MemoryOutboxError("outbox database must be owner-only")
    return metadata.st_dev, metadata.st_ino


def _canonical_body(body: Mapping[str, Any]) -> str:
    if not isinstance(body, Mapping):
        raise MemoryOutboxError("deferred memory request must be an object")
    try:
        encoded = json.dumps(dict(body), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                             allow_nan=False)
    except (TypeError, ValueError) as error:
        raise MemoryOutboxError("deferred memory request is not JSON") from error
    if not encoded or len(encoded.encode("utf-8")) > _MAX_PAYLOAD_BYTES:
        raise MemoryOutboxError("deferred memory request exceeds the outbox limit")
    return encoded


def _bank_name(bank: str) -> str:
    if type(bank) is not str or not 1 <= len(bank) <= _BANK_MAX_LENGTH:
        raise MemoryOutboxError("invalid memory bank")
    if not bank.isascii() or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for character in bank):
        raise MemoryOutboxError("invalid memory bank")
    return bank


class MemoryOutbox:
    """A bounded local outbox whose claimed entries can never be replayed."""

    def __init__(self, path: str | Path, *, max_entries: int = _MAX_ENTRIES, existing_only=False) -> None:
        self.path = Path(path)
        if type(max_entries) is not int or isinstance(max_entries, bool) or not 1 <= max_entries <= _MAX_ENTRIES:
            raise ValueError("invalid outbox entry limit")
        if existing_only and not self.path.is_file():
            raise MemoryOutboxError("outbox database is unavailable")
        self._directory_identity = _private_directory(self.path.parent, create=not existing_only)
        if not existing_only:
            # The admission store already owns the parent. Persist the new
            # directory entry even on a retry after a previous sync failed.
            _sync_directory(self.path.parent.parent)
        if not existing_only and not self.path.exists() and not self.path.is_symlink():
            flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(self.path, flags, 0o600)
            except OSError as error:
                raise MemoryOutboxError("outbox database cannot be created") from error
            try:
                os.fchmod(descriptor, 0o600)
            finally:
                os.close(descriptor)
        self._database_identity = _private_regular_file(self.path)
        self._lock = threading.RLock()
        self._max_entries = max_entries
        self._closed = False
        try:
            self._db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True,
                                       check_same_thread=False, isolation_level=None)
            self._ready()
            if existing_only:
                self._db.execute("PRAGMA secure_delete=ON")
                self._db.execute("PRAGMA synchronous=FULL")
                return
            self._db.execute("PRAGMA journal_mode=DELETE")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA secure_delete=ON")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS deferred_retains ("
                "ordinal INTEGER PRIMARY KEY AUTOINCREMENT, entry_id TEXT NOT NULL UNIQUE, "
                "bank TEXT NOT NULL, body TEXT NOT NULL, retry_at REAL NOT NULL DEFAULT 0, state TEXT NOT NULL "
                "CHECK(state IN ('pending','sending','rejected')))"
            )
            self._db.execute("CREATE INDEX IF NOT EXISTS deferred_retains_next ON deferred_retains(state, bank, ordinal)")
            self._ready()
            _sync_directory(self.path.parent)
        except (OSError, sqlite3.Error, MemoryOutboxError) as error:
            try:
                self._db.close()
            except AttributeError:
                pass
            raise MemoryOutboxError("outbox database is unsafe") from error

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._db.close()
                self._closed = True

    def __enter__(self) -> "MemoryOutbox":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _ready(self) -> None:
        if self._closed:
            raise MemoryOutboxError("outbox is closed")
        if (_private_directory(self.path.parent) != self._directory_identity
                or _private_regular_file(self.path) != self._database_identity):
            raise MemoryOutboxError("outbox storage was replaced")

    def enqueue(self, bank: str, body: Mapping[str, Any]) -> str:
        """Persist one request before maintenance, returning an opaque receipt id."""
        checked_bank, encoded = _bank_name(bank), _canonical_body(body)
        entry_id = "r_" + secrets.token_urlsafe(24)  # Never parse a receipt as a CLI option.
        with self._lock:
            self._ready()
            try:
                self._db.execute("BEGIN IMMEDIATE")
                count = self._db.execute("SELECT count(*) FROM deferred_retains").fetchone()[0]
                if count >= self._max_entries:
                    removed = self._db.execute(
                        "DELETE FROM deferred_retains WHERE ordinal=(SELECT min(ordinal) "
                        "FROM deferred_retains WHERE state='rejected')"
                    ).rowcount
                    if not removed:
                        self._db.execute("ROLLBACK")
                        raise MemoryOutboxError("outbox is full")
                self._db.execute("INSERT INTO deferred_retains(entry_id,bank,body,state) VALUES(?,?,?,'pending')",
                                 (entry_id, checked_bank, encoded))
                self._db.execute("COMMIT")
            except MemoryOutboxError:
                raise
            except sqlite3.Error as error:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise MemoryOutboxError("outbox persistence failed") from error
        # After COMMIT the worker owns the row. A later storage error must
        # fence the next operation without suppressing this receipt.
        return entry_id

    def has_pending(self, bank: str) -> bool:
        """Return whether this bank has work that must preserve its position."""
        checked_bank = _bank_name(bank)
        with self._lock:
            self._ready()
            try:
                row = self._db.execute(
                    "SELECT 1 FROM deferred_retains WHERE bank=? AND state IN ('pending','sending') LIMIT 1",
                    (checked_bank,),
                ).fetchone()
            except sqlite3.Error as error:
                raise MemoryOutboxError("outbox status is unavailable") from error
        return row is not None

    @contextmanager
    def delivery_lock(self):
        """Exclude a local operator settlement during claim, send and ack."""
        import fcntl
        self._ready()
        fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def uncertain_receipts(self):
        """Metadata for the local owner, never a request payload."""
        with self._lock:
            self._ready()
            rows = self._db.execute(
                "SELECT entry_id,bank,body FROM deferred_retains WHERE state='sending' ORDER BY ordinal"
            )
            return [{"receipt": entry_id, "bank": bank,
                     "intent_sha256": hashlib.sha256(body.encode()).hexdigest()}
                    for entry_id, bank, body in rows]

    def claim_next(self) -> DeferredRetain | None:
        """Atomically mark the earliest pending request as non-replayable sending."""
        with self._lock:
            self._ready()
            try:
                self._db.execute("BEGIN IMMEDIATE")
                row = self._db.execute(
                    "SELECT pending.entry_id,pending.bank,pending.body FROM deferred_retains AS pending "
                    "WHERE pending.state='pending' AND pending.retry_at <= ? AND NOT EXISTS ("
                    "SELECT 1 FROM deferred_retains AS prior "
                    "WHERE prior.bank=pending.bank AND prior.state!='rejected' AND prior.ordinal<pending.ordinal) "
                    "ORDER BY pending.ordinal ASC LIMIT 1", (time.time(),)
                ).fetchone()
                if row is None:
                    self._db.execute("COMMIT")
                    return None
                changed = self._db.execute(
                    "UPDATE deferred_retains SET state='sending' WHERE entry_id=? AND state='pending'", (row[0],)
                ).rowcount
                if changed != 1:
                    self._db.execute("ROLLBACK")
                    raise MemoryOutboxError("outbox claim changed unexpectedly")
                self._db.execute("COMMIT")
                return DeferredRetain(row[0], row[1], json.loads(row[2]))
            except MemoryOutboxError:
                raise
            except (json.JSONDecodeError, sqlite3.Error) as error:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise MemoryOutboxError("outbox claim failed") from error

    def acknowledge(self, entry_id: str) -> None:
        """Remove exactly one confirmed sender acknowledgement."""
        if type(entry_id) is not str or not entry_id:
            raise MemoryOutboxError("invalid outbox receipt")
        with self._lock:
            self._ready()
            try:
                self._db.execute("BEGIN IMMEDIATE")
                changed = self._db.execute("DELETE FROM deferred_retains WHERE entry_id=? AND state='sending'", (entry_id,)).rowcount
                if changed != 1:
                    self._db.execute("ROLLBACK")
                    raise MemoryOutboxError("outbox acknowledgement is unavailable")
                self._db.execute("COMMIT")
            except MemoryOutboxError:
                raise
            except sqlite3.Error as error:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise MemoryOutboxError("outbox acknowledgement failed") from error

    def retry_before_send(self, entry_id: str) -> None:
        """Delay an unsent row without overtaking it or stalling other banks."""
        with self._lock:
            self._ready()
            changed = self._db.execute(
                "UPDATE deferred_retains SET state='pending', retry_at=? WHERE entry_id=? AND state='sending'",
                (time.time() + 5, entry_id),
            ).rowcount
            if changed != 1:
                raise MemoryOutboxError("outbox retry is unavailable")

    def reject_before_send(self, entry_id: str) -> None:
        """Reject only after pre-send denial or a reviewed native no-effect proof."""
        if type(entry_id) is not str or not entry_id:
            raise MemoryOutboxError("invalid outbox receipt")
        with self._lock:
            self._ready()
            try:
                self._db.execute("BEGIN IMMEDIATE")
                changed = self._db.execute(
                    "UPDATE deferred_retains SET state='rejected', body='{}' WHERE entry_id=? AND state='sending'", (entry_id,)
                ).rowcount
                if changed != 1:
                    self._db.execute("ROLLBACK")
                    raise MemoryOutboxError("outbox rejection is unavailable")
                self._db.execute("COMMIT")
            except MemoryOutboxError:
                raise
            except sqlite3.Error as error:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise MemoryOutboxError("outbox rejection failed") from error

    def counts(self) -> dict[str, int]:
        """Return aggregate safe state only. Payloads and identifiers stay private."""
        with self._lock:
            self._ready()
            try:
                rows = self._db.execute("SELECT state,count(*) FROM deferred_retains GROUP BY state").fetchall()
            except sqlite3.Error as error:
                raise MemoryOutboxError("outbox status is unavailable") from error
        totals = {state: count for state, count in rows}
        pending, sending = int(totals.get("pending", 0)), int(totals.get("sending", 0))
        rejected = int(totals.get("rejected", 0))
        return {"pending": pending, "sending": sending, "rejected": rejected,
                "total": pending + sending + rejected}

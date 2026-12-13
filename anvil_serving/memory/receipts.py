"""Protected, single-use receipts for reviewed memory mutations.

Callers must independently authorize and revalidate the live target and policy
before beginning dispatch. A begun dispatch is unknown until reconciled, even
if the caller crashes before it sends a request.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time
from contextlib import closing, suppress
from dataclasses import dataclass


class ReceiptError(ValueError):
    """A receipt is invalid, stale, or unavailable."""


_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_FIELDS = ("actor", "action", "target", "policy_revision", "target_revision", "selection_digest")


@dataclass(frozen=True)
class Scope:
    actor: str
    action: str
    target: str
    policy_revision: str
    target_revision: str
    selection_digest: str

    def __post_init__(self):
        for name in _FIELDS[:-1]:
            value = getattr(self, name)
            if type(value) is not str or not _IDENTIFIER.fullmatch(value):
                raise ReceiptError("invalid receipt scope")
        if type(self.selection_digest) is not str or not _DIGEST.fullmatch(self.selection_digest):
            raise ReceiptError("invalid selection digest")


class ReceiptStore:
    """SQLite-backed CAS store rooted in an owner-only directory.

    Scope values are identifiers/revisions and a digest, never source content.
    Only a first installation requests initialize=True. A normal reopen
    requires the original database and its separately installed identity.
    SQLite's transaction lock serializes competing processes as well as threads.
    """

    def __init__(self, directory: str | Path, *, clock=time.time, initialize: bool = False):
        self.directory = Path(directory)
        self.clock = clock
        if not self.directory.is_absolute() or os.name != "posix":
            raise ReceiptError("protected receipt storage is unavailable")
        created = []
        initialized = False
        try:
            self._check_ancestry()
            info = self.directory.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077):
                raise ReceiptError("receipt directory must be owner-only")
            self._directory_identity = (info.st_dev, info.st_ino)
            self.path = self.directory / "receipts.sqlite3"
            self._marker = self.directory / "receipts.identity"
            flags = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
            if initialize is True:
                identity = secrets.token_hex(32)
                marker_identity = self._write_witness(self._marker, identity)
                created.append((self._marker, marker_identity))
                fd = os.open(self.path, flags | os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            else:
                fd = os.open(self.path, flags | os.O_RDWR)
            try:
                info = os.fstat(fd)
                if initialize is True:
                    created.append((self.path, (info.st_dev, info.st_ino)))
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077 or info.st_nlink != 1):
                    raise ReceiptError("receipt file must be owner-only")
                self._file_identity = (info.st_dev, info.st_ino)
            finally:
                with suppress(OSError):
                    os.close(fd)
            if initialize is not True:
                with closing(self._connect()) as connection:
                    self._checked_transaction(connection, write=False)
                return
            with closing(self._connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("CREATE TABLE store_identity (id TEXT PRIMARY KEY)")
                connection.execute("INSERT INTO store_identity VALUES (?)", (identity,))
                connection.execute("""CREATE TABLE receipts (
                    id TEXT PRIMARY KEY, actor TEXT NOT NULL, action TEXT NOT NULL,
                    target TEXT NOT NULL, policy_revision TEXT NOT NULL,
                    target_revision TEXT NOT NULL, selection_digest TEXT NOT NULL,
                    expires_at INTEGER NOT NULL, status TEXT NOT NULL
                )""")
                connection.execute("CREATE UNIQUE INDEX one_unknown_per_target "
                                   "ON receipts(target) WHERE status = 'unknown'")
                connection.commit()
                initialized = True
            self._sync_directory()
        except Exception as exc:
            # After commit another process may already have opened the store.
            # Leave that usable store in place if directory syncing fails.
            if not initialized:
                for path, file_identity in reversed(created):
                    self._remove_owned(path, file_identity)
            if isinstance(exc, (OSError, sqlite3.Error)):
                raise ReceiptError("receipt storage unavailable") from exc
            raise

    def _check_ancestry(self):
        # As in the native custody checks, only the owner and root may
        # replace a path component. A sticky temp parent protects owned entries.
        if ".." in self.directory.parts:
            raise ReceiptError("unsafe receipt directory")
        for parent in reversed(self.directory.parents):
            entry = parent.lstat()
            if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid not in {0, os.geteuid()}
                    or (entry.st_mode & 0o022 and not entry.st_mode & stat.S_ISVTX)):
                raise ReceiptError("unsafe receipt ancestor")

    def _sync_directory(self):
        directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    @staticmethod
    def _remove_owned(path, identity):
        try:
            info = path.lstat()
            if (info.st_dev, info.st_ino) == identity:
                path.unlink()
        except OSError:
            pass

    @staticmethod
    def _write_witness(path, identity):
        flags = os.O_WRONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL
        fd = os.open(path, flags, 0o600)
        file_identity = None
        try:
            info = os.fstat(fd)
            file_identity = (info.st_dev, info.st_ino)
            stream = os.fdopen(fd, "wb")
            fd = None
            with stream:
                stream.write(identity.encode())
                stream.flush()
                os.fsync(stream.fileno())
        except Exception:
            if file_identity is not None:
                ReceiptStore._remove_owned(path, file_identity)
            raise
        finally:
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)
        return file_identity

    def _checked_transaction(self, connection, *, write=True):
        # Take the SQLite lock first so another writer cannot change the
        # witness between validation and our mutation. A reader observing a
        # transition may fail closed and retry its read.
        connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        rows = connection.execute("SELECT id FROM store_identity LIMIT 2").fetchall()
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            fd = os.open(self._marker, flags)
            try:
                meta = os.fstat(fd)
                if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid()
                        or meta.st_mode & 0o077 or meta.st_nlink != 1):
                    raise ReceiptError("invalid receipt identity")
                raw = os.read(fd, 65)
            finally:
                os.close(fd)
        except OSError as exc:
            raise ReceiptError("receipt identity unavailable") from exc
        if (len(rows) != 1 or not re.fullmatch(rb"[0-9a-f]{64}", raw)
                or rows[0][0] != raw.decode()):
            raise ReceiptError("receipt store identity changed")

    def _commit_dispatch_state(self, connection):
        # The witness remains outside the database restore set. Persist it
        # first: interruption before SQL commit closes the store for operator
        # reconciliation, never permitting a replay from an older DB snapshot.
        identity = secrets.token_hex(32)
        connection.execute("UPDATE store_identity SET id = ?", (identity,))
        temporary = self.directory / (".witness-" + secrets.token_hex(12))
        temporary_identity = None
        try:
            temporary_identity = self._write_witness(temporary, identity)
            os.replace(temporary, self._marker)
            self._sync_directory()
        except OSError as exc:
            raise ReceiptError("receipt identity update failed") from exc
        finally:
            if temporary_identity is not None:
                self._remove_owned(temporary, temporary_identity)
        connection.commit()

    def _connect(self):
        try:
            self._check_ancestry()
            for path, identity in ((self.directory, self._directory_identity), (self.path, self._file_identity)):
                info = path.lstat()
                if ((info.st_dev, info.st_ino) != identity or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077 or (path == self.path and info.st_nlink != 1)):
                    raise ReceiptError("receipt storage identity changed")
        except OSError as exc:
            raise ReceiptError("receipt storage unavailable") from exc
        connection = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    def _now(self):
        value = self.clock()
        if type(value) not in (int, float) or not 0 <= value < 2**53:
            raise ReceiptError("receipt clock unavailable")
        return value

    def create(self, scope: Scope, *, expires_at: int) -> str:
        """Record a preview with an absolute UTC epoch deadline."""
        if type(scope) is not Scope or type(expires_at) is not int or not self._now() < expires_at < 2**53:
            raise ReceiptError("invalid receipt or deadline")
        receipt_id = secrets.token_hex(16)
        try:
            with closing(self._connect()) as connection:
                self._checked_transaction(connection)
                if connection.execute("""SELECT 1 FROM receipts
                        WHERE target = ? AND target_revision = ? AND status = 'applied' LIMIT 1""",
                        (scope.target, scope.target_revision)).fetchone():
                    raise ReceiptError("target revision is stale")
                connection.execute("INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (receipt_id, *(getattr(scope, name) for name in _FIELDS), expires_at, "preview"))
                connection.commit()
        except sqlite3.Error as exc:
            raise ReceiptError("receipt storage unavailable") from exc
        return receipt_id

    def begin(self, receipt_id: str, scope: Scope) -> None:
        """Atomically consume the exact, unexpired preview before dispatch."""
        if type(receipt_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", receipt_id) or type(scope) is not Scope:
            raise ReceiptError("invalid receipt")
        try:
            with closing(self._connect()) as connection:
                self._checked_transaction(connection)
                now = self._now()
                result = connection.execute("""UPDATE receipts SET status = 'unknown'
                    WHERE id = ? AND actor = ? AND action = ? AND target = ?
                    AND policy_revision = ? AND target_revision = ? AND selection_digest = ?
                    AND status = 'preview' AND expires_at > ?""",
                    (receipt_id, *(getattr(scope, name) for name in _FIELDS), now))
                if result.rowcount != 1:
                    raise ReceiptError("receipt is stale, expired, or outside scope")
                self._commit_dispatch_state(connection)
        except sqlite3.IntegrityError as exc:
            raise ReceiptError("target has unresolved work") from exc
        except sqlite3.Error as exc:
            raise ReceiptError("receipt storage unavailable") from exc

    def reconcile(self, receipt_id: str, scope: Scope, *, outcome: str, precommit=None) -> None:
        """Record an independently established outcome; never reopen a receipt.

        A supplied precommit guard runs under the receipt write lock and must
        not recursively access this store. Refusal leaves the receipt unknown.
        """
        if (type(receipt_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", receipt_id)
                or type(scope) is not Scope or outcome not in {"applied", "not_applied"}):
            raise ReceiptError("invalid reconciliation")
        try:
            with closing(self._connect()) as connection:
                self._checked_transaction(connection)
                result = connection.execute("""UPDATE receipts SET status = ? WHERE id = ?
                    AND actor = ? AND action = ? AND target = ? AND policy_revision = ?
                    AND target_revision = ? AND selection_digest = ? AND status = 'unknown'""",
                    (outcome, receipt_id, *(getattr(scope, name) for name in _FIELDS)))
                if result.rowcount != 1:
                    raise ReceiptError("receipt cannot be reconciled")
                if precommit is not None:
                    try:
                        if not callable(precommit) or precommit() is not True:
                            raise ValueError
                    except Exception:
                        raise ReceiptError("receipt reconciliation authorization changed") from None
                if outcome == "applied":
                    connection.execute("""UPDATE receipts SET status = 'stale'
                        WHERE target = ? AND target_revision = ? AND status = 'preview'""",
                        (scope.target, scope.target_revision))
                self._commit_dispatch_state(connection)
        except sqlite3.Error as exc:
            raise ReceiptError("receipt storage unavailable") from exc

    def show(self, receipt_id: str, *, actor: str) -> dict:
        """Return bounded status only to the actor bound to the preview."""
        if (type(receipt_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", receipt_id)
                or type(actor) is not str or not _IDENTIFIER.fullmatch(actor)):
            raise ReceiptError("invalid receipt")
        try:
            with closing(self._connect()) as connection:
                self._checked_transaction(connection, write=False)
                row = connection.execute("SELECT id, status, expires_at FROM receipts WHERE id = ? AND actor = ?",
                                         (receipt_id, actor)).fetchone()
        except sqlite3.Error as exc:
            raise ReceiptError("receipt storage unavailable") from exc
        if row is None:
            raise ReceiptError("receipt unavailable")
        return dict(row)

    def require_preview(self, receipt_id: str, scope: Scope) -> None:
        """Check scope and preview state. Only begin can authorize dispatch."""
        self._require_status(receipt_id, scope, "preview")

    def require_applied(self, receipt_id: str, scope: Scope) -> None:
        """Require a durable applied receipt matching the entire reviewed scope."""
        self._require_status(receipt_id, scope, "applied")

    def require_unknown(self, receipt_id: str, scope: Scope) -> None:
        """Require a dispatched, unresolved receipt for exactly this review."""
        self._require_status(receipt_id, scope, "unknown")

    def require_target_clear(self, target: str) -> None:
        """Fail closed if the stable target has an unresolved dispatch."""
        if type(target) is not str or not _IDENTIFIER.fullmatch(target):
            raise ReceiptError("invalid receipt target")
        try:
            with closing(self._connect()) as connection:
                self._checked_transaction(connection, write=False)
                row = connection.execute("SELECT 1 FROM receipts WHERE target = ? AND status = 'unknown' LIMIT 1",
                                         (target,)).fetchone()
        except sqlite3.Error as exc:
            raise ReceiptError("receipt storage unavailable") from exc
        if row is not None:
            raise ReceiptError("target has unresolved work")

    def _require_status(self, receipt_id: str, scope: Scope, status: str) -> None:
        if type(receipt_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", receipt_id) or type(scope) is not Scope:
            raise ReceiptError("invalid receipt")
        try:
            with closing(self._connect()) as connection:
                self._checked_transaction(connection, write=False)
                row = connection.execute("""SELECT 1 FROM receipts WHERE id = ? AND actor = ?
                    AND action = ? AND target = ? AND policy_revision = ? AND target_revision = ?
                    AND selection_digest = ? AND status = ?""",
                    (receipt_id, *(getattr(scope, name) for name in _FIELDS), status)).fetchone()
        except sqlite3.Error as exc:
            raise ReceiptError("receipt storage unavailable") from exc
        if row is None:
            raise ReceiptError(f"{status} receipt unavailable")

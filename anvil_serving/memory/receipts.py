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
from contextlib import closing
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
    SQLite's transaction lock serializes competing processes as well as threads.
    """

    def __init__(self, directory: str | Path, *, clock=time.time):
        self.directory = Path(directory)
        self.clock = clock
        if not self.directory.is_absolute() or os.name != "posix":
            raise ReceiptError("protected receipt storage is unavailable")
        try:
            info = self.directory.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077):
                raise ReceiptError("receipt directory must be owner-only")
            self.path = self.directory / "receipts.sqlite3"
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            try:
                fd = os.open(self.path, flags, 0o600)
            except FileExistsError:
                fd = os.open(self.path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077 or info.st_nlink != 1):
                    raise ReceiptError("receipt file must be owner-only")
            finally:
                os.close(fd)
            with closing(self._connect()) as connection:
                connection.execute("""CREATE TABLE IF NOT EXISTS receipts (
                    id TEXT PRIMARY KEY, actor TEXT NOT NULL, action TEXT NOT NULL,
                    target TEXT NOT NULL, policy_revision TEXT NOT NULL,
                    target_revision TEXT NOT NULL, selection_digest TEXT NOT NULL,
                    expires_at INTEGER NOT NULL, status TEXT NOT NULL
                )""")
                connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_unknown_per_target "
                                   "ON receipts(target) WHERE status = 'unknown'")
        except (OSError, sqlite3.Error) as exc:
            raise ReceiptError("receipt storage unavailable") from exc

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    def _now(self):
        value = self.clock()
        if type(value) not in (int, float) or not 0 <= value < 2**53:
            raise ReceiptError("receipt clock unavailable")
        return value

    def create(self, scope: Scope, *, expires_at: int) -> str:
        """Record a preview with an absolute UTC epoch deadline."""
        if type(scope) is not Scope or type(expires_at) is not int or expires_at <= self._now():
            raise ReceiptError("invalid receipt or deadline")
        receipt_id = secrets.token_hex(16)
        try:
            with closing(self._connect()) as connection:
                connection.execute("INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (receipt_id, *(getattr(scope, name) for name in _FIELDS), expires_at, "preview"))
        except sqlite3.Error as exc:
            raise ReceiptError("receipt storage unavailable") from exc
        return receipt_id

    def begin(self, receipt_id: str, scope: Scope) -> None:
        """Atomically consume the exact, unexpired preview before dispatch."""
        if type(receipt_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", receipt_id) or type(scope) is not Scope:
            raise ReceiptError("invalid receipt")
        try:
            with closing(self._connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                now = self._now()
                result = connection.execute("""UPDATE receipts SET status = 'unknown'
                    WHERE id = ? AND actor = ? AND action = ? AND target = ?
                    AND policy_revision = ? AND target_revision = ? AND selection_digest = ?
                    AND status = 'preview' AND expires_at > ?""",
                    (receipt_id, *(getattr(scope, name) for name in _FIELDS), now))
                if result.rowcount != 1:
                    raise ReceiptError("receipt is stale, expired, or outside scope")
                connection.commit()
        except sqlite3.IntegrityError as exc:
            raise ReceiptError("target has unresolved work") from exc
        except sqlite3.Error as exc:
            raise ReceiptError("receipt storage unavailable") from exc

    def reconcile(self, receipt_id: str, scope: Scope, *, outcome: str) -> None:
        """Record an independently established outcome; never reopen a receipt."""
        if (type(receipt_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", receipt_id)
                or type(scope) is not Scope or outcome not in {"applied", "not_applied"}):
            raise ReceiptError("invalid reconciliation")
        try:
            with closing(self._connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                result = connection.execute("""UPDATE receipts SET status = ? WHERE id = ?
                    AND actor = ? AND action = ? AND target = ? AND policy_revision = ?
                    AND target_revision = ? AND selection_digest = ? AND status = 'unknown'""",
                    (outcome, receipt_id, *(getattr(scope, name) for name in _FIELDS)))
                if result.rowcount != 1:
                    raise ReceiptError("receipt cannot be reconciled")
                if outcome == "applied":
                    connection.execute("""UPDATE receipts SET status = 'stale'
                        WHERE target = ? AND target_revision = ? AND status = 'preview'""",
                        (scope.target, scope.target_revision))
                connection.commit()
        except sqlite3.Error as exc:
            raise ReceiptError("receipt storage unavailable") from exc

    def show(self, receipt_id: str, *, actor: str) -> dict:
        """Return bounded status only to the actor bound to the preview."""
        if (type(receipt_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", receipt_id)
                or type(actor) is not str or not _IDENTIFIER.fullmatch(actor)):
            raise ReceiptError("invalid receipt")
        try:
            with closing(self._connect()) as connection:
                row = connection.execute("SELECT id, status, expires_at FROM receipts WHERE id = ? AND actor = ?",
                                         (receipt_id, actor)).fetchone()
        except sqlite3.Error as exc:
            raise ReceiptError("receipt storage unavailable") from exc
        if row is None:
            raise ReceiptError("receipt unavailable")
        return dict(row)

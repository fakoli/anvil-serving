"""Owner-only durable proposal records with one-way, digest-bound decisions.

The separate witness is excluded from database restores. Its mismatch closes
reads and writes; an interrupted witness-first commit needs reconciliation.
Authorization and reviewer filtering belong to the application service.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat

from .receipts import ReceiptError, ReceiptStore

# Two legal 16 KiB text fields may each expand sixfold in canonical JSON.
# Leave room for bounded audience, identifiers and receipt metadata.
_MAX_RECORD_BYTES = 256 * 1024
_MAX_RECORDS = 4096
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


class ProposalStoreError(ValueError):
    """Proposal state is invalid, stale, or unavailable."""


class ProposalPreWriteError(ProposalStoreError):
    """The locked transaction proved no decision write was attempted."""


def _json_bytes(value):
    try:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                         allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise ProposalStoreError("invalid proposal record") from exc
    if len(raw) > _MAX_RECORD_BYTES:
        raise ProposalStoreError("proposal record exceeds limit")
    return raw


def record_digest(record):
    if type(record) is not dict or any(type(key) is not str for key in record):
        raise ProposalStoreError("invalid proposal record")
    return hashlib.sha256(_json_bytes({key: value for key, value in record.items() if key != "digest"})).hexdigest()


def _record(proposal_id, record):
    if type(proposal_id) is not str or not _ID.fullmatch(proposal_id):
        raise ProposalStoreError("invalid proposal identifier")
    if (type(record) is not dict or record.get("id") != proposal_id
            or type(record.get("status")) is not str or record["status"] not in {"pending", "approved", "rejected"}
            or type(record.get("digest")) is not str or not _DIGEST.fullmatch(record["digest"])):
        raise ProposalStoreError("invalid proposal record")
    raw = _json_bytes(record)
    if record_digest(record) != record["digest"]:
        raise ProposalStoreError("proposal digest differs")
    # Round-trip rejects non-string nested mapping keys and non-JSON types.
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ProposalStoreError("invalid proposal record") from exc
    if parsed != record:
        raise ProposalStoreError("proposal record is not canonical JSON")
    return raw


class ProposalStore:
    """Use the receipt owner's private directory, with a distinct SQLite store."""

    def __init__(self, receipts, *, initialize=False):
        if not isinstance(receipts, ReceiptStore) or type(initialize) is not bool:
            raise ProposalStoreError("protected receipt store required")
        self.receipts = receipts
        self.path = receipts.directory / "proposals.sqlite3"
        self.witness = receipts.directory / "proposals.identity"
        created = []
        initialized = False
        try:
            self._receipt_custody()
            if initialize:
                identity = secrets.token_hex(32)
                witness_identity = receipts._write_witness(self.witness, identity)
                created.append((self.witness, witness_identity))
                fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            else:
                fd = os.open(self.path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                if initialize:
                    created.append((self.path, (info.st_dev, info.st_ino)))
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                    raise ProposalStoreError("unsafe proposal storage")
                self._file_identity = (info.st_dev, info.st_ino)
            finally:
                os.close(fd)
            with closing(self._connect()) as connection:
                if initialize:
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute("CREATE TABLE store_identity (id TEXT PRIMARY KEY)")
                    connection.execute("INSERT INTO store_identity VALUES (?)", (identity,))
                    connection.execute("CREATE TABLE proposals (id TEXT PRIMARY KEY, status TEXT NOT NULL, digest TEXT NOT NULL, record BLOB NOT NULL)")
                    connection.commit()
                    initialized = True
                    receipts._sync_directory()
                else:
                    self._begin(connection, write=False)
        except Exception as exc:
            if not initialized:
                for path, identity in reversed(created):
                    receipts._remove_owned(path, identity)
            if isinstance(exc, (OSError, sqlite3.Error, ReceiptError)):
                raise ProposalStoreError("proposal storage unavailable") from exc
            raise

    def _receipt_custody(self):
        # Verify both the enclosing directory identity and its installed receipt store.
        with closing(self.receipts._connect()) as connection:
            self.receipts._checked_transaction(connection, write=False)

    def _connect(self):
        self._receipt_custody()
        try:
            info = self.path.lstat()
            if (not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != self._file_identity
                    or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise ProposalStoreError("proposal storage identity changed")
            connection = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=10, isolation_level=None)
            try:
                if connection.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete":
                    raise ProposalStoreError("proposal storage requires delete journal mode")
                connection.row_factory = sqlite3.Row
                return connection
            except BaseException:
                connection.close()
                raise
        except (OSError, sqlite3.Error, ReceiptError) as exc:
            raise ProposalStoreError("proposal storage unavailable") from exc

    def _witness(self):
        try:
            fd = os.open(self.witness, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                    raise ProposalStoreError("unsafe proposal witness")
                raw = os.read(fd, 65)
            finally:
                os.close(fd)
            if re.fullmatch(rb"[0-9a-f]{64}", raw) is None:
                raise ProposalStoreError("invalid proposal witness")
            return raw.decode()
        except OSError as exc:
            raise ProposalStoreError("proposal witness unavailable") from exc

    def _begin(self, connection, *, write):
        connection.execute("BEGIN EXCLUSIVE" if write else "BEGIN")
        rows = connection.execute("SELECT id FROM store_identity LIMIT 2").fetchall()
        if len(rows) != 1 or rows[0][0] != self._witness():
            raise ProposalStoreError("proposal store identity changed")
        return rows[0][0]

    def _commit(self, connection):
        identity = secrets.token_hex(32)
        connection.execute("UPDATE store_identity SET id = ?", (identity,))
        temporary = self.receipts.directory / (".proposal-witness-" + secrets.token_hex(12))
        owned = None
        try:
            owned = self.receipts._write_witness(temporary, identity)
            os.replace(temporary, self.witness)
            self.receipts._sync_directory()
            connection.commit()
        finally:
            if owned is not None:
                self.receipts._remove_owned(temporary, owned)

    def create(self, proposal_id, record, *, precommit=None):
        raw = _record(proposal_id, record)
        if record["status"] != "pending":
            raise ProposalStoreError("new proposal must be pending")
        try:
            with closing(self._connect()) as connection:
                self._begin(connection, write=True)
                if connection.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] >= _MAX_RECORDS:
                    raise ProposalStoreError("proposal store is full")
                if precommit is not None:
                    try:
                        if not callable(precommit) or precommit() is not True:
                            raise ValueError
                    except Exception:
                        raise ProposalPreWriteError("proposal authorization changed") from None
                connection.execute("INSERT INTO proposals VALUES (?, ?, ?, ?)",
                                   (proposal_id, record["status"], record["digest"], raw))
                self._commit(connection)
        except sqlite3.IntegrityError as exc:
            raise ProposalStoreError("proposal already exists") from exc
        except (OSError, sqlite3.Error, ReceiptError) as exc:
            raise ProposalStoreError("proposal storage unavailable") from exc

    def get(self, proposal_id):
        if type(proposal_id) is not str or not _ID.fullmatch(proposal_id):
            raise ProposalStoreError("invalid proposal identifier")
        try:
            with closing(self._connect()) as connection:
                identity = self._begin(connection, write=False)
                row = connection.execute("SELECT status, digest, record FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
                if row is None:
                    raise ProposalStoreError("proposal unavailable")
                record = json.loads(row["record"])
                if (_record(proposal_id, record) != row["record"] or record["digest"] != row["digest"]
                        or record["status"] != row["status"] or self._witness() != identity):
                    raise ProposalStoreError("proposal state changed")
                return record
        except (OSError, sqlite3.Error, ReceiptError, ValueError) as exc:
            if isinstance(exc, ProposalStoreError):
                raise
            raise ProposalStoreError("proposal storage unavailable") from exc

    def pending(self, limit=50):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ProposalStoreError("invalid proposal limit")
        try:
            with closing(self._connect()) as connection:
                identity = self._begin(connection, write=False)
                rows = connection.execute("SELECT id FROM proposals WHERE status = 'pending' ORDER BY id LIMIT ?", (limit,)).fetchall()
                if self._witness() != identity:
                    raise ProposalStoreError("proposal state changed")
                return [row[0] for row in rows]
        except (OSError, sqlite3.Error, ReceiptError) as exc:
            raise ProposalStoreError("proposal storage unavailable") from exc

    def pending_for_bank(self, bank):
        """Return bounded candidates for one bank without a global list cutoff."""
        return self._for_bank(bank, terminal=False)

    def decisions_for_bank(self, bank):
        """Return bounded terminal candidates for one bank, before authorization."""
        return self._for_bank(bank, terminal=True)

    def for_workflow(self, source, target, bot, action, *, reviewer=None):
        """Index one explicit bot relationship without a global listing cap."""
        if (any(type(item) is not str or not _ID.fullmatch(item) for item in (source, target, bot))
                or action not in {'correction', 'publish'}
                or (reviewer is not None and (type(reviewer) is not str or not _ID.fullmatch(reviewer)))):
            raise ProposalStoreError("invalid workflow binding")
        try:
            with closing(self._connect()) as connection:
                identity = self._begin(connection, write=False)
                statuses = ('approved', 'rejected') if reviewer is not None else ('pending', 'pending')
                query = """SELECT id FROM proposals WHERE status IN (?, ?)
                    AND json_extract(CAST(record AS TEXT), '$.source_bank') = ?
                    AND json_extract(CAST(record AS TEXT), '$.target_bank') = ?
                    AND json_extract(CAST(record AS TEXT), '$.author') = ?
                    AND json_extract(CAST(record AS TEXT), '$.author_kind') = 'bot'
                    AND json_extract(CAST(record AS TEXT), '$.action') = ?"""
                values = [*statuses, source, target, bot, action]
                if reviewer is not None:
                    query += " AND json_extract(CAST(record AS TEXT), '$.reviewer') = ?"
                    values.append(reviewer)
                rows = connection.execute(query + ' ORDER BY id LIMIT ?', (*values, _MAX_RECORDS + 1)).fetchall()
                if len(rows) > _MAX_RECORDS or self._witness() != identity:
                    raise ProposalStoreError("proposal state changed")
                return [row[0] for row in rows]
        except (OSError, sqlite3.Error, ReceiptError) as exc:
            raise ProposalStoreError("proposal storage unavailable") from exc

    def _for_bank(self, bank, *, terminal):
        if type(bank) is not str or not _ID.fullmatch(bank):
            raise ProposalStoreError("invalid bank")
        try:
            with closing(self._connect()) as connection:
                identity = self._begin(connection, write=False)
                statuses = ("approved", "rejected") if terminal else ("pending", "pending")
                rows = connection.execute("""SELECT id FROM proposals WHERE status IN (?, ?)
                    AND json_extract(CAST(record AS TEXT), '$.source_bank') = ?
                    AND json_extract(CAST(record AS TEXT), '$.target_bank') = ?
                    ORDER BY id LIMIT ?""", (*statuses, bank, bank, _MAX_RECORDS + 1)).fetchall()
                if len(rows) > _MAX_RECORDS or self._witness() != identity:
                    raise ProposalStoreError("proposal state changed")
                return [row[0] for row in rows]
        except (OSError, sqlite3.Error, ReceiptError) as exc:
            raise ProposalStoreError("proposal storage unavailable") from exc

    def replace(self, proposal_id, expected_digest, new_record, *, precommit=None):
        raw = _record(proposal_id, new_record)
        if type(expected_digest) is not str or not _DIGEST.fullmatch(expected_digest):
            raise ProposalStoreError("invalid proposal digest")
        if new_record["status"] not in {"approved", "rejected"}:
            raise ProposalStoreError("invalid proposal transition")
        try:
            with closing(self._connect()) as connection:
                self._begin(connection, write=True)
                row = connection.execute("SELECT status, digest, record FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
                if row is None or row["status"] != "pending" or row["digest"] != expected_digest:
                    raise ProposalPreWriteError("proposal is stale or finalized")
                original = json.loads(row["record"])
                if _record(proposal_id, original) != row["record"] or original["digest"] != row["digest"]:
                    raise ProposalStoreError("invalid stored proposal")
                immutable = {key: value for key, value in original.items() if key not in {"status", "digest"}}
                if (any(key not in new_record for key in immutable)
                        or _json_bytes(immutable) != _json_bytes({key: new_record[key] for key in immutable})):
                    raise ProposalStoreError("proposal content changed during review")
                if precommit is not None:
                    try:
                        if not callable(precommit) or precommit() is not True:
                            raise ValueError
                    except Exception:
                        raise ProposalPreWriteError("proposal authorization changed") from None
                changed = connection.execute("UPDATE proposals SET status = ?, digest = ?, record = ? WHERE id = ? AND status = 'pending' AND digest = ?",
                    (new_record["status"], new_record["digest"], raw, proposal_id, expected_digest))
                if changed.rowcount != 1:
                    raise ProposalStoreError("proposal is stale or finalized")
                self._commit(connection)
        except (OSError, sqlite3.Error, ReceiptError, ValueError) as exc:
            if isinstance(exc, ProposalStoreError):
                raise
            raise ProposalStoreError("proposal storage unavailable") from exc

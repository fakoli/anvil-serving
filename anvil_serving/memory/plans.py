"""Owner-only persistence for receipt-bound policy mutation previews."""
from __future__ import annotations

from contextlib import closing
import json
import os
import re
import stat

from .receipts import ReceiptStore
from .store import StoreError

_ID = re.compile(r"[0-9a-f]{32}\Z")
_MAX_BYTES = 64 * 1024


def _path(receipts, receipt):
    if not isinstance(receipts, ReceiptStore) or type(receipt) is not str or not _ID.fullmatch(receipt):
        raise StoreError("invalid policy receipt")
    with closing(receipts._connect()) as connection:
        receipts._checked_transaction(connection, write=False)
    return receipts.directory / ("policy-plan-" + receipt + ".json")


def save(receipts, receipt, plan):
    path = _path(receipts, receipt)
    raw = json.dumps(plan, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > _MAX_BYTES:
        raise StoreError("policy plan too large")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(fd)
        receipts._sync_directory()
    finally:
        os.close(fd)


def load(receipts, receipt):
    path = _path(receipts, receipt)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise StoreError("unsafe policy plan")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(_MAX_BYTES + 1)
        finally:
            os.close(fd)
        if len(raw) > _MAX_BYTES:
            raise StoreError("policy plan too large")
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise StoreError("invalid policy plan")
                result[key] = value
            return result
        value = json.loads(raw, object_pairs_hook=unique)
        if type(value) is not dict:
            raise StoreError("invalid policy plan")
        return value
    except (OSError, ValueError, UnicodeError) as exc:
        raise StoreError("policy plan unavailable") from exc

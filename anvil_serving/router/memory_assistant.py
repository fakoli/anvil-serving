"""Bounded native evidence for an already authorized personal memory workflow."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import re
from time import monotonic

from ..memory.store import _decode
from ..memory_access import BANK
from .config import normalize_model_alias
from .keys import Principal
from .memory_browser import project_record, record_id

_VERSION = "1.2.1"
_OPERATIONS = frozenset({
    ("GET", "/v1/default/banks/{bank_id}/memories/{memory_id}"),
    ("GET", "/v1/default/banks/{bank_id}/documents/{document_id}"),
})
_DOCUMENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})")
_FACT_FIELDS = ("id", "type", "state", "text", "document_id", "occurred_start", "date", "updated_at")
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_PASSAGE_BYTES = 4096


class EvidenceError(ValueError):
    """A safe failure without source identity or contents."""


class AssistantEvidence:
    """Use a request's personal-route binding. The workflow checks object rights."""

    def __init__(self, memory, bank, *, principal):
        if (type(bank) is not str or BANK.fullmatch(bank) is None or not memory.governed
                or not isinstance(principal, Principal) or principal.category not in {"human", "bot"}):
            raise EvidenceError("assistant evidence unavailable")
        self._memory, self._bank, self._principal = memory, bank, principal
        self._version_verified = False
        self._deadline = monotonic() + 15

    def _get(self, path, *, timeout=3.0, maximum=_MAX_RESPONSE_BYTES):
        try:
            route, token = self._memory._governed_transport(self._principal)
            if self._principal.category == "human":
                if normalize_model_alias(route.alias) != "memory.user" or not route.access_file:
                    raise ValueError
            elif route.bank != self._bank or normalize_model_alias(route.alias) == "memory.imported":
                raise ValueError
            budget = min(route.timeout, timeout, self._deadline - monotonic())
            if budget <= 0 or not self._memory._limit.acquire(blocking=False):
                raise ValueError
            try:
                raw = self._memory._transport(
                    route.base_url.rstrip("/") + path, data=None, method="GET",
                    headers={"Authorization": f"Bearer {token}"}, timeout=budget, max_bytes=maximum,
                )
                if type(raw) is not bytes or len(raw) > maximum or monotonic() >= self._deadline:
                    raise ValueError
                value = _decode(raw.decode("utf-8"))
                if type(value) is not dict:
                    raise ValueError
                return value
            finally:
                self._memory._limit.release()
        except Exception:
            raise EvidenceError("assistant evidence unavailable") from None

    def deployment(self):
        """Return the native reads verified for the pinned version on this route."""
        if not self._version_verified:
            version = self._get("/version", timeout=1.0, maximum=8192)
            if version.get("api_version") != _VERSION:
                raise EvidenceError("assistant evidence unavailable")
            self._version_verified = True
        return {"version": _VERSION, "operations": _OPERATIONS, "recovery": {}}

    def _bank_read(self, bank, path):
        if type(bank) is not str or bank != self._bank:
            raise EvidenceError("assistant evidence unavailable")
        self.deployment()
        return self._get(f"/v1/default/banks/{self._bank}{path}")

    def read_memory(self, bank, memory_id):
        """Return only the live fact or observation and its bounded lineage."""
        try:
            memory_id = record_id(memory_id)
            record = self._bank_read(bank, f"/memories/{memory_id}")
            # The pinned native read is bank-qualified but does not echo its bank.
            if record.get("bank_id", bank) != bank or record.get("state") != "valid":
                raise ValueError
            fields = {key: record[key] for key in _FACT_FIELDS if key in record}
            if "source_memory_ids" in record:
                sources = record["source_memory_ids"]
                if type(sources) is not list:
                    raise ValueError
                # Preserve the exceeded-bound indication for the Explainer.
                fields["source_memory_ids"] = [record_id(identity) for identity in sources[:65]]
            projected = project_record(fields, expected_id=memory_id)
            if len(projected["text"].encode("utf-8")) > 32768:
                raise ValueError
            fact = {key: projected[key] for key in _FACT_FIELDS}
            if "source_memory_ids" in fields or fact["type"] != "observation":
                # Native direct facts omit lineage. Missing observation lineage
                # still means the explanation cannot establish its derivation.
                fact["source_memory_ids"] = fields.get("source_memory_ids", [])
            return fact
        except ValueError:
            raise EvidenceError("assistant evidence unavailable") from None

    def _document(self, bank, document_id):
        if type(document_id) is not str or _DOCUMENT_ID.fullmatch(document_id) is None:
            raise EvidenceError("assistant evidence unavailable")
        record = self._bank_read(bank, f"/documents/{document_id}")
        text, updated_at = record.get("original_text"), record.get("updated_at")
        if (record.get("id") != document_id or record.get("bank_id") != bank
                or type(text) is not str or not text.strip()
                or type(updated_at) is not str or len(updated_at) > 32 or not _TIMESTAMP.fullmatch(updated_at)):
            raise EvidenceError("assistant evidence unavailable")
        try:
            timestamp = datetime.fromisoformat(updated_at).astimezone(timezone.utc)
            revision = timestamp.isoformat().removesuffix("+00:00") + "Z"
            original = text.encode("utf-8")
        except (ValueError, OverflowError):
            raise EvidenceError("assistant evidence unavailable") from None
        return revision, original

    def read_source(self, bank, document_id):
        """Project a bounded excerpt and the exact current document stamp."""
        revision, original = self._document(bank, document_id)
        return {"document_id": document_id, "revision": revision, "digest": sha256(original).hexdigest(),
                "passage": original[:_MAX_PASSAGE_BYTES].decode("utf-8", errors="ignore")}

    def source(self, bank, document_id):
        """Recheck the current source without returning document text."""
        revision, original = self._document(bank, document_id)
        return {"revision": revision, "digest": sha256(original).hexdigest()}

"""Bounded explanations over independently authorized memory evidence.

The injected adapter is a trusted service boundary, not a client-supplied
callback: it must enforce object-level visibility and return Hindsight records
from the selected bank. Its source projection is deliberately explicit because
native memory detail does not establish permission to read document passages.
"""
from __future__ import annotations

from . import capabilities, policy
from ..router.memory_browser import project_record, record_id

_DETAIL = ("GET", "/v1/default/banks/{bank_id}/memories/{memory_id}")
_SOURCE = ("GET", "/v1/default/banks/{bank_id}/documents/{document_id}")
_MAX_FACTS = 16


class ExplainError(ValueError):
    """A safe failure without evidence identifiers or content."""


class Explainer:
    def __init__(self, *, principal, bank, grant_id, policy_snapshot, clock, deployment, adapter):
        self.principal, self.bank, self.grant_id = principal, bank, grant_id
        self.policy_snapshot, self.clock = policy_snapshot, clock
        self.deployment, self.adapter = deployment, adapter

    def _authorized(self, operation, resource_kind, resource_id, capability):
        try:
            decision = policy.decide(self.policy_snapshot(), self.principal, self.bank, operation,
                                     now=self.clock(), grant_id=self.grant_id)
            info = self.deployment()
            available = capabilities.resolve(*capability, deployment_version=info["version"],
                deployment_operations=info["operations"], authorized=decision["allowed"],
                recovery_verified_operations=info["recovery"], owner=False)
            return (decision["allowed"] is True and available is not None
                    and available["status"] == "available"
                    and self.adapter.can_read(self.principal, self.bank, resource_kind, resource_id) is True)
        except Exception:
            return False

    def _require(self, operation, kind, identity, capability):
        if not self._authorized(operation, kind, identity, capability):
            raise ExplainError("evidence unavailable")

    def explain(self, memory_id):
        """Explain a selected memory, never a reconstructed conversation trace."""
        try:
            memory_id = record_id(memory_id)
        except (TypeError, ValueError):
            raise ExplainError("invalid memory selection") from None
        self._require("detail", "memory", memory_id, _DETAIL)
        try:
            selected = project_record(self.adapter.read_memory(self.bank, memory_id), expected_id=memory_id)
        except Exception:
            raise ExplainError("evidence unavailable") from None
        self._require("detail", "memory", memory_id, _DETAIL)
        checked = [("detail", "memory", memory_id, _DETAIL)]
        facts = []
        incomplete = selected["sources_truncated"]
        for source_id in selected["source_ids"][:_MAX_FACTS]:
            if not self._authorized("detail", "memory", source_id, _DETAIL):
                incomplete = True
                continue
            try:
                fact = project_record(self.adapter.read_memory(self.bank, source_id), expected_id=source_id)
            except Exception:
                incomplete = True
                continue
            if not self._authorized("detail", "memory", source_id, _DETAIL):
                incomplete = True
                continue
            checked.append(("detail", "memory", source_id, _DETAIL))
            facts.append(_fact(fact))
        if len(selected["source_ids"]) > _MAX_FACTS:
            incomplete = True
        passage = None
        document_id = selected["document_id"]
        if document_id and self._authorized("source", "document", document_id, _SOURCE):
            try:
                passage = _passage(self.adapter.read_source(self.bank, document_id), document_id)
            except Exception:
                incomplete = True
            else:
                if self._authorized("source", "document", document_id, _SOURCE):
                    checked.append(("source", "document", document_id, _SOURCE))
                else:
                    passage = None
                    incomplete = True
        else:
            incomplete = True
        # A revoked contributor must not leak in a previously assembled result.
        for operation, kind, identity, capability in checked:
            self._require(operation, kind, identity, capability)
        return {"schema": "anvil-memory-explanation/v1", "origin": "selected_memory",
                "recorded_answer_trace": "not_available", "memory": _fact(selected),
                "contributing_facts": facts, "source": passage,
                "incomplete_evidence": incomplete, "uncertainty": "not_provided"}


def _fact(record):
    # Do not copy source IDs, context, tags, entities or raw backend fields.
    return {"id": record["id"], "type": record["type"], "state": record["state"],
            "text": record["text"], "event_date": record["occurred_start"],
            "memory_date": record["date"], "ingestion_date": None, "updated_at": record["updated_at"]}


def _passage(raw, document_id):
    if (type(raw) is not dict or set(raw) != {"document_id", "revision", "passage"}
            or raw["document_id"] != document_id or type(raw["revision"]) is not str
            or not 1 <= len(raw["revision"]) <= 256 or type(raw["passage"]) is not str
            or len(raw["passage"]) > 4096):
        raise ValueError("invalid source projection")
    return dict(raw)

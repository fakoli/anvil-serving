"""Bounded explanations over independently authorized memory evidence.

The injected adapter is a trusted service boundary, not a client-supplied
callback: it must enforce object-level visibility and return Hindsight records
from the selected bank. Its source projection is deliberately explicit because
native memory detail does not establish permission to read document passages.
"""
from __future__ import annotations

import re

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
            selected_raw = self.adapter.read_memory(self.bank, memory_id)
            selected = project_record(selected_raw, expected_id=memory_id)
        except Exception:
            raise ExplainError("evidence unavailable") from None
        self._require("detail", "memory", memory_id, _DETAIL)
        checked = [("detail", "memory", memory_id, _DETAIL)]
        facts = []
        # The native projection does not prove that an observation with no
        # lineage is safe, even when its current document is readable.
        lineage_complete = type(selected_raw.get("source_memory_ids")) is list and not selected["sources_truncated"] and (
            selected["type"] != "observation" or bool(selected["source_ids"])
        )
        for source_id in selected["source_ids"][:_MAX_FACTS]:
            if source_id == memory_id:
                lineage_complete = False
                continue
            if not self._authorized("detail", "memory", source_id, _DETAIL):
                lineage_complete = False
                continue
            try:
                fact_raw = self.adapter.read_memory(self.bank, source_id)
                fact = project_record(fact_raw, expected_id=source_id)
            except Exception:
                lineage_complete = False
                continue
            if not self._authorized("detail", "memory", source_id, _DETAIL):
                lineage_complete = False
                continue
            # Nested or derived contributors require a recursive provenance
            # proof, which this bounded service does not provide.
            if (type(fact_raw.get("source_memory_ids")) is not list or fact["type"] == "observation"
                    or fact["source_ids"] or fact["sources_truncated"]):
                lineage_complete = False
                continue
            checked.append(("detail", "memory", source_id, _DETAIL))
            facts.append(_fact(fact))
        if len(selected["source_ids"]) > _MAX_FACTS:
            lineage_complete = False
        passage = None
        document_id = selected["document_id"]
        if document_id and self._authorized("source", "document", document_id, _SOURCE):
            try:
                passage = _passage(self.adapter.read_source(self.bank, document_id), document_id)
            except Exception:
                pass
            else:
                if self._authorized("source", "document", document_id, _SOURCE):
                    checked.append(("source", "document", document_id, _SOURCE))
                else:
                    passage = None
        # Ingestion time and historical document revision are not established
        # by the native record projection or a current document lookup.
        # A revoked contributor must not leak in a previously assembled result.
        for operation, kind, identity, capability in checked:
            self._require(operation, kind, identity, capability)
        selected_projection = _fact(selected)
        if not lineage_complete:
            selected_projection["text"] = None
        return {"schema": "anvil-memory-explanation/v1", "origin": "selected_memory",
                "recorded_answer_trace": "not_available", "memory": selected_projection,
                "contributing_facts": facts, "source": passage,
                "lineage_complete": lineage_complete, "incomplete_evidence": True,
                "missing_evidence": ["ingestion_date", "historical_document_revision"],
                "uncertainty": "not_provided"}


def _fact(record):
    # Do not copy source IDs, context, tags, entities or raw backend fields.
    return {"id": record["id"], "type": record["type"], "state": record["state"],
            "text": record["text"], "event_date": record["occurred_start"],
            "memory_date": record["date"], "ingestion_date": None, "updated_at": record["updated_at"]}


def _passage(raw, document_id):
    if (type(raw) is not dict or set(raw) - {"digest"} != {"document_id", "revision", "passage"}
            or ("digest" in raw and (type(raw["digest"]) is not str or not re.fullmatch("[a-f0-9]{64}", raw["digest"])))
            or raw["document_id"] != document_id or type(raw["revision"]) is not str
            or not 1 <= len(raw["revision"]) <= 256 or type(raw["passage"]) is not str
            or len(raw["passage"]) > 4096):
        raise ValueError("invalid source projection")
    return {"kind": "current_document_lookup", "document_id": raw["document_id"],
            "current_revision": raw["revision"], "passage": raw["passage"],
            "historical_revision": None, **({"digest": raw["digest"]} if "digest" in raw else {})}

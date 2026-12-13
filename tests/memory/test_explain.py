from dataclasses import replace
from datetime import datetime, timezone
import json

import pytest

from anvil_serving.memory import policy
from anvil_serving.memory.explain import ExplainError, Explainer, _DETAIL, _SOURCE


OLD = "00000000-0000-4000-8000-000000000001"
NEW = "00000000-0000-4000-8000-000000000002"
HIDDEN = "00000000-0000-4000-8000-000000000003"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def record(identity, text, *, sources=(), document=None, date="2025-01-01", updated="2025-01-02"):
    return {"id": identity, "type": "observation" if sources else "world", "text": text,
            "source_memory_ids": list(sources), "document_id": document,
            "occurred_start": date, "date": "2025-02-01", "updated_at": updated}


class Adapter:
    def __init__(self):
        self.records = {OLD: record(OLD, "old hardware", sources=(NEW, HIDDEN), document="inventory"),
                        NEW: record(NEW, "new hardware", date="2025-06-01", updated="2025-06-02"),
                        HIDDEN: record(HIDDEN, "secret fact")}
        self.allowed = {OLD, NEW, "inventory"}
        self.reads = []

    def can_read(self, principal, bank, kind, identity):
        return identity in self.allowed

    def read_memory(self, bank, identity):
        self.reads.append(identity)
        return self.records[identity]

    def read_source(self, bank, identity):
        return {"document_id": identity, "revision": "revision-2", "passage": "reviewed inventory passage"}


@pytest.fixture
def setup():
    principal = policy.Principal("alice", "human", True)
    grant = policy.Grant("g1", "alice", "human", "bank", NOW,
                         frozenset({"detail", "source"}), permanent=True)
    snapshot = [policy.Policy("rev1", (policy.Bank("bank", "alice", "human"),), (grant,))]
    adapter = Adapter()
    deployment = {"version": "1", "operations": {_DETAIL, _SOURCE}, "recovery": {}}
    service = Explainer(principal=principal, bank="bank", grant_id=None,
                        policy_snapshot=lambda: snapshot[0], clock=lambda: NOW,
                        deployment=lambda: deployment, adapter=adapter)
    return service, snapshot, adapter, grant, deployment


def test_explanation_suppresses_hidden_evidence_and_distinguishes_dates(setup):
    service, _, adapter, _, _ = setup
    result = service.explain(OLD)
    assert result["origin"] == "selected_memory" and result["recorded_answer_trace"] == "not_available"
    assert result["memory"]["event_date"] == "2025-01-01"
    assert result["contributing_facts"][0]["event_date"] == "2025-06-01"
    assert result["memory"]["ingestion_date"] is None
    assert result["source"]["current_revision"] == "revision-2"
    assert result["source"]["kind"] == "current_document_lookup"
    assert result["source"]["historical_revision"] is None
    assert "ingestion_date" in result["missing_evidence"]
    assert result["uncertainty"] == "not_provided" and result["incomplete_evidence"] is True
    assert HIDDEN not in json.dumps(result) and "secret fact" not in json.dumps(result)
    assert HIDDEN not in adapter.reads


def test_denied_contributor_cannot_leak_through_observation_text(setup):
    service, _, adapter, _, _ = setup
    adapter.records[OLD]["text"] = "secret fact"
    result = service.explain(OLD)
    assert result["memory"]["text"] is None
    assert "secret fact" not in json.dumps(result)
    assert result["lineage_complete"] is False


@pytest.mark.parametrize("lineage", ["missing", "empty", "cycle", "truncated", "nested", "unreliable"])
def test_incomplete_lineage_suppresses_observation_with_readable_document(setup, lineage):
    service, _, adapter, _, _ = setup
    observation = adapter.records[OLD]
    observation["text"] = "derived private detail"
    if lineage == "missing":
        del observation["source_memory_ids"]
    elif lineage == "empty":
        observation["source_memory_ids"] = []
    elif lineage == "cycle":
        observation["source_memory_ids"] = [OLD]
    elif lineage == "truncated":
        observation["source_memory_ids"] = [NEW] * 65
    elif lineage == "nested":
        observation["source_memory_ids"] = [NEW]
        adapter.records[NEW] = record(NEW, "nested private detail", sources=(HIDDEN,))
    else:
        observation["source_memory_ids"] = [NEW]
        del adapter.records[NEW]["source_memory_ids"]
    result = service.explain(OLD)
    assert result["memory"]["text"] is None
    assert result["lineage_complete"] is False
    assert result["source"]["kind"] == "current_document_lookup"
    assert "derived private detail" not in json.dumps(result)
    assert "nested private detail" not in json.dumps(result)
    if lineage in {"nested", "unreliable"}:
        assert result["contributing_facts"] == []


def test_complete_direct_lineage_can_disclose_observation(setup):
    service, _, adapter, _, _ = setup
    adapter.records[OLD]["source_memory_ids"] = [NEW]
    result = service.explain(OLD)
    assert result["lineage_complete"] is True
    assert result["memory"]["text"] == "old hardware"
    assert result["contributing_facts"][0]["text"] == "new hardware"
    assert result["incomplete_evidence"] is True


def test_revoked_source_and_grant_do_not_leak(setup):
    service, snapshot, adapter, grant, _ = setup
    adapter.allowed.remove("inventory")
    result = service.explain(OLD)
    assert result["source"] is None and "inventory" not in json.dumps(result)
    snapshot[0] = replace(snapshot[0], grants=(replace(grant, revoked=True),))
    with pytest.raises(ExplainError, match="unavailable"):
        service.explain(OLD)


def test_late_revocation_fails_before_return(setup):
    service, snapshot, adapter, grant, _ = setup
    original = adapter.read_source
    def revoke(bank, identity):
        result = original(bank, identity)
        snapshot[0] = replace(snapshot[0], grants=(replace(grant, revoked=True),))
        return result
    adapter.read_source = revoke
    with pytest.raises(ExplainError, match="unavailable"):
        service.explain(OLD)


def test_capability_and_unrelated_principal_fail_closed(setup):
    service, _, _, _, deployment = setup
    service.principal = policy.Principal("other", "human", True)
    with pytest.raises(ExplainError):
        service.explain(OLD)
    service.principal = policy.Principal("alice", "human", True)
    deployment["operations"].remove(_DETAIL)
    with pytest.raises(ExplainError):
        service.explain(OLD)

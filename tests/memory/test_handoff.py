from dataclasses import replace
from datetime import datetime, timezone
import json

import pytest

from anvil_serving.memory import policy
from anvil_serving.memory.explain import Explainer, ExplainError, _DETAIL, _SOURCE
from anvil_serving.memory.handoff import dated_handoff

NOW = datetime(2026, 1, 3, tzinfo=timezone.utc)
IDS = [f"00000000-0000-4000-8000-{i:012d}" for i in range(1, 5)]


class Adapter:
    def __init__(self):
        self.allowed = set(IDS[:3])
        self.authorization_revision = 1
        self.authorization_deadline = None
        self.records = {
            IDS[0]: self.record(IDS[0], "new event", "2026-01-02", "2026-01-02"),
            IDS[1]: self.record(IDS[1], "old event", "2025-01-01", "2026-01-02"),
            IDS[2]: self.record(IDS[2], "unknown timing", None, None),
            IDS[3]: self.record(IDS[3], "secret", "2026-01-02", "2026-01-02"),
        }

    @staticmethod
    def record(identity, text, event, updated):
        return {"id": identity, "type": "world", "text": text, "source_memory_ids": [],
                "occurred_start": event, "date": "2026-01-02", "updated_at": updated}

    def can_read(self, principal, bank, kind, identity):
        return identity in self.allowed

    def authorization_state(self, principal, bank, provenance_reader):
        return {"revision": self.authorization_revision, "valid_until": self.authorization_deadline}

    def read_memory(self, bank, identity):
        return self.records[identity]


@pytest.fixture
def service():
    principal = policy.Principal("alice", "human", True)
    grant = policy.Grant("g", "alice", "human", "bank", NOW,
                         frozenset({"detail", "source"}), permanent=True)
    snapshot = [policy.Policy("r", (policy.Bank("bank", "alice", "human"),), (grant,))]
    adapter = Adapter()
    explainer = Explainer(principal=principal, bank="bank", grant_id=None,
                          policy_snapshot=lambda: snapshot[0], clock=lambda: NOW,
                          deployment=lambda: {"version": "1", "operations": {_DETAIL, _SOURCE}, "recovery": {}},
                          adapter=adapter)
    return explainer, adapter, snapshot, grant


def test_dated_evidence_and_missing_provenance(service):
    explainer, _, _, _ = service
    result = dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS)
    assert [entry["change"] for entry in result["entries"]] == ["event_in_window", "old_event_updated_import_unknown", "date_unknown"]
    assert result["entries"][1]["memory"]["ingestion_date"] is None
    assert result["inaccessible_evidence"] and result["incomplete"]
    assert "ingestion_date" in result["gaps"] and "supersession_relationships" in result["gaps"]
    assert IDS[3] not in json.dumps(result) and "secret" not in json.dumps(result)


def test_later_revocation_fails_before_display(service):
    explainer, adapter, _, _ = service
    original = adapter.read_memory
    def revoke(bank, identity):
        if identity == IDS[1]:
            adapter.allowed.remove(IDS[0])
        return original(bank, identity)
    adapter.read_memory = revoke
    with pytest.raises(ExplainError):
        dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[:2])


def test_invalid_selection_and_dates_fail(service):
    explainer, _, _, _ = service
    for ids in ([IDS[0]] * 2, IDS * 5, ["bad"]):
        with pytest.raises(ValueError):
            dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=ids)
    with pytest.raises(ValueError):
        dated_handoff(explainer, since="2026-01-04", until="2026-01-03", candidate_ids=[])
    with pytest.raises(ValueError):
        dated_handoff(explainer, since="2026-01-01T01:00:00", until="2026-01-03", candidate_ids=[])


def test_recovery_hold_reports_no_contents(service):
    explainer, _, snapshot, grant = service
    snapshot[0] = replace(snapshot[0], grants=(replace(grant, revoked=True),))
    result = dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[:1])
    assert result["entries"] == [] and result["inaccessible_evidence"]


def test_revision_bound_provenance_distinguishes_late_import(service):
    explainer, adapter, _, _ = service
    adapter.allowed.add("doc")
    adapter.records[IDS[1]]["document_id"] = "doc"
    adapter.read_source = lambda bank, identity: {"document_id": identity, "revision": "r1", "passage": "evidence"}
    class Provenance:
        def can_read(self, principal, bank, identity, document, revision):
            return True
        def read(self, bank, identity, document, revision):
            return {"memory_id": identity, "document_id": document, "revision": revision,
                    "ingestion_date": "2026-01-02", "category": "decision", "superseded": False}
    result = dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[1:3], provenance_reader=Provenance())
    assert result["entries"][0]["change"] == "old_event_late_import"
    assert result["entries"][0]["provenance"]["category"] == "decision"
    assert result["entries"][1]["provenance"] is None


def test_mismatched_revision_cannot_establish_provenance(service):
    explainer, adapter, _, _ = service
    adapter.allowed.add("doc")
    adapter.records[IDS[1]]["document_id"] = "doc"
    adapter.read_source = lambda bank, identity: {"document_id": identity, "revision": "r1", "passage": "evidence"}
    class Provenance:
        def can_read(self, *args): return True
        def read(self, bank, identity, document, revision):
            return {"memory_id": identity, "document_id": document, "revision": "other",
                    "ingestion_date": "2026-01-02", "category": "decision", "superseded": False}
    result = dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[1:2], provenance_reader=Provenance())
    assert result["entries"][0]["change"] == "old_event_updated_import_unknown"
    assert result["entries"][0]["provenance"] is None


def test_provenance_revoked_before_display_fails_closed(service):
    explainer, adapter, _, _ = service
    adapter.allowed.add("doc")
    adapter.records[IDS[1]]["document_id"] = "doc"
    adapter.read_source = lambda bank, identity: {"document_id": identity, "revision": "r1", "passage": "evidence"}
    class Provenance:
        calls = 0
        def can_read(self, *args):
            self.calls += 1
            return self.calls < 3
        def read(self, bank, identity, document, revision):
            return {"memory_id": identity, "document_id": document, "revision": revision,
                    "ingestion_date": "2026-01-02", "category": "decision", "superseded": True}
    with pytest.raises(ExplainError):
        dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[1:2], provenance_reader=Provenance())


def test_future_events_and_nonstandard_dates(service):
    explainer, adapter, _, _ = service
    adapter.records[IDS[0]]["occurred_start"] = "2026-02-01"
    result = dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[:1])
    assert result["entries"] == []
    for invalid in ("2026-01-01X01:00:00Z", "2026-01-01T00:00:00" + "0" * 100 + "Z", "0001-01-01T00:00:00+23:59"):
        with pytest.raises(ValueError):
            dated_handoff(explainer, since=invalid, until="2026-01-03", candidate_ids=[])


def test_output_bound_reports_truncation(service):
    explainer, adapter, _, _ = service
    for identity in IDS[:3]:
        adapter.records[identity]["text"] = "漢" * 32000
    result = dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[:3])
    assert len(json.dumps(result).encode("utf-8")) <= 65536
    assert "output_limit_truncated_entries" in result["gaps"]


def test_superseded_open_issue_is_cited(service):
    explainer, adapter, _, _ = service
    adapter.allowed.add("doc")
    adapter.records[IDS[1]]["document_id"] = "doc"
    adapter.read_source = lambda bank, identity: {"document_id": identity, "revision": "r1", "passage": "evidence"}
    class Provenance:
        def can_read(self, *args): return True
        def read(self, bank, identity, document, revision):
            return {"memory_id": identity, "document_id": document, "revision": revision,
                    "ingestion_date": "2025-01-02", "category": "open_issue", "superseded": True}
    result = dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[1:2], provenance_reader=Provenance())
    assert result["entries"][0]["provenance"]["superseded"] is True
    assert result["entries"][0]["provenance"]["category"] == "open_issue"
    assert result["entries"][0]["change"] == "old_event_updated_in_window"


def test_current_revision_after_end_cannot_reconstruct_older_event(service):
    explainer, adapter, _, _ = service
    adapter.records[IDS[0]]["updated_at"] = "2026-01-04"
    result = dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[:1])
    assert not result["entries"] and "updated_after_cutoff" in result["gaps"]
    with pytest.raises(ValueError):
        dated_handoff(explainer, since="2026-01-01T01:00:00+01:91", until="2026-01-03", candidate_ids=[])


def test_future_contributor_withholds_dependent_observation(service):
    explainer, adapter, _, _ = service
    observation = adapter.records[IDS[0]]
    observation.update(type="observation", text="derived future fact", source_memory_ids=[IDS[1]])
    adapter.records[IDS[1]]["updated_at"] = "2026-01-04"
    result = dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[:1])
    assert result["entries"] == []
    assert "contributor_after_cutoff" in result["gaps"]
    assert IDS[1] not in json.dumps(result) and "derived future fact" not in json.dumps(result)


def test_grant_expiring_during_final_adapter_check_fails_closed(service):
    from datetime import timedelta
    explainer, adapter, snapshot, grant = service
    snapshot[0] = replace(snapshot[0], grants=(replace(grant, permanent=False, expires_at=NOW + timedelta(seconds=1)),))
    current = [NOW]
    explainer.clock = lambda: current[0]
    original = adapter.can_read
    calls = [0]
    def expire_on_final_check(*args):
        calls[0] += 1
        if calls[0] == 4:
            current[0] = NOW + timedelta(seconds=1)
        return original(*args)
    adapter.can_read = expire_on_final_check
    with pytest.raises(ExplainError):
        dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[:1])
    assert calls[0] == 4


def test_object_rights_change_during_final_callback_with_same_policy(service):
    explainer, adapter, _, _ = service
    original = adapter.can_read
    calls = [0]
    def change(*args):
        calls[0] += 1
        if calls[0] == 4:
            adapter.authorization_revision += 1
        return original(*args)
    adapter.can_read = change
    with pytest.raises(ExplainError):
        dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[:1])
    assert calls[0] == 4


def test_provenance_revoked_during_final_object_callback(service):
    explainer, adapter, _, _ = service
    adapter.allowed.add("doc")
    adapter.records[IDS[1]]["document_id"] = "doc"
    adapter.read_source = lambda bank, identity: {"document_id": identity, "revision": "r1", "passage": "evidence"}
    class Provenance:
        allowed = True
        def can_read(self, *args): return self.allowed
        def read(self, bank, identity, document, revision):
            return {"memory_id": identity, "document_id": document, "revision": revision,
                    "ingestion_date": "2025-01-02", "category": "fact", "superseded": False}
    provenance = Provenance()
    original = adapter.can_read
    def revoke(*args):
        if provenance.allowed and getattr(provenance, "checked_final", False):
            provenance.allowed = False
            adapter.authorization_revision += 1
        return original(*args)
    adapter.can_read = revoke
    old_can_read = provenance.can_read
    checks = [0]
    def track(*args):
        checks[0] += 1
        if checks[0] == 3:
            provenance.checked_final = True
        return old_can_read(*args)
    provenance.can_read = track
    with pytest.raises(ExplainError):
        dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[1:2], provenance_reader=provenance)
    assert not provenance.allowed


def test_missing_or_expired_independent_authorization_fails_closed(service):
    explainer, adapter, _, _ = service
    adapter.authorization_deadline = NOW
    with pytest.raises(ExplainError):
        dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[:1])
    adapter.authorization_state = lambda *args: None
    with pytest.raises(ExplainError):
        dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[:1])


def test_independent_deadline_crossed_in_last_object_callback(service):
    from datetime import timedelta
    explainer, adapter, _, _ = service
    adapter.authorization_deadline = NOW + timedelta(seconds=1)
    current = [NOW]
    explainer.clock = lambda: current[0]
    original = adapter.can_read
    calls = [0]
    def expire(*args):
        calls[0] += 1
        if calls[0] == 4:
            current[0] = adapter.authorization_deadline
        return original(*args)
    adapter.can_read = expire
    with pytest.raises(ExplainError):
        dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[:1])
    assert calls[0] == 4


@pytest.mark.parametrize("omitted", [False, True])
def test_policy_withdrawal_while_reading_final_independent_authority(service, omitted):
    explainer, adapter, snapshot, grant = service
    if omitted:
        adapter.records[IDS[0]]["updated_at"] = "2026-01-04"
    state = adapter.authorization_state
    reads = []
    def withdraw(*args):
        reads.append(True)
        if len(reads) == 2:
            snapshot[0] = replace(snapshot[0], revision="withdrawn", grants=(replace(grant, revoked=True),))
        return state(*args)
    adapter.authorization_state = withdraw
    with pytest.raises(ExplainError):
        dated_handoff(explainer, since="2026-01-01", until="2026-01-03", candidate_ids=IDS[:1])
    assert len(reads) == 2

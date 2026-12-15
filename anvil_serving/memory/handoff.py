"""Bounded, explicitly incomplete handoffs over selected permitted memories.

The caller supplies candidate IDs; this service does not discover records or
assert that the selection covers a bank. Only Explainer's authorized
projection is used. Its current contract does not establish ingestion dates,
semantic categories, or supersession relationships.
"""
from datetime import date, datetime, time, timezone
import json
import re
from typing import Protocol

from . import policy
from .explain import ExplainError, _DETAIL, _SOURCE
from ..router.memory_browser import record_id

_MAX_CANDIDATES = 16
_MAX_OUTPUT_BYTES = 65536
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d))?\Z", re.ASCII)


class ProvenanceReader(Protocol):
    """Trusted revision-bound reader with independent object authorization."""

    def can_read(self, principal, bank: str, memory_id: str, document_id: str, revision: str) -> bool: ...

    def read(self, bank: str, memory_id: str, document_id: str, revision: str) -> dict: ...


def _authorization_state(explainer, provenance_reader):
    """Read one trusted atomic revision covering object and provenance rights.

    The adapter's authorization_state must track every relevant authorization
    change with a monotonic revision, including changes in the supplied reader.
    valid_until is the earliest independent authorization expiry, or None when
    all relevant rights are permanent. An unsupported reader must be rejected.
    """
    state = explainer.adapter.authorization_state(explainer.principal, explainer.bank, provenance_reader)
    if (type(state) is not dict or set(state) != {"revision", "valid_until"}
            or type(state["revision"]) is not int or state["revision"] < 0
            or (state["valid_until"] is not None and not policy._utc(state["valid_until"]))):
        raise ValueError("invalid authorization state")
    return state["revision"], state["valid_until"]


def _instant(value):
    if type(value) is not str or len(value) > 32 or not _DATE.fullmatch(value):
        raise ValueError("expected ISO date or timezone-aware timestamp")
    try:
        if len(value) == 10:
            return datetime.combine(date.fromisoformat(value), time.min, timezone.utc)
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError
        return result.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError("expected ISO date or timezone-aware timestamp") from None


def _optional_instant(value):
    try:
        return _instant(value)
    except ValueError:
        return None


def dated_handoff(explainer, *, since, until, candidate_ids, provenance_reader: ProvenanceReader | None = None):
    """Return authorized selected evidence for the inclusive UTC time window.

    Date-only boundaries are UTC midnight. Candidate selection and discovery are
    external, so absence of results is never a claim of complete coverage. A
    trusted provenance reader must independently authorize each read and bind
    its result to the current cited document revision and selected memory.
    """
    start, end = _instant(since), _instant(until)
    if start > end:
        raise ValueError("cutoff is after end time")
    if type(candidate_ids) is not list or len(candidate_ids) > _MAX_CANDIDATES:
        raise ValueError("candidate selection exceeds limit")
    try:
        identities = [record_id(value) for value in candidate_ids]
    except (ValueError, TypeError):
        raise ValueError("invalid candidate selection") from None
    if len(set(identities)) != len(identities):
        raise ValueError("duplicate candidate selection")
    try:
        initial_policy = explainer.policy_snapshot()
        auth_revision, auth_deadline = _authorization_state(explainer, provenance_reader)
        auth_start = explainer.clock()
        if not policy._utc(auth_start) or (auth_deadline is not None and auth_start >= auth_deadline):
            raise ValueError
    except Exception:
        raise ExplainError("evidence unavailable") from None

    results, checked, provenance_checked = [], [], []
    truncated = False
    inaccessible = False
    outside_revision = False
    contributor_after_cutoff = False
    for identity in identities:
        try:
            explanation = explainer.explain(identity)
        except ExplainError:
            inaccessible = True
            continue
        # Even an omitted record can contribute a cutoff or coverage warning.
        checked.append(("detail", "memory", identity, _DETAIL))
        for fact in explanation["contributing_facts"]:
            checked.append(("detail", "memory", fact["id"], _DETAIL))
        if explanation["source"] is not None:
            checked.append(("source", "document", explanation["source"]["document_id"], _SOURCE))
        memory = explanation["memory"]
        if any(any((instant := _optional_instant(fact[field])) is not None and instant > end
                   for field in ("event_date", "memory_date", "updated_at"))
               for fact in explanation["contributing_facts"]):
            contributor_after_cutoff = True
            continue
        provenance = None
        source = explanation["source"]
        if provenance_reader is not None and source is not None:
            document_id, revision = source["document_id"], source["current_revision"]
            try:
                if provenance_reader.can_read(explainer.principal, explainer.bank, identity, document_id, revision) is True:
                    raw = provenance_reader.read(explainer.bank, identity, document_id, revision)
                    if (type(raw) is dict and set(raw) == {"memory_id", "document_id", "revision", "ingestion_date", "category", "superseded"}
                            and raw["memory_id"] == identity and raw["document_id"] == document_id
                            and raw["revision"] == revision and raw["category"] in {"decision", "open_issue", "fact"}
                            and type(raw["superseded"]) is bool and _optional_instant(raw["ingestion_date"]) is not None
                            and provenance_reader.can_read(explainer.principal, explainer.bank, identity, document_id, revision) is True):
                        provenance = {"ingestion_date": raw["ingestion_date"], "category": raw["category"], "superseded": raw["superseded"]}
                        provenance_checked.append((identity, document_id, revision))
            except Exception:
                pass
        event, updated = (_optional_instant(memory[name]) for name in ("event_date", "updated_at"))
        ingestion = _optional_instant(provenance["ingestion_date"]) if provenance else None
        if (event is not None and event > end) or (ingestion is not None and ingestion > end):
            continue
        if updated is not None and updated > end:
            # A current projection cannot reconstruct a historical revision.
            outside_revision = True
            continue
        if event is not None and start <= event <= end:
            change = "event_in_window"
        elif event is not None and event < start and ingestion is not None and start <= ingestion <= end:
            change = "old_event_late_import"
        elif event is not None and event < start and updated is not None and start <= updated <= end:
            change = "old_event_updated_in_window" if ingestion is not None else "old_event_updated_import_unknown"
        elif event is None or updated is None:
            change = "date_unknown"
        else:
            continue
        entry = {"change": change, "memory": memory,
                        "contributing_facts": explanation["contributing_facts"],
                        "source": explanation["source"], "provenance": provenance,
                        "lineage_complete": explanation["lineage_complete"]}
        # Reserve space for the fixed envelope and its warnings. Count UTF-8
        # bytes of JSON, including punctuation and escaped characters.
        if len(json.dumps(results + [entry], ensure_ascii=True).encode("utf-8")) > _MAX_OUTPUT_BYTES - 2048:
            truncated = True
            continue
        results.append(entry)
    # A later read may revoke permission for an earlier result. Fail the entire
    # response rather than leak a previously authorized citation or passage.
    for identity, document_id, revision in provenance_checked:
        try:
            authorized = provenance_reader.can_read(explainer.principal, explainer.bank, identity, document_id, revision) is True
        except Exception:
            authorized = False
        if not authorized:
            raise ExplainError("evidence unavailable")
    if checked:
        try:
            snapshot, now = explainer.policy_snapshot(), explainer.clock()
            decisions = [policy.decide(snapshot, explainer.principal, explainer.bank, operation,
                                       now=now, grant_id=explainer.grant_id)
                         for operation in {item[0] for item in checked}]
            if not all(decision["allowed"] for decision in decisions):
                raise ValueError
            for operation, kind, identity, capability in checked:
                explainer._require(operation, kind, identity, capability)
            final_revision, final_deadline = _authorization_state(explainer, provenance_reader)
            # Complete all content-provider calls before the witnessed policy read.
            if snapshot != initial_policy or explainer.policy_snapshot() != initial_policy:
                raise ValueError
            end_time = explainer.clock()
            if (not policy._utc(end_time) or end_time < now
                    or end_time < auth_start or final_revision != auth_revision
                    or final_deadline != auth_deadline
                    or (auth_deadline is not None and end_time >= auth_deadline)
                    or any(decision["valid_until"] is not None
                           and end_time >= datetime.fromisoformat(decision["valid_until"])
                           for decision in decisions)):
                raise ValueError
        except Exception:
            raise ExplainError("evidence unavailable") from None
    result = {"schema": "anvil-memory-handoff/v1", "since": start.isoformat(),
            "until": end.isoformat(), "entries": results, "incomplete": True,
            "inaccessible_evidence": inaccessible,
            "gaps": ["candidate_discovery_and_coverage", "historical_document_revision"]}
    if any(entry["provenance"] is None for entry in results):
        result["gaps"].extend(["ingestion_date", "decisions_and_open_issues", "supersession_relationships"])
    if outside_revision:
        result["gaps"].append("updated_after_cutoff")
    if contributor_after_cutoff:
        result["gaps"].append("contributor_after_cutoff")
    if truncated:
        result["gaps"].append("output_limit_truncated_entries")
    return result

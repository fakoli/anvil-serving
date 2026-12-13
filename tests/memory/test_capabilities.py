"""The capability survey is inventory, never an authorization source."""

from collections import Counter
import hashlib
import json

import pytest

from anvil_serving.memory.capabilities import OPERATIONS, SCHEMA, resolve


RECALL = ("POST", "/v1/default/banks/{bank_id}/memories/recall")
RETAIN = ("POST", "/v1/default/banks/{bank_id}/memories")
RECOVERY = ("POST", "/v1/default/banks/{bank_id}/transfer/import")
LEGACY = ("POST", "/v1/default/banks/{bank_id}/background")
CLOUD_ONLY = ("GET", "/v1/api-keys/scoped")
KNOWLEDGE_WRITE = ("POST", "/v1/default/knowledge-banks/{bank_id}/ingest")
BANK_DELETE = ("DELETE", "/v1/default/banks/{bank_id}")


def decision(identifier, *, deployed=(), authorized=True, recovery_ready=False, owner=True):
    return resolve(*identifier, deployment_version="synthetic-1", deployment_operations=deployed, authorized=authorized,
                   recovery_verified_operations={identifier: recovery_ready}, owner=owner)


def test_survey_accounts_for_each_distinct_operation_and_disposition():
    assert len(OPERATIONS) == len({row[:2] for row in OPERATIONS}) == 150
    # Independent v1 survey export, sorted by method and path with disposition
    # and OSS, Cloud and deprecated booleans. Update only on a new survey.
    encoded = json.dumps(sorted(OPERATIONS), separators=(",", ":")).encode()
    assert hashlib.sha256(encoded).hexdigest() == "af0e1da5f507316cf71fb697541cb20a9f75ef013427fde1a4283f26a2c2412f"
    assert Counter(row[2] for row in OPERATIONS) == {
        "Read candidate": 46, "Recovery blocks": 43, "Absent": 41,
        "Legacy": 15, "Query": 2, "Bound creation only": 1,
        "Diagnostics only": 1, "Restricted retain": 1,
    }
    cloud = decision(CLOUD_ONLY)
    assert cloud["surveyed_cloud_schema"] and not cloud["surveyed_oss_schema"]
    assert (cloud["surveyed_oss_version"], cloud["surveyed_cloud_version"]) == ("1.3.2", "1.3.0")
    assert cloud["disposition"] == "Absent" and cloud["status"] == "unavailable"
    assert decision(LEGACY, deployed={LEGACY})["status"] == "retired"
    assert decision(("GET", "/not-surveyed"), deployed={("GET", "/not-surveyed")}) is None


def test_schema_presence_alone_never_establishes_deployment_or_authority():
    assert decision(RECALL)["status"] == "unavailable"
    denied = decision(RECALL, deployed={RECALL}, authorized=False)
    assert denied["status"] == "unauthorized"
    assert decision(RECALL, deployed={RECALL}, authorized=False, owner=False) is None
    assert decision(RECALL, owner=False) is None
    visible = decision(RECALL, deployed={RECALL}, owner=False)
    assert visible == {"schema": SCHEMA, "method": RECALL[0], "path": RECALL[1], "status": "available"}
    assert "dispatch_allowed" not in visible
    assert decision(RETAIN, deployed={RETAIN})["disposition"] == "Restricted retain"


def test_recovery_hold_and_owner_only_explanation():
    held = decision(RECOVERY, deployed={RECOVERY})
    assert held["status"] == "held_for_recovery"
    assert held["reason"] == "Recovery proof is required."
    assert decision(RECOVERY, deployed={RECOVERY}, owner=False) is None
    assert decision(RECOVERY, deployed={RECOVERY}, recovery_ready=True)["status"] == "available"
    assert decision(RECOVERY, deployed={RECOVERY}, recovery_ready=True, authorized=False)["status"] == "unauthorized"
    assert decision(KNOWLEDGE_WRITE, deployed={KNOWLEDGE_WRITE})["status"] == "held_for_recovery"
    assert decision(KNOWLEDGE_WRITE, deployed={KNOWLEDGE_WRITE}, recovery_ready=True)["status"] == "available"
    assert decision(KNOWLEDGE_WRITE, deployed={KNOWLEDGE_WRITE}, recovery_ready=True, owner=False) is None
    assert decision(BANK_DELETE, deployed={BANK_DELETE}, recovery_ready=True)["status"] == "unavailable"
    assert decision(BANK_DELETE, deployed={BANK_DELETE}, recovery_ready=True, owner=False) is None


@pytest.mark.parametrize("field", ["authorized", "owner"])
def test_decision_facts_require_booleans(field):
    facts = {"deployment_version": "synthetic-1", "deployment_operations": {RECALL}, "authorized": True, "recovery_verified_operations": {}, "owner": True}
    facts[field] = "true"
    with pytest.raises(ValueError):
        resolve(*RECALL, **facts)


def test_recovery_proof_is_strict_and_scoped_to_one_operation():
    with pytest.raises(ValueError):
        resolve(*RECOVERY, deployment_version="synthetic-1", deployment_operations={RECOVERY},
                authorized=True, recovery_verified_operations={RECOVERY: "true"}, owner=True)
    result = resolve(*RECOVERY, deployment_version="synthetic-1", deployment_operations={RECOVERY},
                     authorized=True, recovery_verified_operations={KNOWLEDGE_WRITE: True}, owner=True)
    assert result["status"] == "held_for_recovery"


@pytest.mark.parametrize("deployed", [{RECALL: False}, None, "GET", [RECALL, "invalid"], [("GET", 1)]])
def test_ambiguous_or_malformed_deployment_inventory_is_rejected(deployed):
    with pytest.raises(ValueError, match="deployment operations"):
        decision(RECALL, deployed=deployed, owner=False)

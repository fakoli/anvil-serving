import json

import pytest

from anvil_serving.memory.health import bank_health


OPERATION_ID = "550e8400-e29b-41d4-a716-446655440000"
STATS = "/banks/notes/stats?refresh=true"
CONFIG = "/banks/notes/config"
JOBS = {state: f"/banks/notes/operations?status={state}&limit=1"
        for state in ("pending", "processing", "failed")}


@pytest.fixture
def responses():
    defense = {"enabled": True, "rules": [{"on": "sensitive_data", "action": "block"}]}
    return {
        STATS: {"bank_id": "notes", "total_nodes": 6, "total_documents": 4, "total_observations": 2,
                "pending_operations": 0, "failed_operations": 0,
                "pending_consolidation": 0, "failed_consolidation": 0,
                "paused_mental_models": 0, "last_memory_write_at": "2026-12-12T09:14:00-08:00",
                "last_consolidated_at": None, "details": "private-source"},
        CONFIG: {"bank_id": "notes", "config": {"memory_defense": defense, "model_prompt": "private-source"},
                 "overrides": {"memory_defense": defense}},
        **{path: {"bank_id": "notes", "limit": 1, "offset": 0, "total": 0, "operations": []}
           for path in JOBS.values()},
    }


def job_sample(responses, state, total=3):
    responses[JOBS[state]].update(total=total, operations=[{
        "id": OPERATION_ID, "status": state, "error_message": "private-source",
        "result_metadata": {"content": "private-source"},
    }])


def test_quiet_bank_projects_allowlisted_metadata(responses):
    requests = []

    def backend(path):
        requests.append(path)
        return responses[path]

    result = bank_health(backend, "notes")
    assert requests == [STATS, CONFIG, *JOBS.values()]
    assert result["status"] == "quiet" and result["unavailable"] == []
    assert result["stats"]["total_documents"] == 4
    assert result["stats"]["last_memory_write_at"] == "2026-12-12T17:14:00+00:00"
    assert result["stats"]["last_consolidated_at"] is None
    assert result["protections"] == {"effective_sensitive_data_blocking": True,
                                    "stored_sensitive_data_blocking": True}
    assert result["jobs"]["processing"] == {"count": 0, "latest_operation_id": None}
    assert "private-source" not in json.dumps(result)


@pytest.mark.parametrize(("signal", "status"), [
    ("pending_operations", "delayed"), ("pending_consolidation", "delayed"),
    ("failed_operations", "failed"), ("failed_consolidation", "failed"),
    ("paused_mental_models", "failed"),
])
def test_bank_stats_detect_backlog_and_failure_even_between_job_samples(responses, signal, status):
    responses[STATS][signal] = 1
    result = bank_health(responses.__getitem__, "notes")
    assert result["status"] == status
    assert result["stats"][signal] == 1


@pytest.mark.parametrize(("state", "status"), [
    ("pending", "delayed"), ("processing", "delayed"), ("failed", "failed"),
])
def test_job_summary_preserves_count_and_stable_id_only(responses, state, status):
    job_sample(responses, state, total=3)
    result = bank_health(responses.__getitem__, "notes")
    assert result["status"] == status
    assert result["jobs"][state] == {"count": 3, "latest_operation_id": OPERATION_ID}
    assert "private-source" not in json.dumps(result)


def test_inherited_protection_does_not_count_as_stored(responses):
    responses[CONFIG]["overrides"] = {}
    result = bank_health(responses.__getitem__, "notes")
    assert result["protections"] == {"effective_sensitive_data_blocking": True,
                                    "stored_sensitive_data_blocking": False}
    responses[CONFIG]["config"]["memory_defense"]["enabled"] = 1
    assert bank_health(responses.__getitem__, "notes")["protections"]["effective_sensitive_data_blocking"] is False


@pytest.mark.parametrize("bad", [None, "0", True, -1, 2**63])
def test_invalid_count_is_unknown(responses, bad):
    responses[STATS]["paused_mental_models"] = bad
    result = bank_health(responses.__getitem__, "notes")
    assert result["status"] == "unavailable" and result["stats"] is None


def test_missing_counts_and_transport_errors_do_not_imply_quiet(responses):
    del responses[STATS]["pending_consolidation"]

    def backend(path):
        if path == JOBS["processing"]:
            raise RuntimeError("private-source")
        return responses[path]

    result = bank_health(backend, "notes")
    assert result["status"] == "unavailable"
    assert result["stats"] is None and result["jobs"]["processing"] is None
    assert result["unavailable"] == ["stats", "jobs.processing"]
    assert "private-source" not in json.dumps(result)


@pytest.mark.parametrize("damage", ["bank", "missing total", "wrong filter", "private ID", "too many rows"])
def test_bad_job_readback_is_unknown(responses, damage):
    job_sample(responses, "failed")
    page = responses[JOBS["failed"]]
    if damage == "bank":
        page["bank_id"] = "another-bank"
    elif damage == "missing total":
        page.pop("total")
    elif damage == "wrong filter":
        page["operations"][0]["status"] = "processing"
    elif damage == "private ID":
        page["operations"][0]["id"] = "private-source"
    else:
        page["operations"] *= 2
    result = bank_health(responses.__getitem__, "notes")
    assert result["status"] == "unavailable" and result["jobs"]["failed"] is None
    assert "private-source" not in json.dumps(result)


def test_wrong_bank_configuration_and_untimed_writes_are_unknown(responses):
    responses[CONFIG]["bank_id"] = "another-bank"
    responses[STATS]["last_memory_write_at"] = "2026-12-12T09:14:00"
    result = bank_health(responses.__getitem__, "notes")
    assert result["protections"] is None and result["stats"] is None
    assert result["unavailable"] == ["stats", "protections"]


@pytest.mark.parametrize("bank_id", [None, "../notes", "notes%2Foutside", "notes?offset=0", "https://example.test"])
def test_invalid_bank_selector_never_calls_backend(bank_id):
    def backend(_path):
        pytest.fail("invalid selector reached the backend")

    with pytest.raises(ValueError, match="invalid bank selector"):
        bank_health(backend, bank_id)

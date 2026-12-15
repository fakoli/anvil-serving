"""Project current Hindsight bank metadata for the serving owner."""

from datetime import datetime, timezone
import re

from ..memory_access import BANK


_COUNTS = (
    "total_nodes", "total_documents", "total_observations",
    "pending_operations", "failed_operations", "pending_consolidation",
    "failed_consolidation", "paused_mental_models",
)
_JOB_STATES = ("pending", "processing", "failed")
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                        r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})")
_OPERATION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _count(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("invalid count")
    return value


def _timestamp(value):
    if value is None:
        return None
    if type(value) is not str or not _TIMESTAMP.fullmatch(value):
        raise ValueError("invalid timestamp")
    return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat()


def _metadata(backend, path, bank_id):
    value = backend(path)
    if type(value) is not dict or value.get("bank_id") != bank_id:
        raise ValueError("bank readback differs")
    return value


def _stats(value):
    counts = {name: _count(value[name]) for name in _COUNTS}
    return {**counts,
            "last_memory_write_at": _timestamp(value["last_memory_write_at"]),
            "last_consolidated_at": _timestamp(value["last_consolidated_at"])}


def _blocks_sensitive_data(defense):
    return (type(defense) is dict and set(defense) == {"enabled", "rules"}
            and defense["enabled"] is True
            and defense["rules"] == [{"on": "sensitive_data", "action": "block"}])


def _protections(value):
    config, overrides = value["config"], value["overrides"]
    if type(config) is not dict or type(overrides) is not dict:
        raise ValueError("invalid bank configuration")
    return {"effective_sensitive_data_blocking": _blocks_sensitive_data(config.get("memory_defense")),
            "stored_sensitive_data_blocking": _blocks_sensitive_data(overrides.get("memory_defense"))}


def _jobs(value, status):
    jobs = value["operations"]
    count = _count(value["total"])
    if (_count(value["offset"]) != 0 or _count(value["limit"]) != 1
            or type(jobs) is not list or len(jobs) != min(count, 1)):
        raise ValueError("invalid job summary")
    operation_id = None
    if jobs:
        job = jobs[0]
        if type(job) is not dict or job.get("status") != status:
            raise ValueError("job status differs")
        operation_id = job.get("id")
        if type(operation_id) is not str or not _OPERATION_ID.fullmatch(operation_id):
            raise ValueError("invalid operation ID")
    return {"count": count, "latest_operation_id": operation_id}


def bank_health(backend, bank_id) -> dict:
    """Read only a caller-verified bank ID, with separate live metadata samples."""
    if type(bank_id) is not str or not BANK.fullmatch(bank_id):
        raise ValueError("invalid bank selector")
    prefix = "/banks/" + bank_id
    unavailable = []

    def read(path, label, project, *arguments):
        try:
            metadata = _metadata(backend, prefix + path, bank_id)
            return project(metadata, *arguments)
        except Exception:
            # Backend errors and unknown fields may contain private content.
            unavailable.append(label)
            return None

    stats = read("/stats?refresh=true", "stats", _stats)
    protections = read("/config", "protections", _protections)
    jobs = {state: read(f"/operations?status={state}&limit=1", f"jobs.{state}", _jobs, state)
            for state in _JOB_STATES}
    if unavailable:
        status = "unavailable"
    elif (stats["failed_operations"] or stats["failed_consolidation"]
          or stats["paused_mental_models"] or jobs["failed"]["count"]):
        status = "failed"
    elif (stats["pending_operations"] or stats["pending_consolidation"]
          or jobs["pending"]["count"] or jobs["processing"]["count"]):
        status = "delayed"
    else:
        status = "quiet"
    return {"status": status, "stats": stats, "protections": protections,
            "jobs": jobs, "unavailable": unavailable}

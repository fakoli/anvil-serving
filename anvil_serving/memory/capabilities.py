"""Versioned survey of backend operations; this catalog grants no authority.

The edition flags describe surveyed schemas, not live deployment capabilities.
The caller must obtain deployment and authorization facts from trusted sources.
This module only presents those facts and must never decide dispatch authority.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping

SCHEMA = "anvil-memory-capabilities/v1"
SURVEY_VERSION = "hindsight-operation-survey/v1"
SURVEYED_OSS_VERSION = "1.3.2"
SURVEYED_CLOUD_VERSION = "1.3.0"

# Method, path template, disposition, observed OSS schema, observed Cloud schema,
# deprecated. "Absent" means absent from the surveyed deployment, not from all
# upstream editions. No entry by itself establishes a supported operation.
OPERATIONS = (
    ('GET', '/health', 'Read candidate', True, False, False),
    ('GET', '/health/live', 'Read candidate', True, True, False),
    ('GET', '/health/ready', 'Read candidate', True, True, False),
    ('GET', '/metrics', 'Read candidate', True, False, False),
    ('POST', '/organizations/{org_id}/webhooks', 'Absent', False, True, False),
    ('GET', '/organizations/{org_id}/webhooks', 'Absent', False, True, False),
    ('PATCH', '/organizations/{org_id}/webhooks/{webhook_id}', 'Absent', False, True, False),
    ('DELETE', '/organizations/{org_id}/webhooks/{webhook_id}', 'Absent', False, True, False),
    ('GET', '/v1/api-keys/scoped', 'Absent', False, True, False),
    ('POST', '/v1/api-keys/scoped', 'Absent', False, True, False),
    ('DELETE', '/v1/api-keys/scoped/{key_id}', 'Absent', False, True, False),
    ('GET', '/v1/bank-template-schema', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks', 'Read candidate', True, True, False),
    ('PUT', '/v1/default/banks/{bank_id}', 'Bound creation only', True, True, False),
    ('PATCH', '/v1/default/banks/{bank_id}', 'Recovery blocks', True, True, False),
    ('DELETE', '/v1/default/banks/{bank_id}', 'Diagnostics only', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/aliases', 'Read candidate', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/aliases', 'Recovery blocks', True, True, False),
    ('PATCH', '/v1/default/banks/{bank_id}/aliases/{alias}', 'Recovery blocks', True, True, False),
    ('DELETE', '/v1/default/banks/{bank_id}/aliases/{alias}', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/attachments/{attachment_id}', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/audit-logs', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/audit-logs/stats', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/audit-logs/{log_id}', 'Read candidate', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/background', 'Legacy', True, True, True),
    ('POST', '/v1/default/banks/{bank_id}/clone', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/config', 'Read candidate', True, True, False),
    ('PATCH', '/v1/default/banks/{bank_id}/config', 'Recovery blocks', True, True, False),
    ('DELETE', '/v1/default/banks/{bank_id}/config', 'Recovery blocks', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/consolidate', 'Recovery blocks', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/consolidation-strategies/preview', 'Recovery blocks', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/consolidation/recover', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/directives', 'Read candidate', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/directives', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/directives/{directive_id}', 'Read candidate', True, True, False),
    ('PATCH', '/v1/default/banks/{bank_id}/directives/{directive_id}', 'Recovery blocks', True, True, False),
    ('DELETE', '/v1/default/banks/{bank_id}/directives/{directive_id}', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/document-transfer', 'Legacy', True, True, True),
    ('POST', '/v1/default/banks/{bank_id}/document-transfer', 'Legacy', True, True, True),
    ('POST', '/v1/default/banks/{bank_id}/document-transfer/export', 'Legacy', True, True, True),
    ('GET', '/v1/default/banks/{bank_id}/documents', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/documents/{document_id}', 'Read candidate', True, True, False),
    ('PATCH', '/v1/default/banks/{bank_id}/documents/{document_id}', 'Recovery blocks', True, True, False),
    ('DELETE', '/v1/default/banks/{bank_id}/documents/{document_id}', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/documents/{document_id}/chunks', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/documents/{document_id}/history', 'Read candidate', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/documents/{document_id}/reprocess', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/entities', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/entities/graph', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/entities/{entity_id}', 'Read candidate', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/entities/{entity_id}/regenerate', 'Legacy', True, True, True),
    ('GET', '/v1/default/banks/{bank_id}/export', 'Read candidate', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/files/retain', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/graph', 'Read candidate', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/health/llm', 'Recovery blocks', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/import', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/knowledge-base/export', 'Legacy', True, True, True),
    ('POST', '/v1/default/banks/{bank_id}/knowledge-base/folders', 'Legacy', True, True, True),
    ('PATCH', '/v1/default/banks/{bank_id}/knowledge-base/nodes/{node_id}', 'Legacy', True, True, True),
    ('DELETE', '/v1/default/banks/{bank_id}/knowledge-base/nodes/{node_id}', 'Legacy', True, True, True),
    ('POST', '/v1/default/banks/{bank_id}/knowledge-base/pages', 'Legacy', True, True, True),
    ('GET', '/v1/default/banks/{bank_id}/knowledge-base/pages/{page_id}', 'Legacy', True, True, True),
    ('GET', '/v1/default/banks/{bank_id}/knowledge-base/search', 'Legacy', True, True, True),
    ('GET', '/v1/default/banks/{bank_id}/knowledge-base/tree', 'Legacy', True, True, True),
    ('GET', '/v1/default/banks/{bank_id}/llm-requests', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/llm-requests/stats', 'Read candidate', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/memories', 'Restricted retain', True, True, False),
    ('DELETE', '/v1/default/banks/{bank_id}/memories', 'Recovery blocks', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/memories/dry-run-extract', 'Recovery blocks', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/memories/get', 'Absent', True, False, False),
    ('GET', '/v1/default/banks/{bank_id}/memories/list', 'Read candidate', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/memories/recall', 'Query', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/memories/{memory_id}', 'Read candidate', True, True, False),
    ('PATCH', '/v1/default/banks/{bank_id}/memories/{memory_id}', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/memories/{memory_id}/history', 'Read candidate', True, True, False),
    ('DELETE', '/v1/default/banks/{bank_id}/memories/{memory_id}/observations', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/mental-models', 'Read candidate', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/mental-models', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/mental-models/search', 'Absent', True, False, False),
    ('GET', '/v1/default/banks/{bank_id}/mental-models/{mental_model_id}', 'Read candidate', True, True, False),
    ('PATCH', '/v1/default/banks/{bank_id}/mental-models/{mental_model_id}', 'Recovery blocks', True, True, False),
    ('DELETE', '/v1/default/banks/{bank_id}/mental-models/{mental_model_id}', 'Recovery blocks', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/mental-models/{mental_model_id}/clear', 'Recovery blocks', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/mental-models/{mental_model_id}/dry-run-refresh', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/mental-models/{mental_model_id}/history', 'Read candidate', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/mental-models/{mental_model_id}/refresh', 'Recovery blocks', True, True, False),
    ('DELETE', '/v1/default/banks/{bank_id}/observations', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/observations/scopes', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/observations/tree', 'Absent', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/operations', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/operations/{operation_id}', 'Read candidate', True, True, False),
    ('DELETE', '/v1/default/banks/{bank_id}/operations/{operation_id}', 'Recovery blocks', True, True, False),
    ('DELETE', '/v1/default/banks/{bank_id}/operations/{operation_id}/delete', 'Recovery blocks', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/operations/{operation_id}/retry', 'Recovery blocks', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/pages', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/pages/export', 'Read candidate', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/pages/folders', 'Recovery blocks', True, True, False),
    ('PATCH', '/v1/default/banks/{bank_id}/pages/nodes/{node_id}', 'Recovery blocks', True, True, False),
    ('DELETE', '/v1/default/banks/{bank_id}/pages/nodes/{node_id}', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/pages/search', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/pages/tree', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/pages/{page_id}', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/profile', 'Legacy', True, True, True),
    ('PUT', '/v1/default/banks/{bank_id}/profile', 'Legacy', True, True, True),
    ('POST', '/v1/default/banks/{bank_id}/prompts/preview', 'Recovery blocks', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/reflect', 'Query', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/security-events', 'Absent', False, True, False),
    ('POST', '/v1/default/banks/{bank_id}/security-events:purge', 'Absent', False, True, False),
    ('GET', '/v1/default/banks/{bank_id}/stats', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/stats/memories-timeseries', 'Read candidate', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/stats/summary', 'Absent', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/tags', 'Read candidate', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/transfer/export', 'Recovery blocks', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/transfer/import', 'Recovery blocks', True, True, False),
    ('POST', '/v1/default/banks/{bank_id}/webhooks', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/webhooks', 'Read candidate', True, True, False),
    ('DELETE', '/v1/default/banks/{bank_id}/webhooks/{webhook_id}', 'Recovery blocks', True, True, False),
    ('PATCH', '/v1/default/banks/{bank_id}/webhooks/{webhook_id}', 'Recovery blocks', True, True, False),
    ('GET', '/v1/default/banks/{bank_id}/webhooks/{webhook_id}/deliveries', 'Read candidate', True, True, False),
    ('GET', '/v1/default/chunks/{chunk_id}', 'Read candidate', True, True, False),
    ('GET', '/v1/default/files/download/{key}', 'Read candidate', True, True, False),
    ('POST', '/v1/default/knowledge-banks', 'Absent', True, True, False),
    ('GET', '/v1/default/knowledge-banks', 'Absent', True, True, False),
    ('GET', '/v1/default/knowledge-banks/{bank_id}', 'Absent', True, True, False),
    ('DELETE', '/v1/default/knowledge-banks/{bank_id}', 'Absent', True, True, False),
    ('GET', '/v1/default/knowledge-banks/{bank_id}/config', 'Absent', True, True, False),
    ('PATCH', '/v1/default/knowledge-banks/{bank_id}/config', 'Absent', True, True, False),
    ('DELETE', '/v1/default/knowledge-banks/{bank_id}/config', 'Absent', True, True, False),
    ('GET', '/v1/default/knowledge-banks/{bank_id}/documents', 'Absent', True, True, False),
    ('GET', '/v1/default/knowledge-banks/{bank_id}/documents/{document_id}', 'Absent', True, True, False),
    ('DELETE', '/v1/default/knowledge-banks/{bank_id}/documents/{document_id}', 'Absent', True, True, False),
    ('GET', '/v1/default/knowledge-banks/{bank_id}/documents/{document_id}/file', 'Absent', True, True, False),
    ('GET', '/v1/default/knowledge-banks/{bank_id}/documents/{document_id}/passages/{index}/media', 'Absent', True, True, False),
    ('POST', '/v1/default/knowledge-banks/{bank_id}/files/ingest', 'Absent', True, True, False),
    ('POST', '/v1/default/knowledge-banks/{bank_id}/ingest', 'Absent', True, True, False),
    ('GET', '/v1/default/knowledge-banks/{bank_id}/operations', 'Absent', True, True, False),
    ('GET', '/v1/default/knowledge-banks/{bank_id}/operations/{operation_id}', 'Absent', True, True, False),
    ('DELETE', '/v1/default/knowledge-banks/{bank_id}/operations/{operation_id}', 'Absent', True, True, False),
    ('DELETE', '/v1/default/knowledge-banks/{bank_id}/operations/{operation_id}/delete', 'Absent', True, True, False),
    ('POST', '/v1/default/knowledge-banks/{bank_id}/operations/{operation_id}/retry', 'Absent', True, True, False),
    ('POST', '/v1/default/knowledge-banks/{bank_id}/search', 'Absent', True, True, False),
    ('GET', '/v1/default/knowledge-banks/{bank_id}/stats/timeseries', 'Absent', True, True, False),
    ('GET', '/v1/default/knowledge-banks/{bank_id}/tags', 'Absent', True, True, False),
    ('DELETE', '/v1/{tenant}/banks/{bank_id}/subjects/erase', 'Absent', False, True, False),
    ('POST', '/v1/{tenant}/banks/{bank_id}/subjects/erase/preview', 'Absent', False, True, False),
    ('POST', '/v1/{tenant}/banks/{bank_id}/subjects/export', 'Absent', False, True, False),
    ('GET', '/v1/{tenant}/exports/{export_id}', 'Absent', False, True, False),
    ('GET', '/v1/{tenant}/privacy-events', 'Absent', False, True, False),
    ('GET', '/v1/{tenant}/privacy-events/{receipt_id}', 'Absent', False, True, False),
    ('GET', '/version', 'Read candidate', True, False, False),
 )

_BY_IDENTIFIER = {(method, path): (disposition, oss, cloud, deprecated)
                  for method, path, disposition, oss, cloud, deprecated in OPERATIONS}


def resolve(method: str, path: str, *, deployment_version: str,
            deployment_operations: Collection[tuple[str, str]],
            authorized: bool, recovery_verified_operations: Mapping[tuple[str, str], bool],
            owner: bool) -> dict | None:
    """Project trusted facts for one exact surveyed method and path template.

    ``authorized`` and ``owner`` must come from the calling service's verified
    policy, never from request fields. Client projections hide unauthorized and
    unavailable operations. Returned status is informational and does not grant
    dispatch: the application must independently enforce its policy at dispatch.
    A recovery hold remains visible until the caller supplies verified readiness.
    """
    if type(authorized) is not bool or type(owner) is not bool:
        raise ValueError("capability decisions require verified boolean facts")
    if (not isinstance(deployment_operations, Collection)
            or isinstance(deployment_operations, (Mapping, str, bytes, bytearray))
            or any(type(item) is not tuple or len(item) != 2
                   or any(type(field) is not str for field in item)
                   for item in deployment_operations)):
        raise ValueError("deployment operations require a collection of method and path pairs")
    if not isinstance(recovery_verified_operations, Mapping) or any(
        type(value) is not bool for value in recovery_verified_operations.values()
    ):
        raise ValueError("recovery decisions require per-operation boolean facts")
    if not isinstance(method, str) or not isinstance(path, str):
        raise ValueError("invalid capability identifier")
    if type(deployment_version) is not str or not deployment_version.strip() or len(deployment_version) > 128:
        raise ValueError("deployment version is required")
    identifier = (method, path)
    entry = _BY_IDENTIFIER.get(identifier)
    if entry is None:
        return None
    disposition, oss, cloud, deprecated = entry
    requires_recovery = (disposition == "Recovery blocks" or
                         (method != "GET" and disposition not in {"Query", "Restricted retain", "Legacy"}))
    owner_only = disposition not in {"Read candidate", "Query", "Restricted retain"}
    if not authorized or (owner_only and not owner):
        status = "unauthorized"
    elif deprecated:
        status = "retired"
    elif disposition == "Diagnostics only":
        status = "unavailable"
    elif identifier not in deployment_operations:
        status = "unavailable"
    elif requires_recovery and not recovery_verified_operations.get(identifier, False):
        status = "held_for_recovery"
    else:
        status = "available"
    if not owner and status in {"unauthorized", "unavailable", "retired", "held_for_recovery"}:
        return None
    result = {"schema": SCHEMA, "method": method, "path": path, "status": status}
    if owner:
        result.update({"survey_version": SURVEY_VERSION, "deployment_version": deployment_version,
                       "disposition": disposition,
                       "surveyed_oss_schema": oss, "surveyed_cloud_schema": cloud,
                       "surveyed_oss_version": SURVEYED_OSS_VERSION,
                       "surveyed_cloud_version": SURVEYED_CLOUD_VERSION,
                       "deprecated": deprecated,
                       "reason": {"unauthorized": "No effective authorization.",
                                  "retired": "Surveyed operation is deprecated.",
                                  "unavailable": ("Diagnostic-only operation is not available for dispatch." if disposition == "Diagnostics only" else "Operation was not verified in this deployment."),
                                  "held_for_recovery": "Recovery proof is required.",
                                  "available": "Verified deployment and authorization facts supplied; dispatch requires its own check."}[status]})
    return result

"""Synthetic 1.2.1 readback through the governed personal transport."""
from dataclasses import replace
from hashlib import sha256
import json

import pytest

from anvil_serving.router.config import MemoryRoute
from anvil_serving.router.keys import Principal
from anvil_serving.router.memory import MemoryRouter
from anvil_serving.router.memory_assistant import AssistantEvidence, EvidenceError


BANK = "personal"
ORIGIN = "http://127.0.0.1:8888"
MEMORY = "11111111-1111-4111-8111-111111111111"
CONTRIBUTOR = "22222222-2222-4222-8222-222222222222"
PREFIX = f"{ORIGIN}/v1/default/banks/{BANK}"
DOCUMENT = {"id": "source", "bank_id": BANK, "original_text": "x" * 4095 + "é further text",
            "updated_at": "2026-01-02T03:04:05.123456+01:00", "document_metadata": {"private": "hidden"}}
RECORD = {"id": MEMORY, "type": "world", "state": "valid", "text": "fixture fact", "document_id": "source",
          "context": "hidden", "source_memories": [{"text": "foreign source"}], "tags": ["hidden"]}
PRINCIPAL = Principal("device", ("memory.user",), ("/v1/memory/mcp",), owner=("alice", "1", "0" * 64))


def _router(*, governed=True, alias="memory.user", access_file="fixture", routes=()):
    calls, replies = [], []

    def transport(url, **kwargs):
        calls.append((url, kwargs))
        value = replies.pop(0)
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, bytes) else json.dumps(value).encode()

    route = MemoryRoute(alias, "connect", "hindsight", BANK, ORIGIN, "NATIVE_TOKEN",
                        access_file=access_file)
    router = MemoryRouter([route, *routes], env={"NATIVE_TOKEN": "fixture"}, transport=transport,
                          policy_reader=object() if governed else None)
    return router, calls, replies


@pytest.fixture
def setup():
    router, calls, replies = _router()
    replies.append({"api_version": "1.2.1", "features": {"store_document_text": True}})
    return AssistantEvidence(router, BANK, principal=PRINCIPAL), calls, replies


def test_native_exact_reads_and_bounded_shared_source_digest(setup):
    evidence, calls, replies = setup
    replies.extend([RECORD, DOCUMENT, DOCUMENT, {**DOCUMENT, "original_text": DOCUMENT["original_text"] + "!"}])
    deployment = evidence.deployment()
    assert deployment == {"version": "1.2.1", "recovery": {}, "operations": {
        ("GET", "/v1/default/banks/{bank_id}/memories/{memory_id}"),
        ("GET", "/v1/default/banks/{bank_id}/documents/{document_id}"),
    }}
    result = evidence.read_memory(BANK, MEMORY)
    assert result["text"] == RECORD["text"] and result["source_memory_ids"] == []
    assert "hidden" not in str(result) and "foreign source" not in str(result)
    excerpt = evidence.read_source(BANK, "source")
    full_digest = sha256(DOCUMENT["original_text"].encode()).hexdigest()
    stamp = evidence.source(BANK, "source")
    assert excerpt == {"document_id": "source", "passage": "x" * 4095, "revision": "2026-01-02T02:04:05.123456Z",
                       "digest": full_digest}
    assert stamp == {"revision": excerpt["revision"], "digest": full_digest}
    assert evidence.source(BANK, "source")["digest"] != full_digest
    assert [url for url, _ in calls] == [
        ORIGIN + "/version", PREFIX + "/memories/" + MEMORY, *(PREFIX + "/documents/source" for _ in range(3)),
    ]
    for _, request in calls:
        assert request["method"] == "GET" and request["data"] is None
        assert request["headers"] == {"Authorization": "Bearer fixture"}
    assert calls[0][1]["timeout"] <= 1.0 and calls[0][1]["max_bytes"] == 8192


@pytest.mark.parametrize("overrides", [
    {"state": "invalidated"}, {"state": None}, {"id": CONTRIBUTOR}, {"bank_id": "another"},
    {"source_memory_ids": [None]}, {"text": "é" * 20000},
])
def test_wrong_or_invalid_fact_fails_safely(setup, overrides):
    evidence, _, replies = setup
    replies.append({**RECORD, **overrides})
    with pytest.raises(EvidenceError, match="^assistant evidence unavailable$"):
        evidence.read_memory(BANK, MEMORY)


def test_incomplete_derived_lineage_is_preserved_without_nested_contents(setup):
    evidence, _, replies = setup
    observation = {**RECORD, "type": "observation"}
    replies.extend([observation, {**observation, "source_memory_ids": [CONTRIBUTOR] * 66}])
    assert "source_memory_ids" not in evidence.read_memory(BANK, MEMORY)
    result = evidence.read_memory(BANK, MEMORY)
    assert result["source_memory_ids"] == [CONTRIBUTOR] * 65
    assert "source_memories" not in result


@pytest.mark.parametrize("overrides", [
    {"bank_id": "another"}, {"id": "different"}, {"original_text": None}, {"updated_at": "private"},
    {"updated_at": "2026-01-02T03:04:05"}, {"original_text": " "}, {"updated_at": None},
])
def test_source_identity_revision_and_text_are_required(setup, overrides):
    evidence, _, replies = setup
    replies.append({**DOCUMENT, **overrides})
    with pytest.raises(EvidenceError, match="^assistant evidence unavailable$"):
        evidence.source(BANK, "source")


def test_no_lookup_for_unbound_bank_or_unsafe_selector(setup):
    evidence, calls, _ = setup
    with pytest.raises(EvidenceError):
        evidence.read_memory("another", MEMORY)
    with pytest.raises(EvidenceError):
        evidence.read_source(BANK, "../history")
    assert not calls


@pytest.mark.parametrize("bad_version", [{"api_version": "1.3.2"}, {"version": "1.2.1"},
                                         b'{"api_version":"1.2.0","api_version":"1.2.1"}'])
def test_unverified_deployment_never_dispatches_bank_read(bad_version):
    router, calls, replies = _router()
    replies.append(bad_version)
    evidence = AssistantEvidence(router, BANK, principal=PRINCIPAL)
    with pytest.raises(EvidenceError):
        evidence.read_memory(BANK, MEMORY)
    assert [url for url, _ in calls] == [ORIGIN + "/version"]


@pytest.mark.parametrize(("options", "principal"), [
    ({"governed": False}, PRINCIPAL),
    ({"alias": "memory.other"}, replace(PRINCIPAL, models=("memory.other",))),
    ({"access_file": None}, PRINCIPAL),
    ({}, replace(PRINCIPAL, paths=())),
    ({}, replace(PRINCIPAL, owner=None)),
    ({}, replace(PRINCIPAL, is_bot=True)),
    ({"routes": (MemoryRoute("memory.other", "another", "hindsight", BANK,
                             "http://127.0.0.1:8889", "NATIVE_TOKEN"),)}, PRINCIPAL),
])
def test_unsupported_authority_does_not_dispatch_even_version(options, principal):
    router, calls, _ = _router(**options)
    with pytest.raises(EvidenceError):
        AssistantEvidence(router, BANK, principal=principal).deployment()
    assert not calls


def test_transport_failure_is_redacted_and_does_not_retain_admission(setup):
    evidence, _, replies = setup
    replies.extend([OSError("owner token and private source"), DOCUMENT])
    with pytest.raises(EvidenceError, match="^assistant evidence unavailable$"):
        evidence.source(BANK, "source")
    assert evidence.source(BANK, "source")["digest"] == sha256(DOCUMENT["original_text"].encode()).hexdigest()

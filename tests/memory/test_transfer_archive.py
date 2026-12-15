"""Fixture archives follow the pinned native transfer layout, with no service."""
from copy import deepcopy
from hashlib import sha256
from io import BytesIO, UnsupportedOperation
import json
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest

from anvil_serving.memory import transfer_archive
from anvil_serving.memory.transfer_archive import TransferArchiveError, preservation, screen_archive


_SOURCE = "source"
_TIME = "2026-01-02T03:04:05Z"
_FACT = {
    "text": "A note is reusable.", "source_id": "11111111-1111-4111-8111-111111111111",
    "fact_type": "world", "context": "notes", "event_date": _TIME, "occurred_start": None,
    "occurred_end": None, "mentioned_at": None, "metadata": {"source": "guide"}, "tags": ["topic"],
    "observation_scopes": None, "chunk_index": 0, "entities": ["A note"], "causal_relations": [],
    "created_at": None, "consolidated_at": None, "consolidation_failed_at": None,
}
_DOCUMENT = {
    "id": "note-1", "original_text": "A reusable note.", "retain_params": {"context": "notes", "event_date": None},
    "tags": ["topic"], "created_at": _TIME,
    "chunks": [{"chunk_index": 0, "chunk_text": "A reusable note."}], "facts": [_FACT],
}
_BASE_MANIFEST = {
    "schema_version": 1, "source_bank_id": _SOURCE, "exported_at": _TIME, "archive_type": "documents",
    "observation_count": 0, "mental_model_count": 0, "knowledge_page_count": 0, "directive_count": 0,
    "webhook_count": 0, "includes_history": False, "scope": None, "attachment_count": 0,
    "operation_count": 0, "invalidated_memory_count": 0, "bank_rows_json_encoding": None,
}


class _Stream(BytesIO):
    def seek(self, *_args):
        # Native writes local headers followed by streaming data descriptors.
        raise UnsupportedOperation


class _UTF8Entry(ZipInfo):
    def _encodeFilenameFlags(self):
        return self.filename.encode("utf-8"), self.flag_bits | 0x0800


def _archive(documents, *, manifest=None, extras=()):
    manifest = {**_BASE_MANIFEST, "document_count": len(documents),
                "fact_count": sum(len(document["facts"]) for document in documents), **(manifest or {})}
    entries = [(f"documents/{index:06d}.json", document) for index, document in enumerate(documents)]
    output = _Stream()
    with ZipFile(output, "w") as archive:
        for name, value in [*entries, ("manifest.json", manifest), *extras]:
            data = value if type(value) is bytes else json.dumps(value).encode()
            archive.writestr(_UTF8Entry(name), data, compress_type=ZIP_DEFLATED)
    return output.getvalue()


def _approved(documents):
    return {item["id"]: sha256(item["original_text"].encode()).hexdigest() for item in documents}


def sample_archive(bank="source", *, mutation=None):
    """One selected note with faults relative to the same approval when requested."""
    document, manifest, extras = deepcopy(_DOCUMENT), {"source_bank_id": bank}, []
    if mutation == "fact":
        document["facts"][0]["text"] = "The note has changed."
    elif mutation == "chunk":
        document["chunks"][0]["chunk_text"] = "A changed passage."
    elif mutation == "history":
        manifest["includes_history"] = True
    elif mutation == "extra":
        extras.append(("history/audit_log.json", []))
    elif mutation is not None:
        raise ValueError("unknown fixture mutation")
    return _archive([document], manifest=manifest, extras=extras), bank, _approved([_DOCUMENT])


def test_screen_returns_content_free_metadata_for_native_stream():
    raw, bank, documents = sample_archive()
    assert screen_archive(raw, bank, documents) == {
        "archive_sha256": sha256(raw).hexdigest(), "document_count": 1, "fact_count": 1, "chunk_count": 1,
    }
    assert documents == _approved([_DOCUMENT])


def test_preservation_is_independent_of_bank_and_export_timestamp():
    raw, bank, documents = sample_archive()
    moved = _archive([_DOCUMENT], manifest={"source_bank_id": "target", "exported_at": "2026-01-03T03:04:05Z"})
    before, after = preservation(raw, bank, documents), preservation(moved, "target", documents)
    assert screen_archive(raw, bank, documents)["archive_sha256"] != screen_archive(moved, "target", documents)["archive_sha256"]
    assert before == after
    assert before == {"content_sha256": before["content_sha256"], "document_count": 1, "fact_count": 1, "chunk_count": 1}
    assert len(before["content_sha256"]) == 64


@pytest.mark.parametrize("mutation", ["fact", "chunk"])
def test_preservation_detects_changes_with_the_same_original_source(mutation):
    before = preservation(*sample_archive())
    after = preservation(*sample_archive("target", mutation=mutation))
    assert before["content_sha256"] != after["content_sha256"]
    assert (after["document_count"], after["fact_count"], after["chunk_count"]) == (1, 1, 1)


@pytest.mark.parametrize("mutation", ["history", "extra"])
def test_preservation_uses_screening_boundary(mutation):
    with pytest.raises(TransferArchiveError):
        preservation(*sample_archive(mutation=mutation))


def test_preservation_uses_document_and_fact_content_instead_of_native_order_and_uuid():
    first = deepcopy(_DOCUMENT)
    first["tags"] = ["one", "two"]
    first["facts"][0]["tags"] = ["one", "two"]
    second_fact = {**_FACT, "source_id": "22222222-2222-4222-8222-222222222222", "text": "A second fact."}
    second_fact["causal_relations"] = [{"target_fact_index": 0, "relation_type": "caused_by"}]
    first["facts"].append(second_fact)
    second = {**deepcopy(_DOCUMENT), "id": "note-2", "facts": [], "chunks": []}
    approved = _approved([first, second])
    before = preservation(_archive([first, second]), _SOURCE, approved)

    imported = deepcopy(first)
    imported["tags"].reverse()
    imported["facts"].reverse()
    imported["facts"][0]["causal_relations"][0]["target_fact_index"] = 1
    imported["facts"][0]["source_id"] = "33333333-3333-4333-8333-333333333333"
    imported["facts"][0]["mentioned_at"] = "2026-01-02T04:04:05+01:00"
    imported["facts"][1]["tags"].reverse()
    imported["facts"][1]["source_id"] = "44444444-4444-4444-8444-444444444444"
    assert preservation(_archive([second, imported]), _SOURCE, approved) == before

    imported["facts"][0]["causal_relations"][0]["relation_type"] = "prevents"
    assert preservation(_archive([second, imported]), _SOURCE, approved)["content_sha256"] != before["content_sha256"]


def test_preservation_detects_lost_rows_and_document_metadata():
    before = preservation(*sample_archive())
    approved = _approved([_DOCUMENT])
    changed_document = {**_DOCUMENT, "retain_params": {"context": "different", "event_date": None}}
    assert preservation(_archive([changed_document]), _SOURCE, approved)["content_sha256"] != before["content_sha256"]
    changed_document = {**_DOCUMENT, "facts": [], "chunks": []}
    after = preservation(_archive([changed_document]), _SOURCE, approved)
    assert after["content_sha256"] != before["content_sha256"]
    assert (after["document_count"], after["fact_count"], after["chunk_count"]) == (1, 0, 0)


def test_preservation_holds_ambiguous_causal_identity_without_changing_screening():
    other = {**_FACT, "source_id": "22222222-2222-4222-8222-222222222222",
             "causal_relations": [{"target_fact_index": 0, "relation_type": "caused_by"}]}
    document = {**_DOCUMENT, "facts": [_FACT, other]}
    raw, approved = _archive([document]), _approved([document])
    assert screen_archive(raw, _SOURCE, approved)["fact_count"] == 2
    with pytest.raises(TransferArchiveError):
        preservation(raw, _SOURCE, approved)


def test_exact_approved_set_and_scoped_native_relations():
    first = deepcopy(_DOCUMENT)
    second = {**deepcopy(_DOCUMENT), "id": "Notes/project plan.md", "facts": []}
    next_fact = {**_FACT, "source_id": "22222222-2222-4222-8222-222222222222", "fact_type": "experience"}
    next_fact["causal_relations"] = [{"target_fact_index": 0, "relation_type": "caused_by"}]
    first["facts"].append(next_fact)
    raw = _archive([second, first])
    meta = screen_archive(raw, _SOURCE, _approved([first, second]))
    assert (meta["document_count"], meta["fact_count"], meta["chunk_count"]) == (2, 2, 2)


@pytest.mark.parametrize("approval", ["different digest", "different id", "wrong bank", "omitted", "additional"])
def test_refuses_archive_outside_approval(approval):
    raw, bank, documents = sample_archive()
    if approval == "different digest":
        documents["note-1"] = "f" * 64
    elif approval == "different id":
        documents["note-2"] = documents.pop("note-1")
    elif approval == "wrong bank":
        bank = "other"
    elif approval == "omitted":
        documents.clear()
    else:
        documents["note-2"] = "f" * 64
    with pytest.raises(TransferArchiveError, match="^document transfer archive unavailable or outside the approved subset$"):
        screen_archive(raw, bank, documents)


@pytest.mark.parametrize("override", [
    {"archive_type": "bank"}, {"includes_history": True}, {"operation_count": 1}, {"schema_version": True},
    {"scope": {"data": True, "bank_config": False, "history": True}}, {"fact_count": 2},
    {"document_count": True}, {"observation_count": False}, {"unrecognized": "private"},
])
def test_bank_sections_version_and_counts_fail_closed(override):
    raw = _archive([_DOCUMENT], manifest=override)
    with pytest.raises(TransferArchiveError):
        screen_archive(raw, _SOURCE, _approved([_DOCUMENT]))


@pytest.mark.parametrize("member", [
    "history/audit_log.json", "data/invalidated_memory_units.json", "observations.json", "blobs/000000",
    "documents/000000.json", "documents/000001.json", "../manifest.json",
])
def test_refuses_additional_and_ambiguous_members(member):
    if member == "documents/000000.json":
        with pytest.warns(UserWarning, match="Duplicate name"):
            raw = _archive([_DOCUMENT], extras=[(member, {})])
    else:
        raw = _archive([_DOCUMENT], extras=[(member, {})])
    with pytest.raises(TransferArchiveError):
        screen_archive(raw, _SOURCE, _approved([_DOCUMENT]))


@pytest.mark.parametrize("override", [
    {"fact_type": "observation"}, {"created_at": _TIME}, {"chunk_index": True}, {"chunk_index": 17},
    {"causal_relations": [{"target_fact_index": 1, "relation_type": "caused_by"}]},
    {"causal_relations": [{"target_fact_index": 0, "relation_type": "caused_by"}]},
    {"causal_relations": [{"target_fact_index": 0, "relation_type": "invalid"}]},
    {"source_id": "unrecognized"}, {"source_memory_ids": []}, {"event_date": True},
    {"event_date": "2026-01-02T03:04:05+00:60"},
])
def test_refuses_malformed_and_history_bearing_facts(override):
    document = {**_DOCUMENT, "facts": [{**_FACT, **override}]}
    with pytest.raises(TransferArchiveError):
        screen_archive(_archive([document]), _SOURCE, _approved([document]))


def test_refuses_duplicate_json_keys_and_duplicate_rows():
    document = deepcopy(_DOCUMENT)
    document["facts"].append(deepcopy(_FACT))
    duplicate_id = {**document, "id": "note-2"}
    matching_approval = _approved([document, duplicate_id])
    for raw, approval in (
        (_archive([document]), _approved([document])),
        (_archive([_DOCUMENT, _DOCUMENT]), matching_approval),
        (_archive([{**_DOCUMENT, "chunks": _DOCUMENT["chunks"] * 2}]), _approved([_DOCUMENT])),
    ):
        with pytest.raises(TransferArchiveError):
            screen_archive(raw, _SOURCE, approval)

    manifest = {**_BASE_MANIFEST, "document_count": 1, "fact_count": 1}
    archive_bytes = _Stream()
    with ZipFile(archive_bytes, "w", ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest).replace('"fact_count": 1', '"fact_count": 1, "fact_count": 1'))
        archive.writestr("documents/000000.json", json.dumps(_DOCUMENT))
    with pytest.raises(TransferArchiveError):
        screen_archive(archive_bytes.getvalue(), _SOURCE, _approved([_DOCUMENT]))


def test_refuses_duplicate_relationship_within_one_document():
    relation = {"target_fact_index": 0, "relation_type": "caused_by"}
    second = {**_FACT, "source_id": "22222222-2222-4222-8222-222222222222",
              "causal_relations": [relation, relation]}
    document = {**_DOCUMENT, "facts": [_FACT, second]}
    with pytest.raises(TransferArchiveError):
        screen_archive(_archive([document]), _SOURCE, _approved([document]))


def test_refuses_corrupt_compressed_bytes_and_ignored_prefix_or_trailer():
    raw, bank, documents = sample_archive()
    with ZipFile(BytesIO(raw)) as archive:
        info = archive.getinfo("documents/000000.json")
    body = bytearray(raw)
    body[info.header_offset + 30 + len(info.filename) + 1] ^= 0x80
    for invalid in (bytes(body), raw + b"extra", b"extra" + raw):
        with pytest.raises(TransferArchiveError):
            screen_archive(invalid, bank, documents)


def test_expanded_budget_holds_before_reading_payload(monkeypatch):
    raw, bank, documents = sample_archive()
    monkeypatch.setattr(transfer_archive, "_MAX_EXPANDED", 10)
    monkeypatch.setattr(transfer_archive, "_read_member", lambda *_args: pytest.fail("must not expand"))
    with pytest.raises(TransferArchiveError):
        screen_archive(raw, bank, documents)

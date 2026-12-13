"""Screen a Hindsight 1.2.1 document subset before notes are merged."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import re
from struct import Struct, error as StructError
from uuid import UUID
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
import zlib

from ..memory_access import BANK
from ..observability.dashboard.contracts import digest, strict_json

MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_DOCUMENTS = 32
_MAX_EXPANDED = 16 * 1024 * 1024
_MAX_MEMBER = 4 * 1024 * 1024
_MAX_MANIFEST = 8192
_MAX_ROWS = 4096
_END = Struct("<4s4H2IH")
_LOCAL = Struct("<4s5H3I2H")
_DESCRIPTOR = Struct("<4sIII")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)"
)

_MANIFEST_COUNTS = (
    "observation_count", "mental_model_count", "knowledge_page_count", "directive_count",
    "webhook_count", "attachment_count", "operation_count", "invalidated_memory_count",
)
_MANIFEST_REQUIRED = {"schema_version", "source_bank_id", "archive_type", "document_count", "fact_count"}
_MANIFEST_OPTIONAL = {*_MANIFEST_COUNTS, "exported_at", "scope", "includes_history", "bank_rows_json_encoding"}
_DOCUMENT_REQUIRED = {"id", "original_text", "chunks", "facts"}
_DOCUMENT_OPTIONAL = {"retain_params", "tags", "created_at"}
_DATES = ("event_date", "occurred_start", "occurred_end", "mentioned_at")
_LIFECYCLE = ("created_at", "consolidated_at", "consolidation_failed_at")
_FACT_REQUIRED = {"text", "fact_type", "chunk_index"}
_FACT_OPTIONAL = {"source_id", "context", "metadata", "tags", "observation_scopes", "entities",
                  "causal_relations", *_DATES, *_LIFECYCLE}
_CAUSAL_TYPES = {"caused_by", "causes", "enables", "prevents"}


class TransferArchiveError(ValueError):
    """A refusal which carries no archive contents or internal identifiers."""


def _fields(value, required, optional=()):
    if type(value) is not dict or not required <= value.keys() or value.keys() - required - set(optional):
        raise ValueError


def _text(value, limit, *, nonempty=True):
    if (type(value) is not str or len(value.encode("utf-8")) > limit or "\x00" in value
            or (nonempty and not value.strip())):
        raise ValueError


def _document_id(value):
    _text(value, 512)
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError


def _timestamp(value):
    if value is not None:
        if type(value) is not str or len(value) > 32 or not _TIMESTAMP.fullmatch(value):
            raise ValueError
        datetime.fromisoformat(value)


def _strings(values, *, limit=128):
    if type(values) is not list or len(values) > limit:
        raise ValueError
    for value in values:
        _text(value, 1024)
    if len(set(values)) != len(values):
        raise ValueError


def _metadata(values):
    if type(values) is not dict or len(values) > 128:
        raise ValueError
    for name, value in values.items():
        _text(name, 256)
        _text(value, 32768, nonempty=False)


def _scopes(value):
    if value is None or (type(value) is str and value in {"per_tag", "combined", "all_combinations", "shared"}):
        return
    if type(value) is not list or len(value) > 32:
        raise ValueError
    for tags in value:
        _strings(tags, limit=32)


def _retain_params(value):
    if value is None:
        return
    _fields(value, set(), {"context", "event_date", "metadata", "strategy", "entities",
                           "resolve_entities", "observation_scopes"})
    _timestamp(value.get("event_date"))
    _scopes(value.get("observation_scopes"))
    _metadata(value.get("metadata", {}))
    if "context" in value:
        _text(value["context"], 32768, nonempty=False)
    if "strategy" in value:
        _text(value["strategy"], 128)
    if "resolve_entities" in value and type(value["resolve_entities"]) is not bool:
        raise ValueError
    entities = value.get("entities", [])
    if type(entities) is not list or len(entities) > 128:
        raise ValueError
    for entry in entities:
        _fields(entry, {"text", "type"})
        _text(entry["text"], 1024)
        _text(entry["type"], 128)


def _zip_members(raw, names):
    """Bind the ZIP directory to a single unambiguous physical archive."""
    end = len(raw) - _END.size
    signature, disk, directory_disk, disk_count, count, size, offset, comment = _END.unpack_from(raw, end)
    if (signature != b"PK\x05\x06" or disk or directory_disk or comment
            or count != len(names) or disk_count != count
            or size != sum(46 + len(name) for name in names) or offset + size != end):
        raise ValueError
    with ZipFile(BytesIO(raw)) as archive:
        members = sorted(archive.infolist(), key=lambda entry: entry.header_offset)
    if (len(members) != len(names) or {entry.filename for entry in members} != names
            or sum(entry.file_size for entry in members) > _MAX_EXPANDED):
        raise ValueError
    position = 0
    for entry in members:
        name = entry.filename.encode("ascii")
        member_limit = _MAX_MANIFEST if entry.filename == "manifest.json" else _MAX_MEMBER
        file_type = (entry.external_attr >> 16) & 0o170000
        if (entry.orig_filename != entry.filename or entry.header_offset != position or entry.extra
                or entry.comment or entry.volume or entry.is_dir() or entry.external_attr & 0x10
                or file_type not in (0, 0o100000)
                or entry.flag_bits & ~0x0808 or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                or not 1 <= entry.file_size <= member_limit or not 1 <= entry.compress_size <= MAX_ARCHIVE_BYTES):
            raise ValueError
        header = _LOCAL.unpack_from(raw, position)
        signature, _, flags, method, _, _, crc, compressed, expanded, name_size, extra_size = header
        described = bool(flags & 0x0008)
        expected = (entry.CRC, entry.compress_size, entry.file_size)
        start = position + _LOCAL.size
        if (signature != b"PK\x03\x04" or flags != entry.flag_bits or method != entry.compress_type
                or extra_size or name_size != len(name) or raw[start:start + name_size] != name
                or (crc, compressed, expanded) != ((0, 0, 0) if described else expected)):
            raise ValueError
        start += name_size
        position = start + entry.compress_size
        if described:
            descriptor = _DESCRIPTOR.unpack_from(raw, position)
            if descriptor != (b"PK\x07\x08", *expected):
                raise ValueError
            position += _DESCRIPTOR.size
        if position > offset:
            raise ValueError
        yield entry, start
    if position != offset:
        raise ValueError


def _read_member(raw, entry, start):
    encoded = memoryview(raw)[start:start + entry.compress_size]
    if entry.compress_type == ZIP_DEFLATED:
        decoder = zlib.decompressobj(-zlib.MAX_WBITS)
        data = decoder.decompress(encoded, entry.file_size + 1)
        if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError
    else:
        data = bytes(encoded)
    if len(data) != entry.file_size or zlib.crc32(data) != entry.CRC:
        raise ValueError
    return strict_json(data.decode("utf-8"))


def _manifest(value, source_bank, count):
    _fields(value, _MANIFEST_REQUIRED, _MANIFEST_OPTIONAL)
    if (type(value["schema_version"]) is not int or value["schema_version"] != 1
            or value["source_bank_id"] != source_bank or value["archive_type"] != "documents"
            or type(value["document_count"]) is not int or value["document_count"] != count
            or type(value["fact_count"]) is not int or not 0 <= value["fact_count"] <= _MAX_ROWS
            or value.get("includes_history", False) is not False or value.get("bank_rows_json_encoding") is not None):
        raise ValueError
    for key in _MANIFEST_COUNTS:
        count = value.get(key, 0)
        if type(count) is not int or count:
            raise ValueError
    scope = value.get("scope")
    if scope is not None:
        _fields(scope, {"data", "bank_config", "history"})
        if scope["data"] is not True or scope["bank_config"] is not False or scope["history"] is not False:
            raise ValueError
    _timestamp(value.get("exported_at"))
    return value["fact_count"]


def _fact(value, index, fact_count, chunk_indices, source_ids):
    _fields(value, _FACT_REQUIRED, _FACT_OPTIONAL)
    if (type(value["fact_type"]) is not str or value["fact_type"] not in {"world", "experience"}
            or type(value["chunk_index"]) is not int or value["chunk_index"] not in chunk_indices
            or any(value.get(field) is not None for field in _LIFECYCLE)):
        raise ValueError
    _text(value["text"], 32768)
    if value.get("context") is not None:
        _text(value["context"], 32768, nonempty=False)
    source = value.get("source_id")
    if source is not None:
        if type(source) is not str or len(source) != 36 or str(UUID(source)) != source or source in source_ids:
            raise ValueError
        source_ids.add(source)
    for key in _DATES:
        _timestamp(value.get(key))
    _strings(value.get("tags", []))
    _strings(value.get("entities", []))
    _metadata(value.get("metadata", {}))
    _scopes(value.get("observation_scopes"))
    relations = value.get("causal_relations", [])
    if type(relations) is not list or len(relations) > 128:
        raise ValueError
    seen = set()
    for relation in relations:
        _fields(relation, {"target_fact_index", "relation_type"})
        target, kind = relation["target_fact_index"], relation["relation_type"]
        if (type(target) is not int or not 0 <= target < fact_count or target == index
                or type(kind) is not str or kind not in _CAUSAL_TYPES or (target, kind) in seen):
            raise ValueError
        seen.add((target, kind))


def _document(value, approved, source_ids):
    _fields(value, _DOCUMENT_REQUIRED, _DOCUMENT_OPTIONAL)
    identity, text = value["id"], value["original_text"]
    _document_id(identity)
    _text(text, _MAX_MEMBER)
    if approved.pop(identity, None) != sha256(text.encode("utf-8")).hexdigest():
        raise ValueError
    _timestamp(value.get("created_at"))
    _retain_params(value.get("retain_params"))
    _strings(value.get("tags", []))
    chunks, facts = value["chunks"], value["facts"]
    if type(chunks) is not list or type(facts) is not list or max(len(chunks), len(facts)) > _MAX_ROWS:
        raise ValueError
    chunk_indices = set()
    for chunk in chunks:
        _fields(chunk, {"chunk_index", "chunk_text"})
        index = chunk["chunk_index"]
        if type(index) is not int or not 0 <= index < _MAX_ROWS or index in chunk_indices:
            raise ValueError
        _text(chunk["chunk_text"], 262144)
        chunk_indices.add(index)
    for index, fact in enumerate(facts):
        _fact(fact, index, len(facts), chunk_indices, source_ids)
    return len(facts), len(chunks)


def _utc(value):
    return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat() if value is not None else None


def _fact_content(fact):
    dates = {name: _utc(fact.get(name)) for name in _DATES}
    if dates["occurred_start"] is None and dates["mentioned_at"] is None:
        # Native merge uses event_date as mentioned_at when both other dates
        # are absent. Its next export expresses the same effective timestamp.
        dates["mentioned_at"] = dates["event_date"]
    return {
        "text": fact["text"],
        "fact_type": fact["fact_type"],
        "chunk_index": fact["chunk_index"],
        "context": fact.get("context") or "",
        "metadata": fact.get("metadata", {}),
        "tags": sorted(fact.get("tags", [])),
        "entities": sorted(fact.get("entities", [])),
        "observation_scopes": fact.get("observation_scopes"),
        **dates,
    }


def _document_content(document):
    facts = document["facts"]
    # Native merge generates new source IDs. Relate stable fact content across
    # exports by resolving the archive-local ordinals before sorting.
    fact_digests = [digest(_fact_content(fact)) for fact in facts]
    frequency = Counter(fact_digests)
    relations = []
    for source, fact in zip(fact_digests, facts):
        for relation in fact.get("causal_relations", []):
            target = fact_digests[relation["target_fact_index"]]
            if frequency[source] != 1 or frequency[target] != 1:
                raise ValueError
            relations.append((source, relation["relation_type"], target))

    retain_params = dict(document.get("retain_params") or {})
    if "event_date" in retain_params:
        retain_params["event_date"] = _utc(retain_params["event_date"])
    return digest({
        "original_text": document["original_text"],
        "created_at": _utc(document.get("created_at")),
        "retain_params": retain_params,
        "tags": sorted(document.get("tags", [])),
        "chunks": sorted(document["chunks"], key=lambda chunk: chunk["chunk_index"]),
        "facts": sorted(fact_digests),
        "relations": sorted(relations),
    })


def _inspect(raw, source_bank, documents, *, content=None):
    try:
        if (type(raw) is not bytes or not _END.size <= len(raw) <= MAX_ARCHIVE_BYTES
                or type(source_bank) is not str or BANK.fullmatch(source_bank) is None
                or type(documents) is not dict or not 1 <= len(documents) <= MAX_DOCUMENTS):
            raise ValueError
        for identity, original_digest in documents.items():
            _document_id(identity)
            if type(original_digest) is not str or not _DIGEST.fullmatch(original_digest):
                raise ValueError
        approved = documents.copy()
        names = {"manifest.json", *(f"documents/{index:06d}.json" for index in range(len(approved)))}
        source_ids = set()
        declared_facts = None
        fact_count = chunk_count = 0
        for entry, start in _zip_members(raw, names):
            value = _read_member(raw, entry, start)
            if entry.filename == "manifest.json":
                declared_facts = _manifest(value, source_bank, len(documents))
            else:
                facts, chunks = _document(value, approved, source_ids)
                fact_count += facts
                chunk_count += chunks
                if max(fact_count, chunk_count) > _MAX_ROWS:
                    raise ValueError
                if content is not None:
                    content[value["id"]] = _document_content(value)
        if approved or declared_facts != fact_count:
            raise ValueError
    except (ValueError, BadZipFile, StructError, zlib.error, RecursionError, OverflowError):
        raise TransferArchiveError("document transfer archive unavailable or outside the approved subset") from None
    return {"document_count": len(documents), "fact_count": fact_count, "chunk_count": chunk_count}


def screen_archive(raw: bytes, source_bank: str, documents: dict[str, str]) -> dict:
    """Match an exact approved document subset and return content-free metadata.

    The caller binds bytes to the trusted native export. Document digests cover
    original text; the archive digest covers every accepted byte for import.
    """
    counts = _inspect(raw, source_bank, documents)
    return {"archive_sha256": sha256(raw).hexdigest(), **counts}


def preservation(raw: bytes, source_bank: str, documents: dict[str, str]) -> dict:
    """Screen the subset and hash its logical documents, facts, and relations."""
    projected = {}
    counts = _inspect(raw, source_bank, documents, content=projected)
    return {"content_sha256": digest({"schema": "anvil-memory-transfer-content/v1", "documents": projected}), **counts}

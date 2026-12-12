"""Curated Hindsight import stays explicit, idempotent, and source-safe."""
from __future__ import annotations

import json
import os
from pathlib import Path
import urllib.parse

import pytest

from anvil_serving import cli, memory_import


def _config(tmp_path: Path, source: Path, files: list[str] | None = None) -> Path:
    path = tmp_path / "memory-import.toml"
    paths = files or ["MEMORY.md"]
    rendered = ", ".join(json.dumps(item) for item in paths)
    path.write_text(
        "schema_version = 1\n"
        "base_url = \"http://127.0.0.1:8888\"\n"
        "bank = \"migration\"\n"
        "auth_file = %s\n"
        "[[sources]]\n"
        "id = \"codex-primary\"\n"
        "harness = \"codex\"\n"
        "root = %s\n"
        "files = [%s]\n" % (
            json.dumps(str(tmp_path / "protected-token")),
            json.dumps(str(source)),
            rendered,
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def source_root(tmp_path):
    if os.name != "nt":
        root = tmp_path / "source"
        root.mkdir()
        yield root
        return
    from tests.bootstrap_windows_fixtures import windows_fixture_tree

    with windows_fixture_tree() as tree:
        yield tree.root


def _defense_transport(documents, calls):
    def transport(method, url, token, payload=None):
        calls.append((method, url, payload))
        if url.endswith("/config"):
            return 200, {"config": {"memory_defense": memory_import._DEFENSE}}
        if method == "GET":
            document_id = urllib.parse.unquote(url.rsplit("/", 1)[-1])
            return (200, documents[document_id]) if document_id in documents else (404, {})
        if method == "POST":
            item = payload["items"][0]
            documents[item["document_id"]] = {
                "document_metadata": item["metadata"],
                "content_hash": memory_import.hashlib.sha256(item["content"].encode()).hexdigest(),
                "tags": item["tags"],
            }
            return 200, {"success": True}
        if method == "PATCH":
            document_id = urllib.parse.unquote(url.rsplit("/", 1)[-1])
            documents[document_id]["tags"] = payload["tags"]
            return 200, {"success": True}
        raise AssertionError((method, url))
    return transport


def test_rejects_traversal_and_symlink_sources(tmp_path, source_root):
    source = source_root
    (source / "MEMORY.md").write_text("safe", encoding="utf-8")
    with pytest.raises(memory_import.MemoryImportError, match="unsafe"):
        memory_import.load_config(_config(tmp_path, source, ["../MEMORY.md"]))
    config = _config(tmp_path, source)
    unsafe_root = source / ".." / source.name
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            json.dumps(str(source)), json.dumps(str(unsafe_root))
        ),
        encoding="utf-8",
    )
    with pytest.raises(memory_import.MemoryImportError, match="identity"):
        memory_import.load_config(config)
    try:
        (source / "linked.md").symlink_to(source / "MEMORY.md")
    except OSError:
        pytest.skip("symlink creation is unavailable on this host")
    config = _config(tmp_path, source, ["linked.md"])
    with pytest.raises(memory_import.MemoryImportError, match="unsafe"):
        memory_import.import_memories(config)


def test_rejects_bad_config_types_and_credential_newlines(tmp_path, source_root, monkeypatch):
    source = source_root
    (source / "MEMORY.md").write_text("safe", encoding="utf-8")
    config = _config(tmp_path, source)
    config.write_text(config.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = true"), encoding="utf-8")
    with pytest.raises(memory_import.MemoryImportError, match="schema version"):
        memory_import.load_config(config)
    config = _config(tmp_path, source)
    config.write_text(config.read_text(encoding="utf-8").replace('harness = "codex"', "harness = []"), encoding="utf-8")
    with pytest.raises(memory_import.MemoryImportError, match="identity"):
        memory_import.load_config(config)
    config = _config(tmp_path, source)
    monkeypatch.setattr(memory_import, "read_private_auth_file", lambda *_args, **_kwargs: b"secret\n")
    with pytest.raises(memory_import.MemoryImportError, match="credential"):
        memory_import.import_memories(config, confirm=True)


def test_default_transport_uses_retain_and_read_deadlines(tmp_path, source_root, monkeypatch):
    source = source_root
    (source / "MEMORY.md").write_text("safe", encoding="utf-8")
    monkeypatch.setattr(memory_import, "read_private_auth_file", lambda *_args, **_kwargs: b"secret")
    observed = []

    class Response:
        status = 200

        def __init__(self, body):
            self._body = json.dumps(body).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _limit):
            return self._body

    class Opener:
        def open(self, request, *, timeout):
            observed.append((request.get_method(), timeout))
            if request.get_method() == "GET" and request.full_url.endswith("/config"):
                return Response({"config": {"memory_defense": memory_import._DEFENSE}})
            if request.get_method() == "GET":
                response = Response({})
                response.status = 404
                return response
            return Response({"success": True})

    monkeypatch.setattr(memory_import.urllib.request, "build_opener", lambda *_args: Opener())
    report = memory_import.import_memories(_config(tmp_path, source), confirm=True)

    assert report["imported"] == 1
    assert observed == [
        ("GET", memory_import.READ_REQUEST_TIMEOUT_SECONDS),
        ("GET", memory_import.READ_REQUEST_TIMEOUT_SECONDS),
        ("POST", memory_import.RETAIN_REQUEST_TIMEOUT_SECONDS),
        ("PATCH", memory_import.READ_REQUEST_TIMEOUT_SECONDS),
    ]


def test_unmarked_document_retries_after_timeout_then_completed_rerun_skips(tmp_path, source_root, monkeypatch):
    source = source_root
    (source / "MEMORY.md").write_text("safe", encoding="utf-8")
    config = _config(tmp_path, source)
    monkeypatch.setattr(memory_import, "read_private_auth_file", lambda *_args, **_kwargs: b"secret")
    chunk = memory_import.plan_import(memory_import.load_config(config))[0]
    documents = {chunk.document_id: {
        "document_metadata": memory_import._metadata(chunk),
        "content_hash": chunk.content_sha256,
        "tags": memory_import._tags(chunk, complete=False),
    }}
    attempts = {"post": 0, "patch": 0}
    post_document_ids = []

    def transport(method, url, token, payload=None):
        if url.endswith("/config"):
            return 200, {"config": {"memory_defense": memory_import._DEFENSE}}
        if method == "GET":
            document_id = urllib.parse.unquote(url.rsplit("/", 1)[-1])
            return (200, documents[document_id]) if document_id in documents else (404, {})
        if method == "POST":
            attempts["post"] += 1
            post_document_ids.append(payload["items"][0]["document_id"])
            if attempts["post"] == 1:
                raise memory_import.MemoryImportError("Hindsight request failed")
            item = payload["items"][0]
            documents[item["document_id"]] = {
                "document_metadata": item["metadata"],
                "content_hash": memory_import.hashlib.sha256(item["content"].encode()).hexdigest(),
                "tags": item["tags"],
            }
            return 200, {"success": True}
        if method == "PATCH":
            attempts["patch"] += 1
            document_id = urllib.parse.unquote(url.rsplit("/", 1)[-1])
            documents[document_id]["tags"] = payload["tags"]
            return 200, {"success": True}
        raise AssertionError((method, url))

    timed_out = memory_import.import_memories(config, confirm=True, transport=transport)
    assert attempts == {"post": 1, "patch": 0}
    recovered = memory_import.import_memories(config, confirm=True, transport=transport)
    rerun = memory_import.import_memories(config, confirm=True, transport=transport)

    assert timed_out["skipped"] == 0 and timed_out["failed_chunks"] == [chunk.document_id]
    assert timed_out["failed_chunk_metadata"] == [{"document_id": chunk.document_id, "http_status": None}]
    assert recovered["imported"] == 1 and recovered["failed_chunks"] == []
    assert rerun["skipped"] == 1 and rerun["imported"] == 0
    assert attempts == {"post": 2, "patch": 1}
    assert post_document_ids == [chunk.document_id, chunk.document_id]


def test_lost_retain_acknowledgment_retries_unmarked_same_identity(tmp_path, source_root, monkeypatch):
    (source_root / "MEMORY.md").write_text("reviewed memory", encoding="utf-8")
    config = _config(tmp_path, source_root)
    chunk = memory_import.plan_import(memory_import.load_config(config))[0]
    documents, calls = {}, []
    backend = _defense_transport(documents, calls)

    def transport(method, url, token, payload=None):
        result = backend(method, url, token, payload)
        if method == "POST":
            raise memory_import.MemoryImportError("retain acknowledgment lost")
        return result

    monkeypatch.setattr(memory_import, "read_private_auth_file", lambda *_args, **_kwargs: b"secret")
    uncertain = memory_import.import_memories(config, confirm=True, transport=transport)
    assert uncertain["failed_chunks"] == [chunk.document_id]
    assert uncertain["failed_chunk_metadata"] == [{"document_id": chunk.document_id, "http_status": None}]
    assert memory_import.COMPLETION_TAG not in documents[chunk.document_id]["tags"]
    assert not any(method == "PATCH" for method, _, _ in calls)

    retried = memory_import.import_memories(config, confirm=True, transport=backend)
    assert retried["imported"] == 1 and retried["failed_chunks"] == []
    assert memory_import.COMPLETION_TAG in documents[chunk.document_id]["tags"]
    posted_ids = [payload["items"][0]["document_id"] for method, _, payload in calls if method == "POST"]
    assert posted_ids == [chunk.document_id, chunk.document_id]


def test_mixed_import_preview_partial_rejection_and_retry(tmp_path, source_root, monkeypatch):
    filenames = ["complete.md", "new.md", "rejected.md", "later.md"]
    for filename in filenames:
        (source_root / filename).write_text(filename, encoding="utf-8")
    config = _config(tmp_path, source_root, filenames)
    chunks = memory_import.plan_import(memory_import.load_config(config))
    # Freeze the format already persisted by v1 independently of the current writer.
    digest = "e4451e79ea09adbbaf7c3836b5f50919772227025407996175105abc6fb90f82"
    original_id = f"memory-import:codex-primary:complete.md:{digest}:0"
    assert chunks[0].document_id == original_id
    documents = {original_id: {
        "document_metadata": {
            "source_id": "codex-primary", "harness": "codex", "source_file": "complete.md",
            "source_sha256": digest, "chunk_index": "0", "importer_version": "1",
        },
        "content_hash": digest,
        "tags": ["memory-import", "codex", "memory-import-complete-v1"],
    }}
    original_complete = json.loads(json.dumps(documents[chunks[0].document_id]))
    calls = []
    backend = _defense_transport(documents, calls)
    reject = True

    def transport(method, url, token, payload=None):
        if method == "POST" and payload["items"][0]["document_id"] == chunks[2].document_id and reject:
            calls.append((method, url, payload))
            raise memory_import.MemoryImportError("Hindsight request was rejected", http_status=422)
        return backend(method, url, token, payload)

    monkeypatch.setattr(memory_import, "read_private_auth_file", lambda *_args, **_kwargs: b"secret")
    preview = memory_import.import_memories(config, transport=transport)
    assert preview["apply"] is False and preview["changed"] is False
    assert preview["chunks"] == 4 and calls == []
    assert documents == {chunks[0].document_id: original_complete}

    partial = memory_import.import_memories(config, confirm=True, transport=transport)
    assert (partial["imported"], partial["skipped"]) == (1, 1)
    assert partial["failed_chunks"] == [chunks[2].document_id]
    assert partial["failed_chunk_metadata"] == [{"document_id": chunks[2].document_id, "http_status": 422}]
    assert chunks[3].document_id not in documents
    assert documents[chunks[0].document_id] == original_complete
    assert "memory-import-complete-v1" in documents[chunks[1].document_id]["tags"]

    reject = False
    resumed = memory_import.import_memories(config, confirm=True, transport=transport)
    assert (resumed["imported"], resumed["skipped"]) == (2, 2)
    assert resumed["failed_chunks"] == []
    assert documents[chunks[0].document_id] == original_complete
    posted_ids = [payload["items"][0]["document_id"] for method, _, payload in calls if method == "POST"]
    assert posted_ids == [chunks[1].document_id, chunks[2].document_id, chunks[2].document_id, chunks[3].document_id]


def test_lost_completion_acknowledgment_is_reported_then_verified_without_retain(tmp_path, source_root, monkeypatch):
    (source_root / "MEMORY.md").write_text("reviewed memory", encoding="utf-8")
    config = _config(tmp_path, source_root)
    chunk = memory_import.plan_import(memory_import.load_config(config))[0]
    documents, calls = {}, []
    backend = _defense_transport(documents, calls)

    def transport(method, url, token, payload=None):
        result = backend(method, url, token, payload)
        if method == "PATCH":
            raise memory_import.MemoryImportError("completion acknowledgment lost")
        return result

    monkeypatch.setattr(memory_import, "read_private_auth_file", lambda *_args, **_kwargs: b"secret")
    uncertain = memory_import.import_memories(config, confirm=True, transport=transport)
    assert uncertain["changed"] is True and uncertain["imported"] == 0
    assert uncertain["failed_chunks"] == [chunk.document_id]
    assert uncertain["failed_chunk_metadata"] == [{"document_id": chunk.document_id, "http_status": None}]
    assert memory_import.COMPLETION_TAG in documents[chunk.document_id]["tags"]

    verified = memory_import.import_memories(config, confirm=True, transport=backend)
    assert verified["skipped"] == 1 and verified["imported"] == 0
    assert verified["changed"] is False and verified["failed_chunks"] == []
    assert [payload["items"][0]["document_id"] for method, _, payload in calls if method == "POST"] == [chunk.document_id]


def test_canonical_cli_dispatches_preview_and_partial_failure(tmp_path, source_root, monkeypatch, capsys):
    source = source_root
    (source / "MEMORY.md").write_text("safe", encoding="utf-8")
    config = _config(tmp_path, source)
    monkeypatch.setattr(
        memory_import,
        "read_private_auth_file",
        lambda *_args, **_kwargs: pytest.fail("preview read credential"),
    )

    assert cli.main(["harness", "memory-import", "--config", str(config)]) == 0
    assert '"apply": false' in capsys.readouterr().out

    monkeypatch.setattr(
        memory_import,
        "import_memories",
        lambda *_args, **_kwargs: {"failed_chunks": ["safe-id"]},
    )
    assert cli.main(["harness", "memory-import", "--config", str(config)]) != 0

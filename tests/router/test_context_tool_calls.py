import json
import os

import pytest

from anvil_serving.context.export import ContextError
from anvil_serving.context_harness import LocalContextTool


def call(arguments):
    return {
        "id": "call_123",
        "type": "function",
        "function": {"name": "search_repository", "arguments": arguments},
    }


def test_harness_only_offers_question_and_preserves_correlation(monkeypatch):
    schema = LocalContextTool.function_tool()
    assert schema["type"] == "function"
    assert schema["function"]["name"] == "search_repository"
    parameters = schema["function"]["parameters"]
    assert parameters["required"] == ["question"] and not parameters["additionalProperties"]
    tool = object.__new__(LocalContextTool)
    monkeypatch.setattr(tool, "invoke", lambda **fields: fields)
    request = call(json.dumps({"question": "how do widgets work?"}))
    original = json.dumps(request)
    assert tool.invoke_call(request) == {
        "tool_call_id": "call_123",
        "question": "how do widgets work?",
    }
    assert json.dumps(request) == original


@pytest.mark.parametrize(
    "request_body",
    [
        call('{"question":"test","paths":["outside.txt"]}'),
        call('{"question":"first","question":"again"}'),
        call('{"question":"test","strategy":"v3"}'),
        call('{"question":true}'),
        call('{"question":""}'),
        call('{"question":"test"}') | {"type": "other"},
        call('{"question":"test"}') | {"function": {"name": "unknown", "arguments": "{}"}},
        call("not JSON"),
        call("[]" * 9000),
        call("[]"),
        {},
        None,
    ],
)
def test_malformed_or_scope_changing_calls_rejected_before_lookup(request_body):
    tool = object.__new__(LocalContextTool)

    with pytest.raises(ContextError, match="invalid_tool_call"):
        tool.invoke_call(request_body)


@pytest.mark.parametrize("question", ["\ud800", "\u2713" * 3000], ids=["surrogate", "utf8_limit"])
def test_question_requires_bounded_utf8_before_binding(question):
    tool = object.__new__(LocalContextTool)
    with pytest.raises(ContextError, match="invalid_tool_call"):
        tool.invoke_call(call(json.dumps({"question": question})))


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "O_NOFOLLOW"), reason="protected local files required"
)
def test_protected_input_checks_the_opened_file(tmp_path, monkeypatch):
    from anvil_serving.context_harness import _read_spec

    spec = tmp_path / "spec"
    spec.write_text('{"version": 1}')
    spec.chmod(0o600)
    replacement = tmp_path / "other"
    replacement.write_text('{"version": 2}')
    replacement.chmod(0o644)
    alias = tmp_path / "alias"
    alias.symlink_to(spec)
    for invalid in (alias, replacement):
        with pytest.raises(ContextError, match="unprotected_file"):
            _read_spec(invalid)
    original = os.fstat

    def swap_after_stat(fd):
        info = original(fd)
        if replacement.exists():
            replacement.replace(spec)
        return info

    monkeypatch.setattr(os, "fstat", swap_after_stat)
    assert _read_spec(spec) == {"version": 1}
    assert not replacement.exists()


def test_local_export_enforces_total_before_reading_overflow_blob(tmp_path, monkeypatch):
    from anvil_serving.context import export

    reads = []

    def fake_git(root, *args, input_bytes=None):
        if args[0] == "rev-parse":
            return bytes(root) + b"\n"
        if args[0] == "ls-tree":
            return b"".join(
                b"100644 blob " + b"a" * 40 + b"\t" + name.encode() + b"\0"
                for name in args[args.index("--") + 1 :]
            )
        if args[1] == "-t":
            return b"commit\n"
        if args[1] == "--batch-check":
            return (b"a" * 40 + b" blob 262144\n") * len(input_bytes.splitlines())
        reads.append(args)
        raise AssertionError("blob read before preflight")

    monkeypatch.setattr(export, "_git", fake_git)
    with pytest.raises(ContextError, match="export_too_large"):
        export.candidate_snapshot(
            tmp_path,
            collection="example",
            revision="a" * 40,
            epoch=1,
            destination="context-local",
            paths=[f"{i}.txt" for i in range(33)],
        )
    assert reads == []


def test_protected_files_fail_closed_without_nofollow(tmp_path, monkeypatch):
    from anvil_serving.router.context_gateway import _private

    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    with pytest.raises(ContextError, match="unsupported_platform"):
        _private(tmp_path / "unused")

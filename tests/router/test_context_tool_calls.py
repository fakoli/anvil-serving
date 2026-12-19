import json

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

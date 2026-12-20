"""Strict Chat Completions selection protocol for isolated repository clients."""

import json
import re
import threading

from .export import ContextError, canonical, digest
from .packing import _MARKERS
from .transport import REQUEST_LIMIT, _pairs, exchange, request_envelope

SEARCH = "search_repository"
READ = "read_repository"
MAX_CALLS = 6


def check_controls(text):
    if any(marker in text for marker in _MARKERS):
        raise ContextError("template_control")


def function_call(call):
    """Shared with the original owner-local search adapter."""
    try:
        if (
            not isinstance(call, dict)
            or call.keys() != {"type", "id", "function"}
            or call["type"] != "function"
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", call["id"])
            or not isinstance(call["function"], dict)
            or call["function"].keys() != {"name", "arguments"}
        ):
            raise ValueError
        name = call["function"]["name"]
        raw = call["function"]["arguments"]
        if not isinstance(raw, str) or len(raw) > 65536:
            raise ValueError
        args = json.loads(raw, object_pairs_hook=_pairs)
        if not isinstance(args, dict):
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ContextError("invalid_tool_call") from None
    if "answer" in args:
        raise ContextError("answer_during_selection")
    if name == SEARCH:
        question = args.get("question")
        if args.keys() != {"question"} or not isinstance(question, str) or not question.strip():
            raise ContextError("invalid_tool_call")
        check_controls(question)
        try:
            if len(question.encode()) > 8192:
                raise ContextError("invalid_tool_call")
        except UnicodeEncodeError:
            raise ContextError("invalid_tool_call") from None
    elif name == READ:
        if not isinstance(args.get("handle"), str) or not (
            (args.keys() == {"handle", "section"} and type(args["section"]) is int)
            or (
                args.keys() == {"handle", "start", "end"}
                and type(args["start"]) is int
                and type(args["end"]) is int
            )
        ):
            raise ContextError("invalid_range")
    else:
        raise ContextError("unknown_function")
    return call["id"], name, args


def selection(message):
    if not isinstance(message, dict):
        raise ContextError("invalid_selection")
    if "answer" in message or message.get("content") not in ("", None):
        raise ContextError("answer_during_selection")
    calls = message.get("tool_calls")
    if (
        message.keys() - {"role", "content", "tool_calls"}
        or message.get("role") != "assistant"
        or not isinstance(calls, list)
        or not 1 <= len(calls) <= MAX_CALLS
    ):
        raise ContextError("invalid_selection")
    parsed = [function_call(call) for call in calls]
    if len({call_id for call_id, _, _ in parsed}) != len(parsed):
        raise ContextError("duplicate_call")
    return parsed


def _stream_deltas(choices, terminal):
    """Validate a bounded, complete list of single choices for either turn type."""
    if type(choices) is not list:
        raise ContextError("invalid_stream")
    finished = False
    size = 0
    for choice in choices:
        if (
            finished
            or not isinstance(choice, dict)
            or choice.keys() - {"logprobs"} != {"index", "delta", "finish_reason"}
            or not isinstance(choice.get("logprobs"), (dict, type(None)))
            or type(choice["index"]) is not int
            or choice["index"] != 0
        ):
            raise ContextError("invalid_stream")
        try:
            size += len(canonical(choice))
        except (TypeError, ValueError, RecursionError):
            raise ContextError("invalid_stream") from None
        if size > 65536:
            raise ContextError("overflow")
        delta = choice["delta"]
        if (
            not isinstance(delta, dict)
            or delta.keys() - {"role", "tool_calls", "content", "reasoning_content", "refusal"}
            or delta.get("refusal") is not None
            or not isinstance(delta.get("content"), (str, type(None)))
            or not isinstance(delta.get("reasoning_content"), (str, type(None)))
            or delta.get("role", "assistant") != "assistant"
            or not isinstance(delta.get("tool_calls", []), list)
        ):
            raise ContextError("invalid_stream")
        yield delta
        finished = choice["finish_reason"] == terminal
        if choice["finish_reason"] is not None and not finished:
            raise ContextError("incomplete_stream")
    if not finished:
        raise ContextError("incomplete_stream")


def streamed_answer(choices):
    """Accept text with optional reasoning. No refusal, tools or empty final answer."""
    parts = []
    for delta in _stream_deltas(choices, "stop"):
        if delta.get("tool_calls"):
            raise ContextError("invalid_answer")
        parts.append(delta.get("content") or "")
    text = "".join(parts)
    if not text.strip():
        raise ContextError("invalid_answer")
    return text


def streamed_selection(choices):
    """Assemble a list of single choices through the terminal tool_calls finish."""
    calls = []
    for delta in _stream_deltas(choices, "tool_calls"):
        if delta.get("content") not in ("", None):
            raise ContextError("answer_during_selection")
        for part in delta.get("tool_calls", []):
            if (
                not isinstance(part, dict)
                or type(part.get("index")) is not int
                or not 0 <= part["index"] <= len(calls)
                or part["index"] >= MAX_CALLS
                or not isinstance(part.get("function"), dict)
            ):
                raise ContextError("invalid_stream")
            function = part["function"]
            fragment = function.get("arguments", "")
            if not isinstance(fragment, str):
                raise ContextError("invalid_stream")
            if part["index"] == len(calls):
                if (
                    part.keys() != {"index", "id", "type", "function"}
                    or function.keys() - {"name", "arguments"}
                    or "name" not in function
                ):
                    raise ContextError("invalid_stream")
                calls.append(
                    {
                        "id": part["id"],
                        "type": part["type"],
                        "function": {"name": function["name"], "arguments": fragment},
                    }
                )
            else:
                if part.keys() != {"index", "function"} or function.keys() != {"arguments"}:
                    raise ContextError("invalid_stream")
                calls[part["index"]]["function"]["arguments"] += fragment
    message = {"role": "assistant", "content": None, "tool_calls": calls}
    selection(message)
    return message


def _message_bytes(messages):
    if (
        not isinstance(messages, list)
        or not messages
        or not all(isinstance(message, dict) for message in messages)
    ):
        raise ContextError("invalid_result")
    try:
        return canonical(messages)
    except (TypeError, ValueError, RecursionError):
        raise ContextError("invalid_result") from None


class ChatTools:
    """One trusted harness, one dedicated owner session. No model-facing connection options."""

    def __init__(self, path, *, owner_uid, owner_pid, session_id):
        self._session_id = session_id
        self._path = path
        self._peer = dict(owner_uid=owner_uid, owner_pid=owner_pid)
        self._provider_model = None
        self._prefix_digest = None
        self._history = []
        self._ids = set()
        self._pending = False
        self._ready = False
        self._selection_required = True
        self._lock = threading.Lock()

    def _exchange(self, payload):
        result = exchange(self._path, payload, **self._peer)
        if isinstance(result, dict) and "error" in result:
            code = result["error"]
            if not isinstance(code, str) or not re.fullmatch(r"[a-z_]{1,48}", code):
                raise ContextError("invalid_result")
            raise ContextError(code)
        return result

    def bind_provider(self, model, messages):
        """Pin the isolated provider's first request before any tool lookup."""
        with self._lock:
            if self._provider_model is not None or self._pending or self._history:
                raise ContextError("denied")
            if not isinstance(model, str) or not model.strip():
                raise ContextError("denied")
            self._prefix_digest = digest(_message_bytes(messages))
            self._provider_model = model

    def apply(self, message, *, model=None):
        """Fail closed on a failed or outstanding batch. Never repair or replay."""
        with self._lock:
            if self._ready or self._pending:
                raise ContextError("outstanding_calls")
            self._pending = True
            if model != self._provider_model:
                raise ContextError("denied")
        try:
            encoded = canonical(message)
        except (ValueError, TypeError, RecursionError):
            raise ContextError("invalid_selection") from None
        if len(encoded) > REQUEST_LIMIT:
            raise ContextError("overflow")
        original = json.loads(encoded)
        calls = selection(original)
        if any(call_id in self._ids for call_id, _, _ in calls):
            raise ContextError("duplicate_call")
        payload = {"session": self._session_id, "selection": original}
        # Only exchange generates the nonce. Every 128-bit hex nonce costs 32 bytes.
        if len(canonical(request_envelope(payload, "0" * 32))) > REQUEST_LIMIT:
            raise ContextError("overflow")
        results = self._exchange(payload)
        if not isinstance(results, list) or len(results) != len(calls):
            raise ContextError("missing_results")
        for (call_id, _, _), result in zip(calls, results):
            if (
                not isinstance(result, dict)
                or result.keys() != {"role", "tool_call_id", "content"}
                or result["role"] != "tool"
                or result["tool_call_id"] != call_id
                or not isinstance(result["content"], str)
            ):
                raise ContextError("invalid_result")
        self._ids.update(call_id for call_id, _, _ in calls)
        self._history.extend([original, *results])
        with self._lock:
            self._ready = True
        return json.loads(canonical(results))

    def continuation(self, *, messages=None, model=None, require_selection=False):
        """Recheck exact history and authority once immediately before disclosure."""
        with self._lock:
            if not self._ready:
                raise ContextError("outstanding_calls")
            self._ready = False
        history = canonical(self._history)
        if self._provider_model is None:
            if messages is not None or model is not None:
                raise ContextError("invalid_result")
        else:
            if model != self._provider_model:
                raise ContextError("denied")
            length = len(self._history)
            if (
                not isinstance(messages, list)
                or digest(_message_bytes(messages[:-length])) != self._prefix_digest
                or _message_bytes(messages[-length:]) != history
            ):
                raise ContextError("invalid_result")
        if self._exchange({"session": self._session_id, "receipt": digest(history)}) is not True:
            raise ContextError("invalid_result")
        with self._lock:
            self._selection_required = require_selection
            self._pending = False
        return json.loads(history)

    def finish(self, choices, *, text):
        """Require a permitted terminal turn and the exact answer visible to the harness."""
        with self._lock:
            if self._pending:
                raise ContextError("outstanding_calls")
            self._pending = True
            if self._selection_required is not False:
                raise ContextError("answer_during_selection")
        if streamed_answer(choices) != text:
            raise ContextError("invalid_answer")

"""Strict Chat Completions selection protocol for isolated repository clients."""

import json
import re
import threading
import time
from dataclasses import dataclass, replace

from ..benchmarking.turn_budget import TurnBudget, TurnReceipt
from .export import ContextError, canonical, digest
from .packing import Counter, _MARKERS, _PREFIX, _pack, _snapshot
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


@dataclass(frozen=True, repr=False)
class CountedTurn:
    """Opaque to the caller except for inspection. Only its originating ledger can send it."""

    body: bytes
    sha256: str
    base: int
    final: int


class TurnLedger:
    """Single trusted client attempt, with one initial user boundary and no retries.

    resolve() reads the current destination. render() optionally runs the real
    same-dialect transform on a private copy and returns final wire bytes.
    send(bytes) must hand off those bytes directly and return the native reply
    with explicit served model and terminal usage, including for streams.
    The transport owns timeout and cancellation of in-flight I/O.
    The ledger gates handoff and result release and never retries. Valid
    usage is charged even when the served identity cannot be verified.
    Use one trusted ChatTools session for this grant throughout the attempt.
    The caller validates streamed selections and passes the resulting message
    to continuation. No arbitrary history is accepted on subsequent turns.
    """

    def __init__(
        self,
        permit,
        counter,
        *,
        resolve,
        served_model,
        render=None,
        budget=TurnBudget(),
        cancelled=lambda: False,
        clock=time.monotonic,
    ):
        if (
            not isinstance(served_model, str)
            or not served_model.strip()
            or type(budget) is not TurnBudget
        ):
            raise ContextError("invalid_binding")
        if not isinstance(counter, Counter):
            raise ContextError("unsupported_counter")
        self._permit = permit
        self._grant = permit.grant
        self._counter = counter
        self._version = counter.version
        self._count = counter.count
        self._limit = counter.limit
        self._markers = counter.control_tokens
        self._resolve = resolve
        self._model = served_model
        self._render = render
        self._cancelled = cancelled
        self._clock = clock
        self._deadline = clock() + 600
        self._remaining = budget
        self._receipts = ()
        self._lock = threading.Lock()
        self._state = "initial"
        self._reads = 0
        self._tools = None

    @property
    def remaining(self):
        return self._remaining

    @property
    def receipts(self):
        return self._receipts

    def _begin(self, expected):
        # Claim a single transition. Never hold the lock over callbacks or I/O.
        with self._lock:
            if self._state != expected:
                raise ContextError("already_used")
            self._state = "closed"
        self._check()

    def _check(self):
        destination = self._resolve()
        self._permit.check()
        if self._cancelled():
            raise ContextError("cancelled")
        if not self._clock() < self._deadline:
            raise ContextError("deadline")
        counter = self._counter
        if (
            self._permit.grant != self._grant
            or destination != self._grant.destination
            or counter.destination != destination
            or counter.version != self._version
            or counter.count is not self._count
            or counter.limit != self._limit
            or counter.control_tokens != self._markers
        ):
            raise ContextError("binding_changed")
        if counter.quarantined:
            raise ContextError("unsupported_counter")

    def _encode(self, doc):
        self._check()
        expected = {**doc, "model": self._model}
        expected.setdefault("stream", False)
        if type(expected["stream"]) is not bool:
            raise ContextError("unsupported_chat")
        if expected["stream"]:
            expected["stream_options"] = {"include_usage": True}
        if self._render is None:
            return canonical(expected)
        wire = self._render(json.loads(canonical(doc)))
        if type(wire) is not bytes:
            raise ContextError("controls_changed")
        # _pack rejects oversized bases and trims oversized candidates before
        # counting. Only parse renderings that can actually fit.
        if len(wire) <= 262144:
            try:
                rendered = json.loads(wire.decode(), object_pairs_hook=_pairs)
                if canonical(rendered) != canonical(expected):
                    raise ValueError
            except (TypeError, ValueError, RecursionError):
                raise ContextError("controls_changed") from None
        self._check()
        return wire

    def _prepare(self, chat, lookup=None, *, continuation=False):
        cap = chat.get("max_tokens")
        if type(cap) is not int or not 0 < cap <= self._remaining.output:
            raise ContextError("budget_exceeded")
        packed = _pack(
            chat,
            self._permit,
            self._counter,
            lookup,
            self._encode,
            continuation=continuation,
            check=self._check,
            input_limit=self._remaining.input,
        )
        self._check()
        if packed.final > self._remaining.input:
            raise ContextError("budget_exceeded")
        if not continuation:
            self._prefix_length = len(chat["messages"])
        self._packed = packed
        self._cap = cap
        turn = CountedTurn(packed.body, packed.sha256, packed.base, packed.final)
        self._turn = turn
        with self._lock:
            self._state = "prepared"
        return turn

    def prepare(self, chat, *, lookup=None, user_index=None):
        """Only augment the declared last user in trusted initial history.

        The marker guards against accidentally packing the same history twice.
        It cannot authenticate edited prose. Controls do not request packing.
        """
        self._begin("initial")
        doc = _snapshot(chat)
        if lookup is not None:
            messages = doc.get("messages")
            if (
                not isinstance(messages, list)
                or not messages
                or type(user_index) is not int
                or user_index != len(messages) - 1
                or any(
                    not isinstance(message, dict)
                    or not isinstance(message.get("content"), str)
                    or _PREFIX in message["content"]
                    for message in messages
                )
            ):
                raise ContextError("invalid_boundary")
        return self._prepare(doc, lookup)

    def continuation(self, message, tools, *, max_tokens):
        """Accept a completed selection and obtain its ordered, reauthorized results."""
        self._begin("answered")
        if (
            type(max_tokens) is not int
            or not 0 < max_tokens <= self._remaining.output
            or not self._remaining.input
        ):
            raise ContextError("budget_exceeded")
        if not isinstance(tools, ChatTools) or self._tools is not None and tools is not self._tools:
            raise ContextError("binding_changed")
        self._tools = tools
        try:
            message = json.loads(canonical(message))
        except (ValueError, TypeError, RecursionError):
            raise ContextError("invalid_selection") from None
        calls = selection(message)
        doc = json.loads(self._packed.body)
        declared = {t["function"]["name"] for t in doc.get("tools", [])}
        if any(name not in declared for _, name, _ in calls):
            raise ContextError("unknown_function")
        choice = doc.get("tool_choice", "auto")
        if choice not in ("auto", "required") and not all(
            choice == {"type": "function", "function": {"name": name}} for _, name, _ in calls
        ):
            raise ContextError("invalid_selection")
        if len(calls) > self._remaining.reads:
            raise ContextError("budget_exceeded")
        self._reads = len(calls)
        self._remaining = replace(self._remaining, reads=self._remaining.reads - self._reads)
        results = tools.apply(message)
        self._check()
        self._permit.evaluate(lambda files: self._verify_results(results, files))
        doc["messages"].extend([message, *results])
        doc.update(model=self._grant.destination.alias, max_tokens=max_tokens)
        doc.pop("stream_options", None)
        return self._prepare(doc, continuation=True)

    def _verify_results(self, results, files):
        """Two legitimate tool clients may share a revision but have disjoint grants."""
        try:
            for result in results:
                batch = json.loads(result["content"], object_pairs_hook=_pairs)
                if (
                    batch["untrusted_repository_data"] is not True
                    or type(batch["remaining_calls"]) is not int
                    or batch["remaining_calls"] != self._remaining.reads
                    or batch["revision"] != self._grant.revision
                    or type(batch["epoch"]) is not int
                    or batch["epoch"] != self._grant.epoch
                    or batch.get("edit_revision") != getattr(self._permit, "edit_revision", None)
                    or not isinstance(batch["records"], list)
                ):
                    raise ValueError
                for record in batch["records"]:
                    data = files[record["label"]]
                    if any(
                        mark in record["text"] or mark in record["label"]
                        for mark in (*_MARKERS, *self._markers)
                    ):
                        raise ValueError
                    left, right = record["start"], record["end"]
                    if not (
                        type(left) is int
                        and type(right) is int
                        and 0 <= left < right <= len(data)
                        and right - left <= 4096
                        and record["text"].encode() == data[left:right]
                    ):
                        raise ValueError
        except (KeyError, TypeError, AttributeError, ValueError, RecursionError):
            raise ContextError("invalid_result") from None

    def _reconcile(self, receipt, reply):
        model_ok = isinstance(reply, dict) and reply.get("model") == self._model
        failure = "invalid_usage" if model_ok else "binding_changed"
        usage = reply.get("usage") if isinstance(reply, dict) else None
        if not isinstance(usage, dict):
            raise ContextError(failure)
        prompt = usage.get("prompt_tokens")
        if type(prompt) is not int or prompt <= 0:
            raise ContextError(failure)
        if model_ok and prompt != receipt.prompt:
            self._counter.quarantined = True
            raise ContextError("count_drift")
        completion = usage.get("completion_tokens")
        details = usage.get("completion_tokens_details")
        if details is None:
            details = {}
        if (
            prompt > self._remaining.input
            or type(completion) is not int
            or not 0 <= completion <= receipt.cap
            or not isinstance(details, dict)
        ):
            raise ContextError(failure)
        total = usage.get("total_tokens", prompt + completion)
        if type(total) is not int or total != prompt + completion:
            raise ContextError(failure)
        reasoning = details.get("reasoning_tokens", usage.get("reasoning_tokens"))
        if reasoning is not None and (
            type(reasoning) is not int or not 0 <= reasoning <= completion
        ):
            raise ContextError(failure)
        self._remaining = TurnBudget(
            self._remaining.input - prompt,
            self._remaining.output - completion,
            self._remaining.reads,
        )
        return replace(
            receipt, prompt=prompt, completion=completion, reasoning=reasoning, verified=model_ok
        )

    def dispatch(self, turn, send):
        """Revalidate after any waits. Charge once even on a late cancellation."""
        self._begin("prepared")
        if (
            turn is not self._turn
            or turn.body != self._packed.body
            or turn.sha256 != self._packed.sha256
            or turn.base != self._packed.base
            or turn.final != self._packed.final
        ):
            raise ContextError("binding_changed")
        if self._tools is not None:
            # The ledger owns the frozen prefix. The broker attests every
            # message after it, including the latest selection and results.
            history = self._tools.continuation()
            expected = json.loads(self._packed.body)["messages"][self._prefix_length :]
            if canonical(history) != canonical(expected):
                raise ContextError("invalid_result")
            self._check()

        def handoff(body):
            receipt = TurnReceipt(self._packed.sha256, self._packed.final, self._cap, self._reads)
            try:
                reply = send(body)
                receipt = self._reconcile(receipt, reply)
                if not receipt.verified:
                    raise ContextError("binding_changed")
            finally:
                self._receipts += (receipt,)
            self._check()
            return reply

        reply = self._packed.dispatch(self._grant.destination, handoff, check=self._check)
        with self._lock:
            self._state = "answered"
        return reply

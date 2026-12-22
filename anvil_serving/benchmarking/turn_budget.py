"""Opt-in, request-local budget guidance for multi-turn conversations."""

from dataclasses import dataclass


@dataclass(frozen=True)
class TurnBudget:
    """Remaining aggregate allowances, including previously sent history on every turn."""

    input: int = 16384
    output: int = 32768
    reads: int = 6

    def __post_init__(self):
        for value, limit in ((self.input, 16384), (self.output, 32768), (self.reads, 6)):
            if type(value) is not int or not 0 <= value <= limit:
                raise ValueError("invalid turn budget")


@dataclass(frozen=True)
class TurnReceipt:
    """Private dispatch record. Completion already includes reasoning and tool arguments."""

    sha256: str
    prompt: int
    cap: int
    reads: int
    completion: int | None = None
    reasoning: int | None = None
    verified: bool = False


def finalize_turn(
    messages: list[dict], remaining_output: int, remaining_calls: int, *, reserve: int = 1024
) -> tuple[list[dict], int]:
    """Return request messages and a per-call cap; counts include this request.

    The caller must subtract actual usage and calls from its aggregate budget.
    A reminder is appended only to a final plain user message. Tool calls must
    have exactly one matching response before another conversational turn.
    """
    for name, value in (
        ("remaining_output", remaining_output),
        ("remaining_calls", remaining_calls),
    ):
        if type(value) is not int or value <= 0:
            raise ValueError(f"{name} must be a positive integer")
    if type(reserve) is not int or reserve < 0:
        raise ValueError("reserve must be a nonnegative integer")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a nonempty list")

    pending: set[str] = set()
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError("each message must be a dictionary")
        role = message.get("role")
        if role not in {"system", "developer", "user", "assistant", "tool"}:
            raise ValueError("unsupported message role")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or call_id not in pending:
                raise ValueError("tool response has no pending call")
            pending.remove(call_id)
        else:
            if pending:
                raise ValueError("tool calls require responses before the next turn")
            if "tool_calls" in message:
                calls = message["tool_calls"]
                if role != "assistant" or not isinstance(calls, list):
                    raise ValueError("invalid tool calls")
                for call in calls:
                    if (
                        not isinstance(call, dict)
                        or not isinstance(call.get("id"), str)
                        or not call["id"]
                        or call["id"] in pending
                    ):
                        raise ValueError("invalid or duplicate tool call id")
                    pending.add(call["id"])
    if pending:
        raise ValueError("unanswered tool calls")
    last = messages[-1]
    if (
        last.get("role") != "user"
        or not isinstance(last.get("content"), str)
        or "tool_calls" in last
    ):
        raise ValueError("final message must be a plain user message")

    request_messages = list(messages)
    final_reminder = remaining_output <= 4096 or remaining_calls <= 3
    if final_reminder:
        request_messages[-1] = {
            **last,
            "content": last["content"]
            + (
                f"\n\nBudget reminder: {remaining_output} output tokens and "
                f"{remaining_calls} model calls remain, including this call. "
                "Finish the task and provide your best answer within the remaining budget."
            ),
        }
    # A single remaining token cannot be split across calls.
    reserved_output = min(reserve, 1024, remaining_output // 2) if remaining_calls > 1 else 0
    return request_messages, remaining_output - reserved_output

import copy

import pytest

from anvil_serving.benchmarking.turn_budget import finalize_turn


def test_reminder_preserves_prefix_and_input():
    messages = [
        {"role": "system", "content": "instructions"},
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "a"}, {"id": "b"}]},
        {"role": "tool", "tool_call_id": "b", "content": "result"},
        {"role": "tool", "tool_call_id": "a", "content": "result"},
        {"role": "user", "content": "next", "name": "caller"},
    ]
    original = copy.deepcopy(messages)
    result, cap = finalize_turn(messages, 4096, 4)
    assert messages == original
    assert result[:-1] == original[:-1]
    assert result[-1]["content"].startswith(original[-1]["content"] + "\n\nBudget reminder:")
    assert result[-1]["name"] == "caller"
    assert cap == 3072


def test_no_trigger_and_reserve_are_bounded():
    messages = [{"role": "user", "content": "task"}]
    result, cap = finalize_turn(messages, 6000, 4, reserve=9000)
    assert result == messages and result is not messages
    assert cap == 4976
    assert finalize_turn(messages, 6000, 4, reserve=0)[1] == 6000
    assert finalize_turn(messages, 6000, 3)[1] == 4976
    assert finalize_turn(messages, 40, 1)[1] == 40


def test_aggregate_accounting_can_use_all_remaining_tokens():
    messages = [{"role": "user", "content": "task"}]
    remaining = 6000
    _, first_cap = finalize_turn(messages, remaining, 4)
    remaining -= first_cap
    _, final_cap = finalize_turn(messages, remaining, 3)
    assert first_cap + final_cap == 5488
    assert finalize_turn(messages, remaining - final_cap, 1)[1] == 512
    assert first_cap + final_cap + 512 == 6000
    assert finalize_turn(messages, 1, 2)[1] == 1
    assert finalize_turn(messages, 2, 2)[1] == 1


@pytest.mark.parametrize(
    "messages",
    [
        [{"role": "assistant", "content": "answer"}],
        [{"role": "tool", "tool_call_id": "a", "content": "x"}],
        [{"role": "user", "content": [{"type": "text", "text": "x"}]}],
        [{"role": "assistant", "tool_calls": [{"id": "a"}]}, {"role": "user", "content": "x"}],
        [
            {"role": "assistant", "tool_calls": [{"id": "a"}, {"id": "a"}]},
            {"role": "user", "content": "x"},
        ],
        [{"role": "tool", "tool_call_id": "a"}, {"role": "user", "content": "x"}],
    ],
)
def test_rejects_unsafe_history(messages):
    with pytest.raises(ValueError):
        finalize_turn(messages, 5000, 4)


@pytest.mark.parametrize("output,calls,reserve", [(0, 1, 0), (1, 0, 0), (True, 1, 0), (1, 1, -1)])
def test_invalid_budgets(output, calls, reserve):
    with pytest.raises(ValueError):
        finalize_turn([{"role": "user", "content": "x"}], output, calls, reserve=reserve)

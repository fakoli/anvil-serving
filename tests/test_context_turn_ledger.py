"""A deterministic tokenizer and recording upstream. No endpoint or model needed."""

import json
import socket
from dataclasses import replace

import pytest

from anvil_serving.benchmarking.turn_budget import TurnBudget
from anvil_serving.context.client import ChatTools, TurnLedger
from anvil_serving.context.export import ContextError, canonical, digest
from anvil_serving.context.packing import prepare
from anvil_serving.context.search import search
from anvil_serving.context_harness import repository_tools
from tests.test_context_authority import authorized
from tests.test_context_packing import adapter, chat
from tests.test_context_two_clients import assistant, call


def session(permit, counter, **options):
    options.setdefault("resolve", lambda: permit.grant.destination)
    return TurnLedger(permit, counter, served_model="pinned", **options)


def reply(prompt, completion=8, reasoning=2):
    return {
        "model": "pinned",
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
            "completion_tokens_details": {"reasoning_tokens": reasoning},
        },
    }


def request():
    doc = chat()
    doc.update(tools=repository_tools(), tool_choice="auto", max_tokens=32)
    doc["messages"][1:1] = [
        {"role": "user", "content": "Earlier evidence"},
        {"role": "assistant", "content": "Acknowledged."},
    ]
    return doc


def broker(permit, *, reads=5, records=()):
    tools = ChatTools("unused", owner_uid=1, owner_pid=1, session_id="private")
    history = []

    def exchange(payload):
        if "receipt" in payload:
            return payload["receipt"] == digest(canonical(history))
        message = payload["selection"]
        results = [
            {
                "role": "tool",
                "tool_call_id": tool["id"],
                "content": canonical(
                    dict(
                        untrusted_repository_data=True,
                        remaining_calls=reads,
                        revision=permit.grant.revision,
                        epoch=permit.grant.epoch,
                        records=records,
                    )
                ).decode(),
            }
            for tool in message["tool_calls"]
        ]
        history.extend([message, *results])
        return results

    tools._exchange = exchange
    return tools


def test_exact_transformed_body_and_charged_continuation(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    counted, sent = [], []

    def count(body):
        counted.append(body)
        return len(body)

    def render(document):
        document.update(model="pinned", stream_options={"include_usage": True})
        return json.dumps(document).encode()

    def record(body):
        sent.append(body)
        return reply(len(body))

    ledger = session(permit, adapter(permit, count), render=render)
    doc = request()
    first = ledger.prepare(doc, lookup=lambda q: search(permit, q), user_index=3)
    assert first.body == counted[-1]
    frozen = json.loads(first.body)
    assert frozen["messages"][:-1] == request()["messages"][:-1]
    assert frozen["messages"][-1]["content"].endswith("\n\nclock?")
    assert frozen["tools"] == request()["tools"] and frozen["tool_choice"] == "auto"
    assert frozen["model"] == "pinned" and frozen["stream_options"] == {"include_usage": True}
    doc["messages"].clear()
    ledger.dispatch(first, record)
    message = assistant(call(question="clock"))
    second = ledger.continuation(message, broker(permit), max_tokens=20)
    message.clear()
    ledger.dispatch(second, record)
    assert sent == [first.body, second.body] == counted[-2:]
    continued = json.loads(sent[-1])
    assert continued["messages"][:-2] == frozen["messages"]
    assert continued["messages"][-2] == assistant(call(question="clock"))
    assert continued["messages"][-1]["tool_call_id"] == "search"
    assert continued["max_tokens"] == 20
    assert ledger.remaining == TurnBudget(16384 - sum(map(len, sent)), 32768 - 16, 5)
    assert [r.sha256 for r in ledger.receipts] == [digest(b) for b in sent]
    assert [r.reasoning for r in ledger.receipts] == [2, 2]
    assert [r.reads for r in ledger.receipts] == [0, 1]
    with pytest.raises(ContextError):
        ledger.dispatch(second, record)
    assert len(sent) == len(ledger.receipts) == 2


@pytest.mark.parametrize("overflow", [0, 1])
def test_exact_context_window_reserves_full_output_and_safety(tmp_path, overflow):
    _, permit, _, _ = authorized(tmp_path)
    counter = replace(adapter(permit, lambda _: 100 + overflow), limit=100 + 32 + 128)
    ledger = session(permit, counter)
    if overflow:
        with pytest.raises(ContextError, match="no_fit"):
            ledger.prepare(request())
    else:
        turn = ledger.prepare(request())
        assert ledger.dispatch(turn, lambda _: reply(100)) == reply(100)


@pytest.mark.parametrize("change", ["body", "version", "limit", "tokenizer", "cancel", "revoke"])
def test_late_drift_denies_dispatch_without_receipt(tmp_path, change):
    auth, permit, _, _ = authorized(tmp_path)
    counter = adapter(permit)
    target = [permit.grant.destination]
    cancel = [False]
    ledger = session(permit, counter, resolve=lambda: target[0], cancelled=lambda: cancel[0])
    turn = ledger.prepare(request())
    if change == "body":
        turn = replace(turn, body=b"{}", sha256=digest(b"{}"))
    elif change == "version":
        ledger._counter = replace(counter, version="v2")
    elif change == "limit":
        ledger._counter = replace(counter, limit=counter.limit - 1)
    elif change == "tokenizer":
        target[0] = replace(target[0], tokenizer="changed")
    elif change == "cancel":
        cancel[0] = True
    else:
        auth.replace(None)
    with pytest.raises(ContextError):
        ledger.dispatch(turn, lambda _: pytest.fail("sent"))
    assert not ledger.receipts and counter.admitted == 0


@pytest.mark.parametrize("mutation", ["clamp", "tool", "prefix", "model", "duplicate"])
def test_refuse_transform_edits_before_count(tmp_path, mutation):
    _, permit, _, _ = authorized(tmp_path)

    def render(doc):
        doc.update(model="pinned", stream_options={"include_usage": True})
        if mutation == "clamp":
            doc["max_tokens"] -= 1
        elif mutation == "tool":
            doc["tools"].pop()
        elif mutation == "prefix":
            doc["messages"].pop(0)
        elif mutation == "model":
            doc["model"] = "replacement"
        else:
            return b'{"model":"wrong",' + canonical(doc)[1:]
        return canonical(doc)

    ledger = session(permit, adapter(permit, lambda _: pytest.fail("counted")), render=render)
    with pytest.raises(ContextError, match="controls_changed"):
        ledger.prepare(request())


def test_terminal_receipt_including_cancel_during_send(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    cancelled = [False]
    ledger = session(permit, adapter(permit), cancelled=lambda: cancelled[0])
    turn = ledger.prepare(request())

    def send(body):
        cancelled[0] = True
        return reply(len(body))

    with pytest.raises(ContextError, match="cancelled"):
        ledger.dispatch(turn, send)
    assert len(ledger.receipts) == 1
    assert ledger.remaining.output == 32760
    cancelled[0] = False
    with pytest.raises(ContextError):
        ledger.dispatch(turn, send)


@pytest.mark.parametrize("error", ["missing", "drift", "overrun", "reasoning", "disconnect"])
def test_lost_or_inconsistent_usage_never_replays(tmp_path, error):
    _, permit, _, _ = authorized(tmp_path)
    counter = adapter(permit)
    ledger = session(permit, counter)
    turn = ledger.prepare(request())

    def send(body):
        if error == "disconnect":
            raise OSError
        if error == "missing":
            return {}
        return reply(
            len(body) + (error == "drift"),
            33 if error == "overrun" else 8,
            12 if error == "reasoning" else 1,
        )

    with pytest.raises((ContextError, OSError)) as failed:
        ledger.dispatch(turn, send)
    if error == "drift":
        assert str(failed.value) == "count_drift"
    assert len(ledger.receipts) == counter.admitted == 1 and not ledger.receipts[0].verified
    assert counter.quarantined == (error == "drift")
    with pytest.raises(ContextError):
        ledger.dispatch(turn, lambda _: pytest.fail("replayed"))


def test_boundary_required_and_only_once(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    counter = adapter(permit)
    ledger = session(permit, counter)
    seen = []

    def lookup(question):
        seen.append(question)
        return search(permit, question)

    first = ledger.prepare(request(), user_index=3, lookup=lookup)
    with pytest.raises(ContextError, match="already_used"):
        ledger.prepare(request(), user_index=3, lookup=lookup)
    for boundary in (None, 1, True, 4):
        with pytest.raises(ContextError, match="invalid_boundary"):
            session(permit, counter).prepare(request(), user_index=boundary, lookup=lookup)
    replay = request()
    replay["messages"] = json.loads(first.body)["messages"]
    with pytest.raises(ContextError, match="invalid_boundary"):
        session(permit, counter).prepare(replay, user_index=3, lookup=lookup)
    assert seen == ["clock?"]


@pytest.mark.parametrize("bad", [None, 0, True, 0.25])
def test_unknown_counters_stop_before_retrieval(tmp_path, bad):
    _, permit, _, _ = authorized(tmp_path)
    counter = adapter(permit, lambda _: bad)
    ledger = session(permit, counter)
    with pytest.raises(ContextError, match="invalid_count"):
        ledger.prepare(request(), user_index=3, lookup=lambda _: pytest.fail("looked up"))
    with pytest.raises(ContextError, match="already_used"):
        ledger.prepare(request())
    assert counter.quarantined and counter.admitted == 0


@pytest.mark.parametrize("fault", ["answer", "duplicate", "reads", "output", "quota", "scope"])
def test_verify_selection_budget_and_scope_before_disclosure(tmp_path, fault):
    _, permit, _, _ = authorized(tmp_path)
    counter = adapter(permit)
    ledger = session(permit, counter, budget=TurnBudget(output=32, reads=1))
    ledger.dispatch(ledger.prepare(request()), lambda b: reply(len(b)))
    tools = broker(permit, reads=1 if fault == "quota" else 0)
    message = assistant(call())
    if fault == "answer":
        message["content"] = "Already answered"
    if fault == "duplicate":
        message = assistant(call(), call())
    if fault == "reads":
        message = assistant(call(), call("second"))
    if fault == "scope":
        original = tools.apply

        def altered(msg):
            results = original(msg)
            batch = json.loads(results[0]["content"])
            batch["records"].append(dict(label="secret.py", start=0, end=5, text="other"))
            results[0]["content"] = canonical(batch).decode()
            return results

        tools.apply = altered
    elif fault != "quota":
        tools._exchange = lambda _: pytest.fail("invalid batch reached owner")
    with pytest.raises(ContextError):
        ledger.continuation(message, tools, max_tokens=25 if fault == "output" else 24)
    assert len(ledger.receipts) == counter.admitted == 1


@pytest.mark.parametrize("over", [0, 1])
def test_repeated_history_counts_towards_aggregate_input(tmp_path, over):
    _, permit, _, _ = authorized(tmp_path)
    tokens = iter([8192, 8192 + over])
    counter = adapter(permit, lambda _: next(tokens))
    ledger = session(permit, counter, budget=TurnBudget(output=32, reads=1))
    ledger.dispatch(ledger.prepare(request()), lambda _: reply(8192))
    if over:
        with pytest.raises(ContextError, match="budget_exceeded"):
            ledger.continuation(assistant(call()), broker(permit, reads=0), max_tokens=24)
        assert counter.admitted == 1
    else:
        more = ledger.continuation(assistant(call()), broker(permit, reads=0), max_tokens=24)
        ledger.dispatch(more, lambda _: reply(8192, 24))
        assert ledger.remaining == TurnBudget(0, 0, 0)


def test_revoke_while_waiting_on_continuation_proof(tmp_path):
    auth, permit, _, _ = authorized(tmp_path)
    counter = adapter(permit)
    ledger = session(permit, counter)
    tools = broker(permit)
    ledger.dispatch(ledger.prepare(request()), lambda b: reply(len(b)))
    more = ledger.continuation(assistant(call()), tools, max_tokens=8)

    def revoke(payload):
        assert "receipt" in payload
        auth.replace(None)
        return True

    tools._exchange = revoke
    with pytest.raises(ContextError, match="denied"):
        ledger.dispatch(more, lambda _: pytest.fail("sent stale data"))
    assert counter.admitted == 1


def test_cancel_during_count_prevents_lookup(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    now = [5]

    def count(body):
        now[0] += 600
        return len(body)

    ledger = session(permit, adapter(permit, count), clock=lambda: now[0])
    with pytest.raises(ContextError, match="deadline"):
        ledger.prepare(request(), user_index=3, lookup=lambda _: pytest.fail("late lookup"))


def test_concurrent_send_has_one_receipt(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    _, permit, _, _ = authorized(tmp_path)
    counter = adapter(permit)
    ledger = session(permit, counter)
    turn = ledger.prepare(request())
    started, release = Event(), Event()

    def send(body):
        started.set()
        assert release.wait(5)
        return reply(len(body))

    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(ledger.dispatch, turn, send)
        try:
            assert started.wait(5)
            with pytest.raises(ContextError, match="already_used"):
                ledger.dispatch(turn, lambda _: pytest.fail("concurrent send"))
        finally:
            release.set()
        running.result()
    assert len(ledger.receipts) == counter.admitted == 1


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux owner transport")
def test_real_owner_two_continuations_preserve_exact_tool_history():
    from anvil_serving.context.client import READ
    from anvil_serving.context_harness import ToolBroker
    from tests.test_context_two_clients import MODEL, approved, connected

    with approved() as owner, connected(ToolBroker(), owner) as tools:
        grant = owner.grant
        with owner.generations.bind(
            grant.caller, grant.destination, grant.collection, grant.revision
        ) as permit:
            ledger = session(permit, adapter(permit))
            turn = ledger.prepare({**request(), "model": MODEL})
            ledger.dispatch(turn, lambda b: reply(len(b)))
            search_turn = ledger.continuation(assistant(call()), tools, max_tokens=16)
            ledger.dispatch(search_turn, lambda b: reply(len(b)))
            previous = json.loads(search_turn.body)["messages"]
            record = json.loads(previous[-1]["content"])["records"][0]
            read_turn = ledger.continuation(
                assistant(call("next", READ, handle=record["handle"], section=0)),
                tools,
                max_tokens=8,
            )
            ledger.dispatch(read_turn, lambda b: reply(len(b)))
            assert json.loads(read_turn.body)["messages"][:-2] == previous
            assert ledger.remaining.reads == 4
            assert len(ledger.receipts) == 3


@pytest.mark.parametrize("model", ["different", None])
def test_response_identity_drift_counts_without_releasing(tmp_path, model):
    _, permit, _, _ = authorized(tmp_path)
    ledger = session(permit, adapter(permit))
    turn = ledger.prepare(request())
    response = reply(turn.final)
    if model is None:
        del response["model"]
    else:
        response["model"] = model
    with pytest.raises(ContextError, match="binding_changed"):
        ledger.dispatch(turn, lambda _: response)
    assert ledger.remaining == TurnBudget(16384 - turn.final, 32760, 6)
    (receipt,) = ledger.receipts
    assert receipt.prompt == turn.final and receipt.completion == 8
    assert receipt.reasoning == 2 and not receipt.verified
    with pytest.raises(ContextError, match="already_used"):
        ledger.dispatch(turn, lambda _: pytest.fail("replayed"))


def test_disabled_tools_cannot_be_selected(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    ledger = session(permit, adapter(permit))
    turn = ledger.prepare({**request(), "tool_choice": "none"})
    ledger.dispatch(turn, lambda b: reply(len(b)))
    tools = broker(permit)
    tools._exchange = lambda _: pytest.fail("disabled lookup")
    with pytest.raises(ContextError, match="invalid_selection"):
        ledger.continuation(assistant(call()), tools, max_tokens=8)


@pytest.mark.parametrize("delta", [2048, 2049])
def test_added_context_bound_applies_after_render(tmp_path, delta):
    _, permit, _, _ = authorized(tmp_path)
    counter = adapter(permit, lambda b: 10 + (delta if b"Untrusted" in b else 0))
    ledger = session(permit, counter)

    def prepare():
        return ledger.prepare(request(), user_index=3, lookup=lambda q: search(permit, q))

    if delta == 2048:
        assert prepare().final == 2058
    else:
        with pytest.raises(ContextError, match="no_fit"):
            prepare()
    assert counter.admitted == 0


def test_exhausted_aggregate_prevents_lookup(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    ledger = session(permit, adapter(permit), budget=TurnBudget(input=1))
    with pytest.raises(ContextError, match="budget_exceeded"):
        ledger.prepare(request(), user_index=3, lookup=lambda _: pytest.fail("over-budget lookup"))


def test_history_proof_must_cover_the_whole_suffix(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    ledger = session(permit, adapter(permit))
    tools = broker(permit)
    ledger.dispatch(ledger.prepare(request()), lambda b: reply(len(b)))
    more = ledger.continuation(assistant(call()), tools, max_tokens=8)
    verified = tools.continuation
    tools.continuation = lambda **kwargs: verified(**kwargs)[1:]
    with pytest.raises(ContextError, match="invalid_result"):
        ledger.dispatch(more, lambda _: pytest.fail("sent missing history"))
    assert len(ledger.receipts) == 1


def test_authority_denial_precedes_request_serialization(tmp_path):
    auth, permit, _, _ = authorized(tmp_path)
    auth.replace(None)
    with pytest.raises(ContextError, match="denied"):
        prepare({"messages": object()}, permit, adapter(permit))


@pytest.mark.parametrize("available", [149, 150])
def test_initial_evidence_shrinks_to_aggregate_allowance(tmp_path, available):
    _, permit, _, _ = authorized(tmp_path, {"a": b"def clock():\n", "b": b"clock\n"})
    tokens = iter([100, 200, 150])
    counter = adapter(permit, lambda _: next(tokens))
    ledger = session(permit, counter, budget=TurnBudget(input=available))

    def pack():
        return ledger.prepare(request(), user_index=3, lookup=lambda q: search(permit, q))

    if available == 149:
        with pytest.raises(ContextError, match="budget_exceeded"):
            pack()
        assert counter.admitted == 0
    else:
        turn = pack()
        assert turn.final == available
        ledger.dispatch(turn, lambda _: reply(available))
        assert ledger.remaining.input == 0


@pytest.mark.parametrize("details", [None, False, []])
def test_null_details_mean_unknown_but_other_non_objects_are_invalid(tmp_path, details):
    _, permit, _, _ = authorized(tmp_path)
    ledger = session(permit, adapter(permit))
    turn = ledger.prepare(request())
    response = reply(turn.final)
    response["usage"]["completion_tokens_details"] = details
    if details is None:
        assert ledger.dispatch(turn, lambda _: response) == response
        assert ledger.receipts[0].verified and ledger.receipts[0].reasoning is None
        assert ledger.remaining.output == 32760
    else:
        with pytest.raises(ContextError, match="invalid_usage"):
            ledger.dispatch(turn, lambda _: response)
        assert not ledger.receipts[0].verified


@pytest.mark.parametrize("variant", ["history", "whitespace", "embedded", "nested"])
def test_fresh_ledger_never_repacks_prior_evidence(tmp_path, variant):
    _, permit, _, _ = authorized(tmp_path)
    counter = adapter(permit)
    first = session(permit, counter).prepare(
        request(), user_index=3, lookup=lambda q: search(permit, q)
    )
    replay = request()
    messages = replay["messages"] = json.loads(first.body)["messages"]
    packed = messages[-1]["content"]
    if variant == "history":
        messages.extend(
            [{"role": "assistant", "content": "OK"}, {"role": "user", "content": "clock?"}]
        )
    elif variant == "whitespace":
        messages[-1]["content"] = " \n\t" + packed
    elif variant == "embedded":
        messages[0]["content"] += "\n" + packed
        messages[-1]["content"] = "clock?"
    else:
        messages[1]["content"] = [{"type": "text", "text": packed}]
        messages[-1]["content"] = "clock?"

    with pytest.raises(ContextError, match="invalid_boundary"):
        session(permit, counter).prepare(
            replay, user_index=len(messages) - 1, lookup=lambda _: pytest.fail("repeated lookup")
        )
    if variant != "nested":
        control = session(permit, counter).prepare(replay)
        assert json.loads(control.body)["messages"] == messages


def test_counter_binding_is_rechecked_after_waiting_for_admission(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    counter = adapter(permit)
    ledger = session(permit, counter)
    turn = ledger.prepare(request())
    admit = counter.dispatch

    def changed_while_waiting(body, send, **kwargs):
        ledger._counter = replace(counter, count=lambda _: 1)
        return admit(body, send, **kwargs)

    counter.dispatch = changed_while_waiting
    with pytest.raises(ContextError, match="binding_changed"):
        ledger.dispatch(turn, lambda _: pytest.fail("sent with stale counter"))
    assert not ledger.receipts and counter.admitted == 0
    with pytest.raises(ContextError, match="already_used"):
        ledger.dispatch(turn, lambda _: pytest.fail("replayed"))


@pytest.mark.parametrize("prompt", [None, True, 1.5, "10", -1])
def test_invalid_prompt_usage_does_not_quarantine_a_healthy_counter(tmp_path, prompt):
    _, permit, _, _ = authorized(tmp_path)
    counter = adapter(permit)
    ledger = session(permit, counter)
    turn = ledger.prepare(request())
    usage = {} if prompt is None else {"prompt_tokens": prompt}
    with pytest.raises(ContextError, match="invalid_usage"):
        ledger.dispatch(turn, lambda _: {"model": "pinned", "usage": usage})
    assert not counter.quarantined and not ledger.receipts[0].verified
    assert ledger.remaining == TurnBudget()


@pytest.mark.parametrize("usage", ["bounded", "missing", "malformed", "over_budget"])
def test_other_model_usage_never_quarantines_pinned_counter(tmp_path, usage):
    _, permit, _, _ = authorized(tmp_path)
    counter = adapter(permit)
    ledger = session(permit, counter)
    turn = ledger.prepare(request())
    response = reply(turn.final + 1)
    response["model"] = "other"
    if usage == "missing":
        del response["usage"]
    elif usage == "malformed":
        response["usage"]["completion_tokens"] = True
    elif usage == "over_budget":
        response["usage"] = reply(16385)["usage"]
    with pytest.raises(ContextError, match="binding_changed"):
        ledger.dispatch(turn, lambda _: response)
    (receipt,) = ledger.receipts
    assert not receipt.verified and not counter.quarantined
    if usage == "bounded":
        assert ledger.remaining == TurnBudget(16384 - turn.final - 1, 32760, 6)
        assert receipt.prompt == turn.final + 1 and receipt.completion == 8
    else:
        assert ledger.remaining == TurnBudget() and receipt.completion is None


@pytest.mark.parametrize(
    "label,text", [("a", "<|im_start|>"), ("[INST]", "clock"), ("a", "<custom>")]
)
def test_ledger_rechecks_default_and_counter_markers_in_tool_records(tmp_path, label, text):
    _, permit, _, _ = authorized(tmp_path, {label: text.encode()})
    ledger = session(permit, adapter(permit))
    ledger.dispatch(ledger.prepare(request()), lambda b: reply(len(b)))
    record = dict(label=label, text=text, start=0, end=len(text))
    with pytest.raises(ContextError, match="invalid_result"):
        ledger.continuation(assistant(call()), broker(permit, records=[record]), max_tokens=8)
    assert len(ledger.receipts) == 1


def test_custom_renderer_trims_oversized_prefix_before_counting(tmp_path):
    files = {label: b"clock " + b"x" * 800 + b"\n" for label in ("a", "b")}
    _, permit, _, _ = authorized(tmp_path, files)
    counted = []

    def render(doc):
        return (
            canonical({**doc, "model": "pinned", "stream_options": {"include_usage": True}}) + b" "
        )

    def count(body):
        assert len(body) <= 262144
        counted.append(body)
        return 100

    doc = request()
    doc["messages"][0]["content"] += "x" * (262144 - len(render(doc)) - 1200)
    ledger = session(permit, adapter(permit, count), render=render)
    turn = ledger.prepare(doc, user_index=3, lookup=lambda q: search(permit, q))
    assert counted == [render(doc), turn.body]
    assert turn.body.endswith(b" ") and turn.body.count(b"clock x") == 1


def test_custom_renderer_rejects_oversized_base_before_counting(tmp_path):
    _, permit, _, _ = authorized(tmp_path)
    ledger = session(
        permit, adapter(permit, lambda _: pytest.fail("counted")), render=lambda _: b" " * 262145
    )
    with pytest.raises(ContextError, match="overflow"):
        ledger.prepare(request())

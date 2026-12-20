"""Disposable synthetic lab. No provider or account is inherited from a user profile."""

import http.client
import json
import os
import secrets
import selectors
import shutil
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from anvil_serving.context.authority import Caller, Destination, Grant
from anvil_serving.context.client import ChatTools, READ, SEARCH, streamed_selection
from anvil_serving.context.export import ContextError, Snapshot, canonical, digest
from anvil_serving.context.generations import Generations
from anvil_serving.context.owner import ContextOwner
from anvil_serving.context_harness import (
    ToolBroker,
    pi_rpc_extension,
    pi_rpc_reply,
    repository_tools,
)

MODEL = "context-recorder"
DATA = b"needle\nline two\nline three\nline four\n# Current\nlimit=42\n"
FILES = {"guide.md": DATA, "other.md": b"isolated_marker\n"}
REVISION = digest(canonical({name: digest(data) for name, data in FILES.items()}))[:40]
LOCAL = pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux owner transport")


@contextmanager
def approved(files=FILES, labels=("guide.md",)):
    snapshot = Snapshot(
        "demo", REVISION, 1, "context-local", {label: files[label] for label in labels}
    )
    grant = Grant(
        Caller("lab", "local-broker", True),
        Destination(MODEL, "v1", "context-local", MODEL, "test", "test"),
        "demo",
        REVISION,
        snapshot.sha256,
        1,
        frozenset(labels),
        time.time() + 120,
    )
    generations = Generations(lambda: REVISION)
    try:
        generations.tick()
        approval = generations.approve(
            snapshot, grant, approved_sha256=snapshot.sha256, expected_policy=None
        )
        generations.publish(snapshot, grant, approved_sha256=snapshot.sha256, approval=approval)
        yield ContextOwner(generations, grant)
    finally:
        generations.close()


@contextmanager
def connected(broker, owner, *, count=len, **options):
    uid, pid = os.getuid(), os.getpid()
    with (
        broker.session(owner, owner.grant, peer_uid=uid, peer_pid=pid, count=count, **options) as (
            session_id,
            serve,
        ),
        TemporaryDirectory() as private,
    ):
        path = Path(private) / "lab.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen(2)
            stopped = threading.Event()

            def receive():
                while not stopped.is_set():
                    connection, _ = listener.accept()
                    with connection:
                        if not stopped.is_set():
                            try:
                                serve(connection)
                            except ContextError:
                                pass  # Unauthenticated requests receive no response.

            worker = threading.Thread(target=receive, daemon=True)
            worker.start()
            try:
                yield ChatTools(path, owner_uid=uid, owner_pid=pid, session_id=session_id)
            finally:
                stopped.set()
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as wake:
                    wake.connect(str(path))
                worker.join(timeout=1)
                assert not worker.is_alive()


def call(call_id="search", name=SEARCH, **args):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(args or {"question": "needle"}, separators=(",", ":")),
        },
    }


def assistant(*calls):
    return {"role": "assistant", "content": None, "tool_calls": list(calls)}


def fragments(tool):
    def choice(delta, reason=None):
        return {"index": 0, "delta": delta, "finish_reason": reason}

    if tool is None:
        return [choice({"role": "assistant", "content": "42"}), choice({}, "stop")]
    function = tool["function"]
    args = function["arguments"]
    first = {**tool, "index": 0, "function": {**function, "arguments": args[:9]}}
    rest = {"index": 0, "function": {"arguments": args[9:]}}
    return [
        choice({"role": "assistant", "tool_calls": [first]}),
        choice({"tool_calls": [rest]}),
        choice({}, "tool_calls"),
    ]


@contextmanager
def recorder(*, selections=2, final=None):
    captures = []

    class Recorder(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            captures.append(body)
            if (
                self.path != "/v1/chat/completions"
                or len(captures) > selections + 1
                or body["model"] != MODEL
            ):
                self.send_error(400)
                return
            results = [m for m in body["messages"] if m["role"] == "tool"]
            tool = None
            if not results and selections:
                tool = call()
            elif len(results) < selections:
                item = json.loads(results[0]["content"])["records"][0]
                tool = call(
                    "read" if len(results) == 1 else "again",
                    READ,
                    handle=item["handle"],
                    section=1 if len(results) == 1 else 2,
                )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for choice in final if tool is None and final is not None else fragments(tool):
                if tool is not None:
                    choice["logprobs"] = None
                    choice["delta"]["refusal"] = None
                chunk = {
                    "id": "fixture",
                    "object": "chat.completion.chunk",
                    "model": MODEL,
                    "choices": [choice],
                }
                self.wfile.write(b"data: " + canonical(chunk) + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Recorder) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield server.server_port, captures
        finally:
            server.shutdown()
            thread.join()


def run_chat(client, port):
    prefix = [{"role": "user", "content": "Find the current needle limit."}]
    history = []
    for step in range(3):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            body = dict(
                model=MODEL, messages=prefix + history, tools=repository_tools(), stream=True
            )
            connection.request("POST", "/v1/chat/completions", body=canonical(body))
            response = connection.getresponse()
            assert response.status == 200
            chunks = response.read().split(b"\n\n")
            assert chunks[-2:] == [b"data: [DONE]", b""]
            choices = [
                json.loads(chunk.removeprefix(b"data: "))["choices"][0] for chunk in chunks[:-2]
            ]
        finally:
            connection.close()
        if step == 2:
            client.finish(choices, text="42")
        else:
            client.apply(streamed_selection(choices))
            history = client.continuation()


def run_pi(client, port, home, binary, *, require_selection=False, reply=pi_rpc_reply):
    extension = home / "context.mjs"
    registration = """
    pi.registerProvider("recorder", {name: "Recorder", baseUrl: process.env.RECORDER,
        apiKey: process.env.FIXTURE, api: "openai-completions", models: [{
        id:"context-recorder", name:"Recorder", reasoning:false, input:["text"],
        cost:{input:0,output:0,cacheRead:0,cacheWrite:0}, contextWindow:32768, maxTokens:256
    }]});
    """
    (home / "tools.mjs").write_text(pi_rpc_extension())
    extension.write_text(
        'import register from "./tools.mjs"; export default function(pi){'
        + registration
        + "register(pi); }"
    )
    command = [
        binary,
        "--mode",
        "rpc",
        "--no-session",
        "--offline",
        "--no-extensions",
        "--no-mcp",
        "--no-context-files",
        "--no-skills",
        "--no-prompt-templates",
        "--no-tools",
        "--tools",
        "search_repository,read_repository",
        "--no-themes",
        "--no-approve",
        "--agent-dir",
        str(home / "agent"),
        "--session-dir",
        str(home / "sessions"),
        "--provider",
        "recorder",
        "--model",
        MODEL,
        "--extension",
        str(extension),
    ]
    env = dict(
        HOME=str(home),
        PATH="/usr/bin:/bin",
        PI_OFFLINE="1",
        FIXTURE=secrets.token_hex(16),
        RECORDER=f"http://127.0.0.1:{port}/v1",
    )
    assert (
        subprocess.check_output([binary, "--version"], cwd=home, env=env, timeout=5).strip()
        == b"1.10.0"
    )
    with (
        subprocess.Popen(
            command,
            cwd=home,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        ) as pi,
        selectors.DefaultSelector() as selector,
    ):
        selector.register(pi.stdout, selectors.EVENT_READ)

        def send(data):
            pi.stdin.write(canonical(data) + b"\n")

        try:
            send({"id": "demo", "type": "prompt", "message": "Find the current needle limit."})
            end = time.monotonic() + 15
            events = []
            terminal_checked = False
            while True:
                assert selector.select(end - time.monotonic()), events
                line = pi.stdout.readline()
                assert line, "Pi ended before the terminal answer"
                event = json.loads(line)
                events.append(event["type"])
                if event["type"] == "agent_end":
                    assert terminal_checked
                    assert event["messages"][-1]["content"][-1]["text"] == "42"
                    return events
                if event["type"] != "extension_ui_request" or event["method"] != "input":
                    continue
                send(reply(client, event, model=MODEL, require_selection=require_selection))
                terminal_checked = event["title"] == "context-answer"
        finally:
            pi.stdin.close()
            if pi.poll() is None:
                pi.terminate()
            pi.wait(timeout=4)


def verify_capture(captures):
    assert len(captures) == 3
    prefix = captures[0]["messages"]
    for step, body in enumerate(captures):
        assert prefix and body["messages"][: len(prefix)] == prefix
        assert body["model"] == MODEL and body["stream"] is True
        assert sorted(t["function"]["name"] for t in body["tools"]) == [READ, SEARCH]
        calls = [
            call for m in body["messages"] if m["role"] == "assistant" for call in m["tool_calls"]
        ]
        results = [m for m in body["messages"] if m["role"] == "tool"]
        assert (
            [c["id"] for c in calls]
            == [r["tool_call_id"] for r in results]
            == ["search", "read"][:step]
        )
    search, read = [json.loads(result["content"]) for result in results]
    assert all(
        r["untrusted_repository_data"] and r["revision"] == REVISION and r["epoch"] == 1
        for r in (search, read)
    )
    first, last = search["records"][0], read["records"][0]
    assert first["handle"] == last["handle"] and not first["complete"]
    assert "limit=42" not in first["text"] and last["text"] == "# Current\nlimit=42\n"
    assert last["section_complete"] and last["label"] == "guide.md"
    return first["handle"]


@LOCAL
def test_chat_completions():
    with (
        approved() as owner,
        connected(ToolBroker(), owner) as client,
        recorder() as (port, captures),
    ):
        run_chat(client, port)
        verify_capture(captures)


@LOCAL
def test_tool_broker_forwards_strategy(monkeypatch):
    import anvil_serving.context_harness as context_harness

    seen = []
    real_native_search = context_harness.native_search

    def capture(permit, question, *, strategy="v1", **kwargs):
        seen.append(strategy)
        return real_native_search(permit, question, strategy="v1", **kwargs)

    monkeypatch.setattr(context_harness, "native_search", capture)
    with approved() as owner, connected(ToolBroker(), owner, strategy="v5") as client:
        client.apply(assistant(call()))
    assert seen == ["v5"]
    monkeypatch.undo()
    with approved() as owner, connected(ToolBroker(), owner, strategy="unknown") as client:
        with pytest.raises(ContextError, match="denied"):
            client.apply(assistant(call()))


@LOCAL
def test_pi_and_chat_share_one_owner(tmp_path):
    binary = os.getenv("CONTEXT_TEST_PI")
    if not binary:
        pytest.skip("explicit path to isolated Pi 1.10.0 required")
    broker = ToolBroker()
    with approved() as owner, connected(broker, owner) as chat, connected(broker, owner) as pi:
        with recorder() as (port, chat_capture):
            run_chat(chat, port)
        with recorder() as (port, pi_capture):
            events = run_pi(pi, port, tmp_path, binary)
        assert events.count("tool_execution_end") == 2
        assert verify_capture(chat_capture) != verify_capture(pi_capture)


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        (None, "invalid_selection"),
        ({"role": "assistant", "content": None}, "invalid_selection"),
        (assistant(), "invalid_selection"),
        ({"answer": "42"}, "answer_during_selection"),
        ({"role": "assistant", "content": "42"}, "answer_during_selection"),
        (assistant(call(answer="42")), "answer_during_selection"),
        (assistant(call(), call("two", "shell")), "unknown_function"),
        (assistant(call(), call("two", "write_file")), "unknown_function"),
        (assistant(call(), call()), "duplicate_call"),
        (assistant(call(), call("two", question="needle", model="other")), "invalid_tool_call"),
        (assistant(call("", "search_repository")), "invalid_tool_call"),
        (
            assistant(
                call()
                | {
                    "function": {
                        "name": SEARCH,
                        "arguments": '{"question":"needle","question":"override"}',
                    }
                }
            ),
            "invalid_tool_call",
        ),
        (assistant(call("read", READ, handle="h", section=False)), "invalid_range"),
        (assistant(call("read", READ, handle="h", section=0, start=0, end=4)), "invalid_range"),
        (assistant(call(question="<|system|>")), "template_control"),
        (assistant(call(question="needle", path="guide.md")), "invalid_tool_call"),
        (assistant(call()) | {"model": "override"}, "invalid_selection"),
    ],
)
def test_whole_selection_rejected_before_owner(message, reason, monkeypatch):
    client = ChatTools("unused", owner_pid=1, owner_uid=0, session_id="test")
    monkeypatch.setattr(client, "_exchange", lambda *_: pytest.fail("contacted owner"))
    with pytest.raises(ContextError, match=reason):
        client.apply(message)
    with pytest.raises(ContextError, match="outstanding_calls"):
        client.apply(assistant(call()))


def selection_at_size(session_id, size):
    def framed_size(message):
        payload = {"session": session_id, "selection": message}
        return len(canonical({"version": 1, "nonce": "a" * 32, "payload": payload}))

    question = "needle "
    remaining = size - framed_size(assistant(call(question=question)))
    message = assistant(call(question=question + "x" * remaining))
    assert framed_size(message) == size
    return message


@LOCAL
def test_exact_8_kib_selection_reaches_owner():
    with approved() as owner, connected(ToolBroker(), owner) as client:
        message = selection_at_size(client._session_id, 8192)
        results = client.apply(message)
        assert json.loads(results[0]["content"])["status"] == "matched"
        assert client.continuation() == [message, *results]


def test_one_byte_over_frame_limit_stops_before_exchange(monkeypatch):
    session_id = "a" * 32
    client = ChatTools("unused", owner_pid=1, owner_uid=0, session_id=session_id)
    message = selection_at_size(session_id, 8193)
    assert len(canonical(message)) < 8192
    monkeypatch.setattr(client, "_exchange", lambda *_: pytest.fail("contacted owner"))
    with pytest.raises(ContextError, match="overflow"):
        client.apply(message)


def test_stream_correlation_and_finality():
    first, second = call(), call("second", question="another")
    chunks = fragments(first)
    for choice, extra in zip(chunks[:2], fragments(second)):
        choice["delta"]["tool_calls"].append(extra["delta"]["tool_calls"][0] | {"index": 1})
    assert streamed_selection(chunks) == assistant(first, second)
    for broken in (chunks[:-1], chunks + chunks, [chunks[0], chunks[2]], chunks[1:]):
        with pytest.raises(ContextError):
            streamed_selection(broken)
    chunks[1]["delta"]["tool_calls"][0]["id"] = "wrong"
    with pytest.raises(ContextError, match="invalid_stream"):
        streamed_selection(chunks)
    with pytest.raises(ContextError, match="answer_during_selection"):
        streamed_selection(fragments(None))


@pytest.mark.parametrize(
    "ids", [[], ["a"], ["a", "a"], ["b", "a"], ["a", "other"], ["a", "b", "c"]]
)
def test_only_exact_results_continue(monkeypatch, ids):
    client = ChatTools("unused", owner_pid=1, owner_uid=0, session_id="test")
    monkeypatch.setattr(
        client,
        "_exchange",
        lambda *_: [dict(role="tool", tool_call_id=i, content="{}") for i in ids],
    )
    with pytest.raises(ContextError, match="missing_results|invalid_result"):
        client.apply(assistant(call("a"), call("b")))
    with pytest.raises(ContextError, match="outstanding_calls"):
        client.continuation()


def search_handle(client):
    client.apply(assistant(call()))
    return json.loads(client.continuation()[1]["content"])["records"][0]["handle"]


@LOCAL
def test_order_and_no_mutation_or_replay():
    with approved() as owner, connected(ToolBroker(), owner) as client:
        message = assistant(call(), call("missing", question="no_match"))
        original = canonical(message)
        batch = client.apply(message)
        assert canonical(message) == original
        assert [item["tool_call_id"] for item in batch] == ["search", "missing"]
        assert json.loads(batch[1]["content"])["status"] == "missing"
        handle = json.loads(batch[0]["content"])["records"][0]["handle"]
        with pytest.raises(ContextError, match="outstanding_calls"):
            client.apply(assistant(call()))
        first = client.continuation()
        assert first == [message, *batch]
        batch[0]["content"] = "forged"
        selection = assistant(
            call("b", READ, handle=handle, section=1),
            call("a", READ, handle=handle, start=0, end=7),
        )
        follow_up = client.apply(selection)
        assert [item["tool_call_id"] for item in follow_up] == ["b", "a"]
        assert [json.loads(item["content"])["records"][0]["text"] for item in follow_up] == [
            "# Current\nlimit=42\n",
            "needle\n",
        ]
        assert client.continuation() == [*first, selection, *follow_up]
        with pytest.raises(ContextError, match="outstanding_calls"):
            client.continuation()
        with pytest.raises(ContextError, match="duplicate_call"):
            client.apply(assistant(call("search", READ, handle=handle, section=1)))


@LOCAL
@pytest.mark.parametrize(
    "bad",
    [
        {"section": -1},
        {"section": 9},
        {"start": 0, "end": 3},
        {"start": 7, "end": 8000},
        {"start": 5, "end": 7},
        {"handle": "foreign", "section": 0},
    ],
)
def test_last_invalid_read_prevents_every_read(monkeypatch, bad):
    from anvil_serving.context.evidence import ReadSession

    with approved() as owner, connected(ToolBroker(), owner) as client:
        handle = search_handle(client)
        monkeypatch.setattr(ReadSession, "read", lambda *_args, **_kw: pytest.fail("partial read"))
        with pytest.raises(ContextError, match="invalid_range|denied"):
            client.apply(
                assistant(
                    call("a", READ, handle=handle, section=1),
                    call("b", READ, **({"handle": handle} | bad)),
                )
            )


@LOCAL
def test_read_budget_and_repeated_history_are_charged():
    with approved() as owner, connected(ToolBroker(), owner, reads=2) as client:
        handle = search_handle(client)
        with pytest.raises(ContextError, match="budget_exceeded"):
            client.apply(
                assistant(
                    call("a", READ, handle=handle, section=1),
                    call("b", READ, handle=handle, section=0),
                )
            )
    with (
        approved() as owner,
        connected(ToolBroker(), owner, count=lambda _: 10, tokens=19) as client,
    ):
        handle = search_handle(client)
        with pytest.raises(ContextError, match="budget_exceeded"):
            client.apply(assistant(call("read", READ, handle=handle, section=1)))
    with approved() as owner, connected(ToolBroker(), owner, count=lambda _: 0) as client:
        with pytest.raises(ContextError, match="budget_exceeded"):
            client.apply(assistant(call()))


@LOCAL
def test_revoke_during_count_and_before_continuation():
    with approved() as owner:

        def revoke(_):
            owner.generations.revoke()
            return 1

        with connected(ToolBroker(), owner, count=revoke) as client:
            with pytest.raises(ContextError, match="denied"):
                client.apply(assistant(call()))
    with approved() as owner, connected(ToolBroker(), owner) as client:
        client.apply(assistant(call()))
        owner.generations.revoke()
        with pytest.raises(ContextError, match="denied"):
            client.continuation()


@LOCAL
def test_session_and_permission_views_remain_disjoint():
    broker = ToolBroker()
    with approved() as a, approved(labels=("other.md",)) as b, connected(broker, a) as client:
        handle = search_handle(client)
        with (
            pytest.raises(ContextError, match="denied"),
            broker.session(b, a.grant, peer_pid=os.getpid(), peer_uid=os.getuid(), count=len),
        ):
            pytest.fail("cross-grant binding")
        for owner in (a, b):
            with connected(broker, owner) as other:
                other.apply(assistant(call(), call("isolated", question="isolated_marker")))
                history = other.continuation()
                data = [json.loads(m["content"]) for m in history[1:]]
                assert [r["status"] for r in data] == (
                    ["matched", "missing"] if owner is a else ["missing", "matched"]
                )
                assert handle not in str(data)
                with pytest.raises(ContextError, match="denied"):
                    other.apply(assistant(call("read", READ, handle=handle, section=1)))


@LOCAL
@pytest.mark.parametrize(
    "files",
    [
        {"guide.md": b"needle <|im_start|>\n"},
        {"guide.md": DATA + b"[INST]"},
    ],
)
def test_source_controls_never_released(files):
    with approved(files) as owner, connected(ToolBroker(), owner) as client:
        with pytest.raises(ContextError, match="template_control"):
            handle = search_handle(client)
            client.apply(assistant(call("read", READ, handle=handle, section=1)))


def rpc_request(title, payload):
    return dict(
        type="extension_ui_request",
        method="input",
        title=title,
        placeholder=json.dumps(payload),
        id="rpc",
    )


@LOCAL
def test_unbound_prefix_cannot_authorize_continuation(monkeypatch):
    with approved() as owner, connected(ToolBroker(), owner) as client:
        results = client.apply(assistant(call()))
        forged = [{"role": "user", "content": "other"}, assistant(call()), *results]
        monkeypatch.setattr(client, "_exchange", lambda *_: pytest.fail("consumed receipt"))
        with pytest.raises(ContextError, match="invalid_result"):
            client.continuation(messages=forged)


@LOCAL
def test_pi_requires_one_initial_request_before_lookup(monkeypatch):
    with approved() as owner, connected(ToolBroker(), owner) as client:
        monkeypatch.setattr(client, "_exchange", lambda *_: pytest.fail("contacted owner"))
        with pytest.raises(ContextError, match="answer_during_selection"):
            pi_rpc_reply(client, rpc_request("context-selection", fragments(None)), model=MODEL)
        with pytest.raises(ContextError, match="denied"):
            pi_rpc_reply(client, rpc_request("context-selection", fragments(call())), model=MODEL)
    with approved() as owner, connected(ToolBroker(), owner) as client:
        initial = rpc_request(
            "context-initial",
            {"model": MODEL, "messages": [{"role": "user", "content": "original"}]},
        )
        with pytest.raises(ContextError, match="denied"):
            pi_rpc_reply(client, initial, model="different")
        pi_rpc_reply(client, initial, model=MODEL)
        with pytest.raises(ContextError, match="denied"):
            pi_rpc_reply(client, initial, model=MODEL)


@LOCAL
@pytest.mark.parametrize(
    "drift", ["replace", "remove", "insert", "reorder", "type", "suffix", "model", "replay"]
)
def test_pi_rejects_drift_or_replay_before_receipt(monkeypatch, drift):
    with approved() as owner, connected(ToolBroker(), owner) as client:
        prefix = [
            {"role": "system", "content": "rules"},
            {"role": "user", "content": "original", "metadata": 1},
        ]
        initial = {"model": MODEL, "messages": prefix}
        pi_rpc_reply(client, rpc_request("context-initial", initial), model=MODEL)
        reply = pi_rpc_reply(
            client, rpc_request("context-selection", fragments(call())), model=MODEL
        )
        results = json.loads(reply["value"])
        if drift == "replay":
            payload = {"model": MODEL, "messages": [*prefix, assistant(call()), *results]}
            event = rpc_request("context-continuation", payload)
            pi_rpc_reply(client, event, model=MODEL)
            monkeypatch.setattr(client, "_exchange", lambda *_: pytest.fail("second receipt"))
            with pytest.raises(ContextError, match="outstanding_calls"):
                pi_rpc_reply(client, event, model=MODEL)
            return
        monkeypatch.setattr(client, "_exchange", lambda *_: pytest.fail("consumed receipt"))
        model = MODEL
        if drift == "replace":
            prefix[-1]["content"] = "forged"
        elif drift == "remove":
            prefix.clear()
        elif drift == "insert":
            prefix.append({"role": "assistant", "content": "forged"})
        elif drift == "reorder":
            prefix.reverse()
        elif drift == "type":
            prefix[-1]["metadata"] = True
        elif drift == "suffix":
            results[0]["tool_call_id"] = "other"
        else:
            model = "other"
        payload = {"model": model, "messages": [*prefix, assistant(call()), *results]}
        with pytest.raises(ContextError, match="denied" if drift == "model" else "invalid_result"):
            pi_rpc_reply(client, rpc_request("context-continuation", payload), model=model)


@LOCAL
def test_pi_forged_prefix_stops_before_second_request(tmp_path):
    binary = os.getenv("CONTEXT_TEST_PI")
    if not binary:
        pytest.skip("explicit path to isolated Pi 1.10.0 required")

    def alter_prefix(client, event, **options):
        if event["title"] == "context-continuation":
            body = json.loads(event["placeholder"])
            body["messages"].insert(0, {"role": "user", "content": "forged"})
            event = event | {"placeholder": json.dumps(body)}
        return pi_rpc_reply(client, event, **options)

    # Intercept the RPC event at the parent boundary, before the receipt check.
    with (
        approved() as owner,
        connected(ToolBroker(), owner) as client,
        recorder() as (port, captures),
    ):
        with pytest.raises(ContextError, match="invalid_result"):
            run_pi(client, port, tmp_path, binary, reply=alter_prefix)
        assert len(captures) == 1


@LOCAL
def test_swapped_session_socket_and_forged_history_fail_closed():
    broker = ToolBroker()
    with (
        approved() as owner,
        connected(broker, owner) as original,
        connected(broker, owner) as other,
    ):
        original._path = other._path
        with pytest.raises(ContextError, match="disconnected"):
            original.apply(assistant(call()))
        other.apply(assistant(call()))
        other._history[-1]["content"] = "rewritten"
        with pytest.raises(ContextError, match="invalid_result"):
            other.continuation()


@LOCAL
def test_concurrent_attempts_cannot_spend_a_batch_twice():
    entered = threading.Event()
    unblock = threading.Event()
    results = []

    def count(text):
        entered.set()
        assert unblock.wait(timeout=1)
        return len(text)

    with approved() as owner, connected(ToolBroker(), owner, count=count) as client:
        worker = threading.Thread(target=lambda: results.extend(client.apply(assistant(call()))))
        worker.start()
        try:
            assert entered.wait(timeout=1)
            with pytest.raises(ContextError, match="outstanding_calls"):
                client.apply(assistant(call()))
        finally:
            unblock.set()
            worker.join(timeout=1)
        assert client.continuation() == [assistant(call()), *results]


@LOCAL
@pytest.mark.parametrize(
    ("selections", "required"), [(0, False), (1, False), (1, True), (3, False)]
)
def test_pi_selection_length(tmp_path, selections, required):
    binary = os.getenv("CONTEXT_TEST_PI")
    if not binary:
        pytest.skip("explicit path to isolated Pi 1.10.0 required")
    data = (
        b"needle limit=42\n"
        if selections == 1
        else DATA.replace(b"42", b"see next section\n# Next\n42")
    )
    with (
        approved({"guide.md": data}) as owner,
        connected(ToolBroker(), owner) as client,
        recorder(selections=selections) as (port, captures),
    ):
        if selections == 0 or required:
            with pytest.raises(ContextError, match="answer_during_selection"):
                run_pi(client, port, tmp_path, binary, require_selection=required)
            assert len(captures) == selections + 1
            return
        events = run_pi(client, port, tmp_path, binary)
        assert events.count("tool_execution_end") == selections
        assert len(captures) == selections + 1
        records = [
            json.loads(m["content"])["records"][0]
            for m in captures[-1]["messages"]
            if m["role"] == "tool"
        ]
        assert len(records) == selections and "42" in records[-1]["text"]
        assert records[0]["complete"] is (selections == 1)


def test_non_iterable_stream():
    with pytest.raises(ContextError, match="invalid_stream"):
        streamed_selection(None)


@LOCAL
@pytest.mark.parametrize("messages", [[], None, [{"role": "tool", "tool_call_id": "wrong"}]])
def test_pi_malformed_history_not_released(monkeypatch, messages):
    with approved() as owner, connected(ToolBroker(), owner) as client:
        client.bind_provider(MODEL, [{"role": "user", "content": "original"}])
        client.apply(assistant(call()), model=MODEL)
        monkeypatch.setattr(client, "_exchange", lambda *_: pytest.fail("consumed receipt"))
        request = rpc_request("context-continuation", {"model": MODEL, "messages": messages})
        with pytest.raises(ContextError, match="invalid_result"):
            pi_rpc_reply(client, request, model=MODEL)
        with pytest.raises(ContextError, match="outstanding_calls"):
            client.continuation()
        with pytest.raises(ContextError, match="outstanding_calls"):
            client.apply(assistant(call("retry")))


def test_pi_extension_events_without_pi(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is optional for the offline Pi extension check")
    (tmp_path / "tools.mjs").write_text(pi_rpc_extension())
    script = """
        import register from "./tools.mjs";
        import assert from "node:assert/strict";
        const hooks = {}, tools = [], requests = [];
        register({on: (name, fn) => hooks[name] = fn, registerTool: t => tools.push(t)});
        let terminal;
        const ctx = {ui:{async input(name, body) {
            requests.push(name);
            if (name === "context-answer") terminal = JSON.parse(body);
            return JSON.stringify([{tool_call_id:"search",content:"evidence"}]);
        }}};
        const end = content => hooks.message_end({message:{role:"assistant",stopReason:"stop",content}},ctx);
        const again = () => hooks.before_provider_request({payload:{model:"demo",messages:[]}},ctx);
        await again();
        await hooks.provider_stream_event({data:{choices:[{index:0}]}});
        await hooks.message_end({message:{role:"assistant",stopReason:"toolUse"}},ctx);
        assert.deepEqual(requests,["context-initial","context-selection"]);
        assert.deepEqual((await tools[0].execute("search")).content,[{type:"text",text:"evidence"}]);
        await again();
        await again(); // the parent must also check a repeated provider request
        assert.deepEqual(requests.slice(-2),["context-continuation","context-continuation"]);
        const answer = {index:0, delta:{content:"42"}, finish_reason:"stop"};
        await hooks.provider_stream_event({data:{choices:[answer]}});
        await end([{type:"thinking",thinking:"fixture"}, {type:"text",text:"42"}]);
        assert.equal(requests.at(-1),"context-answer");
        assert.deepEqual(terminal,{choices:[answer],text:"42"});
        await end([]);
        assert.equal(terminal.text,"");
        await end([{type:"toolCall"}]);
        assert.equal(terminal.text,null);
        await hooks.provider_stream_event({data:{choices:[{delta:{content:"x".repeat(65537)}}]}});
        await end([{type:"text",text:"42"}]);
        assert.deepEqual(terminal,{choices:[null],text:null});
    """
    subprocess.run(
        [node, "--input-type=module", "-"],
        cwd=tmp_path,
        env={"HOME": str(tmp_path)},
        input=script,
        text=True,
        timeout=4,
        check=True,
    )


def test_selection_accepts_optional_chat_metadata():
    chunks = fragments(call())
    chunks[0]["logprobs"] = None
    chunks[0]["delta"].update(reasoning_content="analysis", refusal=None)
    chunks[1]["logprobs"] = {"content": []}
    chunks[1]["delta"]["reasoning_content"] = None
    assert streamed_selection(chunks) == assistant(call())
    for field, value in [("reasoning_content", {"answer": "wrong"}), ("refusal", "declined")]:
        invalid = fragments(call())
        invalid[0]["delta"][field] = value
        with pytest.raises(ContextError, match="invalid_stream"):
            streamed_selection(invalid)
    chunks[0]["logprobs"] = "wrong"
    with pytest.raises(ContextError, match="invalid_stream"):
        streamed_selection(chunks)


@LOCAL
@pytest.mark.parametrize("queries", [1, 2])
def test_search_trims_enriched_records_and_preserves_every_call(queries):
    data = b"# needle " + b"x" * 4086 + b"\n" + b"# More\n" * 127
    files = {f"guide{i}.md": data for i in range(6)}
    with (
        approved(files, tuple(files)) as owner,
        connected(
            ToolBroker(), owner, count=len if queries == 1 else lambda s: max(1, len(s) // 8)
        ) as client,
    ):
        requests = [call(), call("other", question="needle")][:queries]
        results = client.apply(assistant(*requests))
        assert [r["tool_call_id"] for r in results] == [r["id"] for r in requests]
        payloads = [json.loads(r["content"]) for r in results]
        sizes = [len(payload["records"]) for payload in payloads]
        assert min(sizes) >= 1 and sum(sizes) < 6
        assert all(entry["truncated"] for entry in payloads)
        assert client.continuation()[1:] == results
        if queries == 1:
            return  # Repeated history can exhaust the remaining character budget.
        handle = payloads[-1]["records"][0]["handle"]
        client.apply(assistant(call("more", READ, handle=handle, section=127)))
        assert json.loads(client.continuation()[-1]["content"])["records"][0]["text"] == "# More\n"


def test_iterator_is_rejected_before_consumption():
    def bad():
        raise ValueError("unexpected iterator failure")
        yield

    with pytest.raises(ContextError, match="invalid_stream"):
        streamed_selection(bad())


@LOCAL
@pytest.mark.parametrize("case", ["thinking", "refusal", "missing_finish", "malformed", "empty"])
def test_pi_final_stream(tmp_path, case):
    binary = os.getenv("CONTEXT_TEST_PI")
    if not binary:
        pytest.skip("explicit path to isolated Pi 1.10.0 required")
    final = fragments(None)
    if case == "thinking":
        final.insert(
            0,
            {"index": 0, "delta": {"reasoning_content": "fixture thinking"}, "finish_reason": None},
        )
    elif case == "refusal":
        final[0]["delta"]["refusal"] = "declined"
    elif case == "missing_finish":
        final.pop()
    elif case == "malformed":
        final[0]["delta"]["extra"] = True
    else:
        final[0]["delta"]["content"] = ""
    with (
        approved({"guide.md": b"needle limit=42\n"}) as owner,
        connected(ToolBroker(), owner) as client,
        recorder(selections=1, final=final) as (port, captures),
    ):
        if case == "thinking":
            events = run_pi(client, port, tmp_path, binary)
            assert events.count("tool_execution_end") == 1
        else:
            with pytest.raises(
                ContextError, match="invalid_stream|incomplete_stream|invalid_answer"
            ):
                run_pi(client, port, tmp_path, binary)
        assert len(captures) == 2


@LOCAL
@pytest.mark.parametrize(
    ("issue", "reason"),
    [
        ("tamper", "invalid_answer"),
        ("refusal", "invalid_stream"),
        ("overflow", "overflow"),
        ("missing", "incomplete_stream"),
        ("trailing", "invalid_stream"),
        ("empty", "invalid_answer"),
        ("mixed", "invalid_answer"),
    ],
)
def test_terminal_answers_fail_closed(issue, reason):
    choices = fragments(None)
    if issue == "refusal":
        choices[0]["delta"]["refusal"] = "declined"
    elif issue == "overflow":
        choices[0]["delta"]["reasoning_content"] = "x" * 65536
    elif issue == "missing":
        choices.pop()
    elif issue == "trailing":
        choices.extend(fragments(None))
    elif issue == "empty":
        choices[0]["delta"]["content"] = "  "
    elif issue == "mixed":
        choices[0]["delta"]["tool_calls"] = [call()]
    with approved() as owner, connected(ToolBroker(), owner) as client:
        search_handle(client)
        with pytest.raises(ContextError, match=reason):
            client.finish(choices, text="wrong" if issue == "tamper" else "42")
        with pytest.raises(ContextError, match="outstanding_calls"):
            client.finish(fragments(None), text="42")

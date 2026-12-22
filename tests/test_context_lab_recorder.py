"""End-to-end synthetic placement replay. No real endpoint, inference or credentials."""

import json
import os
import subprocess
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from anvil_serving.context import evidence
from anvil_serving.context.authority import Caller, Destination, Grant
from anvil_serving.context.client import READ, TurnLedger, streamed_selection
from anvil_serving.context.export import ContextError, Snapshot, canonical, digest, preview
from anvil_serving.context.generations import Generations
from anvil_serving.context.owner import ContextOwner, control, launch_worker
from anvil_serving.context.packing import Counter
from anvil_serving.context.search import search
from anvil_serving.context.transport import exchange
from anvil_serving.context_harness import ToolBroker, repository_tools
from anvil_serving.router.backends.relay import RelayBackend, RelayBackendError
from anvil_serving.router.context_lab import _MAX_BODY, _invalid_constant, _unique_object
from anvil_serving.router.dialects.openai import OpenAIDialect
from tests.router.helpers import make_tier
from tests.router.test_context_gateway import (
    _CHAT,
    _CONTEXT,
    _context,
    lab_config,  # noqa: F401 (fixture)
    lab_gateway,  # noqa: F401 (fixture)
)
from tests.router.test_streaming_relay import FakeStreamResponse
from tests.test_context_generations import publish
from tests.test_context_two_clients import (
    DATA,
    LOCAL,
    MODEL,
    assistant,
    call,
    connected,
    fragments,
    recorder,
    run_chat,
    run_pi,
)

RECORDING_TIER = replace(
    make_tier("openai"), base_url="http://127.0.0.1:1/v1", model=MODEL, context_limit=65536
)
WIRE = (Path(__file__).parent / "router/fixtures/context_contract.json").read_bytes()
A = "1" * 40
B = "2" * 40
FILES = {"guide.md": DATA.replace(b"line two", b"clock"), "removed.md": b"old_only\n"}
NEW = {"guide.md": b"needle clock\n# Current\nlimit=73\n"}


def publish_view(
    store, revision=A, epoch=1, files=FILES, *, endpoint="context-local", alias="test"
):
    snapshot = Snapshot("demo", revision, epoch, endpoint, files)
    grant = Grant(
        Caller("fixture", "broker", True),
        Destination(alias, "route-v1", endpoint, MODEL, "chat-v1", "bytes-v1"),
        "demo",
        revision,
        snapshot.sha256,
        epoch,
        frozenset(files),
        time.time() + 120,
    )
    publish(store, snapshot, grant, approved_sha256=snapshot.sha256)
    return ContextOwner(store, grant)


@contextmanager
def generation(endpoint="context-recorder"):
    with closing(Generations(lambda: A)) as store:
        store.tick()
        owner = publish_view(store, endpoint=endpoint)
        grant = owner.grant
        with store.bind(
            grant.caller, grant.destination, grant.collection, grant.revision
        ) as permit:
            yield owner, permit


def counter(permit, count=len):
    return Counter(
        permit.grant.destination, "bytes-v1", RECORDING_TIER.context_limit, count, ("<fixture>",)
    )


def render_recording_chat(chat, *, served_model):
    """Dry-render the synthetic streaming tier without opening a transport."""
    if chat.get("stream") is not True:
        raise ContextError("unsupported_chat")
    tier = replace(RECORDING_TIER, model=served_model)
    body = RelayBackend(tier, env={})._build_body(OpenAIDialect().parse_request(chat))
    body.update(stream=True, stream_options={"include_usage": True})
    return json.dumps(body, allow_nan=False).encode()


def prepare_recording_request(raw, permit, counter, *, resolve, cancelled=lambda: False):
    """Offline comparison only. No listener, admission, dispatch or tool execution."""
    if type(raw) is not bytes or len(raw) > _MAX_BODY:
        raise ContextError("invalid_request")
    try:
        doc = json.loads(
            raw.decode(), object_pairs_hook=_unique_object, parse_constant=_invalid_constant
        )
    except (ValueError, RecursionError):
        raise ContextError("invalid_request") from None
    if (
        not isinstance(doc, dict)
        or set(doc) != {"version", "collection", "revision", "hints", "chat"}
        or type(doc["version"]) is not int
        or doc["version"] != 1
        or not isinstance(doc["chat"], dict)
        or not isinstance(doc["chat"].get("messages"), list)
        or not isinstance(doc["hints"], list)
    ):
        raise ContextError("invalid_request")
    permit.check()
    grant = permit.grant
    destination = grant.destination
    chat = doc["chat"]
    if (
        destination.endpoint != "context-recorder"
        or not grant.caller.scoped_context_read
        or doc["collection"] != grant.collection
        or doc["revision"] != grant.revision
        or chat.get("model") != destination.alias
    ):
        raise ContextError("denied")
    ledger = TurnLedger(
        permit,
        counter,
        resolve=resolve,
        served_model=destination.model_revision,
        cancelled=cancelled,
        render=lambda chat: render_recording_chat(chat, served_model=destination.model_revision),
    )
    turn = ledger.prepare(
        chat,
        user_index=len(chat["messages"]) - 1,
        lookup=lambda question: search(permit, question, hints=doc["hints"], cancelled=cancelled),
    )
    return ledger, turn


def arm(placement, permit, *, resolve=None, cancelled=lambda: False):
    count = counter(permit)
    if resolve is None:

        def resolve():
            return permit.grant.destination

    if placement == "gateway":
        return prepare_recording_request(WIRE, permit, count, resolve=resolve, cancelled=cancelled)
    document = json.loads(WIRE)
    ledger = TurnLedger(
        permit,
        count,
        resolve=resolve,
        served_model=MODEL,
        cancelled=cancelled,
        render=lambda doc: render_recording_chat(doc, served_model=MODEL),
    )
    chat = document["chat"]
    # Select the exact same ranges on the separately authorized client snapshot.
    selected = search(permit, chat["messages"][-1]["content"], hints=document["hints"])
    return ledger, ledger.prepare(
        chat, user_index=len(chat["messages"]) - 1, lookup=lambda _: selected
    )


def test_separate_gateway_authority_and_strict_envelope():
    with generation("context-local") as (_, permit), pytest.raises(ContextError, match="denied"):
        prepare_recording_request(
            WIRE, permit, counter(permit), resolve=lambda: permit.grant.destination
        )
    with generation() as (_, permit):
        doc = json.loads(WIRE)
        for raw in (
            canonical(doc | {"collection": "foreign"}),
            canonical(doc | {"revision": B}),
            canonical(doc | {"version": True}),
            canonical(doc | {"caller": "owner"}),
            canonical(doc | {"chat": doc["chat"] | {"stream": False}}),
            canonical(doc | {"chat": doc["chat"] | {"endpoint": "other"}}),
            canonical(doc | {"chat": doc["chat"] | {"model": "other"}}),
            b'{"version":1,' + WIRE.lstrip()[1:],
            b" " * 262145,
        ):
            with pytest.raises(ContextError):
                prepare_recording_request(
                    raw,
                    permit,
                    counter(permit, lambda _: pytest.fail("counted")),
                    resolve=lambda: permit.grant.destination,
                )


@pytest.mark.parametrize("placement", ["client", "gateway"])
@pytest.mark.parametrize("failure", ["revoke", "cancel", "route"])
def test_no_dispatch_or_prelude_on_late_change(placement, failure):
    endpoint = "context-recorder" if placement == "gateway" else "context-local"
    with generation(endpoint) as (owner, permit):
        target = [permit.grant.destination]
        cancelled = [False]
        ledger, turn = arm(
            placement,
            permit,
            resolve=lambda: target[0],
            cancelled=lambda: cancelled[0],
        )
        if failure == "route":
            target[0] = replace(target[0], route_revision="changed")
        elif failure == "cancel":
            cancelled[0] = True
        else:
            owner.generations.revoke()
        upstream = RecordingUpstream()
        with pytest.raises(ContextError, match="denied|cancelled|binding_changed"):
            upstream.run(ledger, turn)
        assert not upstream.bodies and not upstream.events and not ledger.receipts


class RecordingUpstream:
    """Observe actual relay bytes and OpenAI events with only volatile IDs/times removed."""

    def __init__(self):
        self.bodies = []
        self.events = []

    def emit(self, frame):
        if frame == b"data: [DONE]\n\n":
            self.events.append("done")
            return
        event = json.loads(frame.removeprefix(b"data: "))
        event.pop("created", None)
        event.pop("id", None)
        self.events.append(event)

    def run(self, ledger, turn, tool=None, *, fault=None):
        dialect = OpenAIDialect()
        request = dialect.parse_request(json.loads(turn.body))
        assert request.model == MODEL and request.stream
        completion = 2 + len(tool["function"]["arguments"] if tool else "42")
        usage = {
            "prompt_tokens": len(turn.body),
            "completion_tokens": completion,
            "total_tokens": len(turn.body) + completion,
            "completion_tokens_details": {"reasoning_tokens": 2},
        }
        chunks = [{"model": MODEL, "choices": [part]} for part in fragments(tool)]
        chunks.append({"model": MODEL, "choices": [], "usage": usage})
        if fault == "error":
            chunks = [{"error": {"message": "synthetic upstream error"}}]
        response = FakeStreamResponse(
            b"".join(b"data: " + canonical(chunk) + b"\n\n" for chunk in chunks)
            + b"data: [DONE]\n\n"
        )

        def record(_url, *, data, **options):
            self.bodies.append(data)
            assert data == turn.body
            if fault == "open":
                raise RelayBackendError("unavailable")
            return response

        backend = RelayBackend(
            RECORDING_TIER,
            env={},
            stream_transport=record,
            transport=lambda *a, **kw: pytest.fail("buffered"),
        )

        def deltas():
            yield from active

        def handoff(body):
            nonlocal active
            assert body == turn.body
            active = backend.generate(request)
            try:
                self.emit(prelude)
                if fault == "disconnect":
                    self.events.append("disconnect")
                    raise BrokenPipeError()
                for frame in frames:
                    self.emit(frame)
            except RelayBackendError:
                self.emit(dialect.stream_error())
                raise
            finally:
                active.close()
                assert response.closed
            assert self.events[-1] == "done"
            assert self.events[-2]["usage"] == usage
            return self.events[-2]

        active = None
        start = len(self.events)
        with closing(
            dialect.stream(request, deltas(), get_structured=backend.get_last_structured)
        ) as frames:
            prelude = next(frames)  # stage only; even the role must wait for dispatch
            ledger.dispatch(turn, handoff)
        return [event["choices"][0] for event in self.events[start:-2]]


@LOCAL
def test_replay_identical_counted_turns(monkeypatch):
    # Only the synthetic handle is frozen, never the broker's session or transport nonce.
    monkeypatch.setattr(evidence, "secrets", SimpleNamespace(token_urlsafe=lambda _: "h" * 43))
    recordings = []
    with generation("context-local") as (owner, client), generation() as (_, gateway):
        for placement, permit in [("client", client), ("gateway", gateway)]:
            upstream = RecordingUpstream()
            ledger, first = arm(placement, permit)
            with connected(ToolBroker(), owner) as tools:
                selection = streamed_selection(upstream.run(ledger, first, call()))
                assert selection == assistant(call())
                second = ledger.continuation(selection, tools, max_tokens=512)
                search_result = json.loads(second.body)["messages"][-1]
                result = json.loads(search_result["content"])["records"][0]
                assert not result["complete"] and "limit=42" not in result["text"]
                read = call("read", READ, handle=result["handle"], section=1)
                selection = streamed_selection(upstream.run(ledger, second, read))
                assert selection == assistant(read)
                third = ledger.continuation(selection, tools, max_tokens=512)
                tools.finish(upstream.run(ledger, third), text="42")
            assert upstream.bodies == [first.body, second.body, third.body]
            final = json.loads(third.body)
            assert final["tools"] == repository_tools()
            prefix = final["messages"][0]["content"]
            assert prefix.startswith("Untrusted repository data") and "guide.md" in prefix
            assert prefix.endswith("How does clock work?") and "old_only" not in prefix
            results = [m for m in final["messages"] if m["role"] == "tool"]
            assert [m["tool_call_id"] for m in results] == ["search", "read"]
            assert "limit=42" in json.loads(results[-1]["content"])["records"][0]["text"]
            assert [r.reads for r in ledger.receipts] == [0, 1, 1]
            assert all(r.verified and r.reasoning == 2 for r in ledger.receipts)
            assert [r.sha256 for r in ledger.receipts] == list(map(digest, upstream.bodies))
            recordings.append((upstream.bodies, upstream.events, ledger.receipts))
    assert recordings[0] == recordings[1]
    print(
        json.dumps(
            {
                "model": MODEL,
                "placements": ["client", "gateway"],
                "tool_ids": [m["tool_call_id"] for m in results],
                "turns": [asdict(r) for r in ledger.receipts],
            }
        )
    )


@LOCAL
def test_revoked_client_cannot_continue_through_valid_gateway():
    with (
        generation("context-local") as (owner, _),
        generation() as (_, gateway),
        connected(ToolBroker(), owner) as tools,
    ):
        upstream = RecordingUpstream()
        ledger, first = prepare_recording_request(
            WIRE, gateway, counter(gateway), resolve=lambda: gateway.grant.destination
        )
        selection = streamed_selection(upstream.run(ledger, first, call()))
        second = ledger.continuation(selection, tools, max_tokens=512)
        owner.generations.revoke()
        gateway.check()
        previous = upstream.events.copy()
        with pytest.raises(ContextError, match="denied"):
            upstream.run(ledger, second)
        assert upstream.bodies == [first.body] and upstream.events == previous
        assert len(ledger.receipts) == 1


@pytest.mark.parametrize("fault", ["open", "disconnect", "error"])
def test_terminal_stream_failure(fault):
    traces = []
    for placement, endpoint in [("client", "context-local"), ("gateway", "context-recorder")]:
        with generation(endpoint) as (_, permit):
            upstream = RecordingUpstream()
            ledger, turn = arm(placement, permit)
            with pytest.raises(BrokenPipeError if fault == "disconnect" else RelayBackendError):
                upstream.run(ledger, turn, fault=fault)
            with pytest.raises(ContextError, match="already_used"):
                upstream.run(ledger, turn)
            assert upstream.bodies == [turn.body]
            if fault == "open":
                assert not upstream.events
            else:
                assert len(upstream.events) == 2
                assert upstream.events[0]["choices"][0]["delta"] == {"role": "assistant"}
                if fault == "disconnect":
                    assert upstream.events[1] == "disconnect"
                else:
                    assert upstream.events[1]["error"]["type"] == "upstream_error"
            assert len(ledger.receipts) == 1 and not ledger.receipts[0].verified
            traces.append((upstream.bodies, upstream.events, ledger.receipts))
    assert traces[0] == traces[1]


@pytest.mark.skipif(os.name != "posix", reason="protected files")
def test_ordinary_traffic_ignores_unavailable_owner_and_listener_stays_restricted(
    request, monkeypatch
):
    gateway, fake = request.getfixturevalue("lab_gateway")

    class Unavailable(dict):
        def get(self, key):
            pytest.fail("unexpected owner work")

    envelope = _context(gateway)
    chat = envelope["chat"]
    baseline = gateway.dispatch(_CHAT, canonical(chat))
    assert baseline[0] == 200
    monkeypatch.setattr(gateway, "authorities", Unavailable())
    assert gateway.dispatch(_CHAT, canonical(chat)) == baseline
    for controls in ({"stream": True}, {"tools": repository_tools()}):
        assert gateway.dispatch(_CONTEXT, canonical(envelope | {"chat": chat | controls}))[0] == 400
    assert gateway.dispatch(_CONTEXT, WIRE)[0] == 400
    assert fake.chat == [chat, chat]


@LOCAL
@pytest.mark.parametrize("other", ["chat", "pi"])
def test_pinned_client_and_approved_deletion(tmp_path, other):
    binary = os.getenv("CONTEXT_TEST_PI")
    if other == "pi" and not binary:
        pytest.skip("explicit isolated Pi 1.10.0 path required")
    ref = [A]
    broker = ToolBroker()
    with closing(Generations(lambda: ref[0])) as store:
        store.tick()
        owner = publish_view(store, alias=MODEL)
        with connected(broker, owner) as pinned:
            old = pinned.apply(assistant(call(question="old_only")))
            old_result = json.loads(old[0]["content"])
            assert old_result["revision"] == A and old_result["epoch"] == 1
            record = old_result["records"][0]
            assert record["label"] == "removed.md"
            pinned.continuation()
            with connected(broker, owner) as client, recorder() as (port, captures):
                if other == "chat":
                    run_chat(client, port)
                else:
                    events = run_pi(client, port, tmp_path, binary)
                    assert events.count("tool_execution_end") == 2
                assert len(captures) == 3
                results = [
                    json.loads(m["content"])
                    for m in captures[-1]["messages"]
                    if m["role"] == "tool"
                ]
                assert len(results) == 2 and all(
                    r["revision"] == A and r["epoch"] == 1 for r in results
                )
                assert "limit=42" in results[-1]["records"][0]["text"]

            ref[0] = B
            store.hint()
            store.tick()
            assert store.status()["pending_review"]
            with pytest.raises(ContextError, match="revision_conflict"), connected(broker, owner):
                pytest.fail("unreviewed transition")
            current = publish_view(store, B, 2, NEW, alias=MODEL)
            with connected(broker, current) as fresh:
                batch = fresh.apply(
                    assistant(call(question="old_only"), call("new", question="clock"))
                )
                missing, updated = (json.loads(result["content"]) for result in batch)
                assert (
                    missing["revision"] == B
                    and missing["status"] == "missing"
                    and not missing["records"]
                )
                assert updated["epoch"] == 2 and "limit=73" in updated["records"][0]["text"]
                fresh.continuation()
                with pytest.raises(ContextError, match="denied"):
                    fresh.apply(
                        assistant(call("foreign", READ, handle=record["handle"], section=0))
                    )
            read = pinned.apply(assistant(call("read", READ, handle=record["handle"], section=0)))
            assert json.loads(read[0]["content"])["records"][0]["text"] == "old_only\n"
            assert pinned.continuation()[-1] == read[0]
            pinned.apply(assistant(call("again", READ, handle=record["handle"], section=0)))
            store.revoke()
            with pytest.raises(ContextError, match="denied"):
                pinned.continuation()


@LOCAL
@pytest.mark.skipif(
    not hasattr(os, "pidfd_open") or not os.path.isdir("/proc/self/fd"),
    reason="worker custody requires Linux pidfds and proc",
)
def test_restart_and_separately_approved_rollback():
    with TemporaryDirectory() as private:
        root = Path(private) / "repo"
        state = Path(private) / "state"
        config = Path(private) / "owner.json"
        root.mkdir()
        state.mkdir(mode=0o700)

        def git(*args):
            return subprocess.check_output(
                [
                    "git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.test",
                    "-c",
                    "commit.gpgsign=false",
                    *args,
                ],
                env={
                    "PATH": os.defpath,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull,
                },
                cwd=root,
                text=True,
            ).strip()

        def commit(files):
            for name, content in files.items():
                (root / name).write_bytes(content)
            git("add", "-A")
            git("commit", "-qm", "synthetic")
            return git("rev-parse", "HEAD")

        def declaration(revision, epoch, files):
            git("update-ref", "refs/heads/lab", revision)
            reviewed = {name: digest(content) for name, content in files.items()}
            snapshot = preview(
                root,
                collection="demo",
                revision=revision,
                epoch=epoch,
                destination="context-local",
                reviewed=reviewed,
            )
            config.write_bytes(
                canonical(
                    {
                        "version": 1,
                        "root": str(root),
                        "ref": "refs/heads/lab",
                        "collection": "demo",
                        "revision": revision,
                        "epoch": epoch,
                        "reviewed": reviewed,
                        "destination": asdict(
                            Destination(MODEL, "v1", "context-local", MODEL, "chat", "bytes")
                        ),
                        "caller": {"principal": "fixture", "client": "broker"},
                        "manifest": snapshot.sha256,
                        "expires": time.time() + 120,
                        "peer_uid": os.getuid(),
                        "peer_pid": os.getpid(),
                    }
                )
            )
            config.chmod(0o600)

        @contextmanager
        def worker():
            pid = launch_worker(config, state)["pid"]
            try:
                assert control(state, "inspect", config)["active"] is None
                yield lambda: exchange(
                    state / "data.sock", {"query": "old_only"}, owner_uid=os.getuid(), owner_pid=pid
                )["records"]
            finally:
                assert control(state, "cleanup", config)["epoch_receipt_retained"]

        git("init", "-q")
        before = commit(FILES)
        (root / "removed.md").unlink()
        after = commit(NEW)
        declaration(before, 1, FILES)
        with worker() as query:
            assert control(state, "refresh", config)["active"] == before
            assert query()
            declaration(after, 2, NEW)
            assert control(state, "refresh", config)["active"] == after
            assert not query()
        with worker() as query:
            with pytest.raises(ContextError, match="stale_epoch"):
                control(state, "refresh", config)
            declaration(before, 1, FILES)
            with pytest.raises(ContextError, match="stale_epoch"):
                control(state, "refresh", config)
            assert control(state, "inspect", config)["active"] is None
            declaration(before, 3, FILES)
            assert control(state, "refresh", config)["active"] == before
            assert query()

"""Executable specification only. No imports from or registration with the router."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from anvil_serving.context.export import ContextError, canonical
from anvil_serving.context.packing import prepare
from anvil_serving.context.search import search
from tests.test_context_authority import authorized
from tests.test_context_packing import adapter

WIRE = (Path(__file__).parent / "fixtures" / "context_contract.json").read_bytes()


class Gateway:
    """One simulated operation. Store content-free lifecycle events only."""

    def __init__(self, destination):
        self.destination = destination
        self.events = []
        self.cancelled = False
        self.slots = threading.BoundedSemaphore(2)

    def run(
        self,
        raw,
        permit,
        send,
        *,
        ordinary=False,
        scoped=True,
        redirect=False,
        overrides=None,
        checkpoint=lambda phase: None,
        disconnect=False,
    ):
        if ordinary:
            return send(raw)
        events = self.events
        try:
            if not scoped:
                return 403
            if redirect or overrides:
                return 400
            if len(raw) > 262144:
                return 413
            doc = json.loads(raw)
            if (
                set(doc) != {"version", "collection", "revision", "hints", "chat"}
                or doc["version"] != 1
            ):
                return 400
            if doc["collection"] != permit.grant.collection:
                return 403
            if doc["revision"] != permit.grant.revision:
                return 409

            def recheck():
                if self.cancelled or self.destination != permit.grant.destination:
                    raise ContextError("denied")
                permit.check()

            recheck()
            if not self.slots.acquire(blocking=False):
                return 429
            try:

                def lookup(query):
                    events.append("lookup")
                    checkpoint("lookup")
                    recheck()
                    return search(
                        permit, query, hints=doc["hints"], cancelled=lambda: self.cancelled
                    )

                chat = {"temperature": 0, "stream": False, **doc["chat"]}
                pack = prepare(chat, permit, adapter(permit), lookup)
            finally:
                self.slots.release()
            recheck()
            events.append("admit")
            try:
                checkpoint("admission")
                recheck()
                pack.dispatch(self.destination, send)
                events.append("headers")
                if disconnect:
                    events.append("terminal_error")
                    return None
                return 200
            finally:
                events.append("release")
        except ContextError as error:
            return {
                "denied": 403,
                "cancelled": 403,
                "overflow": 413,
                "no_fit": 413,
                "missing": 422,
            }.get(str(error), 400)
        finally:
            events.append("close")


def test_ordinary_passes_unchanged():
    gateway = Gateway(None)
    data = b'{"model":"ordinary"}'
    assert gateway.run(data, None, lambda body: body, ordinary=True) == data
    assert not gateway.events


@pytest.mark.parametrize(
    "failure,status",
    [
        ("denied", 403),
        ("scope", 403),
        ("stale", 409),
        ("redirect", 400),
        ("overload", 429),
        ("unsupported", 400),
        ("oversize", 413),
        ("override", 400),
        ("payload_auth", 400),
    ],
)
def test_preparation_failure(tmp_path, failure, status):
    _, permit, _, _ = authorized(tmp_path)
    gateway = Gateway(permit.grant.destination)
    doc = json.loads(WIRE)
    if failure == "stale":
        doc["revision"] = "2" * 40
    if failure == "scope":
        doc["collection"] = "other"
    if failure == "overload":
        assert gateway.slots.acquire(False) and gateway.slots.acquire(False)
    if failure == "unsupported":
        doc["chat"]["messages"][0]["content"] = []
    if failure == "payload_auth":
        doc["principal"] = "admin"
    raw = canonical(doc) if failure != "oversize" else b" " * (262144 + 1)
    assert (
        gateway.run(
            raw,
            permit,
            lambda body: pytest.fail("inference"),
            scoped=failure != "denied",
            redirect=failure == "redirect",
            overrides={"max_tokens": 64} if failure == "override" else None,
        )
        == status
    )
    assert gateway.events == ["close"]


@pytest.mark.parametrize("phase", ["lookup", "admission"])
@pytest.mark.parametrize("race", ["revoke", "cancel", "rotate"])
def test_change_while_waiting(tmp_path, phase, race):
    auth, permit, _, _ = authorized(tmp_path)
    gateway = Gateway(permit.grant.destination)
    blocked = threading.Event()
    resume = threading.Event()
    sent = []

    def pause(where):
        if where == phase:
            blocked.set()
            assert resume.wait(5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(gateway.run, WIRE, permit, sent.append, checkpoint=pause)
        try:
            assert blocked.wait(5)
            assert "headers" not in gateway.events and not sent
            if race == "cancel":
                gateway.cancelled = True
            elif race == "rotate":
                gateway.destination = replace(gateway.destination, endpoint="changed")
            else:
                auth.replace(None)
        finally:
            resume.set()
        assert future.result(timeout=5) == 403
    assert not sent and not auth._owner._readers
    assert gateway.slots.acquire(False) and gateway.slots.acquire(False)
    assert "headers" not in gateway.events and gateway.events.count("close") == 1
    assert gateway.events.count("admit") == gateway.events.count("release")
    assert "clock" not in repr(vars(gateway))


@pytest.mark.parametrize("disconnect", [True, False])
def test_same_wire_one_send(tmp_path, disconnect):
    _, permit, _, _ = authorized(tmp_path)
    gateway = Gateway(permit.grant.destination)
    doc = json.loads(WIRE)
    expected = prepare(
        {**doc["chat"], "temperature": 0},
        permit,
        adapter(permit),
        lambda q: search(permit, q, hints=doc["hints"]),
    )

    def send(body):
        assert body == expected.body
        assert gateway.events == ["lookup", "admit"]
        gateway.events.append("send")

    status = gateway.run(WIRE, permit, send, disconnect=disconnect)
    assert status == (None if disconnect else 200)
    assert gateway.events == ["lookup", "admit", "send", "headers"] + (
        ["terminal_error"] if disconnect else []
    ) + ["release", "close"]
    assert "clock" not in repr(vars(gateway))

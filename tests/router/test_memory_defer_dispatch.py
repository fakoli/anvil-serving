"""Deferred retains preserve current memory authority and never look saved."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json

import pytest

from anvil_serving.router.config import MemoryRoute
from anvil_serving.memory.identity import human_subject
from anvil_serving.memory.policy import Bank, Grant, Policy
from anvil_serving.router.keys import Principal
from anvil_serving.router.memory import MemoryError, MemoryRouter
from anvil_serving.router.memory_mcp import MemoryMCP


ROUTE = MemoryRoute("memory.fixture", "fixture", "hindsight", "fixture-bank",
                    "http://127.0.0.1:9010", "MEMORY_TOKEN")


def make_router(transport):
    return MemoryRouter((ROUTE,), env={"MEMORY_TOKEN": "test-secret"}, transport=transport)


def retain_body():
    return {"alias": "memory.fixture", "operation": "retain",
            "arguments": {"content": "only this private fact", "tags": ["test"]}}


def test_guarded_retain_is_explicitly_queued_and_never_exposes_token():
    calls, observed = [], []

    def transport(*args, **kwargs):
        calls.append((args, kwargs))
        return b'{"success":true,"bank_id":"fixture-bank","async":false,"items_count":1}'

    @contextmanager
    def guard(intent):
        observed.append(intent)
        yield "receipt-123"

    router = make_router(transport)
    router.retain_guard = guard
    with router.request_path("/v1/memory"):
        result = router.dispatch(retain_body(), principal="fixture")

    assert result == {"alias": "memory.fixture", "backend": "hindsight", "operation": "retain",
                      "ok": False, "queued": True, "receipt_id": "receipt-123"}
    assert not calls
    assert observed[0]["path"] == "/v1/memory"
    assert observed[0]["bank"] == "fixture-bank"
    assert len(observed[0]["payload_sha256"]) == 64
    assert json.dumps(observed[0]).count("only this private fact") == 1
    assert "test-secret" not in json.dumps(observed[0])


def test_redelivery_bypasses_queue_only_for_the_exact_revalidated_binding():
    observed, calls = [], []

    def transport(_url, **kwargs):
        calls.append(kwargs)
        return b'{"success":true,"bank_id":"fixture-bank","async":false,"items_count":1}'

    @contextmanager
    def guard(intent):
        observed.append(intent)
        yield "receipt-123"

    router = make_router(transport)
    router.retain_guard = guard
    queued = router.dispatch(retain_body(), principal="fixture")
    assert queued["queued"] is True

    delivered = router.redeliver_deferred(observed[0], "fixture")
    assert delivered["result"] == {"success": True, "bank_id": "fixture-bank", "async": False, "items_count": 1}
    assert len(calls) == 1

    changed = dict(observed[0])
    changed["bank"] = "other-bank"
    with pytest.raises(MemoryError) as error:
        router.redeliver_deferred(changed, "fixture")
    assert (error.value.status, error.value.code) == (409, "deferred_rejected")
    assert len(calls) == 1


def test_mcp_marks_deferred_retain_unsaved():
    @contextmanager
    def guard(_intent):
        yield "receipt-123"

    router = make_router(lambda *_args, **_kwargs: pytest.fail("transport must not run"))
    router.retain_guard = guard
    mcp = MemoryMCP(router, "fixture", ("memory.fixture",))
    with router.request_path("/v1/memory/mcp"):
        result = mcp._call("memory_retain", {"alias": "memory.fixture", "content": "queued"})

    assert result == {"ok": False, "alias": "memory.fixture", "backend": "hindsight",
                      "operation": "retain", "queued": True, "receipt_id": "receipt-123"}


def test_granted_retain_queues_then_redelivers_only_with_fresh_matching_identity():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    owner, fence = "human:" + "a" * 64, "b" * 64
    subject = human_subject(owner, fence)

    class Reader:
        def __init__(self):
            self.policy = Policy("1", (Bank("shared", "human:other", "human"),), (
                Grant("borrow", subject, "human", "shared", now,
                      expires_at=now + timedelta(hours=1), operations=frozenset({"retain"})),
            ))

        def snapshot(self):
            return self.policy

    reader, captured, calls = Reader(), [], []
    principal = Principal("key-human", ("memory.user",), ("/v1/memory", "/v1/memory/mcp"),
                          (owner, "1", fence), memory_owner_recheck=lambda: True)
    route = MemoryRoute("memory.user", "connect", "hindsight", "connect", "http://127.0.0.1:9010",
                        "MEMORY_TOKEN", access_file="/not-read-by-governed-tests")

    def transport(_url, **kwargs):
        calls.append(kwargs)
        return b'{"success":true,"bank_id":"shared","async":false,"items_count":1}'

    @contextmanager
    def guard(intent):
        captured.append(intent)
        yield "receipt-grant"

    router = MemoryRouter((route,), env={"MEMORY_TOKEN": "test-secret"}, transport=transport,
                          policy_reader=reader, clock=lambda: now)
    router.retain_guard = guard
    queued = router.dispatch({"grant_id": "borrow", "operation": "retain", "arguments": {"content": "private"}},
                             principal=principal)
    assert queued == {"grant_id": "borrow", "operation": "retain", "ok": False,
                      "queued": True, "receipt_id": "receipt-grant"}
    assert captured[0]["kind"] == "grant"
    assert not calls

    stale = {**captured[0], "route_binding_sha256": "0" * 64}
    with pytest.raises(MemoryError) as changed:
        router.redeliver_deferred(stale, principal)
    assert changed.value.code == "deferred_rejected" and not calls
    assert router.redeliver_deferred(captured[0], principal)["result"] == {"accepted": True}
    assert len(calls) == 1

    wrong_principal = Principal("key-other", ("memory.user",), ("/v1/memory",), (owner, "1", fence))
    with pytest.raises(MemoryError) as error:
        router.redeliver_deferred(captured[0], wrong_principal)
    assert (error.value.status, error.value.code) == (409, "deferred_rejected")
    assert len(calls) == 1

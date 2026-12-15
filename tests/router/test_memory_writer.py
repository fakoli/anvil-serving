"""Authenticated writer labels on the actual Hindsight request."""
from dataclasses import replace
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from anvil_serving.memory.policy import Bank, BotBinding, Grant, Policy
from anvil_serving.router.config import MemoryRoute
from anvil_serving.router.keys import Principal, _tailscale_key_id
from anvil_serving.router.memory import MemoryError, MemoryRouter
from anvil_serving.router.memory_mcp import MemoryMCP
from anvil_serving.router.tailscale import Requirement


@pytest.fixture
def writers():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    bots, bindings, banks, grants, routes, calls = [], [], [], [], [], []
    for index, home in enumerate(("editor", "researcher")):
        subject = "bot:" + str(index) * 32
        requirement = Requirement("login", f"example.test/node-{index}", "bot")
        alias = f"memory.agent{index}"
        bot = Principal(_tailscale_key_id(bytes([index]) * 32), (alias, "memory.imported"),
                        ("/v1/memory", "/v1/memory/mcp"), is_bot=True,
                        verified_tailscale=requirement, verified_device_id=f"100.64.0.{10 + index}")
        bots.append(bot)
        bindings.append(BotBinding(subject, bot.key_id, "login", bot.verified_device_id, requirement.capability, home))
        banks.append(Bank(home, subject, "bot"))
        grants.append(Grant(home, subject, "bot", home, now, permanent=True, operations=frozenset({"retain", "recall"})))
        for route, bank in ((alias, home), ("memory.imported", "imported")):
            routes.append(MemoryRoute(route, bot.key_id, "hindsight", bank, "http://127.0.0.1:9010", "TOKEN"))
    grants.append(Grant("borrow", bindings[1].subject, "bot", "editor", now, permanent=True,
                        operations=frozenset({"retain", "recall"})))
    policy = Policy("1", tuple(banks), tuple(grants), tuple(bindings))

    def transport(url, *, data, **kwargs):
        calls.append((url, json.loads(data)))
        return json.dumps({"success": True, "bank_id": url.split("/")[-2], "results": []}).encode()

    router = MemoryRouter(routes, env={"TOKEN": "synthetic"}, transport=transport,
                          policy_reader=SimpleNamespace(snapshot=lambda: policy), clock=lambda: now)
    return router, *bots, calls


def test_owner_and_borrower_on_same_bank_have_distinct_writers(writers):
    router, editor, researcher, calls = writers
    arguments = {"content": "sample", "context": "source", "tags": [f"tag{i}" for i in range(16)]}
    original = json.loads(json.dumps(arguments))
    body = {"operation": "retain", "arguments": arguments}
    router.dispatch({**body, "alias": "memory.agent0"}, principal=editor)
    result = router.dispatch({**body, "grant_id": "borrow"}, principal=researcher)
    assert result["result"] == {"accepted": True}
    assert arguments == original
    assert len(calls) == 2
    for (url, payload), home in zip(calls, ("editor", "researcher")):
        assert url.endswith("/banks/editor/memories")
        item = {**original, "tags": [*original["tags"], f"writer:bot:{home}"]}
        assert payload == {"items": [item], "async": False}


@pytest.mark.parametrize("selector", [{"alias": "memory.agent1"}, {"alias": "memory.imported"}, {"grant_id": "borrow"}])
def test_mcp_stamps_unlabelled_retain_and_preserves_recall_filters(writers, selector):
    router, _, bot, calls = writers
    mcp = MemoryMCP(router, bot, router.aliases(bot))
    assert mcp._call("memory_retain", {**selector, "content": "sample"})["ok"]
    assert calls[0][1]["items"] == [{"content": "sample", "tags": ["writer:bot:researcher"]}]
    assert mcp._call("memory_recall", {**selector, "query": "q", "tags": ["writer:bot:editor"]})["ok"]
    assert calls[1][1]["tags"] == ["writer:bot:editor"]


@pytest.mark.parametrize("selector", [{"alias": "memory.agent1"}, {"grant_id": "borrow"}])
def test_cannot_forge_a_writer_or_use_another_device(writers, selector):
    router, editor, bot, calls = writers
    body = {**selector, "operation": "retain", "arguments": {"content": "sample"}}
    for tag in ("writer:bot:editor", "WRITER:Bot:editor"):
        with pytest.raises(MemoryError) as error:
            router.dispatch({**body, "arguments": {"content": "sample", "tags": [tag]}}, principal=bot)
        assert error.value.status == 422
    with pytest.raises(MemoryError) as denied:
        router.dispatch(body, principal=replace(bot, verified_device_id=editor.verified_device_id))
    assert denied.value.status == 403
    assert not calls


def test_fixed_client_cannot_claim_bot_attribution(writers):
    _, bot, _, calls = writers
    route = MemoryRoute("memory.notes", bot.key_id, "hindsight", "notes", "http://127.0.0.1:9010", "TOKEN")
    router = MemoryRouter((route,), env={"TOKEN": "synthetic"}, transport=lambda *a, **kw: calls.append(kw))
    with pytest.raises(MemoryError) as error:
        router.dispatch({"alias": "memory.notes", "operation": "retain",
                         "arguments": {"content": "sample", "tags": ["writer:bot:editor"]}}, principal=bot.key_id)
    assert error.value.status == 422
    assert not calls

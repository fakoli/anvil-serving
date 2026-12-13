from dataclasses import replace

import pytest

from anvil_serving import memory_access
from anvil_serving.router.memory import MemoryError, MemoryRouter
from tests.router.test_memory_governance import GRANTS, PERSON, ROUTE, setup_router


def body(**changes):
    return {"alias": "memory.user", "bank": "home", "require_governed": True,
            "operation": "recall", "arguments": {"query": "fixture query"}, **changes}


@pytest.mark.parametrize("operation, endpoint", [("recall", "/memories/recall"), ("reflect", "/reflect")])
def test_governed_check_uses_exact_home_and_rechecks_owner(operation, endpoint):
    calls, checks = [], []

    def respond(url, **_kwargs):
        calls.append(url)
        if operation == "recall":
            return b'{"results":[{"id":"fact","text":"fixture","document_id":"doc"}]}'
        return b'{"text":"fixture"}'

    principal = replace(PERSON, memory_owner_recheck=lambda: checks.append(True) or True)
    router, reader, _, _ = setup_router(transport=respond)
    reader.policy = replace(reader.policy, grants=(
        replace(GRANTS[0], operations=frozenset({"recall", "reflect"})), GRANTS[1],
    ))
    result = router.dispatch(body(operation=operation), principal=principal)["result"]
    assert calls == [f"{ROUTE.base_url}/v1/default/banks/home{endpoint}"]
    assert len(checks) == 4
    if operation == "recall":
        assert result["results"][0]["document_id"] == "doc"
    else:
        assert result["text"] == "fixture"


def test_governed_check_refuses_legacy_projection_before_any_read(monkeypatch):
    calls = []

    def legacy(*_args):
        calls.append("legacy")
        return "home", {}

    def transport(*_args, **_kwargs):
        calls.append("transport")
        return b'{"results":[]}'

    monkeypatch.setattr(memory_access, "resolve", legacy)
    router = MemoryRouter((ROUTE,), env={"TOKEN": "synthetic"}, transport=transport)
    with pytest.raises(MemoryError) as caught:
        router.dispatch(body(), principal=PERSON)
    assert (caught.value.status, caught.value.code) == (503, "memory_unavailable")
    assert not calls
    legacy_body = body()
    del legacy_body["require_governed"]
    assert router.dispatch(legacy_body, principal=PERSON)["result"]["results"] == []
    assert calls == ["legacy", "legacy", "transport"]


@pytest.mark.parametrize("changes", [
    {"require_governed": False}, {"require_governed": 1}, {"operation": "retain"},
    {"operation": "banks"}, {"alias": "Memory.User"}, {"grant_id": "borrow"},
])
def test_governed_check_precondition_cannot_be_used_for_other_operations(changes):
    router, _, _, calls = setup_router()
    with pytest.raises(MemoryError) as caught:
        router.dispatch(body(**changes), principal=PERSON)
    assert (caught.value.status, caught.value.code) == (422, "invalid_request")
    assert not calls


def test_governed_check_refuses_missing_bank_or_ungranted_home():
    router, _, _, calls = setup_router()
    missing_bank = body()
    del missing_bank["bank"]
    with pytest.raises(MemoryError) as caught:
        router.dispatch(missing_bank, principal=PERSON)
    assert caught.value.status == 422
    with pytest.raises(MemoryError) as caught:
        router.dispatch(body(bank="shared"), principal=PERSON)
    assert caught.value.status == 403 and not calls


def test_governed_check_refuses_other_routes_and_mcp_only_keys():
    router, reader, _, calls = setup_router()
    with pytest.raises(MemoryError) as caught:
        router.dispatch(body(), principal=replace(PERSON, paths=("/v1/memory/mcp",)))
    assert caught.value.status == 403 and not calls
    fixed = replace(ROUTE, principal=PERSON.key_id, access_file=None, bank="home")
    fixed_router = MemoryRouter((fixed,), env={"TOKEN": "synthetic"}, policy_reader=reader,
                               transport=lambda **_kwargs: pytest.fail("unexpected dispatch"))
    with pytest.raises(MemoryError) as caught:
        fixed_router.dispatch(body(), principal=PERSON)
    assert caught.value.status == 403


def test_governed_check_discards_a_result_after_revocation():
    router, reader, _, _ = setup_router()

    def revoke(*_args, **_kwargs):
        reader.policy = replace(reader.policy, grants=(replace(GRANTS[0], revoked=True), GRANTS[1]))
        return b'{"results":[{"id":"fact","text":"private fixture"}]}'

    router._transport = revoke
    with pytest.raises(MemoryError) as caught:
        router.dispatch(body(), principal=PERSON)
    assert (caught.value.status, caught.value.code) == (403, "memory_forbidden")
    assert "private" not in str(caught.value)

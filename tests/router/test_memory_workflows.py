"""Real local proposal custody and synthetic native evidence, without network I/O."""
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import secrets
import time

import pytest

from anvil_serving.memory.identity import human_subject
from anvil_serving.memory.policy import Bank, Grant, Policy
from anvil_serving.memory.proposal_store import ProposalStore
from anvil_serving.memory.receipts import ReceiptStore
from anvil_serving.memory.review import ReviewError
from anvil_serving.observability.dashboard.access import ConnectAssertion, ConnectBinding
from anvil_serving.router.config import MemoryRoute
from anvil_serving.router.connect_keys import ConnectKeys, provision_memory_key
from anvil_serving.router.keys import KeyStore
from anvil_serving.router.memory import MemoryRouter
from anvil_serving.router.memory_workflows import AssistantWorkflows
from tests.router.key_fixtures import tmp_path as tmp_path
from tests.router.test_memory_assistant import MEMORY, DOCUMENT, RECORD
from tests.router.test_memory_governance import Reader

pytestmark = pytest.mark.skipif(os.name != "posix", reason="protected storage requires POSIX")

OWNER = "human:" + "a" * 64
OTHER = "human:" + "b" * 64
FENCE = "e" * 64
BANK = "personal"


@pytest.fixture
def workflow(tmp_path):
    now = datetime.now(timezone.utc)
    subject = human_subject(OWNER, FENCE)
    permissions = frozenset({"recall", "detail", "source", "retain", "publish"})
    reader = Reader(Policy("1", (Bank(BANK, subject, "human"),),
                           (Grant("home", subject, "human", BANK, now, permissions, permanent=True),)))
    reader.directory, reader.witness_directory = tmp_path / "policy", tmp_path / "witness"
    reader.directory.mkdir(mode=0o700)
    reader.witness_directory.mkdir(mode=0o700)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    receipts = ReceiptStore(private, initialize=True)
    ProposalStore(receipts, initialize=True)
    keys = KeyStore.initialize(tmp_path / "keys.sqlite3")
    ConnectKeys(keys, ["memory.user"])
    permitted = {(OWNER, "1", FENCE)}
    keys.owner_check = lambda *owner: owner in permitted
    token = "ask_" + secrets.token_urlsafe(32)
    metadata = provision_memory_key(keys, (OWNER, "1", FENCE), secret=token, apply=True)
    principal = replace(keys.authenticate(token, snapshot=True), memory_owner_recheck=lambda: keys.owner_check(OWNER, "1", FENCE))
    doc = dict(DOCUMENT)
    calls = []
    def transport(url, **kwargs):
        calls.append((url, kwargs))
        if url.endswith("/version"):
            result = {"api_version": "1.2.1", "features": {"store_document_text": True}}
        elif url.endswith("/memories/" + MEMORY):
            result = RECORD
        elif url.endswith("/documents/source"):
            result = doc
        else:
            raise AssertionError("unexpected backend read")
        return json.dumps(result).encode()
    route = MemoryRoute("memory.user", "connect", "hindsight", BANK, "http://127.0.0.1:8888", "NATIVE_TOKEN", access_file="fixture")
    memory = MemoryRouter([route], env={"NATIVE_TOKEN": "fixture"}, transport=transport,
                          policy_reader=reader, clock=lambda: now)
    workflows = AssistantWorkflows(memory, private)
    service = workflows.review_service(keys, keys.owner_check)
    assertion = ConnectAssertion(ConnectBinding(OWNER, "1" * 32, 1, 1, FENCE, "member"), int(time.time()) + 3600, "member")
    return {"workflows": workflows, "service": service, "reader": reader, "keys": keys, "principal": principal,
            "assertion": assertion, "doc": doc, "calls": calls, "permitted": permitted, "key": metadata, "subject": subject}


def submit(fixture):
    explanation = fixture["workflows"].invoke(fixture["principal"], "memory_explain", {"memory_id": MEMORY})
    source = explanation["source"]
    assert source["passage"] == "x" * 4095
    assert source["digest"] == sha256(fixture["doc"]["original_text"].encode()).hexdigest()
    result = fixture["workflows"].invoke(fixture["principal"], "memory_propose", {"action": "correction",
        "source_id": source["document_id"], "source_revision": source["current_revision"],
        "source_digest": source["digest"], "proposed_text": "reviewable correction"})
    return result["id"]


def test_explain_propose_and_human_decision_use_read_only_backend(workflow):
    proposal_id = submit(workflow)
    service, assertion = workflow["service"], workflow["assertion"]
    proposals = service.dispatch(assertion, {"operation": "list"})["proposals"]
    assert len(proposals) == 1 and proposals[0]["id"] == proposal_id
    detail = service.dispatch(assertion, {"operation": "review", "proposal_id": proposal_id})["proposal"]
    assert detail["source_digest"] == sha256(workflow["doc"]["original_text"].encode()).hexdigest()
    assert detail["evidence"]["before"] == "x" * 4095
    assert detail["evidence"]["complete"] is False
    assert detail["audience"] == [workflow["subject"]]
    response = service.dispatch(assertion, {"operation": "decide", "proposal_id": proposal_id,
        "decision": "approve", "expected_digest": detail["digest"], "reviewed_text": "redacted correction"})
    assert response == {"proposal": {"id": proposal_id, "status": "approved"}}
    assert service.dispatch(assertion, {"operation": "list"}) == {"proposals": []}
    history = service.dispatch(assertion, {"operation": "history"})["decisions"]
    assert len(history) == 1 and history[0]["status"] == "approved" and history[0]["id"] == proposal_id
    assert all(call[1]["method"] == "GET" and call[1]["data"] is None for call in workflow["calls"])
    assert "redacted correction" not in json.dumps(history)


def test_wrong_account_and_revoked_author_cannot_review(workflow):
    proposal_id = submit(workflow)
    wrong = ConnectAssertion(ConnectBinding(OTHER, "1" * 32, 1, 1, FENCE, "member"), int(time.time()) + 3600, "member")
    with pytest.raises(ReviewError):
        workflow["service"].dispatch(wrong, {"operation": "review", "proposal_id": proposal_id})
    workflow["keys"].revoke(workflow["key"]["key_id"])
    with pytest.raises(ReviewError):
        workflow["service"].dispatch(workflow["assertion"], {"operation": "review", "proposal_id": proposal_id})
    assert workflow["service"].dispatch(workflow["assertion"], {"operation": "list"}) == {"proposals": []}


@pytest.mark.parametrize("missing", ["detail", "source"])
def test_missing_evidence_rights_do_not_expose_source(workflow, missing):
    reader = workflow["reader"]
    grant = reader.policy.grants[0]
    reader.policy = replace(reader.policy, grants=(replace(grant, operations=grant.operations - {missing}),))
    if missing == "detail":
        with pytest.raises(PermissionError):
            workflow["workflows"].invoke(workflow["principal"], "memory_explain", {"memory_id": MEMORY})
    else:
        result = workflow["workflows"].invoke(workflow["principal"], "memory_explain", {"memory_id": MEMORY})
        assert result["source"] is None
        assert "memory_propose" not in workflow["workflows"].operations(workflow["principal"])
        assert not any("/documents/" in call[0] for call in workflow["calls"])


def test_changed_document_invalidates_pending_proposal(workflow):
    proposal_id = submit(workflow)
    workflow["doc"]["original_text"] += " changed"
    with pytest.raises(ReviewError):
        workflow["service"].dispatch(workflow["assertion"], {"operation": "review", "proposal_id": proposal_id})
    assert workflow["service"].dispatch(workflow["assertion"], {"operation": "list"}) == {"proposals": []}


def test_source_withdrawal_hides_a_previously_pending_proposal(workflow):
    proposal_id = submit(workflow)
    reader = workflow["reader"]
    grant = reader.policy.grants[0]
    reader.policy = replace(reader.policy, grants=(replace(grant, operations=grant.operations - {"source"}),))
    with pytest.raises(ReviewError):
        workflow["service"].dispatch(workflow["assertion"], {"operation": "review", "proposal_id": proposal_id})
    assert workflow["service"].dispatch(workflow["assertion"], {"operation": "list"}) == {"proposals": []}


@pytest.mark.parametrize("text, visible", [("Short note", True), ("Example password: withheld", False),
                                          ("Hidden\u202ereversal", False)])
def test_home_evidence_is_screened_and_complete_only_for_a_whole_source(workflow, text, visible):
    workflow["doc"]["original_text"] = text
    workflows = workflow["workflows"]
    explanation = workflows.invoke(workflow["principal"], "memory_explain", {"memory_id": MEMORY})
    source = explanation["source"]
    proposal = workflows.invoke(workflow["principal"], "memory_propose", {
        "action": "correction", "source_id": source["document_id"], "source_revision": source["current_revision"],
        "source_digest": source["digest"], "proposed_text": "updated note"})
    response = workflows.dispatch(workflow["assertion"], {"operation": "review", "proposal_id": proposal["id"]})
    assert response["proposal"]["evidence"] == {
        "before": text if visible else "", "complete": visible, "uncertainty": ""}


def test_final_discovery_cannot_disclose_a_withdrawn_source(workflow, monkeypatch):
    from anvil_serving.router.memory_mcp import MemoryMCP

    workflows = workflow["workflows"]
    memory = workflows.memory
    memory.workflows = workflows
    adapter = MemoryMCP(memory, workflow["principal"], ("memory.user",))
    operations = workflows.operations
    reader = workflow["reader"]
    calls = []

    def withdraw_on_final_discovery(principal, *, discovery):
        calls.append(True)
        if len(calls) == 2:
            grant = reader.policy.grants[0]
            reader.policy = replace(reader.policy, revision="2", grants=(replace(
                grant, operations=grant.operations - {"source"}),))
        return operations(principal, discovery=discovery)

    monkeypatch.setattr(workflows, "operations", withdraw_on_final_discovery)
    result = adapter._call_workflow("memory_explain", {"memory_id": MEMORY})
    assert len(calls) == 2 and any("/documents/" in call[0] for call in workflow["calls"])
    assert not result["ok"] and "source" not in result


@pytest.mark.parametrize("operation", ["detail", "source"])
def test_discovery_and_disclosure_use_post_callback_time(workflow, operation, monkeypatch):
    from datetime import timedelta
    workflows = workflow["workflows"]
    memory = workflows.memory
    reader = workflow["reader"]
    grant = reader.policy.grants[0]
    deadline = grant.starts_at + timedelta(minutes=2)
    initial = memory._clock
    reader.policy = replace(reader.policy, grants=(
        replace(grant, operations=grant.operations - {operation}),
        replace(grant, grant_id="short", operations=frozenset({operation}), permanent=False, expires_at=deadline)))
    transport = memory._transport

    def expire_during_probe(*args, **kwargs):
        memory._clock = lambda: deadline
        return transport(*args, **kwargs)

    memory._transport = expire_during_probe
    names = workflows.operations(workflow["principal"])
    assert names == (("memory_propose",) if operation == "detail" else ("memory_explain",))
    memory._clock = initial
    principal = workflow["principal"]

    def expire_before_disclosure():
        memory._clock = lambda: deadline
        return True

    with pytest.raises(PermissionError):
        workflows.check_projection(replace(principal, memory_owner_recheck=expire_before_disclosure),
                                   "memory_explain", {"source": {"passage": "withhold"}}, reader.policy)


def test_discovery_rechecks_native_account_after_probe(workflow):
    workflows = workflow["workflows"]
    original = workflows.memory._transport

    def withdraw(*args, **kwargs):
        result = original(*args, **kwargs)
        workflow["permitted"].clear()
        return result

    workflows.memory._transport = withdraw
    assert workflows.operations(workflow["principal"]) == ()


def test_expired_connect_key_at_projection_with_unchanged_bank_rights(workflow):
    workflows = workflow["workflows"]
    principal = workflow["principal"]
    expiry = principal.caller_snapshot.grant.expires_at
    assert expiry is not None
    workflows.memory._clock = lambda: datetime.fromtimestamp(expiry, timezone.utc)
    with pytest.raises(PermissionError):
        workflows.check_projection(principal, "memory_explain", {}, workflow["reader"].policy)


def test_workflow_contention_is_not_an_empty_catalog(workflow):
    from anvil_serving.router.memory_governance import OwnerCheckBusy

    def busy():
        raise OwnerCheckBusy

    principal = replace(workflow["principal"], memory_owner_recheck=busy)
    with pytest.raises(OwnerCheckBusy):
        workflow["workflows"].operations(principal)


def test_author_expires_after_final_generation_read_in_home(workflow, monkeypatch):
    from anvil_serving.router.memory_workflows import _Authority

    proposal_id = submit(workflow)
    expiry = workflow["principal"].caller_snapshot.grant.expires_at
    deadline = datetime.fromtimestamp(expiry, timezone.utc)
    workflow["assertion"] = replace(workflow["assertion"], session_exp=int(expiry) + 3600)
    original = _Authority.generation

    samples = []
    final = None

    def expire_after_read(authority):
        revision = original(authority)
        samples.append(bool(authority.bindings))
        if len(samples) == final:
            authority.memory._clock = lambda: deadline
        return revision

    monkeypatch.setattr(_Authority, "generation", expire_after_read)
    request = {"operation": "review", "proposal_id": proposal_id}
    workflow["service"].dispatch(workflow["assertion"], request)
    assert samples[-1]
    final = len(samples)
    samples.clear()
    with pytest.raises(ReviewError):
        workflow["service"].dispatch(workflow["assertion"], {"operation": "review", "proposal_id": proposal_id})
    assert workflow["workflows"].memory._clock() == deadline


@pytest.mark.parametrize('action,required,other', [('publish', 'publish', 'retain'),
                                                   ('correction', 'retain', 'publish')])
@pytest.mark.parametrize('expire_at', ['source_read', 'write_lock'])
def test_proposal_action_expiry_never_stages(workflow, monkeypatch, action, required, other, expire_at):
    from datetime import timedelta
    from anvil_serving.router.memory_mcp import MemoryMCP

    workflows = workflow['workflows']
    memory, reader = workflows.memory, workflow['reader']
    source = workflows.invoke(workflow['principal'], 'memory_explain', {'memory_id': MEMORY})['source']
    original = reader.policy.grants[0]
    deadline = original.starts_at + timedelta(minutes=2)
    reader.policy = replace(reader.policy, grants=(
        replace(original, operations=frozenset({'source', other})),
        replace(original, grant_id='temporary', operations=frozenset({required}),
                permanent=False, expires_at=deadline)))
    if expire_at == 'source_read':
        transport = memory._transport
        def expire_during_source(url, **kwargs):
            result = transport(url, **kwargs)
            if '/documents/' in url:
                memory._clock = lambda: deadline
            return result
        memory._transport = expire_during_source
    else:
        begin = workflows.store._begin
        def expire_after_lock(connection, *, write):
            result = begin(connection, write=write)
            if write:
                memory._clock = lambda: deadline
            return result
        monkeypatch.setattr(workflows.store, '_begin', expire_after_lock)
    memory.workflows = workflows
    adapter = MemoryMCP(memory, workflow['principal'], ('memory.user',))
    result = adapter._call_workflow('memory_propose', {'action': action, 'source_id': source['document_id'],
        'source_revision': source['current_revision'], 'source_digest': source['digest'], 'proposed_text': 'draft'})
    assert result['ok'] is False
    assert workflows.store.pending() == []


def test_source_and_publish_only_support_proposal_and_human_review(workflow):
    from anvil_serving.router.memory_mcp import MemoryMCP

    workflows, reader = workflow['workflows'], workflow['reader']
    source = workflows.invoke(workflow['principal'], 'memory_explain', {'memory_id': MEMORY})['source']
    grant = reader.policy.grants[0]
    reader.policy = replace(reader.policy, grants=(replace(grant, operations=frozenset({'source', 'publish'})),))
    workflows.memory.workflows = workflows
    adapter = MemoryMCP(workflows.memory, workflow['principal'], ('memory.user',))
    assert {item['name'] for item in adapter._list_tools()} == {'memory_propose'}
    result = adapter._call_workflow('memory_propose', {'action': 'publish', 'source_id': source['document_id'],
        'source_revision': source['current_revision'], 'source_digest': source['digest'], 'proposed_text': 'draft'})
    assert result['ok'] is True
    proposal_id = result['id']
    assertion = workflow['assertion']
    assert workflows.dispatch(assertion, {'operation': 'list'})['proposals'][0]['id'] == proposal_id
    detail = workflows.dispatch(assertion, {'operation': 'review', 'proposal_id': proposal_id})['proposal']
    assert workflows.dispatch(assertion, {'operation': 'decide', 'proposal_id': proposal_id,
        'decision': 'approve', 'expected_digest': detail['digest'], 'reviewed_text': 'approved'})['proposal']['status'] == 'approved'


def test_missing_workflow_directory_has_clean_error(workflow, tmp_path):
    memory = workflow['workflows'].memory
    with pytest.raises(ValueError, match='^workflow directory unavailable$') as error:
        AssistantWorkflows(memory, tmp_path / 'missing')
    assert error.value.__suppress_context__


def test_workflow_directory_inode_alias_is_rejected(workflow, tmp_path):
    memory = workflow['workflows'].memory
    alias = tmp_path / 'policy-alias'
    try:
        alias.symlink_to(workflow['reader'].directory, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip('directory symlinks unavailable')
    with pytest.raises(ValueError, match='^separate workflow directory required$'):
        AssistantWorkflows(memory, alias)


def test_workflow_call_probes_version_once_and_rechecks_owner(workflow):
    from anvil_serving.router.memory_mcp import MemoryMCP

    workflows = workflow["workflows"]
    memory = workflows.memory
    memory.workflows = workflows
    source = workflows.invoke(workflow["principal"], "memory_explain", {"memory_id": MEMORY})["source"]
    checks = []
    owner = workflow["principal"].memory_owner_recheck

    def count_owner():
        checks.append(len(workflow["calls"]))
        return owner()

    principal = replace(workflow["principal"], memory_owner_recheck=count_owner)
    adapter = MemoryMCP(memory, principal, ("memory.user",))
    workflow["calls"].clear()
    result = adapter._call_workflow("memory_propose", {"action": "correction",
        "source_id": source["document_id"], "source_revision": source["current_revision"],
        "source_digest": source["digest"], "proposed_text": "reviewable correction"})
    assert result["ok"]
    assert checks[0] == 0 and checks[-1] == len(workflow["calls"])
    assert len(checks) <= 9
    assert sum(url.endswith("/version") for url, _ in workflow["calls"]) == 1


def test_unknown_workflow_name_cannot_project_source(workflow):
    with pytest.raises(PermissionError):
        workflow["workflows"].check_projection(workflow["principal"], "memory_other", {}, workflow["reader"].policy)

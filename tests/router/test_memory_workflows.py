"""Real local proposal custody and synthetic native evidence, without network I/O."""
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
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
from anvil_serving.router.keys import KeyStore, KeyStoreError
from anvil_serving.router.memory import MemoryRouter
from anvil_serving.router.memory_workflows import AssistantWorkflows
from tests.router.key_fixtures import tmp_path as tmp_path
from tests.router.test_memory_assistant import MEMORY, DOCUMENT, RECORD
from tests.router.test_memory_governance import Reader

pytestmark = pytest.mark.skipif(os.name != "posix", reason="protected storage requires POSIX")

OWNER = "human:" + "a" * 64
OTHER = "human:" + "b" * 64
FENCE = "f" * 64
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


def submit_publication(fixture):
    explanation = fixture['workflows'].invoke(fixture['principal'], 'memory_explain', {'memory_id': MEMORY})
    source = explanation['source']
    return fixture['workflows'].invoke(fixture['principal'], 'memory_propose', {
        'action': 'publish', 'source_id': source['document_id'], 'source_revision': source['current_revision'],
        'source_digest': source['digest'], 'proposed_text': 'draft lesson'})['id']


def decide_publication(fixture, proposal_id, decision='approve'):
    service, assertion = fixture['service'], fixture['assertion']
    detail = service.dispatch(assertion, {'operation': 'review', 'proposal_id': proposal_id})['proposal']
    return service.dispatch(assertion, {'operation': 'decide', 'proposal_id': proposal_id, 'decision': decision,
        'expected_digest': detail['digest'], 'reviewed_text': 'redacted lesson'})


def test_publication_without_trusted_writer_has_protected_held_status(workflow):
    proposal_id = submit_publication(workflow)
    assert decide_publication(workflow, proposal_id) == {'proposal': {'id': proposal_id, 'status': 'approved'}}
    status = workflow['workflows'].publication_status(workflow['assertion'], proposal_id)
    assert status['status'] == 'held_for_writer' and status['job_receipt'] is None
    assert status['decision_receipt'] == workflow['workflows'].store.get(proposal_id)['receipt']
    history = workflow['service'].dispatch(workflow['assertion'], {'operation': 'history'})
    assert history['decisions'][0]['publication_status'] == 'held_for_writer'
    assert status['decision_receipt'] not in json.dumps(history)
    writer = publication_writer(workflow)
    workflow['workflows'].publication_writer = writer
    history = workflow['service'].dispatch(workflow['assertion'], {'operation': 'history'})
    assert history['decisions'][0]['publication_status'] == 'not_applied'
    assert writer.writes == []
    workflow['permitted'].clear()
    with pytest.raises(ReviewError):
        workflow['workflows'].publication_status(workflow['assertion'], proposal_id)
    assert all(call[1]['method'] == 'GET' for call in workflow['calls'])


def publication_writer(workflow, *, withdraw=None, lost=False):
    from anvil_serving.memory.policy import Principal as Actor
    from copy import deepcopy

    class Writer:
        def __init__(self):
            self.retain_deadline = None
            self.epoch = 'generation1'
            self.recovered_retain = True
            self.reader_present = True
            self.data = {}
            self.writes = []
            self.reads = []
        def generation(self): return self.epoch
        def now(self): return workflow['workflows'].memory._clock()
        def snapshot(self): return workflow['reader'].snapshot()
        def authenticate(self, session):
            assert session.binding.subject == OWNER
            return Actor(workflow['subject'], 'human', True)
        def interactive(self, session): return session.binding.subject == OWNER
        def is_assistant(self, session): return False
        def deadline(self, session, approved): return self.now() + timedelta(minutes=5)
        def recovered(self, action): return self.recovered_retain and action == 'retain'
        def available(self, action): return action == 'retain'
        def readers(self, actor, bank): return [workflow['subject']]
        def can_read(self, actor, bank): return self.reader_present and actor.subject == workflow['subject'] and bank == BANK
        def grant_reference(self, actor, bank, operation): return None
        def destination(self, session, bank, identity, generation, deadline): return deepcopy(self.data.get(identity))
        def retain(self, session, bank, identity, text, proposal_id, generation, deadline, *, guard):
            if withdraw is not None:
                withdraw()
            assert guard() is True
            self.retain_deadline = deadline
            assert generation == self.epoch and self.now() < deadline
            self.writes.append(text)
            self.data[identity] = {'id': identity, 'revision': 'revision-1', 'text': text, 'proposal_id': proposal_id}
            self.epoch = 'generation2'
            if lost:
                raise TimeoutError('lost native acknowledgment')
        def readback(self, session, bank, identity, generation, deadline):
            assert self.can_read(self.authenticate(session), bank)
            self.reads.append(identity)
            return deepcopy(self.data[identity])

    return Writer()


def test_approved_publication_retains_redacted_text_and_independent_readback(workflow):
    writer = publication_writer(workflow)
    workflow['workflows'].publication_writer = writer
    proposal_id = submit_publication(workflow)
    assert decide_publication(workflow, proposal_id) == {'proposal': {'id': proposal_id, 'status': 'approved'}}
    status = workflow['workflows'].publication_status(workflow['assertion'], proposal_id)
    assert status['status'] == 'applied' and status['decision_receipt'] and status['job_receipt']
    assert writer.writes == ['redacted lesson'] and len(writer.reads) == 2
    history = workflow['service'].dispatch(workflow['assertion'], {'operation': 'history'})
    assert history['decisions'][0]['publication_status'] == 'applied'
    assert set(history['decisions'][0]) == {'action', 'id', 'source_revision', 'status', 'publication_status'}
    assert not any(secret in json.dumps(history) for secret in (status['decision_receipt'], status['job_receipt'],
                                                               next(iter(writer.data)), 'redacted lesson'))
    assert all(call[1]['method'] == 'GET' for call in workflow['calls'])


def test_rejected_publication_never_uses_writer(workflow):
    workflow['workflows'].publication_writer = object()
    proposal_id = submit_publication(workflow)
    assert decide_publication(workflow, proposal_id, 'reject')['proposal']['status'] == 'rejected'
    with pytest.raises(ReviewError):
        workflow['workflows'].publication_status(workflow['assertion'], proposal_id)


def test_withdrawal_before_publication_never_calls_writer(workflow):
    proposal_id = submit_publication(workflow)
    detail = workflow['service'].dispatch(workflow['assertion'], {'operation': 'review', 'proposal_id': proposal_id})['proposal']
    workflow['workflows'].publication_writer = object()
    workflow['permitted'].clear()
    with pytest.raises(ReviewError):
        workflow['service'].dispatch(workflow['assertion'], {'operation': 'decide', 'proposal_id': proposal_id,
            'decision': 'approve', 'expected_digest': detail['digest'], 'reviewed_text': 'redacted lesson'})
    assert workflow['workflows'].store.get(proposal_id)['status'] == 'pending'


def test_approved_correction_never_uses_publication_writer(workflow):
    workflow['workflows'].publication_writer = object()
    proposal_id = submit(workflow)
    assert decide_publication(workflow, proposal_id)['proposal']['status'] == 'approved'
    with pytest.raises(ReviewError):
        workflow['workflows'].publication_status(workflow['assertion'], proposal_id)



def test_approval_uses_earliest_temporary_grant_deadline(workflow):
    writer = publication_writer(workflow)
    workflow['workflows'].publication_writer = writer
    now = workflow['workflows'].memory._clock()
    grant = workflow['reader'].policy.grants[0]
    expiry = now + timedelta(seconds=20)
    retain = replace(grant, grant_id='short-retain', operations=frozenset({'retain'}),
                     permanent=False, expires_at=expiry)
    home = replace(grant, operations=grant.operations - {'retain'})
    workflow['reader'].policy = replace(workflow['reader'].policy, grants=(home, retain))
    proposal_id = submit_publication(workflow)
    assert decide_publication(workflow, proposal_id)['proposal']['status'] == 'approved'
    assert writer.retain_deadline.timestamp() == int(expiry.timestamp())


@pytest.mark.parametrize('change', ['reader', 'recovery', 'different_destination'])
def test_history_withholds_publication_status_when_current_writer_cannot_verify_it(workflow, change):
    writer = publication_writer(workflow)
    workflow['workflows'].publication_writer = writer
    proposal_id = submit_publication(workflow)
    decide_publication(workflow, proposal_id)
    if change == 'reader':
        writer.reader_present = False
    elif change == 'recovery':
        writer.recovered_retain = False
    else:
        next(iter(writer.data.values()))['text'] = 'changed destination'
    history = workflow['service'].dispatch(workflow['assertion'], {'operation': 'history'})
    assert history['decisions'][0]['id'] == proposal_id
    assert 'publication_status' not in history['decisions'][0]


@pytest.mark.parametrize('withdraw', [False, True])
def test_signed_http_publication_guard_and_history(workflow, monkeypatch, withdraw):
    from anvil_serving.memory import plans
    from anvil_serving.router.connect_keys import ConnectKeys
    from tests.router.test_connect_keys import assertion, running, send_http

    workflows = workflow['workflows']
    proposal_id = submit_publication(workflow)
    writer = publication_writer(workflow, withdraw=workflow['permitted'].clear if withdraw else None)
    workflows.publication_writer = writer
    memory = workflows.memory
    memory.workflows = workflows
    portal = (ConnectKeys(workflow['keys'], ['memory.user']), workflow['permitted'])
    workflows.keys = None
    with running(portal, monkeypatch, memory=memory) as (address, secret, _check, _master):
        def call(request):
            body = json.dumps(request).encode()
            target = '/v1/connect/memory?body_sha256=' + sha256(body).hexdigest()
            return send_http(address, target, body, {'X-Anvil-Connect-Identity': assertion(secret, owner=OWNER, target=target)})
        status, _, raw = call({'operation': 'review', 'proposal_id': proposal_id})
        assert status == 200
        digest = json.loads(raw)['proposal']['digest']
        status, headers, raw = call({'operation': 'decide', 'proposal_id': proposal_id, 'decision': 'approve',
                                    'expected_digest': digest, 'reviewed_text': 'redacted lesson'})
        assert status == (503 if withdraw else 200) and headers['Cache-Control'] == 'no-store'
        assert b'redacted lesson' not in raw
        status, headers, raw = call({'operation': 'history'})
        if withdraw:
            assert status != 200
            assert writer.writes == [] and writer.data == {}
        else:
            assert status == 200 and headers['Cache-Control'] == 'no-store'
            [item] = json.loads(raw)['decisions']
            assert item == {'id': proposal_id, 'status': 'approved', 'action': 'publish',
                            'source_revision': workflows.store.get(proposal_id)['source_revision'],
                            'publication_status': 'applied'}
            assert writer.writes == ['redacted lesson']
    decision = workflows.store.get(proposal_id)
    assert decision['status'] == 'approved'
    receipt = plans.load(workflows.receipts, decision['receipt'])['job_receipt']
    assert workflows.receipts.show(receipt, actor=workflow['subject'])['status'] == ('unknown' if withdraw else 'applied')
    assert receipt.encode() not in raw and b'redacted lesson' not in raw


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



def test_signed_http_reconciles_exact_unknown_publication_without_retain(workflow, monkeypatch):
    from anvil_serving.memory import plans
    from tests.router.test_connect_keys import assertion, running, send_http

    workflows = workflow['workflows']
    proposal_id = submit_publication(workflow)
    writer = publication_writer(workflow, lost=True)
    workflows.publication_writer = writer
    memory = workflows.memory
    memory.workflows = workflows
    portal = (ConnectKeys(workflow['keys'], ['memory.user']), workflow['permitted'])
    workflows.keys = None
    with running(portal, monkeypatch, memory=memory) as (address, secret, _check, _master):
        def call(request, *, owner=OWNER):
            body = json.dumps(request).encode()
            target = '/v1/connect/memory?body_sha256=' + sha256(body).hexdigest()
            return send_http(address, target, body,
                             {'X-Anvil-Connect-Identity': assertion(secret, owner=owner, target=target)})
        status, _, raw = call({'operation': 'review', 'proposal_id': proposal_id})
        assert status == 200
        digest = json.loads(raw)['proposal']['digest']
        status, _, raw = call({'operation': 'decide', 'proposal_id': proposal_id, 'decision': 'approve',
                               'expected_digest': digest, 'reviewed_text': 'redacted lesson'})
        assert status == 200 and json.loads(raw) == {'proposal': {'id': proposal_id, 'status': 'approved'}}
        assert b'redacted lesson' not in raw
        decision = workflows.store.get(proposal_id)
        receipt = plans.load(workflows.receipts, decision['receipt'])['job_receipt']
        for _ in range(2):
            status, _, raw = call({'operation': 'history'})
            assert status == 200 and json.loads(raw)['decisions'][0]['publication_status'] == 'unknown'
            assert workflows.receipts.show(receipt, actor=workflow['subject'])['status'] == 'unknown'
        request = {'operation': 'reconcile_publication', 'proposal_id': proposal_id}
        assert call(request, owner=OTHER)[0] != 200
        assert call(dict(request, receipt=receipt))[0] != 200
        workflows.publication_writer = None
        status, _, raw = call({'operation': 'history'})
        assert status == 200 and json.loads(raw)['decisions'][0]['publication_status'] == 'held_for_writer'
        assert receipt.encode() not in raw and call(request)[0] != 200
        workflows.publication_writer = writer
        writer.reader_present = False
        assert call(request)[0] != 200
        assert workflows.receipts.show(receipt, actor=workflow['subject'])['status'] == 'unknown'
        writer.reader_present = True
        for _ in range(2):
            status, headers, raw = call(request)
            assert status == 200 and headers['Cache-Control'] == 'no-store'
            assert json.loads(raw) == {'publication': {'id': proposal_id, 'status': 'applied'}}
            assert receipt.encode() not in raw and b'redacted lesson' not in raw
        status, _, raw = call({'operation': 'history'})
        assert status == 200 and json.loads(raw)['decisions'][0]['publication_status'] == 'applied'
    assert writer.writes == ['redacted lesson']



def test_recovery_hold_history_withheld_when_writer_reader_is_withdrawn(workflow):
    writer = publication_writer(workflow)
    writer.recovered_retain = False
    workflow['workflows'].publication_writer = writer
    proposal_id = submit_publication(workflow)
    assert decide_publication(workflow, proposal_id)['proposal']['status'] == 'approved'
    history = workflow['service'].dispatch(workflow['assertion'], {'operation': 'history'})
    assert history['decisions'][0]['publication_status'] == 'held_for_recovery'
    writer.reader_present = False
    history = workflow['service'].dispatch(workflow['assertion'], {'operation': 'history'})
    assert history['decisions'][0]['id'] == proposal_id
    assert 'publication_status' not in history['decisions'][0]
    assert writer.writes == []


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



@contextmanager
def signed_publication_calls(workflow, monkeypatch):
    from tests.router.test_connect_keys import assertion, running, send_http

    workflows = workflow['workflows']
    memory = workflows.memory
    memory.workflows = workflows
    portal = (ConnectKeys(workflow['keys'], ['memory.user']), workflow['permitted'])
    workflows.keys = None
    with running(portal, monkeypatch, memory=memory) as (address, secret, _check, _master):
        def call(request):
            body = json.dumps(request).encode()
            target = '/v1/connect/memory?body_sha256=' + sha256(body).hexdigest()
            signed = assertion(secret, owner=OWNER, target=target)
            return send_http(address, target, body, {'X-Anvil-Connect-Identity': signed})
        yield call


@pytest.mark.parametrize('change', ['expiry', 'generation'])
def test_signed_history_rechecks_writer_after_final_home_admission(workflow, monkeypatch, change):
    from anvil_serving.memory.review import ReviewService

    workflows = workflow['workflows']
    writer = publication_writer(workflow)
    workflows.publication_writer = writer
    base_time = writer.now()
    clock = [base_time]
    writer.now = lambda: clock[0]
    deadline = base_time + timedelta(seconds=20)
    writer.deadline = lambda *_: deadline
    proposal_id = submit_publication(workflow)
    decide_publication(workflow, proposal_id)
    original_check = ReviewService._check
    changed = []

    def check(service, assertion, context, record=None):
        result = original_check(service, assertion, context, record)
        if record is None:
            changed.append(True)
            if change == 'expiry':
                clock[0] = deadline
            else:
                writer.epoch = 'later-generation'
        return result

    monkeypatch.setattr(ReviewService, '_check', check)
    with signed_publication_calls(workflow, monkeypatch) as call:
        status, _, raw = call({'operation': 'history'})
    assert status == 200 and changed == [True]
    item, = json.loads(raw)['decisions']
    assert item['id'] == proposal_id and item['status'] == 'approved'
    assert 'publication_status' not in item
    assert writer.writes == ['redacted lesson']


def test_signed_history_rechecks_earlier_writer_deadline_after_later_row(workflow, monkeypatch):
    workflows = workflow['workflows']
    writer = publication_writer(workflow)
    workflows.publication_writer = writer
    first_id, later_id = sorted(submit_publication(workflow) for _ in range(2))
    for proposal_id in (first_id, later_id):
        decide_publication(workflow, proposal_id)
    base_time = writer.now()
    clock = [base_time]
    writer.now = lambda: clock[0]
    earliest = base_time + timedelta(seconds=20)
    deadlines = {first_id: earliest, later_id: base_time + timedelta(seconds=40)}
    writer.deadline = lambda _session, approved: deadlines[approved['id']]
    readback = writer.readback
    read_order = []

    def expire_earlier_row(*args):
        result = readback(*args)
        read_order.append(result['proposal_id'])
        if result['proposal_id'] == later_id:
            clock[0] = earliest
        return result

    writer.readback = expire_earlier_row
    with signed_publication_calls(workflow, monkeypatch) as call:
        status, _, raw = call({'operation': 'history'})
    assert status == 200 and read_order == [first_id, later_id]
    first, later = json.loads(raw)['decisions']
    assert first['id'] == first_id and 'publication_status' not in first
    assert later['id'] == later_id and later['publication_status'] == 'applied'
    assert len(writer.writes) == 2


def test_signed_settlement_withholds_result_if_writer_expires_after_readback(workflow, monkeypatch):
    from anvil_serving.memory import plans, refresh_review
    from anvil_serving.memory.review import ReviewService

    workflows = workflow['workflows']
    writer = publication_writer(workflow, lost=True)
    workflows.publication_writer = writer
    base_time = writer.now()
    clock = [base_time]
    writer.now = lambda: clock[0]
    deadline = base_time + timedelta(seconds=20)
    writer.deadline = lambda *_: deadline
    proposal_id = submit_publication(workflow)
    decide_publication(workflow, proposal_id)
    proposal = workflows.store.get(proposal_id)
    receipt = plans.load(workflows.receipts, proposal['receipt'])['job_receipt']
    assert workflows.receipts.show(receipt, actor=workflow['subject'])['status'] == 'unknown'
    original_reconcile = refresh_review.reconcile
    original_check = ReviewService._check
    completed = []
    later_checks = []

    def reconcile(*args, **kwargs):
        result = original_reconcile(*args, **kwargs)
        completed.append(True)
        return result

    def check(service, assertion, context, record=None):
        result = original_check(service, assertion, context, record)
        if completed:
            later_checks.append(True)
            if len(later_checks) == 2:
                clock[0] = deadline
        return result

    monkeypatch.setattr(refresh_review, 'reconcile', reconcile)
    monkeypatch.setattr(ReviewService, '_check', check)
    with signed_publication_calls(workflow, monkeypatch) as call:
        status, headers, raw = call({'operation': 'reconcile_publication', 'proposal_id': proposal_id})
    assert completed == [True] and later_checks == [True, True]
    assert status == 503 and headers['Cache-Control'] == 'no-store'
    assert b'applied' not in raw and receipt.encode() not in raw and b'redacted lesson' not in raw
    assert workflows.receipts.show(receipt, actor=workflow['subject'])['status'] == 'applied'
    assert writer.writes == ['redacted lesson']


def bot_workflow(fixture):
    from anvil_serving.memory.policy import BotBinding
    from anvil_serving.router.config import BotWorkflowBinding
    from anvil_serving.router.tailscale import Requirement

    workflows, reader, keys = fixture['workflows'], fixture['reader'], fixture['keys']
    now = workflows.memory._clock()
    from anvil_serving.router.keys import _token_digest
    bot_secret = 'ask_ts1_' + secrets.token_urlsafe(32)
    fixture['bot_secret'] = bot_secret
    metadata, _ = keys.create('bot', ['memory.bot'], ['/v1/memory', '/v1/memory/mcp'],
                              tailscale_verifier=_token_digest(bot_secret, tailscale_bound=True))
    key_id = metadata['key_id']
    keys._bot_key_ids = frozenset({key_id})
    requirement = Requirement('bot@example.test', 'example.test/cap/bot', 'bot')
    enrollment = BotBinding('bot:one', key_id, requirement.login, '100.64.0.10', requirement.capability, 'bot-home')
    relation = BotWorkflowBinding('bot:one', 'bot-home', fixture['subject'], BANK)
    bot_grant = Grant('bot-home-grant', 'bot:one', 'bot', 'bot-home', now,
                      frozenset({'detail', 'source', 'publish', 'retain'}), permanent=True)
    reviewer_grant = Grant('human-bot-review', fixture['subject'], 'human', 'bot-home', now,
                           frozenset({'source', 'publish', 'retain'}), permanent=True)
    reader.policy = replace(reader.policy, banks=(*reader.policy.banks, Bank('bot-home', 'bot:one', 'bot')),
                            grants=(*reader.policy.grants, bot_grant, reviewer_grant), bot_bindings=(enrollment,))
    old = workflows.memory
    route = MemoryRoute('memory.bot', key_id, 'hindsight', 'bot-home', 'http://127.0.0.1:8888', 'NATIVE_TOKEN')
    human_route = MemoryRoute('memory.user', 'connect', 'hindsight', BANK, 'http://127.0.0.1:8888',
                              'NATIVE_TOKEN', access_file='fixture')
    document = {**fixture['doc'], 'bank_id': 'bot-home'}
    def transport(url, **kwargs):
        if url.endswith('/documents/source') and '/banks/bot-home/' in url:
            fixture['calls'].append((url, kwargs))
            return json.dumps(document).encode()
        return old._transport(url, **kwargs)
    workflows.memory = MemoryRouter([human_route, route], env={'NATIVE_TOKEN': 'fixture'}, transport=transport,
                                    policy_reader=reader, clock=old._clock)
    workflows.memory.workflows = workflows
    workflows.bot_bindings = (relation,)
    bot = replace(keys._workflow_candidate(key_id), verified_tailscale=requirement, verified_device_id='100.64.0.10')
    return bot, document, relation


@pytest.mark.parametrize('state', ['absent', 'stale'])
def test_workflow_bot_binding_requires_current_caller_snapshot(workflow, state):
    from anvil_serving.router.identity import Actor

    bot, _document, relation = bot_workflow(workflow)
    context = {'enrollment': asdict(workflow['reader'].policy.bot_bindings[0]), 'workflow': asdict(relation)}
    keys = workflow['keys']
    binding = keys.workflow_bot_binding(bot, context)
    assert keys.workflow_bot_author(binding, context).caller_snapshot == bot.caller_snapshot
    snapshot = None if state == 'absent' else replace(
        bot.caller_snapshot, actor=Actor('service', 'prior-binding', 1), attribution_state='owned_service')
    with pytest.raises(KeyStoreError, match='workflow credential unavailable'):
        keys.workflow_bot_binding(replace(bot, caller_snapshot=snapshot), context)


def test_bot_mcp_to_human_review_and_protected_publication(workflow):
    from anvil_serving.router.memory_mcp import MemoryMCP

    bot, _document, _relation = bot_workflow(workflow)
    workflows = workflow['workflows']
    mcp = MemoryMCP(workflows.memory, bot, ('memory.bot',))
    assert {'memory_explain', 'memory_propose'} <= {item['name'] for item in mcp._list_tools()}
    explanation = mcp._call_workflow('memory_explain', {'memory_id': MEMORY})
    assert explanation['ok'] and explanation['source']['passage']
    source = explanation['source']
    proposal = mcp._call_workflow('memory_propose', {'action': 'publish', 'source_id': source['document_id'],
        'source_revision': source['current_revision'], 'source_digest': source['digest'], 'proposed_text': 'draft'})
    assert proposal['ok'] and set(proposal) == {'ok', 'id', 'status'}
    writer = publication_writer(workflow)
    workflows.publication_writer = writer
    assert writer.data == {}
    detail = workflows.dispatch(workflow['assertion'], {'operation': 'review', 'proposal_id': proposal['id']})['proposal']
    outcome = workflows.dispatch(workflow['assertion'], {'operation': 'decide', 'proposal_id': proposal['id'],
        'decision': 'approve', 'expected_digest': detail['digest'], 'reviewed_text': 'redacted lesson'})
    assert outcome['proposal']['status'] == 'approved'
    assert writer.writes == ['redacted lesson'] and writer.reads
    from anvil_serving.memory.policy import Principal as MemoryPrincipal
    assert writer.can_read(MemoryPrincipal(workflow['subject'], 'human', True), BANK)
    assert not writer.can_read(MemoryPrincipal('human:other', 'human', True), BANK)
    visible = writer.readback(workflow['assertion'], BANK, next(iter(writer.data)), writer.epoch,
                              writer.deadline(workflow['assertion'], {}))
    assert visible['text'] == 'redacted lesson' and 'draft' not in str(visible)


def test_bot_review_deadline_includes_temporary_bot_source_grant(workflow):
    from anvil_serving.router.memory_workflows import _Authority

    bot, _document, _relation = bot_workflow(workflow)
    reader = workflow['reader']
    grants = list(reader.policy.grants)
    deadline = workflow['workflows'].memory._clock() + timedelta(seconds=20)
    bot_grant = next(index for index, grant in enumerate(grants) if grant.subject == 'bot:one')
    grants[bot_grant] = replace(grants[bot_grant], permanent=False, expires_at=deadline)
    grants.append(replace(grants[bot_grant], grant_id='unrelated-bot', subject='bot:other',
                          expires_at=deadline - timedelta(seconds=5)))
    reader.policy = replace(reader.policy, grants=tuple(grants))
    authority = _Authority(workflow['workflows'], workflow['assertion'])
    assert authority.review_bindings(workflow['assertion'], BANK)
    assert authority.review_deadline(workflow['assertion'], BANK) == deadline


def test_bot_grant_expiring_before_final_list_check_withholds_proposal(workflow, monkeypatch):
    from anvil_serving.memory.review import ReviewService
    from anvil_serving.router.memory_mcp import MemoryMCP

    bot, _document, _relation = bot_workflow(workflow)
    workflows = workflow['workflows']
    adapter = MemoryMCP(workflows.memory, bot, ('memory.bot',))
    source = adapter._call_workflow('memory_explain', {'memory_id': MEMORY})['source']
    proposal = adapter._call_workflow('memory_propose', {'action':'publish', 'source_id':source['document_id'],
        'source_revision':source['current_revision'], 'source_digest':source['digest'], 'proposed_text':'draft'})
    assert proposal['ok']
    grants = list(workflow['reader'].policy.grants)
    deadline = workflows.memory._clock() + timedelta(seconds=20)
    index = next(i for i, grant in enumerate(grants) if grant.subject == 'bot:one')
    grants[index] = replace(grants[index], permanent=False, expires_at=deadline)
    workflow['reader'].policy = replace(workflow['reader'].policy, grants=tuple(grants))
    check = ReviewService._check
    expired = []

    def expire_before_final_context(service, assertion, context, record=None):
        if record is None:
            expired.append(True)
            workflows.memory._clock = lambda: deadline
        return check(service, assertion, context, record)

    monkeypatch.setattr(ReviewService, '_check', expire_before_final_context)
    with pytest.raises(ReviewError):
        workflows.dispatch(workflow['assertion'], {'operation':'list'})
    assert expired == [True]


@pytest.mark.parametrize('surface', ['status', 'history'])
def test_no_writer_status_withheld_if_grant_expires_in_final_principal_check(workflow, monkeypatch, surface):
    workflows = workflow['workflows']
    proposal_id = submit_publication(workflow)
    decide_publication(workflow, proposal_id)
    grant = workflow['reader'].policy.grants[0]
    deadline = workflows.memory._clock() + timedelta(seconds=20)
    workflow['reader'].policy = replace(workflow['reader'].policy, grants=(
        replace(grant, permanent=False, expires_at=deadline),))
    sample = workflows._sample_publication_writer
    principal_check = workflows.principal_check
    called = []

    def final_sample(authority):
        def expire(*args):
            called.append(True)
            workflows.memory._clock = lambda: deadline
            return principal_check(*args)
        with monkeypatch.context() as patch:
            patch.setattr(workflows, 'principal_check', expire)
            return sample(authority)

    monkeypatch.setattr(workflows, '_sample_publication_writer', final_sample)
    if surface == 'status':
        with pytest.raises(ReviewError):
            workflows.publication_status(workflow['assertion'], proposal_id)
    else:
        with pytest.raises(ReviewError):
            workflows.dispatch(workflow['assertion'], {'operation': 'history'})
    assert called == [True]


def test_signed_no_writer_history_hides_decision_when_reviewer_grant_expires(workflow, monkeypatch):
    workflows = workflow['workflows']
    proposal_id = submit_publication(workflow)
    decide_publication(workflow, proposal_id)
    grant = workflow['reader'].policy.grants[0]
    deadline = workflows.memory._clock() + timedelta(seconds=20)
    workflow['reader'].policy = replace(workflow['reader'].policy, grants=(
        replace(grant, permanent=False, expires_at=deadline),))
    sample = workflows._sample_publication_writer
    called = []

    def final_sample(authority):
        principal_check = workflows.principal_check
        def expire(*args):
            called.append(True)
            workflows.memory._clock = lambda: deadline
            return principal_check(*args)
        with monkeypatch.context() as patch:
            patch.setattr(workflows, 'principal_check', expire)
            return sample(authority)

    monkeypatch.setattr(workflows, '_sample_publication_writer', final_sample)
    with signed_publication_calls(workflow, monkeypatch) as call:
        status, _, raw = call({'operation': 'history'})
    assert called == [True] and status == 503
    assert proposal_id.encode() not in raw and b'held_for_writer' not in raw


def test_bot_correction_requires_explicit_human_review(workflow):
    from anvil_serving.router.memory_mcp import MemoryMCP

    bot, _document, _relation = bot_workflow(workflow)
    mcp = MemoryMCP(workflow['workflows'].memory, bot, ('memory.bot',))
    source = mcp._call_workflow('memory_explain', {'memory_id': MEMORY})['source']
    args = {'action': 'correction', 'source_id': source['document_id'],
            'source_revision': source['current_revision'], 'source_digest': source['digest'], 'proposed_text': 'fix'}
    proposal = mcp._call_workflow('memory_propose', args)
    assert proposal['ok']
    assert workflow['service'].dispatch(workflow['assertion'], {'operation': 'list'})['proposals'][0]['id'] == proposal['id']
    with pytest.raises(ReviewError):
        workflow['service'].dispatch(bot, {'operation': 'review', 'proposal_id': proposal['id']})
    detail = workflow['service'].dispatch(workflow['assertion'], {'operation': 'review', 'proposal_id': proposal['id']})['proposal']
    result = workflow['service'].dispatch(workflow['assertion'], {'operation': 'decide', 'proposal_id': proposal['id'],
        'decision': 'reject', 'expected_digest': detail['digest'], 'reviewed_text': 'reject correction'})
    assert result['proposal']['status'] == 'rejected'
    assert all(call[1]['method'] == 'GET' for call in workflow['calls'])


@pytest.mark.parametrize('change', ['binding', 'source_grant', 'wrong_node', 'missing_login', 'target_grant'])
def test_bot_workflow_is_never_available_without_exact_opt_in_and_grants(workflow, change):
    from anvil_serving.router.memory_mcp import MemoryMCP
    from anvil_serving.router.tailscale import Requirement

    bot, _document, _relation = bot_workflow(workflow)
    if change == 'binding': workflow['workflows'].bot_bindings = ()
    elif change == 'source_grant':
        grants = list(workflow['reader'].policy.grants)
        grants[-1] = replace(grants[-1], revoked=True)
        workflow['reader'].policy = replace(workflow['reader'].policy, grants=tuple(grants))
    elif change == 'target_grant':
        grants = list(workflow['reader'].policy.grants)
        grants[0] = replace(grants[0], revoked=True)
        workflow['reader'].policy = replace(workflow['reader'].policy, grants=tuple(grants))
    elif change == 'wrong_node': bot = replace(bot, verified_device_id='100.64.0.11')
    else: bot = replace(bot, verified_tailscale=Requirement(None, 'example.test/cap/bot', 'bot'))
    mcp = MemoryMCP(workflow['workflows'].memory, bot, ('memory.bot',))
    assert not {'memory_explain', 'memory_propose'} & {item['name'] for item in mcp._list_tools()}
    assert not mcp._call_workflow('memory_explain', {'memory_id': MEMORY})['ok']


def test_bot_revocation_or_relation_change_hides_pending_lesson(workflow):
    from anvil_serving.router.memory_mcp import MemoryMCP

    bot, _document, relation = bot_workflow(workflow)
    mcp = MemoryMCP(workflow['workflows'].memory, bot, ('memory.bot',))
    source = mcp._call_workflow('memory_explain', {'memory_id': MEMORY})['source']
    proposal = mcp._call_workflow('memory_propose', {'action': 'publish', 'source_id': source['document_id'],
        'source_revision': source['current_revision'], 'source_digest': source['digest'], 'proposed_text': 'draft'})
    assert proposal['ok']
    assert workflow['service'].dispatch(workflow['assertion'], {'operation': 'list'})['proposals']
    workflow['workflows'].bot_bindings = (replace(relation, reviewer_subject='human:' + 'f' * 64),)
    assert workflow['service'].dispatch(workflow['assertion'], {'operation': 'list'}) == {'proposals': []}
    with pytest.raises(ReviewError):
        workflow['service'].dispatch(workflow['assertion'], {'operation': 'review', 'proposal_id': proposal['id']})


def test_bot_lesson_is_hidden_from_other_humans_and_revocation_holds_publication(workflow):
    from anvil_serving.router.memory_mcp import MemoryMCP

    bot, document, _relation = bot_workflow(workflow)
    mcp = MemoryMCP(workflow['workflows'].memory, bot, ('memory.bot',))
    source = mcp._call_workflow('memory_explain', {'memory_id': MEMORY})['source']
    proposal = mcp._call_workflow('memory_propose', {'action': 'publish', 'source_id': source['document_id'],
        'source_revision': source['current_revision'], 'source_digest': source['digest'], 'proposed_text': 'draft'})
    assert proposal['ok']
    wrong = ConnectAssertion(ConnectBinding(OTHER, '1' * 32, 1, 1, FENCE, 'member'), int(time.time()) + 3600, 'member')
    admin = ConnectAssertion(ConnectBinding(OWNER, '1' * 32, 1, 1, FENCE, 'admin'), int(time.time()) + 3600, 'admin')
    for assertion in (wrong, admin):
        with pytest.raises(ReviewError):
            workflow['service'].dispatch(assertion, {'operation': 'review', 'proposal_id': proposal['id']})
    document['original_text'] += ' changed'
    with pytest.raises(ReviewError):
        workflow['service'].dispatch(workflow['assertion'], {'operation': 'review', 'proposal_id': proposal['id']})
    assert workflow['workflows'].store.get(proposal['id'])['status'] == 'pending'


def test_bot_approval_cannot_publish_after_review_grant_revocation(workflow):
    from anvil_serving.router.memory_mcp import MemoryMCP

    bot, _document, _relation = bot_workflow(workflow)
    mcp = MemoryMCP(workflow['workflows'].memory, bot, ('memory.bot',))
    source = mcp._call_workflow('memory_explain', {'memory_id': MEMORY})['source']
    proposal = mcp._call_workflow('memory_propose', {'action': 'publish', 'source_id': source['document_id'],
        'source_revision': source['current_revision'], 'source_digest': source['digest'], 'proposed_text': 'draft'})
    detail = workflow['service'].dispatch(workflow['assertion'], {'operation': 'review', 'proposal_id': proposal['id']})['proposal']
    def withdraw():
        grants = list(workflow['reader'].policy.grants)
        grants[-1] = replace(grants[-1], revoked=True)
        workflow['reader'].policy = replace(workflow['reader'].policy, grants=tuple(grants))
    writer = publication_writer(workflow, withdraw=withdraw)
    workflow['workflows'].publication_writer = writer
    try:
        workflow['service'].dispatch(workflow['assertion'], {'operation': 'decide', 'proposal_id': proposal['id'],
            'decision': 'approve', 'expected_digest': detail['digest'], 'reviewed_text': 'redacted'})
    except ReviewError:
        pass  # The decision may have committed; publication remains held.
    assert writer.writes == [] and writer.data == {}


@pytest.mark.skipif(__import__('sys').platform != 'linux', reason='Tailscale Unix ingress requires Linux')
def test_bot_mcp_to_signed_connect_review_and_reader(workflow, monkeypatch):
    import socket
    import tempfile
    import threading
    from pathlib import Path
    from anvil_serving.router import connect_keys, tailscale
    from anvil_serving.router.config import ServerConfig
    from anvil_serving.router.front_door import MEMORY_MCP_PATH, make_server
    from anvil_serving.router.tailscale import ServePolicy
    from tests.router.helpers import StaticBackend
    from tests.router.test_connect_keys import assertion, send_http
    from tests.router.test_tailscale_keys import send

    bot, _document, _relation = bot_workflow(workflow)
    workflows = workflow['workflows']
    writer = publication_writer(workflow)
    workflows.publication_writer = writer
    workflows.keys = None
    signer, checker, master = (secrets.token_urlsafe(32) for _ in range(3))
    monkeypatch.setenv('TEST_BOT_REVIEW_SIGNER', signer)
    monkeypatch.setenv('TEST_BOT_REVIEW_CHECK', checker)
    monkeypatch.setattr(connect_keys, 'principal_checker', lambda *_: workflow['keys'].owner_check)
    monkeypatch.setattr(tailscale, '_root_peer', lambda connection: connection.family == socket.AF_UNIX)
    snapshots, admissions = [], []
    bind = KeyStore.workflow_bot_binding
    admit = KeyStore.admit

    def observe_binding(store, principal, context):
        snapshots.append(principal.caller_snapshot)
        return bind(store, principal, context)

    def observe_admission(store, key, *args, **kwargs):
        if key == bot.key_id or getattr(key, 'key_id', None) == bot.key_id:
            admissions.append(key)
        return admit(store, key, *args, **kwargs)

    monkeypatch.setattr(KeyStore, 'workflow_bot_binding', observe_binding)
    monkeypatch.setattr(KeyStore, 'admit', observe_admission)
    with tempfile.TemporaryDirectory(dir='/tmp') as directory:
        ingress = Path(directory) / 'serve.sock'
        policy = ServePolicy(str(ingress), {bot.key_id: bot.verified_tailscale})
        server_config = ServerConfig(api_keys_path=str(workflow['keys'].path),
            connect_keys_env='TEST_BOT_REVIEW_SIGNER', connect_check_env='TEST_BOT_REVIEW_CHECK',
            connect_home_url='https://home.example.test', tailscale=policy)
        server = make_server('127.0.0.1', 0, StaticBackend(['ok']), auth_token=master,
            model_routes=['llm.primary'], server_config=server_config, memory=workflows.memory,
            usage_store=None, webui_bindings=())
        server.daemon_threads = False
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        try:
            headers = {'Tailscale-User-Login': 'bot@example.test',
                'Tailscale-App-Capabilities': json.dumps({'example.test/cap/bot': [{}]}),
                'X-Forwarded-For': '100.64.0.10'}
            probe = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list', 'params': {}}
            wrong_node = {**headers, 'X-Forwarded-For': '100.64.0.11'}
            no_login = {key: value for key, value in headers.items() if key != 'Tailscale-User-Login'}
            status, raw = send(ingress, workflow['bot_secret'], MEMORY_MCP_PATH, probe, headers=wrong_node)
            assert status in (200, 403)
            if status == 200:
                assert not {'memory_explain', 'memory_propose'} & {
                    item['name'] for item in json.loads(raw)['result']['tools']}
            assert send(ingress, workflow['bot_secret'], MEMORY_MCP_PATH, probe, headers=no_login)[0] == 403
            def bot_call(name, arguments):
                request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                           'params': {'name': name, 'arguments': arguments}}
                status, raw = send(ingress, workflow['bot_secret'], MEMORY_MCP_PATH, request, headers=headers)
                assert status == 200
                return json.loads(json.loads(raw)['result']['content'][0]['text'])
            source = bot_call('memory_explain', {'memory_id': MEMORY})['source']
            proposal = bot_call('memory_propose', {'action': 'publish', 'source_id': source['document_id'],
                'source_revision': source['current_revision'], 'source_digest': source['digest'], 'proposed_text': 'draft'})
            assert proposal['ok'] and writer.data == {}
            assert snapshots and all(snapshot == bot.caller_snapshot for snapshot in snapshots)
            assert admissions and all(key == bot.key_id for key in admissions)
            def review_call(request, *, owner=OWNER, role='member'):
                body = json.dumps(request).encode()
                target = '/v1/connect/memory?body_sha256=' + sha256(body).hexdigest()
                return send_http(server.server_address, target, body, {'X-Anvil-Connect-Identity':
                    assertion(signer, owner=owner, role=role, target=target)})
            assert review_call({'operation': 'review', 'proposal_id': proposal['id']}, owner=OTHER)[0] != 200
            assert review_call({'operation': 'review', 'proposal_id': proposal['id']}, role='admin')[0] != 200
            status, _, raw = review_call({'operation': 'review', 'proposal_id': proposal['id']})
            assert status == 200
            digest = json.loads(raw)['proposal']['digest']
            status, _, raw = review_call({'operation': 'decide', 'proposal_id': proposal['id'], 'decision': 'approve',
                                           'expected_digest': digest, 'reviewed_text': 'reviewed lesson'})
            assert status == 200 and json.loads(raw)['proposal']['status'] == 'approved'
            assert writer.writes == ['reviewed lesson'] and writer.reads
            assert next(iter(writer.data.values()))['text'] == 'reviewed lesson'
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)


def test_bot_key_revocation_hides_unreviewed_proposal(workflow):
    from anvil_serving.router.memory_mcp import MemoryMCP

    bot, _document, _relation = bot_workflow(workflow)
    mcp = MemoryMCP(workflow['workflows'].memory, bot, ('memory.bot',))
    source = mcp._call_workflow('memory_explain', {'memory_id': MEMORY})['source']
    proposal = mcp._call_workflow('memory_propose', {'action': 'publish', 'source_id': source['document_id'],
        'source_revision': source['current_revision'], 'source_digest': source['digest'], 'proposed_text': 'draft'})
    assert proposal['ok']
    workflow['keys'].revoke(bot.key_id)
    assert workflow['service'].dispatch(workflow['assertion'], {'operation': 'list'}) == {'proposals': []}
    with pytest.raises(ReviewError):
        workflow['service'].dispatch(workflow['assertion'], {'operation': 'review', 'proposal_id': proposal['id']})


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


@pytest.mark.parametrize('change', ['expiry', 'revocation', 'reviewer_suspension'])
def test_signed_history_fails_if_author_changes_during_final_writer_sample(workflow, monkeypatch, change):
    from anvil_serving.memory.review import ReviewService

    workflows = workflow['workflows']
    writer = publication_writer(workflow)
    workflows.publication_writer = writer
    proposal_id = submit_publication(workflow)
    decide_publication(workflow, proposal_id)
    expiry = workflow['principal'].caller_snapshot.grant.expires_at
    workflow['assertion'] = replace(workflow['assertion'], session_exp=int(expiry) + 3600)
    original_check = ReviewService._check
    original_generation = writer.generation
    armed = []
    changed = []

    def check(service, assertion, context, record=None):
        result = original_check(service, assertion, context, record)
        if record is None:
            armed.append(True)
        return result

    def generation():
        result = original_generation()
        if armed and not changed:
            changed.append(True)
            if change == 'expiry':
                workflows.memory._clock = lambda: datetime.fromtimestamp(expiry, timezone.utc)
            elif change == 'revocation':
                workflow['keys'].revoke(workflow['key']['key_id'])
            else:
                workflow['permitted'].clear()
        return result

    monkeypatch.setattr(ReviewService, '_check', check)
    writer.generation = generation
    with signed_publication_calls(workflow, monkeypatch) as call:
        status, _, raw = call({'operation': 'history'})
    assert changed == [True] and status == 503
    assert proposal_id.encode() not in raw and b'applied' not in raw


def test_reviewer_suspension_during_final_source_read_prevents_retain(workflow, monkeypatch):
    from anvil_serving.memory.proposals import ProposalService

    workflows = workflow['workflows']
    writer = publication_writer(workflow)
    workflows.publication_writer = writer
    proposal_id = submit_publication(workflow)
    original_retain = writer.retain
    original_use = ProposalService.use
    inside_retain = []
    suspended = []

    def retain(*args, **kwargs):
        inside_retain.append(True)
        return original_retain(*args, **kwargs)

    def use(service, *args, **kwargs):
        result = original_use(service, *args, **kwargs)
        if inside_retain and not suspended:
            suspended.append(True)
            workflow['permitted'].clear()
        return result

    writer.retain = retain
    monkeypatch.setattr(ProposalService, 'use', use)
    try:
        decide_publication(workflow, proposal_id)
    except ReviewError:
        pass
    assert suspended == [True]
    assert writer.writes == []


@pytest.mark.parametrize('expiry_kind', ['deadline', 'session'])
def test_signed_history_fences_expiry_during_final_local_read(workflow, monkeypatch, expiry_kind):
    from anvil_serving.memory.review import ReviewService
    from anvil_serving.router.memory_workflows import _Authority

    workflows = workflow['workflows']
    writer = publication_writer(workflow)
    workflows.publication_writer = writer
    base = writer.now()
    deadline = base + timedelta(seconds=20)
    writer.deadline = lambda *_: deadline
    proposal_id = submit_publication(workflow)
    decide_publication(workflow, proposal_id)
    original_check = ReviewService._check
    original_generation = _Authority.generation
    armed = []
    changed = []

    def check(service, assertion, context, record=None):
        result = original_check(service, assertion, context, record)
        if record is None:
            armed.append(True)
        return result

    def generation(authority):
        result = original_generation(authority)
        if armed and not changed:
            changed.append(True)
            if expiry_kind == 'session':
                monkeypatch.setattr(time, 'time', lambda: authority.session.session_exp)
            else:
                workflows.memory._clock = lambda: deadline
        return result

    monkeypatch.setattr(ReviewService, '_check', check)
    monkeypatch.setattr(_Authority, 'generation', generation)
    with signed_publication_calls(workflow, monkeypatch) as call:
        status, _, raw = call({'operation': 'history'})
    assert changed == [True]
    if expiry_kind == 'session':
        assert status == 503 and proposal_id.encode() not in raw
    else:
        assert status == 200
        assert 'publication_status' not in json.loads(raw)['decisions'][0]


def test_signed_settlement_fails_if_reviewer_suspended_during_final_writer_sample(workflow, monkeypatch):
    from anvil_serving.memory import refresh_review
    from anvil_serving.memory.review import ReviewService

    workflows = workflow['workflows']
    writer = publication_writer(workflow, lost=True)
    workflows.publication_writer = writer
    proposal_id = submit_publication(workflow)
    decide_publication(workflow, proposal_id)
    original_reconcile = refresh_review.reconcile
    original_check = ReviewService._check
    original_generation = writer.generation
    completed, armed, suspended = [], [], []

    def reconcile(*args, **kwargs):
        result = original_reconcile(*args, **kwargs)
        completed.append(True)
        return result

    def check(service, assertion, context, record=None):
        result = original_check(service, assertion, context, record)
        if completed:
            armed.append(True)
        return result

    def generation():
        result = original_generation()
        if armed and not suspended:
            suspended.append(True)
            workflow['permitted'].clear()
        return result

    monkeypatch.setattr(refresh_review, 'reconcile', reconcile)
    monkeypatch.setattr(ReviewService, '_check', check)
    writer.generation = generation
    with signed_publication_calls(workflow, monkeypatch) as call:
        status, _, raw = call({'operation': 'reconcile_publication', 'proposal_id': proposal_id})
    assert completed and suspended == [True] and status == 503
    assert b'applied' not in raw and proposal_id.encode() not in raw


def test_review_deadline_includes_bound_author_key_expiry(workflow):
    from anvil_serving.router.memory_workflows import _Authority

    principal = workflow["principal"]
    expiry = principal.caller_snapshot.grant.expires_at
    session = replace(workflow["assertion"], session_exp=expiry + 60)
    authority = _Authority(workflow["workflows"], session)
    authority.bindings["author"] = principal
    assert authority.review_deadline(session, BANK).timestamp() == expiry

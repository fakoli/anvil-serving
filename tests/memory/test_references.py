"""Synthetic reference capability, object authorization and proposal custody."""
from copy import deepcopy
from datetime import timedelta
import os

import pytest

from anvil_serving.memory.proposal_store import ProposalStore
from anvil_serving.memory.proposals import ProposalError, ProposalService
from anvil_serving.memory.receipts import ReceiptStore
from anvil_serving.memory.references import (
    ReferenceError, _DOCUMENT, _FILE, _SEARCH, original, propose_linked_note, search,
)
from tests.memory.test_proposals import Authority as ProposalAuthority, HUMAN, NOW


class Authority:
    def __init__(self):
        self.epoch = 'generation-1'
        self.clock = NOW
        self.until = NOW + timedelta(minutes=1)
        self.operations = {_SEARCH, _DOCUMENT, _FILE}
        self.recovery = {_SEARCH: True}
        self.owner = True
        self.denied = set()
        self.calls = []
        self.revision = 'revision-1'
        self.hits = [
            {'document_id': 'manual', 'revision': 'revision-1', 'passage': 'Manual says use A.',
             'location': {'page': 12, 'media': None}},
            {'document_id': 'private', 'revision': 'revision-1', 'passage': 'HIDDEN SENTINEL',
             'location': {'page': 13, 'media': None}},
        ]
        self.decision_value = {'id': 'decision-1', 'revision': 'd1', 'text': 'Fleet decided B.'}
        self.conflict = True

    def generation(self): return self.epoch
    def authenticate(self, session): return HUMAN if session == 'human' else None
    def is_owner(self, _actor): return self.owner
    def now(self): return self.clock
    def deadline(self, _session, _bank, _purpose): return self.until
    def deployment(self): return {'version': 'candidate-1', 'operations': set(self.operations), 'recovery': dict(self.recovery)}
    def allowed(self, _actor, operation, _bank, identity, _revision):
        return (operation, identity) not in self.denied and (operation, None) not in self.denied
    def interactive(self, session): return session == 'human'
    def is_assistant(self, _session): return False
    def search(self, _actor, _bank, _query, _limit, _generation, _deadline):
        self.calls.append('search')
        return deepcopy(self.hits)
    def document_revision(self, _actor, _bank, _identity, _generation, _deadline):
        self.calls.append('revision')
        return self.revision
    def decision(self, _actor, _bank, _identity, _generation, _deadline):
        self.calls.append('decision')
        return deepcopy(self.decision_value)
    def reviewed_conflict(self, _actor, _hit, _decision): return self.conflict
    def original(self, _actor, _bank, _identity, _revision, _maximum, _generation, _deadline):
        self.calls.append('original')
        return b'original synthetic manual'
    def linked_source(self, _actor, _bank):
        return {'document_id': 'document-1', 'revision': 'revision-1', 'digest': 'a' * 64,
                'label': 'Approved manual section'}


def test_supported_search_filters_hidden_passage_and_labels_reviewed_conflict():
    authority = Authority()
    authority.denied.add(('passage', 'private'))
    result = search('human', authority, 'source', 'query', decision_id='decision-1')
    assert result['status'] == 'available' and len(result['results']) == 1
    entry = result['results'][0]
    assert (entry['kind'], entry['revision'], entry['location']['page']) == ('manual', 'revision-1', 12)
    assert entry['comparison']['kind'] == 'fleet_decision' and entry['comparison']['relationship'] == 'conflicts'
    assert 'HIDDEN' not in str(result) and authority.calls.count('search') == 1


@pytest.mark.parametrize('mode', ['absent', 'unverified', 'no_recovery'])
def test_unsupported_is_explicit_hold_without_backend_calls(mode):
    authority = Authority()
    if mode == 'absent': authority.operations.clear()
    if mode == 'unverified': authority.operations.remove(_DOCUMENT)
    if mode == 'no_recovery': authority.recovery = {}
    result = search('human', authority, 'source', 'query')
    assert result['status'] == 'held' and result['missing'] and result['results'] == []
    assert authority.calls == []


def test_passage_access_does_not_grant_original_and_original_does_not_grant_passage():
    authority = Authority()
    authority.denied.add(('original', 'manual'))
    assert search('human', authority, 'source', 'query')['status'] == 'available'
    with pytest.raises(ReferenceError): original('human', authority, 'source', 'manual', 'revision-1')
    assert 'original' not in authority.calls
    authority.denied = {('passage', 'manual'), ('passage', 'private')}
    assert search('human', authority, 'source', 'query')['results'] == []
    assert original('human', authority, 'source', 'manual', 'revision-1')['content'] == b'original synthetic manual'


def test_decision_requires_separate_object_authorization():
    authority = Authority()
    authority.denied.add(('decision', 'decision-1'))
    with pytest.raises(ReferenceError): search('human', authority, 'source', 'query', decision_id='decision-1')
    assert 'decision' not in authority.calls


@pytest.mark.parametrize('change', ['generation', 'expiry', 'revision', 'permission'])
def test_late_changes_never_disclose_results(change):
    authority = Authority()
    original_search = authority.search
    def mutate(*args):
        result = original_search(*args)
        if change == 'generation': authority.epoch = 'generation-2'
        elif change == 'expiry': authority.clock = authority.until
        elif change == 'revision': authority.revision = 'revision-2'
        else: authority.denied.add(('search', None))
        return result
    authority.search = mutate
    with pytest.raises(ReferenceError): search('human', authority, 'source', 'query')


def test_linked_note_is_a_real_pending_proposal_not_a_backend_write(tmp_path):
    if os.name != 'posix': pytest.skip('protected receipt storage requires POSIX')
    receipts = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    store = ProposalStore(receipts, initialize=True)
    proposals = ProposalService(store, receipts, ProposalAuthority())
    authority = Authority()
    authority.operations.clear()
    result = propose_linked_note('human', authority, proposals, 'source', text='Review this linked note')
    record = store.get(result['proposal_id'])
    assert result['status'] == 'pending_review' and record['status'] == 'pending'
    assert record['source_id'] == 'document-1' and record['source_revision'] == 'revision-1'
    assert 'source/document-1@revision-1 — Approved manual section' in record['proposed_text']
    assert authority.calls == []
    with pytest.raises(ProposalError): proposals.review('human', result['proposal_id'])


def test_linked_note_requires_interactive_human_and_missing_capability(tmp_path):
    if os.name != 'posix': pytest.skip('protected receipt storage requires POSIX')
    receipts = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    store = ProposalStore(receipts, initialize=True)
    proposals = ProposalService(store, receipts, ProposalAuthority())
    authority = Authority()
    with pytest.raises(ReferenceError): propose_linked_note('human', authority, proposals, 'source', text='note')
    authority.operations.clear()
    with pytest.raises(ReferenceError): propose_linked_note('assistant', authority, proposals, 'source', text='note')
    assert store.pending() == [] and authority.calls == []


def test_linked_note_requires_independent_granted_human_approval(tmp_path):
    from dataclasses import replace
    from anvil_serving.memory.policy import Grant, Principal

    if os.name != 'posix': pytest.skip('protected receipt storage requires POSIX')
    receipts = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    store = ProposalStore(receipts, initialize=True)
    proposal_authority = ProposalAuthority()
    reviewer = Principal('human:bob', 'human', True)
    proposal_authority.policy = replace(proposal_authority.policy, grants=(*proposal_authority.policy.grants,
        Grant('reviewer', reviewer.subject, 'human', 'source', NOW,
              frozenset({'source', 'retain'}), permanent=True)))
    proposal_authority.authenticate = lambda session: reviewer if session == 'reviewer' else HUMAN
    proposal_authority.interactive = lambda session: session in {'human', 'reviewer'}
    proposal_authority.is_assistant = lambda _session: False
    proposal_authority.grant_reference = lambda actor, _bank, _op: 'reviewer' if actor == reviewer else None
    proposals = ProposalService(store, receipts, proposal_authority)
    authority = Authority()
    authority.operations.clear()
    proposal_id = propose_linked_note('human', authority, proposals, 'source', text='Reviewed link')['proposal_id']
    with pytest.raises(ProposalError): proposals.review('human', proposal_id)
    plan = proposals.preview('reviewer', proposal_id, decision='approved', reviewed_text='Redacted linked note', expires_at=110)
    assert proposals.decide('reviewer', proposal_id, decision='approved', reviewed_text='Redacted linked note',
                            receipt=plan['receipt'], expected_digest=plan['proposal_digest'])['status'] == 'approved'
    assert proposals.use('reviewer', proposal_id)['reviewed_text'] == 'Redacted linked note'
    assert authority.calls == []


def test_supported_but_unauthorized_is_not_reported_as_a_missing_capability(tmp_path):
    if os.name != 'posix': pytest.skip('protected receipt storage requires POSIX')
    receipts = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    store = ProposalStore(receipts, initialize=True)
    proposals = ProposalService(store, receipts, ProposalAuthority())
    authority = Authority()
    authority.owner = False
    with pytest.raises(ReferenceError): search('human', authority, 'source', 'query')
    with pytest.raises(ReferenceError): propose_linked_note('human', authority, proposals, 'source', text='note')
    assert authority.calls == [] and store.pending() == []


def test_permission_lost_during_revision_read_holds_original():
    authority = Authority()
    def revoke(*_args):
        authority.denied.add(('original', 'manual'))
        return 'revision-1'
    authority.document_revision = revoke
    with pytest.raises(ReferenceError): original('human', authority, 'source', 'manual', 'revision-1')
    assert 'original' not in authority.calls


def test_fallback_available_when_document_lookup_is_missing(tmp_path):
    if os.name != 'posix': pytest.skip('protected receipt storage requires POSIX')
    receipts = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    proposals = ProposalService(ProposalStore(receipts, initialize=True), receipts, ProposalAuthority())
    authority = Authority()
    authority.operations.remove(_DOCUMENT)
    assert search('human', authority, 'source', 'query')['missing'] == ['document_revision']
    fallback = propose_linked_note('human', authority, proposals, 'source', text='note')
    assert fallback['status'] == 'pending_review' and fallback['missing'] == ['document_revision']
    assert authority.calls == []


@pytest.mark.parametrize('change', ['source', 'source_permission', 'deployment', 'expiry', 'session'])
def test_linked_note_rechecks_every_authority_under_proposal_write_lock(tmp_path, monkeypatch, change):
    if os.name != 'posix': pytest.skip('protected receipt storage requires POSIX')
    receipts = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    store = ProposalStore(receipts, initialize=True)
    proposals = ProposalService(store, receipts, ProposalAuthority())
    authority = Authority()
    authority.operations.clear()
    begin = store._begin
    def change_after_lock(connection, *, write):
        identity = begin(connection, write=write)
        if write:
            if change == 'source':
                authority.linked_source = lambda *_: {'document_id': 'document-1', 'revision': 'revision-2',
                    'digest': 'a' * 64, 'label': 'Approved manual section'}
            elif change == 'source_permission': authority.denied.add(('linked_source', 'document-1'))
            elif change == 'deployment': authority.operations.update({_SEARCH, _DOCUMENT})
            elif change == 'expiry': authority.clock = authority.until
            else: authority.interactive = lambda _session: False
        return identity
    monkeypatch.setattr(store, '_begin', change_after_lock)
    with pytest.raises(ReferenceError):
        propose_linked_note('human', authority, proposals, 'source', text='note')
    assert store.pending() == [] and authority.calls == []


@pytest.mark.parametrize('result_mode', ['empty', 'hidden', 'visible', 'unsupported'])
def test_unreadable_decision_blocks_backend_even_when_no_passages(result_mode):
    authority = Authority()
    authority.denied.add(('decision', 'decision-1'))
    if result_mode == 'empty': authority.hits = []
    elif result_mode == 'hidden': authority.denied.update({('passage', 'manual'), ('passage', 'private')})
    elif result_mode == 'unsupported': authority.operations.clear()
    with pytest.raises(ReferenceError):
        search('human', authority, 'source', 'query', decision_id='decision-1')
    assert authority.calls == []


def test_decision_authority_is_rechecked_even_after_empty_search():
    authority = Authority()
    def search_and_revoke(*_args):
        authority.calls.append('search')
        authority.denied.add(('decision', 'decision-1'))
        return []
    authority.search = search_and_revoke
    with pytest.raises(ReferenceError):
        search('human', authority, 'source', 'query', decision_id='decision-1')
    assert authority.calls == ['search']


def test_search_does_not_read_decision_after_document_revision_guard_drifts():
    authority = Authority()
    read_revision = authority.document_revision

    def expire_before_decision(*args):
        revision = read_revision(*args)
        authority.clock = authority.until
        return revision

    authority.document_revision = expire_before_decision
    with pytest.raises(ReferenceError):
        search('human', authority, 'source', 'query', decision_id='decision-1')
    assert authority.calls == ['search', 'revision']


def test_search_does_not_recheck_decision_after_document_revision_guard_drifts():
    authority = Authority()
    read_revision = authority.document_revision
    reads = 0

    def expire_before_recheck_decision(*args):
        nonlocal reads
        reads += 1
        revision = read_revision(*args)
        if reads == 2:
            authority.clock = authority.until
        return revision

    authority.document_revision = expire_before_recheck_decision
    with pytest.raises(ReferenceError):
        search('human', authority, 'source', 'query', decision_id='decision-1')
    assert authority.calls == ['search', 'revision', 'decision', 'revision']


def test_original_uses_independent_purpose_and_shorter_deadline():
    authority = Authority()
    original_deadline = NOW + timedelta(seconds=5)
    authority.deadline = lambda _session, _bank, purpose: original_deadline if purpose == 'original' else authority.until
    authority.denied.add(('search', None))
    calls = []
    def read(_actor, _bank, _identity, _revision, _maximum, _generation, deadline):
        calls.append(deadline)
        return b'original'
    authority.original = read
    assert original('human', authority, 'source', 'manual', 'revision-1')['content'] == b'original'
    assert calls == [original_deadline]
    with pytest.raises(ReferenceError): search('human', authority, 'source', 'query')


def test_original_expiry_crossed_during_revision_read_prevents_file_request():
    authority = Authority()
    deadline = NOW + timedelta(seconds=5)
    authority.deadline = lambda _session, _bank, purpose: deadline if purpose == 'original' else authority.until
    def expire(*_args):
        authority.clock = deadline
        return 'revision-1'
    authority.document_revision = expire
    with pytest.raises(ReferenceError): original('human', authority, 'source', 'manual', 'revision-1')
    assert 'original' not in authority.calls


def test_original_unsupported_does_not_override_revocation():
    authority = Authority()
    authority.operations.discard(_FILE)
    count = []
    allowed = authority.allowed
    def revoke_on_second(_actor, operation, bank, identity, revision):
        if operation == 'original' and identity == 'manual':
            count.append(True)
            if len(count) == 2: return False
        return allowed(_actor, operation, bank, identity, revision)
    authority.allowed = revoke_on_second
    with pytest.raises(ReferenceError): original('human', authority, 'source', 'manual', 'revision-1')
    assert authority.calls == []


def test_original_identifies_missing_revision_capability():
    authority = Authority()
    authority.operations.remove(_DOCUMENT)
    assert original('human', authority, 'source', 'manual', 'revision-1')['missing'] == ['document_revision']
    assert 'original' not in authority.calls


@pytest.mark.parametrize('control', ['\x00', '\u202e'])
def test_passage_rejects_hidden_controls(control):
    authority = Authority()
    authority.hits[0]['passage'] += control
    with pytest.raises(ReferenceError):
        search('human', authority, 'source', 'manual')


@pytest.mark.parametrize('late', [False, True])
def test_linked_note_requires_human_session_in_both_authorities(tmp_path, late):
    if os.name != 'posix':
        pytest.skip('protected receipt storage requires POSIX')
    receipts = ReceiptStore(tmp_path, initialize=True, clock=lambda: 100)
    store = ProposalStore(receipts, initialize=True)
    proposal_authority = ProposalAuthority()
    proposals = ProposalService(store, receipts, proposal_authority)
    authority = Authority()
    authority.operations.clear()
    calls = []

    def assistant(_session):
        calls.append(True)
        return not late or len(calls) >= 3

    proposal_authority.is_assistant = assistant
    with pytest.raises(ReferenceError):
        propose_linked_note('human', authority, proposals, 'source', text='note')
    assert not store.pending()


def test_original_checks_expiry_before_object_lookup_and_after_file_read():
    for event in ('initial', 'after_file'):
        authority = Authority()
        allowed, read = authority.allowed, authority.original
        objects = []

        def allow(actor, operation, bank, identity, revision):
            if identity is not None:
                objects.append(identity)
            elif event == 'initial':
                authority.clock = authority.until
            return allowed(actor, operation, bank, identity, revision)

        def expire(*args):
            authority.clock = authority.until
            return read(*args)

        authority.allowed, authority.original = allow, expire
        with pytest.raises(ReferenceError):
            original('human', authority, 'source', 'manual', 'revision-1')
        if event == 'initial':
            assert not objects
        else:
            assert authority.calls.count('revision') == 1


@pytest.mark.parametrize('decision_id', [None, 'decision-1'])
def test_search_guard_rejects_drift_before_object_permission_checks(decision_id):
    authority = Authority()
    original_search = authority.search
    original_allowed = authority.allowed
    queried_objects = []

    def search_then_expire(*args):
        result = original_search(*args)
        authority.clock = authority.until
        return result

    def track_object_checks(actor, operation, bank, identity, revision):
        if authority.calls and operation in {'passage', 'decision'}:
            queried_objects.append((operation, identity))
        return original_allowed(actor, operation, bank, identity, revision)

    authority.search = search_then_expire
    authority.allowed = track_object_checks
    with pytest.raises(ReferenceError):
        search('human', authority, 'source', 'query', decision_id=decision_id)
    assert not queried_objects
    assert authority.calls == ['search']

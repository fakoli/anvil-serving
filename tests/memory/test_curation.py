"""Approved curation using real receipts and a synthetic versioned backend."""
from dataclasses import replace
from datetime import timedelta
import hashlib
import os

import pytest

from anvil_serving.memory.curation import CurationError, apply, prepare, reconcile
from anvil_serving.memory.proposal_store import ProposalStore, record_digest
from anvil_serving.memory.proposals import ProposalService
from anvil_serving.memory.receipts import ReceiptStore, Scope
from tests.memory.test_proposals import Authority, NOW

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='protected stores require POSIX')


class Backend(Authority):
    def __init__(self):
        super().__init__()
        self.policy = replace(self.policy, grants=(replace(self.policy.grants[0],
            operations=frozenset({'source', 'retain', 'invalidate', 'restore'})),))
        self.document = 'original fact'
        self.visible = True
        self.source_digest = hashlib.sha256(self.document.encode()).hexdigest()
        self.epoch = 'g1'
        self.allowed = True
        self.clock = NOW
        self.writes = []
        self.receipts_readback = {}
        self.lost_ack = False
        self.readback_live = True
        self.enabled = {('PATCH', '/v1/default/banks/{bank_id}/documents/{document_id}'),
                        ('PATCH', '/v1/default/banks/{bank_id}/memories/{memory_id}')}
        self.recovery = True
        self.impact_index = []

    def generation(self): return self.epoch
    def now(self): return self.clock
    def curation_deadline(self, _session, _record): return NOW + timedelta(minutes=5)
    def curation_allowed(self, _session, _record): return self.allowed
    def deployment(self):
        operations = sorted(self.enabled)
        return {'deployment_version':'1.2.1', 'deployment_operations':operations,
                'recovery_verified_operations':{item:self.recovery for item in operations}}
    def grant_reference(self, *_args): return None
    def apply_curation(self, _session, record, receipt, *, generation, deadline):
        assert generation == self.epoch and self.clock < deadline and self.allowed
        assert record['source_revision'] == self.source_revision
        before = self.source_revision
        action = record['action']
        if action == 'correction': self.document = record['reviewed_text']
        elif action == 'invalidate': self.visible = False
        elif action == 'restore': self.visible = True
        else: raise AssertionError('unexpected action')
        self.source_revision = 'revision-' + str(len(self.writes) + 2)
        self.source_digest = hashlib.sha256(self.document.encode()).hexdigest()
        self.writes.append((receipt, action))
        self.epoch = 'g' + str(len(self.writes) + 1)
        self.receipts_readback[receipt] = {'receipt':receipt, 'bank':record['source_bank'],
            'id':record['source_id'], 'previous_revision':before, 'revision':self.source_revision,
            'action':action, 'verified_text_sha256':hashlib.sha256(record['reviewed_text'].encode()).hexdigest(),
            'observations_current':True, 'query_verified':True}
        if self.lost_ack: raise TimeoutError('private')
    def curation_readback(self, _session, _record, receipt):
        return self.receipts_readback.get(receipt) if self.readback_live else None
    def impact_allowed(self, *_args): return self.allowed
    def impact_ids(self, *_args): return list(self.impact_index)
    def impact_visible(self, *_args): return self.allowed
    def impact_deadline(self, *_args): return NOW + timedelta(minutes=5)
    def query(self): return self.document if self.visible else None


@pytest.fixture
def setup(tmp_path):
    receipts = ReceiptStore(tmp_path, initialize=True, clock=lambda: NOW.timestamp())
    records = ProposalStore(receipts, initialize=True)
    authority = Backend()
    return ProposalService(records, receipts, authority), authority


def approved(service, authority, action, *, decision='approved', text='corrected fact'):
    proposal = service.submit('assistant', action=action, source_bank='source', source_id='document-1',
        source_revision=authority.source_revision, source_digest=authority.source_digest, source_grant_id=None,
        target_bank='source', audience=['owner'], proposed_text='proposed fact')['id']
    plan = service.preview('human', proposal, decision=decision, reviewed_text=text, expires_at=int(NOW.timestamp()) + 10)
    service.decide('human', proposal, decision=decision, reviewed_text=text, receipt=plan['receipt'],
                   expected_digest=plan['proposal_digest'])
    return proposal


def staged(service, proposal):
    return prepare(service, 'human', proposal, expires_at=int(NOW.timestamp()) + 10)['receipt']


def add_publication(service):
    """Make an independently protected applied copy for downstream reporting."""
    record = {'id':'copy-1', 'status':'pending', 'actor':'human:alice', 'target_key':'copy-target',
              'policy_revision':'1', 'source_revision':'revision-1', 'selection_digest':'c'*64,
              'source_bank':'source', 'source_id':'document-1', 'target_bank':'other', 'destination_id':'copy'}
    record['digest'] = record_digest(record)
    scope = Scope(record['actor'], 'publish', record['target_key'], record['policy_revision'],
                  record['source_revision'], record['selection_digest'])
    receipt = service.receipts.create(scope, expires_at=int(NOW.timestamp()) + 10)
    record['id'] = receipt
    record['digest'] = record_digest(record)
    service.store.create(receipt, record)
    service.receipts.begin(receipt, scope)
    final = dict(record, status='approved')
    final['digest'] = record_digest(final)
    service.store.replace(receipt, record['digest'], final)
    service.receipts.reconcile(receipt, scope, outcome='applied')
    return receipt


def test_approved_correction_changes_query_and_reports_downstream_impact(setup):
    service, authority = setup
    copy_receipt = add_publication(service)
    authority.impact_index = [copy_receipt]
    proposal = approved(service, authority, 'correction', text='corrected fact')
    receipt = staged(service, proposal)
    assert authority.query() == 'original fact'
    result = apply(service, 'human', proposal, receipt)
    assert result['status'] == 'verified' and result['action'] == 'correction' and result['receipt'] == receipt
    assert authority.query() == 'corrected fact'
    assert result['impact']['items'][0]['receipt'] == copy_receipt
    assert result['impact']['unmanaged_copies'] == 'unknown'
    assert len(authority.writes) == 1


def test_invalidation_and_restore_are_separate_approved_operations(setup):
    service, authority = setup
    invalid = approved(service, authority, 'invalidate')
    receipt = staged(service, invalid)
    assert apply(service, 'human', invalid, receipt)['status'] == 'verified'
    assert authority.query() is None
    restored = approved(service, authority, 'restore')
    receipt2 = staged(service, restored)
    assert apply(service, 'human', restored, receipt2)['status'] == 'verified'
    assert authority.query() == 'original fact'
    assert [action for _, action in authority.writes] == ['invalidate', 'restore']


def test_lost_ack_never_redispatches_and_requires_verified_readback(setup):
    service, authority = setup
    proposal = approved(service, authority, 'correction')
    receipt = staged(service, proposal)
    authority.lost_ack = True
    with pytest.raises(CurationError): apply(service, 'human', proposal, receipt)
    assert len(authority.writes) == 1
    authority.readback_live = False
    with pytest.raises(CurationError): reconcile(service, 'human', proposal, receipt)
    with pytest.raises(CurationError): apply(service, 'human', proposal, receipt)
    assert len(authority.writes) == 1
    authority.readback_live = True
    assert reconcile(service, 'human', proposal, receipt)['status'] == 'verified'
    assert len(authority.writes) == 1


def test_stale_denied_and_rejected_proposals_never_write(setup):
    service, authority = setup
    rejected = approved(service, authority, 'correction', decision='rejected')
    with pytest.raises(CurationError): staged(service, rejected)
    proposal = approved(service, authority, 'correction')
    receipt = staged(service, proposal)
    authority.source_revision = 'revision-changed'
    with pytest.raises(CurationError): apply(service, 'human', proposal, receipt)
    authority.source_revision = 'revision-1'
    authority.allowed = False
    with pytest.raises(CurationError): apply(service, 'human', proposal, receipt)
    assert authority.writes == []


@pytest.mark.parametrize('problem', ['denied', 'capability', 'recovery', 'generation', 'deadline', 'unverified'])
def test_hold_when_authority_recovery_or_readback_is_unavailable(setup, problem):
    service, authority = setup
    proposal = approved(service, authority, 'correction')
    receipt = staged(service, proposal)
    if problem == 'denied': authority.allowed = False
    elif problem == 'capability': authority.enabled.clear()
    elif problem == 'recovery': authority.recovery = False
    elif problem == 'generation': authority.epoch = 'g2'
    elif problem == 'deadline': authority.clock += timedelta(minutes=5)
    elif problem == 'unverified': authority.readback_live = False
    with pytest.raises(CurationError): apply(service, 'human', proposal, receipt)
    if problem in {'denied', 'capability', 'recovery', 'generation', 'deadline'}:
        assert authority.writes == []


@pytest.mark.parametrize('field,value', [
    ('receipt', 'different'), ('bank', 'other'), ('id', 'different'),
    ('previous_revision', 'stale'), ('revision', 'revision-1'),
    ('action', 'restore'), ('verified_text_sha256', '0'*64),
    ('observations_current', False), ('query_verified', False),
])
def test_incorrect_readback_remains_unresolved_without_retry(setup, field, value):
    service, authority = setup
    proposal = approved(service, authority, 'correction')
    receipt = staged(service, proposal)
    authority.lost_ack = True
    with pytest.raises(CurationError): apply(service, 'human', proposal, receipt)
    authority.receipts_readback[receipt][field] = value
    with pytest.raises(CurationError): reconcile(service, 'human', proposal, receipt)
    assert len(authority.writes) == 1


def test_revocation_after_dispatch_suppresses_readback_and_replay(setup):
    service, authority = setup
    proposal = approved(service, authority, 'correction')
    receipt = staged(service, proposal)
    authority.lost_ack = True
    with pytest.raises(CurationError): apply(service, 'human', proposal, receipt)
    authority.allowed = False
    with pytest.raises(CurationError): reconcile(service, 'human', proposal, receipt)
    with pytest.raises(CurationError): apply(service, 'human', proposal, receipt)
    assert len(authority.writes) == 1


def test_privilege_expiry_during_readback_holds_result(setup):
    service, authority = setup
    proposal = approved(service, authority, 'correction')
    receipt = staged(service, proposal)
    original = authority.curation_readback
    def readback(*args):
        result = original(*args)
        authority.clock = NOW + timedelta(minutes=5)
        return result
    authority.curation_readback = readback
    with pytest.raises(CurationError): apply(service, 'human', proposal, receipt)
    assert len(authority.writes) == 1
    with pytest.raises(CurationError): reconcile(service, 'human', proposal, receipt)
    assert len(authority.writes) == 1


def test_drift_while_begin_waits_releases_undispatched_receipt(setup, monkeypatch):
    service, authority = setup
    proposal = approved(service, authority, 'correction')
    receipt = staged(service, proposal)
    begin = service.receipts.begin
    def drift(*args):
        begin(*args)
        authority.epoch = 'g2'
    with monkeypatch.context() as patch:
        patch.setattr(service.receipts, 'begin', drift)
        with pytest.raises(CurationError):
            apply(service, 'human', proposal, receipt)
    assert not authority.writes
    assert service.receipts.show(receipt, actor='human:alice')['status'] == 'not_applied'
    fresh = staged(service, proposal)
    assert apply(service, 'human', proposal, fresh)['status'] == 'verified'
    assert len(authority.writes) == 1


@pytest.mark.parametrize('cause', ['copy_expired', 'no_index'])
def test_verified_source_result_survives_unavailable_copy_review(setup, cause):
    service, authority = setup
    proposal = approved(service, authority, 'correction')
    receipt = staged(service, proposal)
    copy = add_publication(service)
    authority.impact_index = [copy]
    def index(*_):
        if cause == 'no_index':
            raise OSError
        authority.curation_allowed = expire_copy
        return [copy]
    def expire_copy(*_):
        authority.clock = NOW + timedelta(minutes=2)
        return True
    authority.impact_ids = index
    authority.impact_deadline = lambda *args: NOW + timedelta(minutes=1 if args[-1] else 5)
    result = apply(service, 'human', proposal, receipt)
    assert result['status'] == 'verified'
    assert result['impact'] == {'status': 'unavailable', 'unmanaged_copies': 'unknown'}
    assert copy not in str(result)


def test_source_expires_in_final_impact_generation_check(setup):
    service, authority = setup
    authority.curation_deadline = lambda *_: NOW + timedelta(minutes=1)
    proposal = approved(service, authority, 'correction')
    receipt = staged(service, proposal)
    def index(*_):
        # On returning the impact index, three generation reads remain:
        # the two surrounding the source check, then the final impact check.
        reads = iter([False, False, True])
        def generation():
            if next(reads, False):
                authority.clock = NOW + timedelta(minutes=1)
            return authority.epoch
        authority.generation = generation
        return []
    authority.impact_ids = index
    with pytest.raises(CurationError):
        apply(service, 'human', proposal, receipt)
    assert len(authority.writes) == 1
    assert service.receipts.show(receipt, actor='human:alice')['status'] == 'applied'



def test_expired_receipt_after_begin_is_settled_without_dispatch(setup, monkeypatch):
    service, authority = setup
    proposal = approved(service, authority, 'correction')
    receipt = staged(service, proposal)
    begin = service.receipts.begin

    def expire(*args):
        begin(*args)
        service.receipts.clock = lambda: NOW.timestamp() + 10

    monkeypatch.setattr(service.receipts, 'begin', expire)
    with pytest.raises(CurationError, match="withheld before dispatch"):
        apply(service, 'human', proposal, receipt)
    assert authority.writes == []
    assert service.receipts.show(receipt, actor='human:alice')['status'] == 'not_applied'


def test_atomic_curation_deadline_includes_receipt_expiry(setup, monkeypatch):
    service, authority = setup
    proposal = approved(service, authority, 'correction')
    receipt = staged(service, proposal)
    write = authority.apply_curation

    def checked(*args, generation, deadline):
        assert deadline == NOW + timedelta(seconds=10)
        return write(*args, generation=generation, deadline=deadline)

    monkeypatch.setattr(authority, 'apply_curation', checked)
    assert apply(service, 'human', proposal, receipt)['status'] == 'verified'
    assert len(authority.writes) == 1


@pytest.mark.parametrize('drift', ['privilege', 'expiry', 'generation'])
def test_curation_rechecks_under_receipt_write_lock(setup, monkeypatch, drift):
    service, authority = setup
    proposal = approved(service, authority, 'correction')
    receipt = staged(service, proposal)
    authority.lost_ack = True
    with pytest.raises(CurationError):
        apply(service, 'human', proposal, receipt)
    reconcile_receipt = service.receipts.reconcile

    def delayed(receipt, scope, *, outcome, precommit):
        def guard():
            if drift == 'privilege':
                authority.allowed = False
            elif drift == 'expiry':
                authority.clock = NOW + timedelta(minutes=5)
            else:
                authority.epoch = 'generation-drifted'
            return precommit()
        return reconcile_receipt(receipt, scope, outcome=outcome, precommit=guard)

    monkeypatch.setattr(service.receipts, 'reconcile', delayed)
    with pytest.raises(CurationError):
        reconcile(service, 'human', proposal, receipt)
    assert service.receipts.show(receipt, actor='human:alice')['status'] == 'unknown'
    assert len(authority.writes) == 1


def test_preview_bindings_do_not_enter_proposal_queue(setup):
    from anvil_serving.memory import plans

    service, authority = setup
    proposal = approved(service, authority, 'correction')
    receipts = [staged(service, proposal) for _ in range(52)]
    assert service.store.pending() == []
    for receipt in receipts:
        assert set(plans.load(service.receipts, receipt)) == {'generation', 'deadline'}
    assert apply(service, 'human', proposal, receipts[-1])['status'] == 'verified'
    assert len(authority.writes) == 1


def test_legacy_preview_binding_remains_usable_without_a_new_row(setup):
    from anvil_serving.memory import curation
    from anvil_serving.memory.proposals import _seal

    service, authority = setup
    proposal = approved(service, authority, 'correction')
    record, scope = curation._approval(service, 'human', proposal)
    binding = curation._binding(curation._fence(service, 'human', record, writing=True))
    receipt = service.receipts.create(curation._bound(scope, binding), expires_at=int(NOW.timestamp()) + 10)
    service.store.create(receipt, _seal({'id': receipt, 'status': 'pending', 'curation_binding': binding}))
    assert apply(service, 'human', proposal, receipt)['status'] == 'verified'
    assert len(authority.writes) == 1

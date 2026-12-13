"""Approved lessons use protected proposal decisions and one-time receipts."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import os

import pytest

from anvil_serving.memory.proposal_store import ProposalStore
from anvil_serving.memory.proposals import ProposalError, ProposalService
from anvil_serving.memory.receipts import ReceiptStore
from anvil_serving.memory.refresh_review import LessonPublicationError, prepare, publish, reconcile
from tests.memory.test_proposals import Authority, NOW, submit

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='protected storage requires POSIX')


def approve(proposals, proposal_id, *, decision='approved', text='redacted lesson'):
    plan = proposals.preview('human', proposal_id, decision=decision, reviewed_text=text,
                             expires_at=int(NOW.timestamp()) + 60)
    return proposals.decide('human', proposal_id, decision=decision, reviewed_text=text,
                            receipt=plan['receipt'], expected_digest=plan['proposal_digest'])


class PublicationAuthority(Authority):
    def __init__(self):
        super().__init__()
        grants = self.policy.grants
        self.policy = replace(self.policy, grants=(grants[0], replace(grants[1], operations=frozenset({'publish', 'retain', 'detail'}))))
        self.epoch, self.until = 'generation1', NOW + timedelta(hours=1)
        self.audience, self.data, self.calls = ['team'], {}, []
        self.recovery, self.allowed, self.lost = True, True, False
    def generation(self): return self.epoch
    def deadline(self, _session, _approved): return self.until
    def recovered(self, action): return self.recovery and action == 'retain'
    def readers(self, _actor, _bank): return list(self.audience)
    def can_read(self, _actor, _bank, *_args): return self.allowed
    def destination(self, _session, _bank, identity, generation, deadline):
        assert generation == self.epoch and NOW < deadline
        return deepcopy(self.data.get(identity))
    def retain(self, session, bank, identity, text, proposal_id, generation, deadline, *, guard):
        assert session == 'human' and bank == 'destination' and generation == self.epoch and NOW < deadline
        assert identity not in self.data and guard() is True
        self.calls.append(text)
        self.data[identity] = {'id': identity, 'revision': 'revision-1', 'text': text, 'proposal_id': proposal_id}
        self.epoch = 'generation2'
        if self.lost: raise TimeoutError('private native failure')
    def readback(self, _session, _bank, identity, generation, deadline):
        assert generation == self.epoch and NOW < deadline and self.allowed
        return deepcopy(self.data[identity])


@pytest.fixture
def setup(tmp_path):
    receipts = ReceiptStore(tmp_path, clock=lambda: NOW.timestamp(), initialize=True)
    records = ProposalStore(receipts, initialize=True)
    authority = PublicationAuthority()
    proposals = ProposalService(records, receipts, authority)
    return proposals, authority, receipts


def stage(setup):
    proposals, authority, receipts = setup
    proposal_id = submit(proposals)['id']
    approve(proposals, proposal_id)
    preview = prepare(proposal_id, 'human', proposals, authority, receipts, expires_at=int(NOW.timestamp()) + 60)
    assert preview['status'] == 'preview'
    return proposal_id, preview['receipt']


def test_approved_redacted_lesson_is_retained_once_and_read_back(setup):
    proposals, authority, receipts = setup
    proposal_id, receipt = stage(setup)
    result = publish(receipt, 'human', proposals, authority, receipts)
    assert result['status'] == 'applied' and authority.calls == ['redacted lesson']
    assert authority.data[result['destination_id']]['proposal_id'] == proposal_id
    assert 'redacted lesson' not in str(result) and 'draft lesson' not in str(result)
    assert reconcile(receipt, 'human', proposals, authority, receipts) == result
    with pytest.raises(LessonPublicationError): publish(receipt, 'human', proposals, authority, receipts)
    assert len(authority.calls) == 1


def test_lost_acknowledgement_requires_readback_and_never_retries(setup):
    proposals, authority, receipts = setup
    _, receipt = stage(setup)
    authority.lost = True
    with pytest.raises(LessonPublicationError): publish(receipt, 'human', proposals, authority, receipts)
    assert receipts.show(receipt, actor='human:alice')['status'] == 'unknown'
    with pytest.raises(LessonPublicationError): publish(receipt, 'human', proposals, authority, receipts)
    authority.until = NOW + timedelta(seconds=20)
    assert reconcile(receipt, 'human', proposals, authority, receipts)['status'] == 'applied'
    assert authority.calls == ['redacted lesson']


def test_rejected_or_unapproved_proposal_and_bot_self_approval_never_publish(setup):
    proposals, authority, receipts = setup
    proposal_id = submit(proposals)['id']
    with pytest.raises(LessonPublicationError):
        prepare(proposal_id, 'human', proposals, authority, receipts, expires_at=int(NOW.timestamp()) + 60)
    with pytest.raises(ProposalError): approve(proposals, proposal_id, decision='approved', text='')
    with pytest.raises(ProposalError): proposals.review('assistant', proposal_id)
    with pytest.raises(ProposalError): proposals.review('bot', proposal_id)
    approve(proposals, proposal_id, decision='rejected')
    with pytest.raises(LessonPublicationError):
        prepare(proposal_id, 'human', proposals, authority, receipts, expires_at=int(NOW.timestamp()) + 60)
    assert authority.calls == []


@pytest.mark.parametrize('change', ['source', 'audience', 'reader', 'generation', 'new_generation', 'recovery', 'capability', 'grant', 'expiry', 'conflict'])
def test_changed_authority_or_destination_holds_before_dispatch(setup, change):
    proposals, authority, receipts = setup
    _, receipt = stage(setup)
    if change == 'source': authority.source_revision = 'other'
    elif change == 'audience': authority.audience = ['other']
    elif change == 'reader': authority.allowed = False
    elif change == 'generation':
        # A fresh generation is fine before the dispatch if all inputs remain
        # exact; instead change it during an individual authorization check.
        counter = iter(['old', 'new'] * 100)
        authority.generation = lambda: next(counter)
    elif change == 'recovery': authority.recovery = False
    elif change == 'capability': authority.capability_live = False
    elif change == 'new_generation': authority.epoch = 'generation2'
    elif change == 'grant':
        source, target = authority.policy.grants
        authority.policy = replace(authority.policy, grants=(source, replace(target, operations=frozenset({'publish'}))))
    elif change == 'expiry': authority.until = NOW
    else:
        from anvil_serving.memory import plans
        record = plans.load(receipts, receipt)['record']
        authority.data[record['destination_id']] = {'other': 'independent edit'}
    with pytest.raises(LessonPublicationError): publish(receipt, 'human', proposals, authority, receipts)
    assert authority.calls == []


def test_recovery_hold_is_visible_before_receipt_creation(setup):
    proposals, authority, receipts = setup
    proposal_id = submit(proposals)['id']
    approve(proposals, proposal_id)
    authority.recovery = False
    assert prepare(proposal_id, 'human', proposals, authority, receipts, expires_at=int(NOW.timestamp()) + 60) == {
        'status': 'held_for_recovery', 'missing': ['retain'], 'applied': False}
    with pytest.raises(LessonPublicationError):
        prepare(proposal_id, 'bot', proposals, authority, receipts, expires_at=int(NOW.timestamp()) + 60)
    assert authority.calls == []


def test_modified_readback_and_permission_loss_leave_receipt_unknown(setup):
    proposals, authority, receipts = setup
    _, receipt = stage(setup)
    authority.lost = True
    with pytest.raises(LessonPublicationError): publish(receipt, 'human', proposals, authority, receipts)
    item = next(iter(authority.data.values()))
    item['text'] = 'independent edit'
    with pytest.raises(LessonPublicationError): reconcile(receipt, 'human', proposals, authority, receipts)
    item['text'] = 'redacted lesson'
    authority.allowed = False
    with pytest.raises(LessonPublicationError): reconcile(receipt, 'human', proposals, authority, receipts)
    assert receipts.show(receipt, actor='human:alice')['status'] == 'unknown'


def test_revocation_after_receipt_begin_never_dispatches_and_marks_not_applied(setup, monkeypatch):
    proposals, authority, receipts = setup
    _, receipt = stage(setup)
    original = receipts.begin
    def begin_then_revoke(*args):
        original(*args)
        authority.allowed = False
    monkeypatch.setattr(receipts, 'begin', begin_then_revoke)
    with pytest.raises(LessonPublicationError): publish(receipt, 'human', proposals, authority, receipts)
    assert receipts.show(receipt, actor='human:alice')['status'] == 'not_applied'
    assert authority.calls == []


def test_expiry_during_final_generation_check_blocks_disclosure(setup):
    from anvil_serving.memory.refresh_review import _fence

    proposals, authority, _ = setup
    proposal_id = submit(proposals)['id']
    approve(proposals, proposal_id)
    clock = [NOW]
    calls = [0]
    authority.now = lambda: clock[0]
    def generation():
        calls[0] += 1
        if calls[0] == 3:
            clock[0] = authority.until
        return authority.epoch
    authority.generation = generation
    with pytest.raises(ValueError):
        _fence(proposal_id, 'human', proposals, authority)
    assert calls[0] == 3
    assert authority.calls == []


def test_deadline_change_during_final_proposal_read_blocks_disclosure(setup):
    from anvil_serving.memory.refresh_review import _fence

    proposals, authority, _ = setup
    proposal_id = submit(proposals)['id']
    approve(proposals, proposal_id)
    use = proposals.use
    calls = 0

    def shorten_deadline(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = use(*args, **kwargs)
        if calls == 2:
            authority.until = NOW + timedelta(seconds=1)
        return result

    proposals.use = shorten_deadline
    with pytest.raises(ValueError):
        _fence(proposal_id, 'human', proposals, authority)
    assert calls == 2


def test_deadline_change_during_final_reader_read_blocks_disclosure(setup):
    from anvil_serving.memory.refresh_review import _fence

    proposals, authority, _ = setup
    proposal_id = submit(proposals)['id']
    approve(proposals, proposal_id)
    readers = authority.readers
    calls = 0

    def shorten_deadline(*args):
        nonlocal calls
        calls += 1
        result = readers(*args)
        if calls == 2:
            authority.until = NOW + timedelta(seconds=1)
        return result

    authority.readers = shorten_deadline
    with pytest.raises(ValueError):
        _fence(proposal_id, 'human', proposals, authority)
    assert calls == 2


def test_receipt_deadline_is_passed_to_atomic_retain(setup):
    proposals, authority, receipts = setup
    _, receipt = stage(setup)
    original = authority.retain
    seen = []
    def retain(session, bank, identity, text, proposal_id, generation, deadline, *, guard):
        seen.append(deadline)
        return original(session, bank, identity, text, proposal_id, generation, deadline, guard=guard)
    authority.retain = retain
    assert publish(receipt, 'human', proposals, authority, receipts)['status'] == 'applied'
    assert seen == [NOW + timedelta(seconds=60)]
    assert seen[0] < authority.until


def test_receipt_expiring_after_begin_cannot_dispatch(setup, monkeypatch):
    proposals, authority, receipts = setup
    _, receipt = stage(setup)
    original = receipts.begin
    def begin_then_expire(*args):
        original(*args)
        receipts.clock = lambda: NOW.timestamp() + 60
    monkeypatch.setattr(receipts, 'begin', begin_then_expire)
    with pytest.raises(LessonPublicationError):
        publish(receipt, 'human', proposals, authority, receipts)
    assert authority.calls == []
    assert receipts.show(receipt, actor='human:alice')['status'] == 'not_applied'



def test_reviewed_text_expansion_does_not_increase_plan_size(setup):
    from anvil_serving.memory import plans

    proposals, authority, receipts = setup
    proposal_id = submit(proposals)['id']
    import json

    text = '\x01' * 16383 + 'x'
    assert len(text.encode()) == 16384 and len(json.dumps(text)) > 65536
    approve(proposals, proposal_id, text=text)
    receipt = prepare(proposal_id, 'human', proposals, authority, receipts,
                      expires_at=int(NOW.timestamp()) + 60)['receipt']
    assert text not in str(plans.load(receipts, receipt))
    assert publish(receipt, 'human', proposals, authority, receipts)['status'] == 'applied'
    assert authority.calls == [text]



def test_generation_drift_at_reconciliation_commit_leaves_ack_unknown(setup, monkeypatch):
    proposals, authority, receipts = setup
    _, receipt = stage(setup)
    original = receipts.reconcile

    def change_before_commit(*args, **kwargs):
        authority.epoch = 'generation3'
        return original(*args, **kwargs)

    monkeypatch.setattr(receipts, 'reconcile', change_before_commit)
    with pytest.raises(LessonPublicationError):
        publish(receipt, 'human', proposals, authority, receipts)
    assert receipts.show(receipt, actor='human:alice')['status'] == 'unknown'
    assert authority.calls == ['redacted lesson']



@pytest.mark.parametrize('withdrawal', ['reader', 'writer', 'generation', 'expiry', 'approval_receipt'])
def test_status_rechecks_writer_permissions_and_time_after_receipt_wait(setup, monkeypatch, withdrawal):
    from anvil_serving.memory.refresh_review import status

    proposals, authority, receipts = setup
    proposal_id, receipt = stage(setup)
    publish(receipt, 'human', proposals, authority, receipts)
    original = receipts._require_status
    checks = 0

    def blocked_check(receipt_id, scope, state):
        nonlocal checks
        result = original(receipt_id, scope, state)
        if receipt_id == receipt:
            checks += 1
            if checks == 2:
                if withdrawal == 'reader': authority.allowed = False
                elif withdrawal == 'writer': authority.recovery = False
                elif withdrawal == 'generation': authority.epoch = 'generation3'
                elif withdrawal == 'expiry': authority.now = lambda: authority.until
        elif withdrawal == 'approval_receipt' and checks == 2:
            authority.allowed = False
        return result

    monkeypatch.setattr(receipts, '_require_status', blocked_check)
    with pytest.raises(ValueError):
        status(receipt, proposal_id, 'human', proposals, authority, receipts)
    assert checks == 2 and authority.calls == ['redacted lesson']



@pytest.mark.parametrize('drift', ['retain', 'detail', 'audience', 'reader', 'deadline', 'generation', 'recovery'])
def test_recovery_hold_requires_current_target_authority(setup, drift):
    proposals, authority, receipts = setup
    proposal_id = submit(proposals)['id']
    approve(proposals, proposal_id)
    authority.recovery = False
    if drift in {'retain', 'detail'}:
        source, target = authority.policy.grants
        authority.policy = replace(authority.policy, grants=(source, replace(target, operations=target.operations - {drift})))
    elif drift == 'audience':
        authority.audience = ['different']
    elif drift == 'reader':
        authority.allowed = False
    elif drift == 'deadline':
        authority.until = NOW
    elif drift == 'generation':
        generations = iter(('before', 'after'))
        authority.generation = lambda: next(generations)
    else:
        recovery = iter((False, True))
        authority.recovered = lambda _: next(recovery)

    with pytest.raises(LessonPublicationError):
        prepare(proposal_id, 'human', proposals, authority, receipts, expires_at=int(NOW.timestamp()) + 60)
    assert authority.calls == []

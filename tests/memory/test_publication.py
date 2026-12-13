"""Publication dispatch and lost acknowledgement using protected stores."""
from copy import deepcopy
from datetime import timedelta
import os
import secrets

import pytest

from anvil_serving.memory.proposal_store import ProposalStore
from anvil_serving.memory.publication import PublicationError, _scope, impact, prepare, publish, reconcile
from anvil_serving.memory.receipts import ReceiptStore
from tests.memory.test_recipes import Authority, NOW

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='protected stores require POSIX')


class Backend(Authority):
    def __init__(self):
        super().__init__()
        self.record = None
        self.data = {}
        self.lost = False
        self.calls = 0
        self.allowed = True
        self.ancestors = []
        self.index = []
        self.impact_permission = True

    def lineage(self, *_args): return list(self.ancestors)
    def reviewed(self, _session, _selection): return True
    def authorize(self, _session, record):
        return (self.allowed and self.source_value['revision'] == record['source_revision']
                and self.clock < self.until and self.current_readers == record['audience'])
    def retain(self, _session, record, generation, deadline):
        assert generation == self.epoch and self.clock < deadline
        self.calls += 1
        assert record['destination_id'] not in self.data
        self.data[record['destination_id']] = {'id': record['destination_id'], 'revision': 'v1',
            'text': record['text'], 'source_id': record['source_id'], 'scope_digest': record['scope_digest']}
        if self.lost: raise TimeoutError
    def readback(self, _session, record, _generation, _deadline):
        return deepcopy(self.data[record['destination_id']])
    def impact_allowed(self, *_args): return self.impact_permission
    def impact_ids(self, *_args): return list(self.index)
    def impact_visible(self, *_args): return self.impact_permission
    def impact_deadline(self, *_args): return self.until


@pytest.fixture
def setup(tmp_path):
    receipts = ReceiptStore(tmp_path, clock=lambda: NOW.timestamp(), initialize=True)
    records = ProposalStore(receipts, initialize=True)
    return Backend(), receipts, records


def stage(setup):
    authority, receipts, records = setup
    return prepare('recipe', 'one', 'human-session', authority, receipts, records,
                   expires_at=int(NOW.timestamp()) + 60)['receipt']


def test_write_and_lost_ack_reconcile_without_repeat(setup):
    authority, receipts, records = setup
    receipt = stage(setup)
    authority.lost = True
    with pytest.raises(PublicationError):
        publish(receipt, 'human-session', authority, receipts, records)
    assert authority.calls == 1
    with pytest.raises(PublicationError):
        publish(receipt, 'human-session', authority, receipts, records)
    authority.clock = NOW + timedelta(seconds=61)
    receipts.clock = lambda: authority.clock.timestamp()
    assert receipts.show(receipt, actor='human:owner')['expires_at'] < receipts.clock()
    result = reconcile(receipt, 'human-session', authority, receipts, records)
    assert result['status'] == 'applied' and authority.calls == 1
    assert reconcile(receipt, 'human-session', authority, receipts, records) == result
    assert records.get(receipt)['destination_revision'] == 'v1'
    authority.index = [receipt]
    assert impact('source', 'one', 'human-session', authority, receipts, records)['items'][0]['decision_required']


@pytest.mark.parametrize('operation', [publish, reconcile, impact])
def test_matching_receipt_in_separate_custody_is_rejected(setup, tmp_path, monkeypatch, operation):
    authority, receipts, records = setup
    receipt = stage(setup)
    scope = _scope(records.get(receipt))
    directory = tmp_path / 'separate-custody'
    directory.mkdir(mode=0o700)
    separate_receipts = ReceiptStore(directory, clock=lambda: NOW.timestamp(), initialize=True)
    token_hex = secrets.token_hex
    with monkeypatch.context() as patch:
        patch.setattr(secrets, 'token_hex', lambda size: receipt if size == 16 else token_hex(size))
        assert separate_receipts.create(scope, expires_at=int(NOW.timestamp()) + 60) == receipt
    if operation is not publish:
        separate_receipts.begin(receipt, scope)
    if operation is reconcile:
        authority.lost = True
        with pytest.raises(PublicationError):
            publish(receipt, 'human-session', authority, receipts, records)
    authority.index = [receipt]
    authority.source_calls.clear()
    identity = ('source', 'one') if operation is impact else (receipt,)
    with pytest.raises(PublicationError):
        operation(*identity, 'human-session', authority, separate_receipts, records)
    assert authority.source_calls == []
    assert authority.calls == (1 if operation is reconcile else 0)
    assert records.get(receipt)['status'] == 'pending'
    assert receipts.show(receipt, actor='human:owner')['status'] == ('unknown' if operation is reconcile else 'preview')
    assert separate_receipts.show(receipt, actor='human:owner')['status'] == ('preview' if operation is publish else 'unknown')


def test_modified_destination_or_late_revocation_prevents_acknowledgement(setup):
    authority, receipts, records = setup
    receipt = stage(setup)
    authority.lost = True
    with pytest.raises(PublicationError): publish(receipt, 'human-session', authority, receipts, records)
    record = records.get(receipt)
    authority.data[record['destination_id']]['text'] = 'independent edit'
    with pytest.raises(PublicationError): reconcile(receipt, 'human-session', authority, receipts, records)
    authority.data[record['destination_id']]['text'] = record['text']
    authority.allowed = False
    with pytest.raises(PublicationError): reconcile(receipt, 'human-session', authority, receipts, records)
    assert receipts.show(receipt, actor=record['actor'])['status'] == 'unknown'


def test_reverse_lineage_and_stale_source_are_held(setup):
    authority, receipts, records = setup
    authority.ancestors = ['target']
    with pytest.raises(PublicationError): stage(setup)
    authority.ancestors = []
    receipt = stage(setup)
    authority.source_value['revision'] = 'v2'
    with pytest.raises(PublicationError): publish(receipt, 'human-session', authority, receipts, records)
    assert authority.calls == 0


def test_withdrawal_reports_managed_impact_without_source_disclosure(setup):
    authority, receipts, records = setup
    receipt = stage(setup)
    publish(receipt, 'human-session', authority, receipts, records)
    authority.index = [receipt]
    authority.allowed = False
    result = impact('source', 'one', 'human-session', authority, receipts, records)
    assert len(result['items']) == 1 and result['unmanaged_copies'] == 'unknown'
    assert 'text' not in result['items'][0]
    authority.impact_permission = False
    with pytest.raises(PublicationError):
        impact('source', 'one', 'human-session', authority, receipts, records)


def test_generation_change_during_readback_leaves_unknown(setup):
    authority, receipts, records = setup
    receipt = stage(setup)
    original = authority.readback
    def readback(*args):
        result = original(*args)
        authority.epoch = 'g2'
        return result
    authority.readback = readback
    with pytest.raises(PublicationError):
        publish(receipt, 'human-session', authority, receipts, records)
    assert receipts.show(receipt, actor='human:owner')['status'] == 'unknown'
    assert authority.calls == 1


def test_review_required_and_expiry_prevents_dispatch(setup):
    authority, receipts, records = setup
    authority.reviewed = lambda *_args: False
    with pytest.raises(PublicationError): stage(setup)
    authority.reviewed = lambda *_args: True
    receipt = stage(setup)
    authority.clock = authority.until
    with pytest.raises(PublicationError):
        publish(receipt, 'human-session', authority, receipts, records)
    assert authority.calls == 0


def test_lost_ack_and_withdrawal_report_unknown_alongside_applied(setup):
    authority, receipts, records = setup
    applied = stage(setup)
    publish(applied, 'human-session', authority, receipts, records)
    authority.source_value['revision'] = 'v2'
    unknown = stage(setup)
    authority.lost = True
    with pytest.raises(PublicationError):
        publish(unknown, 'human-session', authority, receipts, records)
    authority.allowed = False
    with pytest.raises(PublicationError):
        reconcile(unknown, 'human-session', authority, receipts, records)
    authority.index = [applied, unknown]
    items = impact('source', 'one', 'human-session', authority, receipts, records)['items']
    assert [(item['receipt'], item['status']) for item in items] == [
        (applied, 'applied'), (unknown, 'unresolved')]
    assert all('text' not in item and item['decision_required'] for item in items)
    assert authority.calls == 2


def test_partial_finalization_unknown_is_reported_after_withdrawal(setup, monkeypatch):
    authority, receipts, records = setup
    receipt = stage(setup)
    def fail_reconciliation(*_args, **_kwargs):
        raise OSError('interrupted')
    monkeypatch.setattr(receipts, 'reconcile', fail_reconciliation)
    with pytest.raises(PublicationError):
        publish(receipt, 'human-session', authority, receipts, records)
    assert records.get(receipt)['status'] == 'approved'
    assert receipts.show(receipt, actor='human:owner')['status'] == 'unknown'
    authority.allowed = False
    authority.index = [receipt]
    items = impact('source', 'one', 'human-session', authority, receipts, records)['items']
    assert len(items) == 1 and items[0]['status'] == 'unresolved'
    assert 'text' not in items[0]


def test_prepared_only_not_reported_and_late_copy_authorization_rechecked(setup):
    authority, receipts, records = setup
    receipt = stage(setup)
    authority.index = [receipt]
    assert impact('source', 'one', 'human-session', authority, receipts, records)['items'] == []
    authority.lost = True
    with pytest.raises(PublicationError):
        publish(receipt, 'human-session', authority, receipts, records)
    checks = 0
    def visible(*_args):
        nonlocal checks
        checks += 1
        return checks == 1
    authority.impact_visible = visible
    with pytest.raises(PublicationError):
        impact('source', 'one', 'human-session', authority, receipts, records)
    assert checks == 2


def test_first_copy_expiring_during_final_second_copy_check_holds_all(setup):
    authority, receipts, records = setup
    first = stage(setup)
    publish(first, 'human-session', authority, receipts, records)
    authority.source_value['revision'] = 'v2'
    second = stage(setup)
    publish(second, 'human-session', authority, receipts, records)
    authority.index = [first, second]
    first_expiry = NOW + timedelta(seconds=1)
    authority.impact_deadline = lambda _session, _bank, _source, record: (
        first_expiry if record is not None and record['id'] == first else authority.until)
    calls = 0
    def visible(*_args):
        nonlocal calls
        calls += 1
        if calls == 4:
            authority.clock = first_expiry
        return True
    authority.impact_visible = visible
    with pytest.raises(PublicationError):
        impact('source', 'one', 'human-session', authority, receipts, records)
    assert calls == 4


def test_session_expiry_during_final_authorization_holds_result(setup):
    authority, receipts, records = setup
    receipt = stage(setup)
    publish(receipt, 'human-session', authority, receipts, records)
    authority.index = [receipt]
    calls = 0
    def allowed(*_args):
        nonlocal calls
        calls += 1
        if calls == 3:
            authority.clock = authority.until
        return True
    authority.impact_allowed = allowed
    with pytest.raises(PublicationError):
        impact('source', 'one', 'human-session', authority, receipts, records)
    assert calls == 3


@pytest.mark.parametrize("different", ["source_bank", "recipe_id"])
def test_same_document_identity_is_independent_between_publication_scopes(setup, different):
    from dataclasses import replace

    authority, receipts, records = setup
    first = stage(setup)
    publish(first, "human-session", authority, receipts, records)
    with pytest.raises(PublicationError):
        stage(setup)
    if different == "recipe_id":
        authority.saved["id"] = "another-recipe"
    else:
        authority.saved["source_bank"] = "other"
        bank, target = authority.policy.banks
        source_grant, target_grant = authority.policy.grants
        authority.policy = replace(authority.policy,
            banks=(replace(bank, bank_id="other"), target),
            grants=(replace(source_grant, bank_id="other"), target_grant))
    second = prepare(authority.saved["id"], "one", "human-session", authority, receipts, records,
                     expires_at=int(NOW.timestamp()) + 60)["receipt"]
    assert records.get(first)["target_key"] != records.get(second)["target_key"]
    publish(second, "human-session", authority, receipts, records)
    assert authority.calls == 2


def test_revised_recipe_cannot_bypass_unresolved_write(setup):
    authority, receipts, records = setup
    first = stage(setup)
    authority.lost = True
    with pytest.raises(PublicationError):
        publish(first, "human-session", authority, receipts, records)
    assert authority.calls == 1
    authority.lost = False
    authority.saved["revision"] = "r2"
    new_preview = stage(setup)
    with pytest.raises(PublicationError):
        publish(new_preview, "human-session", authority, receipts, records)
    assert authority.calls == 1 and len(authority.data) == 1
    assert receipts.show(first, actor="human:owner")["status"] == "unknown"


def test_authority_at_receipt_expiry_does_not_begin_dispatch(setup):
    authority, receipts, records = setup
    receipt = stage(setup)
    # The receipt store clock lags the authoritative writer clock.
    authority.clock = NOW + timedelta(seconds=60)
    with pytest.raises(PublicationError):
        publish(receipt, 'human-session', authority, receipts, records)
    assert receipts.show(receipt, actor='human:owner')['status'] == 'preview'
    assert authority.calls == 0

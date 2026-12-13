"""Unattended refresh over protected publication records and receipts."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import os

import pytest

from anvil_serving.memory.policy import Principal
from anvil_serving.memory.proposal_store import ProposalStore
from anvil_serving.memory.publication import prepare, publish
from anvil_serving.memory.receipts import ReceiptStore
from anvil_serving.memory.recipes import _digest
from anvil_serving.memory.refresh import RefreshError, reconcile, run
from anvil_serving.memory import refresh_owner
from anvil_serving.memory import store as policy_store
from tests.memory.test_publication import Backend
from tests.memory.test_recipes import NOW

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='protected stores require POSIX')


class RefreshBackend(Backend):
    def __init__(self):
        super().__init__()
        self.enabled = True
        self.decision = True
        self.latest = None
        self.last_record = None
        self.changed_at_dispatch = None
        self.recovery_ok = True
        self.dispatch_deadline = None

    def refresh_principal(self, previous): return Principal(previous['actor'], 'human', True)
    def refresh_approved(self, _recipe, _previous, _decision): return self.decision
    def refresh_enabled(self, _recipe): return self.enabled
    def refresh_deadline(self, _previous): return self.until
    def recovered(self, operation): return operation == 'retain' and self.recovery_ok
    def refresh_destination(self, previous):
        item = self.data[previous['destination_id']]
        return {'id':item['id'], 'revision':item['revision'], 'text_digest':_digest(item['text']), 'receipt':self.latest}
    def refresh_retain(self, record, previous, generation, deadline):
        self.dispatch_deadline = deadline
        if self.changed_at_dispatch:
            self.changed_at_dispatch()
        # This is a synthetic atomic queue/write boundary, independent of the service checks.
        if (not self.enabled or not self.decision or self.epoch != generation or self.clock >= deadline
                or self.refresh_destination(previous) != {'id':previous['destination_id'],
                    'revision':previous['destination_revision'], 'text_digest':previous['destination_digest'], 'receipt':previous['id']}):
            raise PermissionError
        self.calls += 1
        self.latest = record['id']
        self.data[record['destination_id']] = {'id':record['destination_id'], 'revision':'v2', 'text':record['text'],
            'source_id':record['source_id'], 'scope_digest':record['scope_digest'], 'receipt':record['id']}
        self.last_record = deepcopy(record)
        if self.lost:
            raise TimeoutError
    def refresh_readback(self, record, _generation, _deadline):
        return deepcopy(self.data[record['destination_id']])


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(policy_store, '_OWNER_UID', os.geteuid())
    receipts = ReceiptStore(tmp_path, clock=lambda:NOW.timestamp(), initialize=True)
    records = ProposalStore(receipts, initialize=True)
    authority = RefreshBackend()
    authority.saved['audience'] = ['reader', 'reader2']
    authority.current_readers = ['reader', 'reader2']
    receipt = prepare('recipe', 'one', 'human-session', authority, receipts, records,
                      expires_at=int(NOW.timestamp())+60)['receipt']
    publish(receipt, 'human-session', authority, receipts, records)
    authority.current_readers = ['reader2', 'reader']
    authority.latest = receipt
    store = SimpleNamespace(receipts=receipts, snapshot=lambda:authority.policy)
    manager = Principal('management:owner', 'management', True)
    profile = {'schema':'anvil-publication/v1', 'recipe':deepcopy(authority.saved),
               'decision':'human-decision', 'expires_at':int(NOW.timestamp())+300}
    monkeypatch.setattr(refresh_owner, '_profile', lambda _name, _snapshot:deepcopy(profile))
    preview = refresh_owner.run_owner(store, manager, authority.policy, NOW, recipe='recipe')
    owner_receipt = refresh_owner.run_owner(store, manager, authority.policy, NOW,
                                            confirm=True, receipt=preview['receipt'])['receipt']
    authority.owner_options = {'owner_store':store, 'management_actor':manager, 'recipe':deepcopy(authority.saved),
                               'decision':'human-decision', 'owner_receipt':owner_receipt}
    authority.source_value = {'revision':'v2', 'fields':{'text':'updated note'}}
    return authority, receipts, records, receipt


def execute(setup):
    authority, receipts, records, prior = setup
    return run(prior, authority, receipts, records, expires_at=int(NOW.timestamp())+60, **authority.owner_options)


def test_refresh_preserves_target_and_no_duplicate(setup):
    authority, receipts, records, prior = setup
    result = execute(setup)
    assert result['status'] == 'applied' and authority.calls == 2
    original, updated = records.get(prior), records.get(result['receipt'])
    assert updated['destination_id'] == original['destination_id'] and updated['target_key'] == original['target_key']
    assert updated['text'] == 'updated note' and updated['previous_receipt'] == prior
    assert run(result['receipt'], authority, receipts, records, expires_at=int(NOW.timestamp())+60, **authority.owner_options)['status'] == 'unchanged'
    with pytest.raises(RefreshError): execute(setup)
    assert authority.calls == 2


@pytest.mark.parametrize('change', ['disabled', 'approval', 'policy', 'audience', 'edited', 'revoked', 'removed', 'recipe'])
def test_conflicts_hold_without_write(setup, change):
    authority, receipts, records, prior = setup
    if change == 'disabled': authority.enabled = False
    elif change == 'approval': authority.decision = False
    elif change == 'policy': authority.policy = replace(authority.policy, revision='p2')
    elif change == 'audience': authority.current_readers = ['other']
    elif change == 'edited': authority.data[records.get(prior)['destination_id']]['text'] = 'manual edit'
    elif change == 'revoked': authority.policy = replace(authority.policy, grants=())
    elif change == 'removed': authority.members = ['new']
    else: authority.saved['source_ids'] = ['one', 'new']
    with pytest.raises(RefreshError): execute(setup)
    assert authority.calls == 1


def test_disable_at_atomic_dispatch_leaves_unknown_without_write(setup):
    authority, receipts, records, _ = setup
    authority.changed_at_dispatch = lambda:setattr(authority, 'enabled', False)
    with pytest.raises(RefreshError) as caught: execute(setup)
    assert caught.value.receipt
    assert receipts.show(caught.value.receipt, actor='human:owner')['status'] == 'unknown'
    assert authority.calls == 1
    with pytest.raises(RefreshError): reconcile(caught.value.receipt, authority, receipts, records, owner_store=authority.owner_options['owner_store'], management_actor=authority.owner_options['management_actor'])


@pytest.mark.parametrize('failure', ['missing', 'not_callable', 'copy_failed', 'expired_during_lookup'])
def test_failed_writer_preparation_settles_without_dispatch_and_allows_retry(setup, monkeypatch, failure):
    from anvil_serving.memory import refresh

    authority, receipts, records, prior = setup
    with monkeypatch.context() as patch:
        if failure == 'missing':
            patch.delattr(type(authority), 'refresh_retain')
        elif failure == 'not_callable':
            patch.setattr(authority, 'refresh_retain', None)
        elif failure == 'copy_failed':
            def copy_payload(value):
                if isinstance(value, dict) and value.get('previous_receipt') == prior:
                    raise ValueError('synthetic dispatch payload copy failure')
                return deepcopy(value)

            patch.setattr(refresh, 'deepcopy', copy_payload)
        else:
            retain = authority.refresh_retain

            def lookup(_writer):
                authority.clock = NOW + timedelta(seconds=60)
                return retain

            patch.setattr(type(authority), 'refresh_retain', property(lookup))
        with pytest.raises(RefreshError) as caught:
            execute(setup)
    receipt = caught.value.receipt
    assert caught.value.dispatch_attempted is False
    assert receipts.show(receipt, actor='human:owner')['status'] == 'not_applied'
    assert records.get(receipt)['status'] == 'pending'
    assert authority.calls == 1
    authority.clock = NOW
    assert execute(setup)['status'] == 'applied'
    assert authority.calls == 2


def test_lost_ack_reconciles_once_and_unknown_blocks_new_dispatch(setup):
    authority, receipts, records, prior = setup
    authority.lost = True
    with pytest.raises(RefreshError) as caught: execute(setup)
    receipt = caught.value.receipt
    assert caught.value.dispatch_attempted is True
    assert receipt and authority.calls == 2
    with pytest.raises(RefreshError): execute(setup)
    assert authority.calls == 2
    authority.lost = False
    assert reconcile(receipt, authority, receipts, records, owner_store=authority.owner_options['owner_store'], management_actor=authority.owner_options['management_actor'])['status'] == 'applied'
    assert reconcile(receipt, authority, receipts, records, owner_store=authority.owner_options['owner_store'], management_actor=authority.owner_options['management_actor'])['status'] == 'applied'
    assert authority.calls == 2


def test_owner_disable_after_job_scheduled_prevents_dispatch(setup):
    authority, receipts, records, prior = setup
    options = authority.owner_options
    store, manager = options['owner_store'], options['management_actor']
    preview = refresh_owner.run_owner(store, manager, authority.policy, NOW, recipe='recipe', disable=True)
    refresh_owner.run_owner(store, manager, authority.policy, NOW, confirm=True, receipt=preview['receipt'])
    with pytest.raises(RefreshError):
        run(prior, authority, receipts, records, expires_at=int(NOW.timestamp())+60, **options)
    assert authority.calls == 1


def test_pinned_decision_and_owner_receipt_are_not_interchangeable(setup):
    authority, receipts, records, prior = setup
    options = {**authority.owner_options, 'decision':'another-decision'}
    with pytest.raises(RefreshError):
        run(prior, authority, receipts, records, expires_at=int(NOW.timestamp())+60, **options)
    assert authority.calls == 1


def test_receipt_expiry_fences_backend_dispatch(setup):
    authority, receipts, records, prior = setup
    expires_at = int(NOW.timestamp()) + 30
    run(prior, authority, receipts, records, expires_at=expires_at, **authority.owner_options)
    assert authority.dispatch_deadline == NOW + timedelta(seconds=30)


@pytest.mark.parametrize(('callback', 'operation'), [('source', 'source'), ('screen', 'retain')])
def test_capability_withdrawn_by_last_adapter_read_never_previews(setup, monkeypatch, callback, operation):
    authority, _, _, _ = setup
    original = getattr(authority, callback)
    reads = 0

    def withdraw(*args):
        nonlocal reads
        result = original(*args)
        reads += 1
        if reads == 2:
            monkeypatch.setattr(authority, 'available', lambda requested:requested != operation)
        return result

    monkeypatch.setattr(authority, callback, withdraw)
    with pytest.raises(RefreshError) as caught:
        execute(setup)
    assert caught.value.receipt is None
    assert authority.calls == 1


def test_receipt_deadline_is_checked_again_after_begin(setup, monkeypatch):
    authority, receipts, _, _ = setup
    authority.until = NOW + timedelta(seconds=5)
    begin = receipts.begin

    def delay_until_receipt_expires(*args):
        begin(*args)
        monkeypatch.setattr(receipts, '_now', lambda:int(authority.until.timestamp()))

    monkeypatch.setattr(receipts, 'begin', delay_until_receipt_expires)
    with pytest.raises(RefreshError) as caught:
        execute(setup)
    assert receipts.show(caught.value.receipt, actor='human:owner')['status'] == 'not_applied'
    assert authority.calls == 1


def test_owner_reconciles_after_dispatch_receipt_expiry(setup, monkeypatch):
    authority, receipts, records, prior = setup
    authority.lost = True
    with pytest.raises(RefreshError) as caught:
        run(prior, authority, receipts, records, expires_at=int(NOW.timestamp())+5, **authority.owner_options)
    receipt = caught.value.receipt
    authority.clock = NOW + timedelta(seconds=6)
    monkeypatch.setattr(receipts, '_now', lambda:int(authority.clock.timestamp()))
    options = authority.owner_options
    assert receipts.show(receipt, actor='human:owner')['expires_at'] < receipts._now()
    assert reconcile(receipt, authority, receipts, records, owner_store=options['owner_store'],
                     management_actor=options['management_actor'])['status'] == 'applied'
    assert authority.calls == 2


def test_unqualified_recovery_blocks_dispatch_and_reconciliation(setup):
    authority, receipts, records, prior = setup
    authority.recovery_ok = False
    with pytest.raises(RefreshError): execute(setup)
    assert authority.calls == 1
    authority.recovery_ok = True
    authority.lost = True
    with pytest.raises(RefreshError) as caught: execute(setup)
    authority.recovery_ok = False
    with pytest.raises(RefreshError):
        reconcile(caught.value.receipt, authority, receipts, records,
                  owner_store=authority.owner_options['owner_store'],
                  management_actor=authority.owner_options['management_actor'])
    assert receipts.show(caught.value.receipt, actor='human:owner')['status'] == 'unknown'


@pytest.mark.parametrize('stage', ['readback', 'record', 'final'])
def test_owner_expiry_during_reconciliation_never_succeeds(setup, monkeypatch, stage):
    from anvil_serving.memory import refresh
    authority, receipts, records, _ = setup
    authority.until = NOW + timedelta(minutes=10)
    authority.lost = True
    with pytest.raises(RefreshError) as caught: execute(setup)
    receipt = caught.value.receipt
    authority.lost = False
    expiry = NOW + timedelta(seconds=300)
    if stage == 'readback':
        original = authority.refresh_readback
        def readback(*args):
            result = original(*args)
            authority.clock = expiry
            return result
        monkeypatch.setattr(authority, 'refresh_readback', readback)
    elif stage == 'record':
        original = records.replace
        def replace_record(*args, **kwargs):
            result = original(*args, **kwargs)
            authority.clock = expiry
            return result
        monkeypatch.setattr(records, 'replace', replace_record)
    else:
        original = refresh._same_fence
        calls = []
        def final_fence(*args):
            result = original(*args)
            calls.append(True)
            if len(calls) == 2:
                authority.clock = expiry
            return result
        monkeypatch.setattr(refresh, '_same_fence', final_fence)
    with pytest.raises(RefreshError):
        reconcile(receipt, authority, receipts, records,
                  owner_store=authority.owner_options['owner_store'],
                  management_actor=authority.owner_options['management_actor'])
    state = receipts.show(receipt, actor='human:owner')['status']
    assert state == ('applied' if stage == 'final' else 'unknown')


def test_owner_expiry_before_locked_finalization_keeps_record_pending(setup, monkeypatch):
    authority, receipts, records, _ = setup
    authority.until = NOW + timedelta(minutes=10)
    authority.lost = True
    with pytest.raises(RefreshError) as caught:
        execute(setup)
    authority.lost = False
    original = records.replace
    def delayed_replace(*args, **kwargs):
        authority.clock = NOW + timedelta(seconds=300)
        return original(*args, **kwargs)
    monkeypatch.setattr(records, 'replace', delayed_replace)
    with pytest.raises(RefreshError):
        reconcile(caught.value.receipt, authority, receipts, records,
                  owner_store=authority.owner_options['owner_store'],
                  management_actor=authority.owner_options['management_actor'])
    assert records.get(caught.value.receipt)['status'] == 'pending'
    assert receipts.show(caught.value.receipt, actor='human:owner')['status'] == 'unknown'


@pytest.mark.parametrize('grant_index', [0, 1])
def test_temporary_grant_expiry_clamps_atomic_write_and_readback(setup, grant_index):
    authority, receipts, records, prior = setup
    grants = list(authority.policy.grants)
    grants[grant_index] = replace(grants[grant_index], permanent=False, expires_at=NOW+timedelta(seconds=5))
    authority.policy = replace(authority.policy, grants=tuple(grants))
    read_deadlines = []
    original = authority.refresh_readback
    def readback(record, generation, deadline):
        read_deadlines.append(deadline)
        return original(record, generation, deadline)
    authority.refresh_readback = readback
    result = run(prior, authority, receipts, records, expires_at=int(NOW.timestamp())+60, **authority.owner_options)
    assert result['status'] == 'applied'
    assert receipts.show(result['receipt'], actor='human:owner')['expires_at'] == int(NOW.timestamp()) + 5
    assert authority.dispatch_deadline == NOW+timedelta(seconds=5)
    assert read_deadlines == [NOW+timedelta(seconds=5)]


def test_predispatch_expiry_is_not_applied_and_can_retry(setup, monkeypatch):
    authority, receipts, records, _ = setup
    original = receipts.begin
    def delayed(*args):
        original(*args)
        authority.clock = NOW+timedelta(seconds=60)
    monkeypatch.setattr(receipts, 'begin', delayed)
    with pytest.raises(RefreshError) as caught:
        execute(setup)
    assert receipts.show(caught.value.receipt, actor='human:owner')['status'] == 'not_applied'
    assert authority.calls == 1
    monkeypatch.setattr(receipts, 'begin', original)
    authority.clock = NOW
    assert execute(setup)['status'] == 'applied'


def test_concurrent_reconcile_reloads_after_owner_lock(setup, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from anvil_serving.memory import refresh
    authority, receipts, records, _ = setup
    authority.lost = True
    with pytest.raises(RefreshError) as caught: execute(setup)
    receipt = caught.value.receipt
    authority.lost = False
    original = refresh._checked
    lock, barrier = threading.Lock(), threading.Barrier(2)
    seen = []
    def checked(store, identity):
        result = original(store, identity)
        if identity == receipt:
            with lock:
                first = len(seen) < 2
                if first: seen.append(True)
            if first: barrier.wait(timeout=5)
        return result
    monkeypatch.setattr(refresh, '_checked', checked)
    def work(_):
        return reconcile(receipt, authority, receipts, records, owner_store=authority.owner_options['owner_store'],
                         management_actor=authority.owner_options['management_actor'])['status']
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(work, range(2))) == ['applied', 'applied']


def test_temporary_grant_expiring_at_atomic_write_cannot_commit(setup):
    authority, receipts, _, _ = setup
    grants = list(authority.policy.grants)
    grants[1] = replace(grants[1], permanent=False, expires_at=NOW+timedelta(seconds=5))
    authority.policy = replace(authority.policy, grants=tuple(grants))
    authority.changed_at_dispatch = lambda:setattr(authority, 'clock', NOW+timedelta(seconds=5))
    with pytest.raises(RefreshError) as caught: execute(setup)
    assert receipts.show(caught.value.receipt, actor='human:owner')['status'] == 'unknown'
    assert authority.calls == 1


def test_temporary_grant_expires_while_receipt_reconcile_waits_for_lock(setup, monkeypatch):
    authority, receipts, records, _ = setup
    grants = list(authority.policy.grants)
    grants[1] = replace(grants[1], permanent=False, expires_at=NOW+timedelta(seconds=5))
    authority.policy = replace(authority.policy, grants=tuple(grants))
    authority.lost = True
    with pytest.raises(RefreshError) as caught: execute(setup)
    authority.lost = False
    original = receipts._checked_transaction
    def delayed(connection, *, write=True):
        original(connection, write=write)
        if write:
            authority.clock = NOW+timedelta(seconds=5)
    monkeypatch.setattr(receipts, '_checked_transaction', delayed)
    with pytest.raises(RefreshError):
        reconcile(caught.value.receipt, authority, receipts, records, owner_store=authority.owner_options['owner_store'],
                  management_actor=authority.owner_options['management_actor'])
    assert receipts.show(caught.value.receipt, actor='human:owner')['status'] == 'unknown'



@pytest.mark.parametrize('stage', ['record', 'receipt'])
@pytest.mark.parametrize('drift', ['generation', 'retain', 'detail'])
def test_authority_drift_under_finalization_locks_leaves_refresh_unsettled(setup, monkeypatch, stage, drift):
    authority, receipts, records, _ = setup
    authority.lost = True
    with pytest.raises(RefreshError) as caught:
        execute(setup)
    receipt = caught.value.receipt
    assert receipts.show(receipt, actor='human:owner')['status'] == 'unknown'
    target, method = (records, 'replace') if stage == 'record' else (receipts, 'reconcile')
    original = getattr(target, method)

    def delayed(*args, precommit, **kwargs):
        def guard():
            if drift == 'generation':
                authority.epoch = 'revoked-generation'
            else:
                monkeypatch.setattr(authority, 'available', lambda requested:requested != drift)
            return precommit()
        return original(*args, precommit=guard, **kwargs)

    monkeypatch.setattr(target, method, delayed)
    with pytest.raises(RefreshError):
        reconcile(receipt, authority, receipts, records,
                  owner_store=authority.owner_options['owner_store'],
                  management_actor=authority.owner_options['management_actor'])
    assert records.get(receipt)['status'] == ('pending' if stage == 'record' else 'approved')
    assert receipts.show(receipt, actor='human:owner')['status'] == 'unknown'
    assert authority.calls == 2


def test_generation_drift_during_begin_withholds_without_dispatch(setup, monkeypatch):
    authority, receipts, _, _ = setup
    original = receipts.begin

    def delayed(*args):
        original(*args)
        authority.epoch = 'changed-generation'

    monkeypatch.setattr(receipts, 'begin', delayed)
    with pytest.raises(RefreshError) as caught:
        execute(setup)
    assert receipts.show(caught.value.receipt, actor='human:owner')['status'] == 'not_applied'
    assert authority.calls == 1

"""Owner retirement follows a separately verified copy and protected receipt."""
from copy import deepcopy
from dataclasses import replace
import os

import pytest

from anvil_serving.memory import retirement, transfer
from anvil_serving.memory.retirement import RetirementError
from tests.memory.test_transfer import OWNER

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='protected receipts require POSIX')
pytest_plugins = ('tests.memory.test_transfer',)


@pytest.fixture
def moved(service, monkeypatch):
    adapter = service.adapter
    source, destination = adapter.policy.grants
    adapter.policy = replace(adapter.policy, grants=(replace(source, operations=source.operations | {'invalidate'}), destination))
    copy = service.preview('selected')['receipt']
    assert service.confirm(copy)['status'] == 'verified_copy'
    monkeypatch.setattr(transfer, '_installed', lambda *_: service)
    adapter.retirement_supported = lambda: True
    adapter.retirement_proof = lambda _copy: 'a' * 64
    adapter.retirement_state = lambda _copy: deepcopy(adapter.retirement_current)
    adapter.retirement_current = {'source': {identity: {'revision':'source-v1', 'digest':digest}
                                for identity, digest in adapter.plan['documents'].items()},
                                  'dependencies':[], 'destination_revision':'dest-v2',
                                  'destination_content_sha256':adapter.plan['content_sha256']}
    adapter.retired = False
    adapter.lost_retirement_ack = False
    def invalidate(record, receipt, generation, deadline):
        assert generation == adapter.generation() and adapter.now() < deadline
        assert record['state'] == adapter.retirement_current
        adapter.calls.append('invalidate')
        adapter.retired = True
        for item in adapter.retirement_current['source'].values():
            item['revision'] = 'source-v2'
        adapter.retirement_receipt = receipt
        if adapter.lost_retirement_ack:
            raise TimeoutError
    adapter.retirement_invalidate = invalidate
    def readback(record, receipt, generation, deadline):
        assert generation == adapter.generation() and adapter.now() < deadline
        if not adapter.retired or receipt != adapter.retirement_receipt:
            raise ValueError
        return {'receipt':receipt, 'status':'invalidated', 'source':{key:item['revision'] for key, item in adapter.retirement_current['source'].items()},
                'observations_current':True, 'query_verified':True}
    adapter.retirement_readback = readback
    return service, copy


def preview(moved):
    service, copy = moved
    return transfer.run_owner(service.store, OWNER, service.adapter.policy, retire_copy=copy)


def test_separate_retirement_preview_and_invalidation(moved):
    service, copy = moved
    result = preview(moved)
    assert result['source'] == 'retained' and result['verified_copy'] and result['receipt'] != copy
    assert service.adapter.calls == ['export', 'merge']
    confirmed = transfer.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=result['receipt'])
    assert confirmed['status'] == 'retired' and confirmed['source'] == 'invalidated' and confirmed['reversible']
    assert service.adapter.calls == ['export', 'merge', 'invalidate']
    assert transfer.status(service.store, OWNER, result['receipt']) == confirmed
    with pytest.raises(RetirementError):
        retirement.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=result['receipt'])


def test_unsupported_installation_holds_after_verified_copy(moved):
    service, _ = moved
    service.adapter.retirement_supported = lambda:False
    result = preview(moved)
    assert result['status'] == 'held_for_recovery' and result['source'] == 'unknown'
    assert result['retirement_dispatched'] is False
    assert service.adapter.calls == ['export', 'merge']


@pytest.mark.parametrize('change', ['permission', 'source', 'dependency', 'destination', 'proof', 'recovery'])
def test_changed_authority_or_copy_prevents_retirement(moved, change):
    service, _ = moved
    receipt = preview(moved)['receipt']
    adapter = service.adapter
    if change == 'permission':
        source, target = adapter.policy.grants
        adapter.policy = replace(adapter.policy, grants=(replace(source, operations=source.operations - {'invalidate'}), target))
    elif change == 'source': adapter.retirement_current['source'][next(iter(adapter.plan['documents']))]['revision'] = 'changed'
    elif change == 'dependency': adapter.retirement_current['dependencies'] = ['still-used']
    elif change == 'destination': adapter.destination[next(iter(adapter.destination))]['original_text'] = 'independent edit'
    elif change == 'proof': adapter.retirement_proof = lambda _: 'b' * 64
    else: adapter.retirement_supported = lambda:False
    if change == 'recovery':
        assert retirement.run_owner(service.store, OWNER, adapter.policy, confirm=True, receipt=receipt)['status'] == 'held_for_recovery'
    else:
        with pytest.raises(RetirementError):
            retirement.run_owner(service.store, OWNER, adapter.policy, confirm=True, receipt=receipt)
    assert adapter.calls == ['export', 'merge']


def test_lost_ack_is_unknown_and_only_readback_reconciles(moved):
    service, _ = moved
    receipt = preview(moved)['receipt']
    service.adapter.lost_retirement_ack = True
    result = retirement.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=receipt)
    assert result['status'] == 'unresolved' and result['source'] == 'unknown'
    assert retirement.status(service.store, OWNER, receipt)['source'] == 'unknown'
    service.adapter.lost_retirement_ack = False
    result = retirement.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=receipt)
    assert result['status'] == 'retired'
    assert service.adapter.calls == ['export', 'merge', 'invalidate']


def test_invalidation_receives_receipt_expiry_as_upper_deadline(moved):
    service, _ = moved
    receipt = preview(moved)['receipt']
    original = service.adapter.retirement_invalidate
    deadlines = []
    def capture(record, receipt, generation, deadline):
        deadlines.append((deadline.timestamp(), record['deadline']))
        return original(record, receipt, generation, deadline)
    service.adapter.retirement_invalidate = capture
    assert transfer.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=receipt)['status'] == 'retired'
    assert deadlines and deadlines[0][0] <= deadlines[0][1]


def test_readback_permission_revocation_keeps_retirement_unknown(moved):
    service, _ = moved
    receipt = preview(moved)['receipt']
    service.adapter.lost_retirement_ack = True
    assert transfer.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=receipt)['status'] == 'unresolved'
    source, destination = service.adapter.policy.grants
    service.adapter.policy = replace(service.adapter.policy, grants=(replace(source, operations=source.operations - {'invalidate'}), destination))
    assert transfer.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=receipt)['status'] == 'unresolved'
    assert service.adapter.calls == ['export', 'merge', 'invalidate']


def test_preview_displays_exact_reviewed_scope_and_pins_confirmation(moved):
    from anvil_serving.memory import plans
    from anvil_serving.memory.recipes import _digest
    service, _ = moved
    view = preview(moved)
    record = plans.load(service.receipts, view['receipt'])
    assert view['selection_digest'] == _digest(record)
    assert view['source_revisions'] == [dict(id=identity, **item) for identity, item in sorted(record['state']['source'].items())]
    assert view['dependencies_digest'] == _digest(record['state']['dependencies'])
    assert view['recovery_proof_sha256'] == record['proof']
    assert view['destination_content_sha256'] == record['state']['destination_content_sha256']
    assert 'original_text' not in str(view)


def test_two_precreated_receipts_cannot_repeat_retirement(moved):
    service, _ = moved
    first, second = preview(moved)['receipt'], preview(moved)['receipt']
    assert transfer.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=first)['status'] == 'retired'
    with pytest.raises(RetirementError):
        transfer.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=second)
    assert service.adapter.calls == ['export', 'merge', 'invalidate']


@pytest.mark.parametrize('callback', ['generation', 'snapshot', 'proof'])
def test_expiry_in_final_authority_callback_never_reports_success(moved, monkeypatch, callback):
    service, _ = moved
    receipt = preview(moved)['receipt']
    service.adapter.lost_retirement_ack = True
    assert transfer.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=receipt)['status'] == 'unresolved'
    service.adapter.lost_retirement_ack = False
    if callback == 'proof':
        original = service.adapter.retirement_proof
        calls = []
        def expire(*args):
            calls.append(True)
            value = original(*args)
            if len(calls) == 2:
                service.adapter.current = service.adapter.expires
            return value
        monkeypatch.setattr(service.adapter, 'retirement_proof', expire)
    elif callback == 'generation':
        original = service.adapter.generation
        def expire():
            value = original()
            service.adapter.current = service.adapter.expires
            return value
        monkeypatch.setattr(service.adapter, 'generation', expire)
    else:
        original = service.store.snapshot
        def expire():
            value = original()
            service.adapter.current = service.adapter.expires
            return value
        monkeypatch.setattr(service.store, 'snapshot', expire)
    try:
        result = transfer.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=receipt)
        assert result['status'] == 'unresolved'
    except (RetirementError, ValueError):
        pass
    assert service.receipts.show(receipt, actor=OWNER.subject)['status'] == 'unknown'


def test_partial_multi_document_invalidation_remains_unknown_without_retry(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from anvil_serving.memory.receipts import ReceiptStore
    from anvil_serving.memory.transfer import Transfer
    from anvil_serving.memory.transfer_archive import preservation
    from tests.memory.test_transfer import Isolated
    from tests.memory.test_transfer_archive import _DOCUMENT, _approved, _archive

    adapter = Isolated()
    first, second = deepcopy(_DOCUMENT), deepcopy(_DOCUMENT)
    second['id'], second['original_text'] = 'note-2', 'Another approved note.'
    second['facts'], second['chunks'] = [], []
    documents = [first, second]
    adapter.raw = _archive(documents)
    adapter.plan['documents'] = _approved(documents)
    adapter.plan['content_sha256'] = preservation(adapter.raw, adapter.plan['source'], adapter.plan['documents'])['content_sha256']
    source, destination = adapter.policy.grants
    adapter.policy = replace(adapter.policy, grants=(replace(source, operations=source.operations | {'invalidate'}), destination))
    receipts = ReceiptStore(tmp_path, initialize=True)
    store = SimpleNamespace(receipts=receipts, snapshot=lambda:adapter.policy)
    service = Transfer(store, OWNER, adapter)
    copy = service.preview('selected')['receipt']
    assert service.confirm(copy)['status'] == 'verified_copy'
    monkeypatch.setattr(transfer, '_installed', lambda *_:service)
    adapter.retirement_supported = lambda:True
    adapter.retirement_proof = lambda _: 'a'*64
    current = {'source':{identity:{'revision':'r1', 'digest':digest} for identity, digest in adapter.plan['documents'].items()},
               'dependencies':[], 'destination_revision':'dest-r1', 'destination_content_sha256':adapter.plan['content_sha256']}
    adapter.retirement_state = lambda _:deepcopy(current)
    calls = []
    def partial(record, receipt, generation, deadline):
        calls.append(receipt)
        current['source'][next(iter(current['source']))]['revision'] = 'r2'
        raise TimeoutError
    adapter.retirement_invalidate = partial
    adapter.retirement_readback = lambda record, receipt, generation, deadline: {
        'receipt':receipt, 'status':'invalidated', 'source':{identity:item['revision'] for identity, item in current['source'].items()},
        'observations_current':True, 'query_verified':True}
    receipt = transfer.run_owner(store, OWNER, adapter.policy, retire_copy=copy)['receipt']
    assert transfer.run_owner(store, OWNER, adapter.policy, confirm=True, receipt=receipt)['status'] == 'unresolved'
    assert transfer.run_owner(store, OWNER, adapter.policy, confirm=True, receipt=receipt)['status'] == 'unresolved'
    assert receipts.show(receipt, actor=OWNER.subject)['status'] == 'unknown' and calls == [receipt]


def test_expiry_while_waiting_for_receipt_write_lock_keeps_unknown(moved, monkeypatch):
    service, _ = moved
    receipt = preview(moved)['receipt']
    service.adapter.lost_retirement_ack = True
    assert transfer.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=receipt)['status'] == 'unresolved'
    service.adapter.lost_retirement_ack = False
    original = service.receipts._checked_transaction
    def locked(connection, *, write=True):
        original(connection, write=write)
        if write:
            service.adapter.current = service.adapter.expires
    monkeypatch.setattr(service.receipts, '_checked_transaction', locked)
    assert transfer.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=receipt)['status'] == 'unresolved'
    assert service.receipts.show(receipt, actor=OWNER.subject)['status'] == 'unknown'


@pytest.mark.parametrize('callback', ['generation', 'snapshot'])
def test_authority_samples_clock_after_final_reads(moved, monkeypatch, callback):
    from anvil_serving.memory import plans
    service, copy_receipt = moved
    copy = dict(plans.load(service.receipts, copy_receipt), receipt=copy_receipt)
    adapter = service.adapter
    deadline = adapter.expires
    monkeypatch.setattr(service, '_check', lambda _:('generation1', deadline))
    if callback == 'generation':
        def generation():
            adapter.current = deadline
            return 'generation1'
        monkeypatch.setattr(adapter, 'generation', generation)
    else:
        original = service.store.snapshot
        calls = []
        def snapshot():
            result = original()
            calls.append(True)
            if len(calls) == 2:
                adapter.current = deadline
            return result
        monkeypatch.setattr(service.store, 'snapshot', snapshot)
    with pytest.raises(ValueError):
        retirement._authority(service, copy)


def test_expiry_in_final_proof_read_never_reports_retired(moved, monkeypatch):
    service, _ = moved
    receipt = preview(moved)['receipt']
    service.adapter.lost_retirement_ack = True
    assert transfer.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=receipt)['status'] == 'unresolved'
    service.adapter.lost_retirement_ack = False
    original = service.adapter.retirement_proof
    calls = []
    def expire(copy):
        calls.append(True)
        result = original(copy)
        if len(calls) == 3:
            service.adapter.current = service.adapter.expires
        return result
    monkeypatch.setattr(service.adapter, 'retirement_proof', expire)
    with pytest.raises(RetirementError):
        transfer.run_owner(service.store, OWNER, service.adapter.policy, confirm=True, receipt=receipt)
    assert len(calls) == 3
    assert service.receipts.show(receipt, actor=OWNER.subject)['status'] == 'applied'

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
        adapter.retirement_receipt = receipt
        if adapter.lost_retirement_ack:
            raise TimeoutError
    adapter.retirement_invalidate = invalidate
    def readback(record, receipt, generation, deadline):
        assert generation == adapter.generation() and adapter.now() < deadline
        if not adapter.retired or receipt != adapter.retirement_receipt:
            raise ValueError
        return {'receipt':receipt, 'status':'invalidated', 'source':{key:'source-v2' for key in record['state']['source']},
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

"""Separate, receipt-bound reversible retirement after a verified subset copy.

No deployed backend is assumed to support this operation. A qualified adapter
must atomically fence the exact source revisions, dependencies, destination,
policy, recovery proof and deadline with reversible invalidation. It must
provide independent readback and never implement this contract with deletion.
"""
from copy import deepcopy
from datetime import datetime
import re

from . import plans, transfer
from .policy import Principal, _utc, decide
from .receipts import Scope
from .recipes import _digest, _id
from .store import StoreError

_HASH = re.compile(r'[0-9a-f]{64}\Z')
_HOLD = {'status': 'held_for_recovery', 'verified_copy': True, 'source': 'unknown',
         'retirement_dispatched': False, 'missing': ['source_retire']}


class RetirementError(ValueError):
    """Retirement is unavailable, stale, or has an unresolved outcome."""


def _copy(store, actor, receipt):
    record = plans.load(store.receipts, receipt)
    if record.get('action') != 'transfer':
        raise ValueError
    plan = record['selection']
    transfer._validate(plan)
    scope = Scope(actor.subject, 'transfer', 'transfer-' + _digest(plan['destination']),
                  record['policy'], plan['destination_revision'], _digest(record))
    store.receipts.require_applied(receipt, scope)
    return record


def _service(store, actor, record):
    service = transfer._installed(store, actor, record['name'])
    if service is None:
        return None
    adapter = service.adapter
    supported = getattr(adapter, 'retirement_supported', None)
    if not callable(supported) or supported() is not True or adapter.recovered('source_retire') is not True:
        return None
    return service


def _scope(actor, record):
    return Scope(actor.subject, 'retirement', 'retire-' + _digest(record['copy']['selection']['source']),
                 record['policy'], _digest(record['state']['source']), _digest(record))


def _authority(service, copy):
    adapter = service.adapter
    generation, base_deadline = service._check(copy)
    deadline = base_deadline
    started = adapter.now()
    plan = copy['selection']
    actor = adapter.principal(plan['principal'])
    snapshot = service.store.snapshot()
    if (not _utc(started) or not isinstance(actor, Principal) or actor.subject != plan['principal']
            or actor.kind != 'human' or actor.authenticated is not True
            or adapter.recovered('source_retire') is not True or adapter.retirement_supported() is not True):
        raise ValueError
    permission = decide(snapshot, actor, plan['source'], 'invalidate', now=started)
    if not permission['allowed']:
        raise ValueError
    if permission['valid_until']:
        deadline = min(deadline, datetime.fromisoformat(permission['valid_until']))
    final_generation = adapter.generation()
    final_snapshot = service.store.snapshot()
    end = adapter.now()
    if (not _utc(end) or not started <= end < deadline or final_generation != generation
            or final_snapshot != snapshot):
        raise ValueError
    return generation, deadline, base_deadline, snapshot, started


def _check(service, copy, state=None, proof=None):
    adapter = service.adapter
    generation, deadline, base_deadline, snapshot, started = _authority(service, copy)
    plan = copy['selection']
    recovery = adapter.retirement_proof(deepcopy(copy))
    current = deepcopy(adapter.retirement_state(deepcopy(copy)))
    if (type(recovery) is not str or not _HASH.fullmatch(recovery)
            or type(current) is not dict or set(current) != {'source', 'dependencies', 'destination_revision', 'destination_content_sha256'}
            or type(current['source']) is not dict or set(current['source']) != set(plan['documents'])
            or current['dependencies'] != [] or not _id(current['destination_revision'])
            or current['destination_content_sha256'] != plan['content_sha256']):
        raise ValueError
    for identity, item in current['source'].items():
        if (type(item) is not dict or set(item) != {'revision', 'digest'} or not _id(item['revision'])
                or item['digest'] != plan['documents'][identity]):
            raise ValueError
    if (state is not None and current != state) or (proof is not None and recovery != proof):
        raise ValueError
    # Independent destination copy verification is not the state adapter's claim.
    if service.reconcile(copy['receipt'])['status'] != 'verified_copy':
        raise ValueError
    if service._check(copy) != (generation, base_deadline):
        raise ValueError
    if (adapter.retirement_proof(deepcopy(copy)) != recovery
            or deepcopy(adapter.retirement_state(deepcopy(copy))) != current
            or adapter.recovered('source_retire') is not True or adapter.retirement_supported() is not True
            or service.store.snapshot() != snapshot or adapter.generation() != generation):
        raise ValueError
    end = adapter.now()
    if not _utc(end) or not started <= end < deadline:
        raise ValueError
    return generation, deadline, current, recovery


def _preview(store, actor, copy_receipt, copy, service):
    copy = dict(copy, receipt=copy_receipt)
    # Existing copy scope does not include the convenience receipt field.
    verified = dict(copy); verified.pop('receipt')
    generation, deadline, state, proof = _check(service, copy)
    expires = min(int(deadline.timestamp()), int(store.receipts._now()) + 300)
    record = {'action':'retirement', 'copy_receipt':copy_receipt, 'copy':verified,
              'policy':copy['policy'], 'generation':generation, 'deadline':expires,
              'state':state, 'proof':proof}
    receipt = store.receipts.create(_scope(actor, record), expires_at=expires)
    plans.save(store.receipts, receipt, record)
    if _check(service, copy, state, proof) != (generation, deadline, state, proof) or store.receipts._now() >= expires:
        raise ValueError
    return {'status':'preview', 'receipt':receipt, 'copy_receipt':copy_receipt,
            'verified_copy':True, 'source':'retained', 'operation':'reversible_invalidation', 'expires_at':expires,
            'selection_digest':_digest(record), 'policy_revision':record['policy'],
            'source_revisions':[{'id':identity, 'revision':entry['revision'], 'digest':entry['digest']}
                                for identity, entry in sorted(state['source'].items())],
            'dependencies_digest':_digest(state['dependencies']), 'dependency_count':len(state['dependencies']),
            'destination_revision':state['destination_revision'],
            'destination_content_sha256':state['destination_content_sha256'], 'recovery_proof_sha256':proof}


def _confirm(store, actor, receipt, record, service):
    scope = _scope(actor, record)
    store.receipts._require_status(receipt, scope, 'preview')
    if store.receipts._now() >= record['deadline']:
        raise ValueError
    copy = dict(record['copy'], receipt=record['copy_receipt'])
    generation, deadline, _, _ = _check(service, copy, record['state'], record['proof'])
    if generation != record['generation']:
        raise ValueError
    deadline = min(deadline, datetime.fromtimestamp(record['deadline'], deadline.tzinfo))
    store.receipts.begin(receipt, scope)
    if store.receipts._now() >= record['deadline'] or service.adapter.now() >= deadline:
        store.receipts.reconcile(receipt, scope, outcome='not_applied')
        return {'status':'withheld', 'receipt':receipt, 'copy_receipt':record['copy_receipt'],
                'verified_copy':True, 'source':'unknown', 'retirement_dispatched':False}
    # The adapter must enforce these exact pins and deadline in the same atomic
    # transaction as invalidation; an exception cannot establish no write.
    service.adapter.retirement_invalidate(deepcopy(record), receipt, generation, deadline)
    return _reconcile(store, actor, receipt, record, service)


def _reconcile(store, actor, receipt, record, service):
    scope = _scope(actor, record)
    state = store.receipts.show(receipt, actor=actor.subject)['status']
    if state == 'unknown':
        store.receipts.require_unknown(receipt, scope)
    elif state == 'applied':
        store.receipts.require_applied(receipt, scope)
    else:
        raise ValueError
    copy = dict(record['copy'], receipt=record['copy_receipt'])
    generation, deadline, _, _, _ = _authority(service, copy)
    if (generation != record['generation'] or service.adapter.recovered('source_retire') is not True
            or service.adapter.retirement_supported() is not True
            or service.adapter.retirement_proof(deepcopy(copy)) != record['proof']):
        raise ValueError
    observed = deepcopy(service.adapter.retirement_readback(deepcopy(record), receipt, generation, deadline))
    expected = record['state']['source']
    if (type(observed) is not dict or set(observed) != {'receipt', 'source', 'status', 'observations_current', 'query_verified'}
            or observed['receipt'] != receipt or observed['status'] != 'invalidated'
            or observed['observations_current'] is not True or observed['query_verified'] is not True
            or type(observed['source']) is not dict or set(observed['source']) != set(expected)
            or any(not _id(revision) or revision == expected[identity]['revision']
                   for identity, revision in observed['source'].items())):
        raise ValueError
    if (service.reconcile(record['copy_receipt'])['status'] != 'verified_copy'
            or _authority(service, copy)[:2] != (generation, deadline)
            or service.adapter.retirement_proof(deepcopy(copy)) != record['proof']
            or service.adapter.recovered('source_retire') is not True):
        raise ValueError
    now = service.adapter.now()
    if not _utc(now) or now >= deadline:
        raise ValueError
    if state == 'unknown':
        def valid_at_commit():
            current = service.adapter.now()
            return _utc(current) and current < deadline
        store.receipts.reconcile(receipt, scope, outcome='applied', precommit=valid_at_commit)
    store.receipts.require_applied(receipt, scope)
    if (_authority(service, copy)[:2] != (generation, deadline)
            or service.adapter.retirement_proof(deepcopy(copy)) != record['proof']):
        raise ValueError
    now = service.adapter.now()
    if not _utc(now) or now >= deadline:
        raise ValueError
    return {'status':'retired', 'receipt':receipt, 'copy_receipt':record['copy_receipt'],
            'verified_copy':True, 'source':'invalidated', 'reversible':True}


def run_owner(store, actor, snapshot, *, copy_receipt=None, confirm=False, receipt=None):
    """Preview or confirm retirement, independently of the copy confirmation."""
    try:
        if (not isinstance(actor, Principal) or actor.kind != 'management' or actor.authenticated is not True
                or snapshot != store.snapshot() or type(confirm) is not bool):
            raise ValueError
        if confirm:
            if copy_receipt is not None or type(receipt) is not str:
                raise ValueError
            record = plans.load(store.receipts, receipt)
            if record.get('action') != 'retirement':
                raise ValueError
            copy = _copy(store, actor, record['copy_receipt'])
            if copy != record['copy']:
                raise ValueError
            receipt_state = store.receipts.show(receipt, actor=actor.subject)['status']
            if receipt_state not in {'preview', 'unknown'}:
                raise ValueError
            service = _service(store, actor, copy)
            if service is None:
                if receipt_state == 'unknown':
                    return {'status':'unresolved', 'receipt':receipt, 'verified_copy':True, 'source':'unknown'}
                return deepcopy(_HOLD)
            return (_reconcile(store, actor, receipt, record, service) if receipt_state == 'unknown'
                    else _confirm(store, actor, receipt, record, service))
        if receipt is not None or type(copy_receipt) is not str:
            raise ValueError
        copy = _copy(store, actor, copy_receipt)
        service = _service(store, actor, copy)
        if service is None:
            return deepcopy(_HOLD)
        return _preview(store, actor, copy_receipt, copy, service)
    except Exception:
        if (confirm and type(receipt) is str and isinstance(actor, Principal)
                and actor.kind == 'management' and actor.authenticated is True):
            try:
                if snapshot != store.snapshot():
                    raise ValueError
                record = plans.load(store.receipts, receipt)
                if (record.get('action') == 'retirement'
                        and store.receipts.show(receipt, actor=actor.subject)['status'] == 'unknown'):
                    store.receipts.require_unknown(receipt, _scope(actor, record))
                    return {'status':'unresolved', 'receipt':receipt,
                            'verified_copy':True, 'source':'unknown'}
            except Exception:
                pass
        raise RetirementError('retirement unavailable, stale, or unresolved') from None


def status(store, actor, receipt):
    """Return a content-free state without dispatching or retrying invalidation."""
    try:
        if not isinstance(actor, Principal) or actor.kind != 'management' or actor.authenticated is not True:
            raise ValueError
        if not plans._path(store.receipts, receipt).exists():
            return None
        record = plans.load(store.receipts, receipt)
        if record.get('action') != 'retirement':
            return None
        if _copy(store, actor, record['copy_receipt']) != record['copy']:
            raise ValueError
        receipt_state = store.receipts.show(receipt, actor=actor.subject)['status']
        store.receipts._require_status(receipt, _scope(actor, record), receipt_state)
        if receipt_state == 'applied':
            try:
                service = _service(store, actor, record['copy'])
                if service is not None:
                    return _reconcile(store, actor, receipt, record, service)
            except Exception:
                pass
        return {'status':'verification_unavailable' if receipt_state == 'applied' else receipt_state,
                'receipt':receipt, 'copy_receipt':record['copy_receipt'], 'verified_copy':True,
                'source':'unknown'}
    except Exception:
        raise StoreError('retirement status unavailable') from None

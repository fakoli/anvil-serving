"""Receipt-bound refresh of an already published, human-approved recipe.

The trusted authority must fence enablement, durable recipe approval, current
permissions, source and destination state atomically with refresh_retain. An
interactive session is neither supplied nor simulated by this service.
"""
from copy import deepcopy
from datetime import datetime, timezone

from . import plans, refresh_owner
from .policy import Principal, _utc, decide
from .proposal_store import ProposalStore, record_digest
from .publication import _checked, _scope
from .receipts import ReceiptStore
from .refresh_owner import admission
from .recipes import _FIELDS, _MAX_TEXT, _digest, _id, _ids, publication_scope


class RefreshError(ValueError):
    """A refresh is unavailable, stale, or has an unresolved outcome."""

    def __init__(self, message, *, receipt=None, dispatch_attempted=False):
        super().__init__(message)
        self.receipt = receipt
        self.dispatch_attempted = dispatch_attempted


def _stores(receipts, records):
    if not isinstance(receipts, ReceiptStore) or not isinstance(records, ProposalStore) or records.receipts is not receipts:
        raise ValueError


def _owner_receipt_status(receipt, store, management_actor):
    """Read the exact receipt state within verified historical owner custody."""
    try:
        if (not isinstance(management_actor, Principal) or management_actor.kind != 'management'
                or management_actor.authenticated is not True):
            raise ValueError
        records = ProposalStore(store.receipts)
        record = _checked(records, receipt)
        recipe, owner_receipt = record['refresh_recipe'], record['owner_receipt']
        plan = plans.load(store.receipts, owner_receipt)
        if (plan.get('action') != 'publication-control' or plan.get('disable') is not False
                or type(recipe) is not dict or recipe.get('id') != plan.get('name')
                or recipe.get('policy_revision') != plan.get('policy')
                or not _id(record.get('refresh_decision'))):
            raise ValueError
        store.receipts.require_applied(owner_receipt, refresh_owner._scope(management_actor, plan))
        projected = store.receipts.show(receipt, actor=record['actor'])
        store.receipts._require_status(receipt, _scope(record), projected['status'])
        return projected['status']
    except Exception:
        raise RefreshError('refresh receipt unavailable') from None


def inspect_owner(receipt, store, management_actor):
    """Acknowledge historical custody without projecting native settlement."""
    _owner_receipt_status(receipt, store, management_actor)
    return {'id': receipt, 'custody': 'historical', 'settlement': 'withheld'}


def _prior(receipt, receipts, records):
    previous = _checked(records, receipt)
    if previous.get('status') != 'approved' or previous.get('action') != 'publish':
        raise ValueError
    receipts.require_applied(receipt, _scope(previous))
    return previous


def _capabilities_available(authority):
    return all(authority.available(operation) is True for operation in ('source', 'publish', 'retain', 'detail'))


def _fence(authority, previous, recipe_pin, decision, *, check_destination):
    generation = authority.generation()
    now = authority.now()
    actor = authority.refresh_principal(deepcopy(previous))
    recipe = deepcopy(authority.recipe(previous['recipe_id']))
    deadline = authority.refresh_deadline(deepcopy(previous))
    fields = {'id', 'revision', 'source_bank', 'target_bank', 'source_ids', 'fields', 'audience',
              'transformation', 'transformation_digest', 'policy_revision', 'unattended'}
    if (not _id(generation) or not _utc(now) or not _utc(deadline) or now >= deadline
            or not isinstance(actor, Principal) or actor.kind != 'human' or actor.authenticated is not True
            or actor.subject != previous['actor'] or type(recipe) is not dict or set(recipe) != fields
            or recipe != recipe_pin or not _id(decision)
            or recipe['id'] != previous['recipe_id'] or recipe['source_bank'] != previous['source_bank']
            or recipe['target_bank'] != previous['target_bank'] or recipe['unattended'] is not True
            or not _ids(recipe['source_ids'], 128) or previous['source_id'] not in recipe['source_ids']
            or not _ids(recipe['fields'], len(_FIELDS)) or not recipe['fields'] or not set(recipe['fields']) <= _FIELDS
            or not _ids(recipe['audience'], 32) or not recipe['audience']
            or sorted(recipe['audience']) != previous['audience']
            or recipe['policy_revision'] != previous['policy_revision']
            or publication_scope(recipe, previous['source_id']) != previous['scope_digest']
            or authority.refresh_approved(deepcopy(recipe), deepcopy(previous), decision) is not True
            or authority.refresh_enabled(deepcopy(recipe)) is not True):
        raise ValueError
    snapshot = deepcopy(authority.snapshot())
    if snapshot.revision != previous['policy_revision']:
        raise ValueError
    target_ref = authority.grant_reference(actor, recipe['target_bank'], 'retain')
    detail_ref = authority.grant_reference(actor, recipe['target_bank'], 'detail')
    decisions = [decide(snapshot, actor, recipe['source_bank'], op, now=now) for op in ('source', 'publish')]
    decisions += [decide(snapshot, actor, recipe['target_bank'], op, now=now, grant_id=ref)
                  for op, ref in (('retain', target_ref), ('detail', detail_ref))]
    readers = deepcopy(authority.readers(actor, recipe['target_bank']))
    if (not all(item['allowed'] for item in decisions)
            or authority.recovered('retain') is not True
            or not _capabilities_available(authority)
            or authority.can_read(actor, recipe['source_bank'], previous['source_id']) is not True
            or authority.can_read(actor, recipe['target_bank'], previous['destination_id']) is not True
            or not _ids(readers, 32) or sorted(readers) != previous['audience']
            or authority.transformation_digest(recipe['transformation']) != recipe['transformation_digest']):
        raise ValueError
    candidates = deepcopy(authority.candidates(actor, recipe['source_bank'], recipe['id']))
    if not _ids(candidates, 128) or previous['source_id'] not in candidates:
        raise ValueError
    source = deepcopy(authority.source(actor, recipe['source_bank'], previous['source_id'], tuple(recipe['fields'])))
    if (type(source) is not dict or set(source) != {'revision', 'fields'} or not _id(source['revision'])
            or type(source['fields']) is not dict or set(source['fields']) != set(recipe['fields'])
            or any(type(value) is not str or len(value.encode()) > _MAX_TEXT for value in source['fields'].values())):
        raise ValueError
    text = authority.transform(recipe['transformation'], recipe['transformation_digest'], deepcopy(source['fields']))
    if (type(text) is not str or not text.strip() or len(text.encode()) > _MAX_TEXT
            or authority.screen(text) is not True):
        raise ValueError
    if check_destination:
        destination = deepcopy(authority.refresh_destination(deepcopy(previous)))
        if destination != {'id':previous['destination_id'], 'revision':previous['destination_revision'],
                           'text_digest':previous['destination_digest'], 'receipt':previous['id']}:
            raise ValueError
    # Re-read mutable adapter results before sampling the final generation/time.
    if (authority.refresh_principal(deepcopy(previous)) != actor or authority.recipe(recipe['id']) != recipe
            or authority.refresh_approved(deepcopy(recipe), deepcopy(previous), decision) is not True
            or authority.refresh_enabled(deepcopy(recipe)) is not True or authority.snapshot() != snapshot
            or authority.recovered('retain') is not True
            or authority.refresh_deadline(deepcopy(previous)) != deadline
            or authority.can_read(actor, recipe['source_bank'], previous['source_id']) is not True
            or authority.can_read(actor, recipe['target_bank'], previous['destination_id']) is not True
            or deepcopy(authority.readers(actor, recipe['target_bank'])) != readers
            or deepcopy(authority.candidates(actor, recipe['source_bank'], recipe['id'])) != candidates
            or deepcopy(authority.source(actor, recipe['source_bank'], previous['source_id'], tuple(recipe['fields']))) != source
            or authority.transformation_digest(recipe['transformation']) != recipe['transformation_digest']
            or authority.screen(text) is not True
            or not _capabilities_available(authority)):
        raise ValueError
    end_generation = authority.generation()
    end = authority.now()
    if (end_generation != generation or not _utc(end) or end < now or end >= deadline
            or any(item['valid_until'] is not None and end >= datetime.fromisoformat(item['valid_until']) for item in decisions)):
        raise ValueError
    effective_deadline = min([deadline] + [datetime.fromisoformat(item['valid_until'])
                                          for item in decisions if item['valid_until'] is not None])
    return generation, effective_deadline, source, text


def run(previous_receipt, authority, receipts, records, *, expires_at, owner_store, management_actor,
        recipe, decision, owner_receipt, admit_writer=None):
    """Refresh one existing copy; a changed in-scope source is required.

    The destination adapter's refresh_retain(new, prior, generation, deadline)
    must atomically recheck owner enablement, durable human decision, policy and
    object permissions, source revision, audience and prior destination CAS.
    It must persist the new receipt ID with its write. Unknown outcomes are
    never retried and must use reconcile.
    """
    receipt = None
    dispatch_attempted = False
    try:
        _stores(receipts, records)
        if owner_store.receipts is not receipts:
            raise ValueError
        if type(expires_at) is not int:
            raise ValueError
        receipt_expiry = datetime.fromtimestamp(expires_at, timezone.utc)
        recipe = deepcopy(recipe)
        with admission(owner_store, management_actor, recipe, decision, owner_receipt) as owner_expiry:
            if admit_writer is not None and admit_writer() is not True:
                raise ValueError
            previous = _prior(previous_receipt, receipts, records)
            generation, deadline, source, text = _fence(authority, previous, recipe, decision, check_destination=True)
            deadline = min(deadline, datetime.fromtimestamp(owner_expiry, timezone.utc), receipt_expiry)
            effective_expires_at = int(deadline.timestamp())
            if not _current(authority, deadline):
                raise ValueError
            source_digest, output_digest = _digest(source), _digest(text)
            if (source_digest, output_digest) == (previous['source_digest'], previous['output_digest']):
                return {'status':'unchanged', 'receipt':previous_receipt}
            if source['revision'] == previous['source_revision'] and source_digest != previous['source_digest']:
                raise ValueError
            record = {key:deepcopy(value) for key, value in previous.items()
                      if key not in {'id', 'status', 'digest', 'destination_revision', 'destination_digest', 'previous_receipt'}}
            record.update(source_revision=source['revision'], source_digest=source_digest, text=text,
                          output_digest=output_digest, previous_receipt=previous_receipt,
                          refresh_recipe=recipe, refresh_decision=decision, owner_receipt=owner_receipt)
            record['selection_digest'] = _digest({'previous':previous_receipt, 'scope':record['scope_digest'],
                                                   'source_revision':source['revision'], 'source_digest':source_digest,
                                                   'output_digest':output_digest, 'owner_receipt':owner_receipt,
                                                   'decision':decision})
            receipt = receipts.create(_scope(record), expires_at=effective_expires_at)
            record.update(id=receipt, status='pending')
            record['digest'] = record_digest(record)
            records.create(receipt, record)
            if admit_writer is not None and admit_writer() is not True:
                raise ValueError
            checked = _fence(authority, previous, recipe, decision, check_destination=True)
            if (checked[0] != generation or checked[2:] != (source, text)
                    or min(checked[1], datetime.fromtimestamp(owner_expiry, timezone.utc), receipt_expiry) != deadline):
                raise ValueError
            receipts.begin(receipt, _scope(record))
            try:
                retain = authority.refresh_retain
                if not callable(retain):
                    raise ValueError
                next_record, prior_record = deepcopy(record), deepcopy(previous)
                checked = _fence(authority, previous, recipe, decision, check_destination=True)
                if (checked[0] != generation or checked[2:] != (source, text)
                        or min(checked[1], datetime.fromtimestamp(owner_expiry, timezone.utc), receipt_expiry) != deadline
                        or not _current(authority, deadline, generation) or receipts._now() >= effective_expires_at
                        or (admit_writer is not None and admit_writer() is not True)):
                    raise ValueError
            except Exception:
                receipts.reconcile(receipt, _scope(record), outcome='not_applied')
                raise
            dispatch_attempted = True
            retain(next_record, prior_record, generation, deadline)
        return reconcile(receipt, authority, receipts, records, owner_store=owner_store, management_actor=management_actor,
                         admit_writer=admit_writer)
    except Exception:
        raise RefreshError('refresh unavailable, stale, or unresolved', receipt=receipt,
                           dispatch_attempted=dispatch_attempted) from None


def reconcile(receipt, authority, receipts, records, *, owner_store, management_actor, admit_writer=None):
    """Read back a dispatched copy; never dispatch or retry a write."""
    try:
        _stores(receipts, records)
        if owner_store.receipts is not receipts:
            raise ValueError
        record = _checked(records, receipt)
        with admission(owner_store, management_actor, record['refresh_recipe'], record['refresh_decision'], record['owner_receipt']) as owner_expiry:
            return _reconcile_locked(receipt, record, authority, receipts, records, owner_expiry, admit_writer)
    except Exception:
        raise RefreshError('refresh unavailable, stale, or unresolved') from None


def _reconcile_locked(receipt, record, authority, receipts, records, owner_expiry, admit_writer):
    try:
        current = _checked(records, receipt)
        if any(current[key] != record[key] for key in ('refresh_recipe', 'refresh_decision', 'owner_receipt')):
            raise ValueError
        record = current
        previous = _prior(record['previous_receipt'], receipts, records)
        if record['target_key'] != previous['target_key'] or record['destination_id'] != previous['destination_id']:
            raise ValueError
        state = receipts.show(receipt, actor=record['actor'])['status']
        if state not in {'unknown', 'applied'}:
            raise ValueError
        receipts._require_status(receipt, _scope(record), state)
        generation, deadline, source, text = _fence(authority, previous, record['refresh_recipe'], record['refresh_decision'], check_destination=False)
        deadline = min(deadline, datetime.fromtimestamp(owner_expiry, timezone.utc))

        def admitted():
            return ((admit_writer is None or admit_writer() is True)
                    and _current(authority, deadline, generation))

        if not admitted():
            raise ValueError
        if (source['revision'] != record['source_revision'] or _digest(source) != record['source_digest']
                or text != record['text'] or _digest(text) != record['output_digest']):
            raise ValueError
        observed = deepcopy(authority.refresh_readback(deepcopy(record), generation, deadline))
        if (type(observed) is not dict or set(observed) != {'id', 'revision', 'text', 'receipt', 'source_id', 'scope_digest'}
                or observed['id'] != record['destination_id'] or not _id(observed['revision'])
                or observed['revision'] == previous['destination_revision'] or observed['text'] != record['text']
                or observed['receipt'] != receipt or observed['source_id'] != record['source_id']
                or observed['scope_digest'] != record['scope_digest']):
            raise ValueError
        if not _same_fence(_fence(authority, previous, record['refresh_recipe'], record['refresh_decision'], check_destination=False), generation, deadline, source, text, owner_expiry):
            raise ValueError
        if not admitted():
            raise ValueError
        if record['status'] == 'pending':
            final = dict(record, status='approved', destination_revision=observed['revision'],
                         destination_digest=_digest(observed['text']))
            final['digest'] = record_digest(final)
            records.replace(receipt, record['digest'], final,
                            precommit=admitted)
            record = final
        elif (record['status'] != 'approved' or record['destination_revision'] != observed['revision']
              or record['destination_digest'] != _digest(observed['text'])):
            raise ValueError
        if state == 'unknown':
            if not admitted():
                raise ValueError
            receipts.reconcile(receipt, _scope(record), outcome='applied',
                               precommit=admitted)
        receipts.require_applied(receipt, _scope(record))
        if not _same_fence(_fence(authority, previous, record['refresh_recipe'], record['refresh_decision'], check_destination=False), generation, deadline, source, text, owner_expiry):
            raise ValueError
        if not admitted():
            raise ValueError
        return {'status':'applied', 'receipt':receipt, 'destination_id':record['destination_id'],
                'destination_revision':record['destination_revision']}
    except Exception:
        raise RefreshError('refresh unavailable, stale, or unresolved') from None


def _same_fence(current, generation, deadline, source, text, owner_expiry):
    return (current[0] == generation and current[2:] == (source, text)
            and min(current[1], datetime.fromtimestamp(owner_expiry, timezone.utc)) == deadline)


def _current(authority, deadline, generation=None):
    if authority.recovered('retain') is not True or not _capabilities_available(authority):
        return False
    if generation is not None and authority.generation() != generation:
        return False
    now = authority.now()
    return _utc(now) and now < deadline

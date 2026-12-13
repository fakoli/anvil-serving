"""Receipt-bound publication of reviewed recipe output.

The adapter is trusted infrastructure, not caller input. It must implement an
atomic, create-only retain fenced by the supplied generation and deadline, and
must read the exact destination revision from the authoritative backend.
"""
from contextlib import closing
from copy import deepcopy
import secrets

from .policy import Principal, _utc
from .proposal_store import ProposalStore, record_digest
from .receipts import ReceiptStore, Scope
from .recipes import _digest, _id, preview, publication_scope


class PublicationError(ValueError):
    """A publication is unavailable, stale, or has an unresolved outcome."""


def _scope(record):
    return Scope(record['actor'], 'publish', record['target_key'], record['policy_revision'],
                 record['source_revision'], record['selection_digest'])


def _checked(store, receipt_id):
    record = store.get(receipt_id)
    if record['id'] != receipt_id or record['digest'] != record_digest(record):
        raise ValueError
    return record


def _fence(authority, session, record):
    """Check coherent state and all current permissions before and after reads.

    `authorize` must independently verify the interactive reviewer, the exact
    approved selection, source revision and digest, audience, recipe, object
    visibility and both source publication and destination retain/detail rights.
    Its generation covers all those facts, and deadline is their earliest expiry.
    """
    generation = authority.generation()
    actor = authority.authenticate(session)
    recipe = deepcopy(authority.recipe(record['recipe_id']))
    deadline = authority.deadline(actor, recipe)
    now = authority.now()
    current = preview(record['recipe_id'], session, authority)
    matching = [item for item in current['items'] if item['source_id'] == record['source_id']]
    if (len(matching) != 1 or matching[0].get('status') not in {'new', 'changed', 'unchanged'}
            or matching[0].get('source_revision') != record['source_revision']
            or matching[0].get('source_digest') != record['source_digest']
            or matching[0].get('text') != record['text']
            or matching[0].get('output_digest') != record['output_digest']
            or matching[0].get('scope_digest') != record['scope_digest']
            or current['policy_revision'] != record['policy_revision']
            or current['audience'] != record['audience']
            or (record.get('status') != 'approved'
                and _digest({'preview': current, 'source_id': record['source_id']}) != record['selection_digest'])):
        raise ValueError
    if (not _id(generation) or not _utc(deadline) or not _utc(now) or now >= deadline
            or not isinstance(actor, Principal) or actor.kind != 'human' or actor.authenticated is not True
            or actor.subject != record['actor'] or authority.interactive(session) is not True
            or authority.is_assistant(session) is not False
            or publication_scope(recipe, record['source_id']) != record['scope_digest']
            or deepcopy(authority.lineage(actor, record['source_bank'], record['source_id'])) + [record['source_bank']] != record['lineage']
            or authority.reviewed(session, record['selection_digest']) is not True
            or authority.authorize(session, deepcopy(record)) is not True
            or authority.generation() != generation or authority.deadline(actor, recipe) != deadline):
        raise ValueError
    end = authority.now()
    if not _utc(end) or end < now or end >= deadline or authority.generation() != generation:
        raise ValueError
    return generation, deadline


def prepare(recipe_id, source_id, session, authority, receipts, records, *, expires_at):
    """Protect one human-reviewed exact preview and return its single-use receipt."""
    try:
        if not isinstance(receipts, ReceiptStore) or not isinstance(records, ProposalStore) or records.receipts is not receipts:
            raise ValueError
        view = preview(recipe_id, session, authority)
        rows = [row for row in view['items'] if row['source_id'] == source_id]
        if len(rows) != 1 or rows[0]['status'] not in {'new', 'changed'}:
            raise ValueError
        row = rows[0]
        # Existing destination edits are never overwritten; each approved copy is new.
        actor = authority.authenticate(session)
        recipe = deepcopy(authority.recipe(recipe_id))
        lineage = deepcopy(authority.lineage(actor, recipe['source_bank'], source_id))
        if (type(lineage) is not list or len(lineage) > 32
                or any(not _id(bank) for bank in lineage) or len(lineage) != len(set(lineage))
                or recipe['target_bank'] in lineage or recipe['target_bank'] == recipe['source_bank']):
            raise ValueError
        selection = _digest({'preview': view, 'source_id': source_id})
        if authority.reviewed(session, selection) is not True:
            raise ValueError
        target_key = 'pub-' + _digest([recipe['target_bank'], source_id])
        record = {'actor': actor.subject, 'action': 'publish', 'recipe_id': recipe_id,
                  'source_id': source_id, 'source_bank': recipe['source_bank'],
                  'source_revision': row['source_revision'], 'source_digest': row['source_digest'],
                  'target_bank': recipe['target_bank'], 'target_key': target_key,
                  'destination_id': 'pub-' + secrets.token_hex(16), 'text': row['text'],
                  'output_digest': row['output_digest'], 'scope_digest': row['scope_digest'],
                  'policy_revision': view['policy_revision'], 'audience': view['audience'],
                  'lineage': lineage + [recipe['source_bank']], 'selection_digest': selection}
        if len(record['lineage']) != len(set(record['lineage'])):
            raise ValueError
        _fence(authority, session, record)
        receipt_id = receipts.create(_scope(record), expires_at=expires_at)
        record.update(id=receipt_id, status='pending')
        record['digest'] = record_digest(record)
        records.create(receipt_id, record)
        return {'receipt': receipt_id, 'selection_digest': selection}
    except Exception:
        raise PublicationError('publication unavailable or stale') from None


def reconcile(receipt_id, session, authority, receipts, records):
    """Prove an exact write and complete its protected record; never dispatch."""
    try:
        record = _checked(records, receipt_id)
        scope = _scope(record)
        state = receipts.show(receipt_id, actor=record['actor'])['status']
        if state not in {'unknown', 'applied'}:
            raise ValueError
        generation, deadline = _fence(authority, session, record)
        observed = deepcopy(authority.readback(session, deepcopy(record), generation, deadline))
        if (type(observed) is not dict or set(observed) != {'id', 'revision', 'text', 'source_id', 'scope_digest'}
                or observed['id'] != record['destination_id'] or not _id(observed['revision'])
                or observed['text'] != record['text'] or observed['source_id'] != record['source_id']
                or observed['scope_digest'] != record['scope_digest']):
            raise ValueError
        if _fence(authority, session, record) != (generation, deadline):
            raise ValueError
        if record['status'] == 'pending':
            final = dict(record, status='approved', destination_revision=observed['revision'],
                         destination_digest=_digest(observed['text']))
            final['digest'] = record_digest(final)
            records.replace(receipt_id, record['digest'], final)
            record = final
        elif (record['status'] != 'approved' or record['destination_revision'] != observed['revision']
              or record['destination_digest'] != _digest(observed['text'])):
            raise ValueError
        if state == 'unknown':
            receipts.reconcile(receipt_id, scope, outcome='applied')
        receipts.require_applied(receipt_id, scope)
        if _fence(authority, session, record) != (generation, deadline):
            raise ValueError
        return {'receipt': receipt_id, 'status': 'applied', 'destination_id': record['destination_id'],
                'destination_revision': record['destination_revision'], 'unmanaged_copies': 'unknown'}
    except Exception:
        raise PublicationError('publication unavailable, stale, or unresolved') from None


def publish(receipt_id, session, authority, receipts, records):
    """Dispatch at most once; an uncertain result can only be reconciled."""
    try:
        record = _checked(records, receipt_id)
        if record['status'] != 'pending':
            raise ValueError
        generation, deadline = _fence(authority, session, record)
        receipts.begin(receipt_id, _scope(record))
        # The backend must reject an existing id and atomically enforce the
        # generation/deadline alongside this write. Exceptions mean unknown.
        authority.retain(session, deepcopy(record), generation, deadline)
    except Exception:
        raise PublicationError('publication unavailable, stale, or unresolved') from None
    return reconcile(receipt_id, session, authority, receipts, records)



def _require_unknown(receipts, receipt_id, scope):
    """Match all scope fields when the receipt API only exposes unknown status."""
    with closing(receipts._connect()) as connection:
        receipts._checked_transaction(connection, write=False)
        row = connection.execute(
            """SELECT 1 FROM receipts WHERE id = ? AND actor = ? AND action = ?
            AND target = ? AND policy_revision = ? AND target_revision = ?
            AND selection_digest = ? AND status = 'unknown'""",
            (receipt_id, scope.actor, scope.action, scope.target, scope.policy_revision,
             scope.target_revision, scope.selection_digest),
        ).fetchone()
        if row is None:
            raise ValueError

def impact(source_bank, source_id, session, authority, receipts, records):
    """List authorized managed copies after a change, including withdrawal.

    The protected index supplied by the adapter must be complete for the
    selected source and must change generation on updates; no unmanaged copies
    are inferred. Dispatched receipts with unknown outcomes are reported as
    unresolved, whether their record is pending or partially finalized; a
    prepared-only receipt is not a downstream copy. Rows contain no content.
    Each receipt and each copy permission are rechecked before disclosure.
    The trusted impact_deadline callback returns the earliest UTC expiry for
    session/source impact authorization when record is None, or for that copy
    and session otherwise. It is independent of the withdrawn source read grant.
    Generation must cover impact authorization, visibility and index changes;
    deadlines account for expiry that does not itself change generation.
    """
    try:
        generation = authority.generation()
        if not _id(generation) or not _id(source_bank) or not _id(source_id):
            raise ValueError
        started = authority.now()
        session_deadline = authority.impact_deadline(session, source_bank, source_id, None)
        if (not _utc(started) or not _utc(session_deadline) or started >= session_deadline
                or authority.impact_allowed(session, source_bank, source_id) is not True):
            raise ValueError
        ids = deepcopy(authority.impact_ids(source_bank, source_id))
        if type(ids) is not list or len(ids) > 128 or len(ids) != len(set(ids)):
            raise ValueError
        items = []
        visible_records = []
        copy_deadlines = []
        for receipt_id in ids:
            record = _checked(records, receipt_id)
            if record['source_bank'] != source_bank or record['source_id'] != source_id:
                raise ValueError
            state = receipts.show(receipt_id, actor=record['actor'])['status']
            if record['status'] == 'pending' and state in {'preview', 'not_applied', 'stale'}:
                continue
            if state == 'unknown' and record['status'] in {'pending', 'approved'}:
                _require_unknown(receipts, receipt_id, _scope(record))
                disposition = 'unresolved'
            elif state == 'applied' and record['status'] == 'approved':
                receipts.require_applied(receipt_id, _scope(record))
                disposition = 'applied'
            else:
                raise ValueError
            deadline = authority.impact_deadline(session, source_bank, source_id, deepcopy(record))
            if not _utc(deadline) or started >= deadline or authority.impact_visible(session, deepcopy(record)) is not True:
                raise ValueError
            visible_records.append(record)
            copy_deadlines.append(deadline)
            items.append({'receipt': receipt_id, 'target_bank': record['target_bank'],
                          'destination_id': record['destination_id'], 'decision_required': True,
                          'status': disposition})
        # Reauthorize every row after all protected reads, so a later read cannot
        # invalidate an earlier copy's permission before it is disclosed.
        if (authority.impact_allowed(session, source_bank, source_id) is not True
                or any(authority.impact_visible(session, deepcopy(record)) is not True
                       for record in visible_records)
                or authority.impact_allowed(session, source_bank, source_id) is not True
                or authority.impact_deadline(session, source_bank, source_id, None) != session_deadline
                or any(authority.impact_deadline(session, source_bank, source_id, deepcopy(record)) != deadline
                       for record, deadline in zip(visible_records, copy_deadlines))):
            raise ValueError
        final_generation = authority.generation()
        finished = authority.now()
        if (not _utc(finished) or finished < started or finished >= session_deadline
                or any(finished >= deadline for deadline in copy_deadlines)
                or final_generation != generation):
            raise ValueError
        return {'items': items, 'unmanaged_copies': 'unknown'}
    except Exception:
        raise PublicationError('publication impact unavailable') from None

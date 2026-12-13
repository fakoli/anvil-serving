"""Publish an exact human-approved lesson with protected retain and readback.

The authority is trusted installed infrastructure, never an assistant-supplied
adapter. Its generation covers session, source, destination, visibility and
policy changes. retain() must atomically check that generation and deadline,
create only the bound destination ID, and retain only the supplied text and
minimal provenance. readback() must use an independently authorized reader.
"""
from copy import deepcopy
from datetime import datetime, timezone
import re

from . import plans
from .policy import Principal, _utc, decide
from .receipts import ReceiptStore, Scope
from .recipes import _digest, _id

_HASH = re.compile(r'[0-9a-f]{64}\Z')


class LessonPublicationError(ValueError):
    """The approved lesson is unavailable, stale, or has an unknown outcome."""


def _scope(record):
    return Scope(record['reviewer'], 'lesson-publish', record['target_key'], record['policy_revision'],
                 record['proposal_digest'], _digest(record))


def _fence(proposal_id, session, proposals, authority, expected=None):
    generation = authority.generation()
    now = authority.now()
    snapshot = authority.snapshot()
    actor = authority.authenticate(session)
    # ProposalService.use checks the actual durable approval, its applied
    # decision receipt, interactive reviewer, author binding and source.
    approved = proposals.use(session, proposal_id)
    proposal = proposals.store.get(proposal_id)
    if (not _id(generation) or not _utc(now) or not isinstance(actor, Principal)
            or actor.kind != 'human' or actor.authenticated is not True
            or authority.interactive(session) is not True or authority.is_assistant(session) is not False
            or proposal.get('status') != 'approved' or proposal.get('reviewer') != actor.subject
            or proposal.get('action') != 'publish' or approved['action'] != 'publish'
            or authority.recovered('retain') is not True or authority.available('retain') is not True
            or proposals.authority.snapshot() != snapshot):
        raise ValueError
    deadline = authority.deadline(session, deepcopy(approved))
    if not _utc(deadline) or now >= deadline:
        raise ValueError
    audience = authority.readers(actor, approved['target_bank'])
    if (type(audience) is not list or not audience or len(audience) > 32
            or any(not _id(value) for value in audience) or len(set(audience)) != len(audience)
            or sorted(audience) != sorted(approved['audience'])
            or authority.can_read(actor, approved['target_bank']) is not True):
        raise ValueError
    for operation in ('retain', 'detail'):
        reference = authority.grant_reference(actor, approved['target_bank'], operation)
        decision = decide(snapshot, actor, approved['target_bank'], operation, now=now, grant_id=reference)
        if not decision['allowed']:
            raise ValueError
        if decision['valid_until']:
            deadline = min(deadline, datetime.fromisoformat(decision['valid_until']))
    record = {'proposal_id': proposal_id, 'proposal_digest': proposal['digest'], 'reviewer': actor.subject,
              'target_bank': approved['target_bank'], 'audience': sorted(audience),
              'text': approved['reviewed_text'], 'source_revision': approved['source_revision'],
              'source_digest': approved['source_digest'], 'policy_revision': snapshot.revision,
              'generation': generation, 'deadline': deadline.isoformat(),
              'target_key': 'lesson-' + _digest([proposal_id, approved['target_bank']]),
              'destination_id': 'lesson-' + _digest([proposal_id, proposal['digest']])[:32]}
    if (type(record['proposal_digest']) is not str or not _HASH.fullmatch(record['proposal_digest'])
            or not _id(snapshot.revision) or not _id(record['target_bank']) or not _id(record['source_revision'])
            or type(record['source_digest']) is not str or not _HASH.fullmatch(record['source_digest'])
            or type(record['text']) is not str or not record['text'].strip()
            or len(record['text'].encode('utf-8')) > 16384 or expected is not None and record != expected):
        raise ValueError
    # Each independent callback can observe a change. Never carry a stale
    # authorization across the return, even if no policy revision changed.
    end = authority.now()
    if (not _utc(end) or not now <= end < deadline or authority.generation() != generation
            or authority.snapshot() != snapshot or proposals.authority.snapshot() != snapshot or authority.authenticate(session) != actor
            or authority.interactive(session) is not True or authority.is_assistant(session) is not False
            or authority.recovered('retain') is not True or authority.available('retain') is not True
            or authority.readers(actor, approved['target_bank']) != audience
            or authority.can_read(actor, approved['target_bank']) is not True
            or proposals.use(session, proposal_id) != approved or proposals.store.get(proposal_id) != proposal):
        raise ValueError
    end2 = authority.now()
    if not _utc(end2) or not end <= end2 < deadline or authority.generation() != generation:
        raise ValueError
    final = authority.now()
    if not _utc(final) or not end2 <= final < deadline:
        raise ValueError
    return record, generation, deadline


def prepare(proposal_id, session, proposals, authority, receipts, *, expires_at):
    """Preview exactly one already-approved lesson; no native write is sent."""
    try:
        if not _id(proposal_id) or not isinstance(receipts, ReceiptStore) or proposals.receipts is not receipts:
            raise ValueError
        actor = authority.authenticate(session)
        if (not isinstance(actor, Principal) or actor.kind != 'human' or actor.authenticated is not True
                or authority.interactive(session) is not True or authority.is_assistant(session) is not False):
            raise ValueError
        approved = proposals.use(session, proposal_id)
        if approved['action'] != 'publish' or proposals.store.get(proposal_id).get('reviewer') != actor.subject:
            raise ValueError
        if authority.recovered('retain') is not True:
            return {'status': 'held_for_recovery', 'missing': ['retain'], 'applied': False}
        record, generation, deadline = _fence(proposal_id, session, proposals, authority)
        existing = authority.destination(session, record['target_bank'], record['destination_id'], generation, deadline)
        if existing is not None or _fence(proposal_id, session, proposals, authority, record)[1:] != (generation, deadline):
            raise ValueError
        if type(expires_at) is not int or expires_at > int(deadline.timestamp()):
            raise ValueError
        receipt = receipts.create(_scope(record), expires_at=expires_at)
        plans.save(receipts, receipt, record)
        if _fence(proposal_id, session, proposals, authority, record)[1:] != (generation, deadline):
            raise ValueError
        return {'status': 'preview', 'receipt': receipt, 'applied': False}
    except Exception:
        raise LessonPublicationError('lesson publication unavailable or stale') from None


def reconcile(receipt, session, proposals, authority, receipts):
    """Read back an unknown write; never send another retain."""
    try:
        record = plans.load(receipts, receipt)
        _, generation, deadline = _fence(record['proposal_id'], session, proposals, authority, record)
        scope = _scope(record)
        state = receipts.show(receipt, actor=record['reviewer'])['status']
        if state == 'unknown':
            receipts.require_unknown(receipt, scope)
        else:
            receipts.require_applied(receipt, scope)
        observed = authority.readback(session, record['target_bank'], record['destination_id'], generation, deadline)
        if (type(observed) is not dict or set(observed) != {'id', 'revision', 'text', 'proposal_id'}
                or observed['id'] != record['destination_id'] or not _id(observed['revision'])
                or observed['text'] != record['text'] or observed['proposal_id'] != record['proposal_id']
                or _fence(record['proposal_id'], session, proposals, authority, record)[1:] != (generation, deadline)):
            raise ValueError
        if state == 'unknown':
            receipts.reconcile(receipt, scope, outcome='applied')
        receipts.require_applied(receipt, scope)
        if _fence(record['proposal_id'], session, proposals, authority, record)[1:] != (generation, deadline):
            raise ValueError
        return {'status': 'applied', 'receipt': receipt, 'destination_id': record['destination_id'],
                'destination_revision': observed['revision'], 'unmanaged_copies': 'unknown'}
    except Exception:
        raise LessonPublicationError('lesson publication unavailable, stale, or unresolved') from None


def publish(receipt, session, proposals, authority, receipts):
    """Consume a receipt and dispatch once; reconcile uncertain outcomes only."""
    try:
        record = plans.load(receipts, receipt)
        _, generation, deadline = _fence(record['proposal_id'], session, proposals, authority, record)
        if authority.destination(session, record['target_bank'], record['destination_id'], generation, deadline) is not None:
            raise ValueError
        if _fence(record['proposal_id'], session, proposals, authority, record)[1:] != (generation, deadline):
            raise ValueError
        receipts.begin(receipt, _scope(record))
        try:
            if _fence(record['proposal_id'], session, proposals, authority, record)[1:] != (generation, deadline):
                raise ValueError
            receipts.require_unknown(receipt, _scope(record))
            receipt_state = receipts.show(receipt, actor=record['reviewer'])
            if receipt_state['status'] != 'unknown' or type(receipt_state['expires_at']) is not int:
                raise ValueError
            retain_deadline = min(deadline, datetime.fromtimestamp(receipt_state['expires_at'], timezone.utc))
            now = authority.now()
            if not _utc(now) or now >= retain_deadline or receipts._now() >= receipt_state['expires_at']:
                raise ValueError
        except Exception:
            receipts.reconcile(receipt, _scope(record), outcome='not_applied')
            raise
        authority.retain(session, record['target_bank'], record['destination_id'], record['text'],
                         record['proposal_id'], generation, retain_deadline)
    except Exception:
        raise LessonPublicationError('lesson publication unavailable, stale, or unresolved') from None
    return reconcile(receipt, session, proposals, authority, receipts)

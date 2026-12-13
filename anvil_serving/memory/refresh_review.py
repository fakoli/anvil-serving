"""Publish an exact human-approved lesson with protected retain and readback.

The authority is trusted installed infrastructure, never an assistant-supplied
adapter. Its generation covers session, source, destination, visibility and
policy changes. retain() must atomically check that generation and deadline,
invoke the supplied guard immediately before writing under that fence,
create only the bound destination ID, and retain only the supplied text and
minimal provenance. readback() must use an independently authorized reader.
"""
from contextlib import suppress
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import re

from . import plans
from .policy import Principal, _utc, decide
from .receipts import ReceiptError, ReceiptStore, Scope
from .recipes import _digest, _id

_HASH = re.compile(r'[0-9a-f]{64}\Z')


class LessonPublicationError(ValueError):
    """The approved lesson is unavailable, stale, or has an unknown outcome."""


def _scope(plan):
    record = plan['record']
    return Scope(record['reviewer'], 'lesson-publish', record['target_key'], record['policy_revision'],
                 record['proposal_digest'], _digest(plan))


def _fence(proposal_id, session, proposals, authority, expected=None, *, recovery_ready=True):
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
            or (authority.recovered('retain') is True) != recovery_ready
            or (recovery_ready and authority.available('retain') is not True)
            or proposals.authority.snapshot() != snapshot):
        raise ValueError
    authority_deadline = authority.deadline(session, deepcopy(approved))
    if not _utc(authority_deadline) or now >= authority_deadline:
        raise ValueError
    deadline = authority_deadline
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
    reviewed_text = approved['reviewed_text']
    if type(reviewed_text) is not str or not reviewed_text.strip() or len(reviewed_text.encode()) > 16384:
        raise ValueError
    record = {'proposal_id': proposal_id, 'proposal_digest': proposal['digest'], 'reviewer': actor.subject,
              'target_bank': approved['target_bank'], 'audience': sorted(audience),
              'text_sha256': sha256(reviewed_text.encode()).hexdigest(),
              'source_revision': approved['source_revision'], 'source_digest': approved['source_digest'],
              'policy_revision': snapshot.revision,
              'target_key': 'lesson-' + _digest([proposal_id, approved['target_bank']]),
              'destination_id': 'lesson-' + _digest([proposal_id, proposal['digest']])[:32]}
    if (type(record['proposal_digest']) is not str or not _HASH.fullmatch(record['proposal_digest'])
            or not _id(snapshot.revision) or not _id(record['target_bank']) or not _id(record['source_revision'])
            or type(record['source_digest']) is not str or not _HASH.fullmatch(record['source_digest'])
            or (expected is not None and record != expected)):
        raise ValueError
    # Each independent callback can observe a change. Never carry a stale
    # authorization across the return, even if no policy revision changed.
    end = authority.now()
    if (not _utc(end) or not now <= end < deadline
            or proposals.use(session, proposal_id) != approved or proposals.store.get(proposal_id) != proposal
            or authority.generation() != generation or authority.snapshot() != snapshot or proposals.authority.snapshot() != snapshot or authority.authenticate(session) != actor
            or authority.interactive(session) is not True or authority.is_assistant(session) is not False
            or (authority.recovered('retain') is True) != recovery_ready
            or (recovery_ready and authority.available('retain') is not True)
            or authority.readers(actor, approved['target_bank']) != audience
            or authority.can_read(actor, approved['target_bank']) is not True
            or authority.deadline(session, deepcopy(approved)) != authority_deadline):
        raise ValueError
    end2 = authority.now()
    if not _utc(end2) or not end <= end2 < deadline or authority.generation() != generation:
        raise ValueError
    final = authority.now()
    if not _utc(final) or not end2 <= final < deadline:
        raise ValueError
    return record, generation, deadline, reviewed_text


def prepare(proposal_id, session, proposals, authority, receipts, *, expires_at):
    """Preview exactly one already-approved lesson; no native write is sent."""
    try:
        if not _id(proposal_id) or not isinstance(receipts, ReceiptStore) or proposals.receipts is not receipts:
            raise ValueError
        ready = authority.recovered('retain') is True
        record, generation, deadline, _ = _fence(proposal_id, session, proposals, authority, recovery_ready=ready)
        if not ready:
            return {'status': 'held_for_recovery', 'missing': ['retain'], 'applied': False}
        existing = authority.destination(session, record['target_bank'], record['destination_id'], generation, deadline)
        if existing is not None or _fence(proposal_id, session, proposals, authority, record)[1:3] != (generation, deadline):
            raise ValueError
        if type(expires_at) is not int:
            raise ValueError
        plan = {'record': record, 'preview_generation': generation}
        receipt = receipts.create(_scope(plan), expires_at=min(expires_at, int(deadline.timestamp())))
        plans.save(receipts, receipt, plan)
        if _fence(proposal_id, session, proposals, authority, record)[1:3] != (generation, deadline):
            raise ValueError
        return {'status': 'preview', 'receipt': receipt, 'applied': False}
    except Exception:
        raise LessonPublicationError('lesson publication unavailable or stale') from None


def recovery_ready(proposal_id, session, proposals, authority, *, observe=None):
    """Check recovery under the same current destination authority as preview."""
    ready = authority.recovered('retain') is True
    _, generation, deadline, _ = _fence(proposal_id, session, proposals, authority, recovery_ready=ready)
    if observe is not None:
        observe(generation, deadline)
    return ready


def _plan(receipts, receipt):
    plan = plans.load(receipts, receipt)
    if (type(plan) is not dict or set(plan) != {'record', 'preview_generation'}
            or type(plan['record']) is not dict or not _id(plan['preview_generation'])):
        raise ValueError
    return plan


def _readback(session, authority, record, generation, deadline):
    observed = authority.readback(session, record['target_bank'], record['destination_id'], generation, deadline)
    if (type(observed) is not dict or set(observed) != {'id', 'revision', 'text', 'proposal_id'}
            or observed['id'] != record['destination_id'] or not _id(observed['revision'])
            or type(observed['text']) is not str or len(observed['text']) > 16384
            or sha256(observed['text'].encode()).hexdigest() != record['text_sha256']
            or observed['proposal_id'] != record['proposal_id']):
        raise ValueError
    return observed['revision']


def status(receipt, proposal_id, session, proposals, authority, receipts, *, observe=None):
    """Project the current job state without mutating the receipt or returning IDs."""
    plan = _plan(receipts, receipt)
    record = plan['record']
    if record['proposal_id'] != proposal_id:
        raise ValueError
    _, generation, deadline, _ = _fence(proposal_id, session, proposals, authority, record)
    scope = _scope(plan)
    observed_receipt = receipts.show(receipt, actor=record['reviewer'])
    state = observed_receipt['status']
    if (state not in {'preview', 'unknown', 'applied', 'not_applied'}
            or (state == 'preview' and receipts._now() >= observed_receipt['expires_at'])):
        raise ValueError
    receipts._require_status(receipt, scope, state)
    if state == 'applied':
        _readback(session, authority, record, generation, deadline)
    else:
        existing = authority.destination(session, record['target_bank'], record['destination_id'], generation, deadline)
        if state in {'preview', 'not_applied'} and existing is not None:
            raise ValueError
    receipts._require_status(receipt, scope, state)
    if _fence(proposal_id, session, proposals, authority, record)[1:3] != (generation, deadline):
        raise ValueError
    if state == 'preview' and receipts._now() >= observed_receipt['expires_at']:
        raise ValueError
    if observe is not None:
        observe(generation, deadline, observed_receipt['expires_at'] if state == 'preview' else None)
    return state


def reconcile(receipt, session, proposals, authority, receipts, *,
              native_admission=None, expected_proposal_id=None, observe=None):
    """Read back an unknown write; never send another retain."""
    try:
        plan = _plan(receipts, receipt)
        record = plan['record']
        proposal_id = record['proposal_id']
        if expected_proposal_id is not None and proposal_id != expected_proposal_id:
            raise ValueError
        _, generation, deadline, _ = _fence(proposal_id, session, proposals, authority, record)
        scope = _scope(plan)
        state = receipts.show(receipt, actor=record['reviewer'])['status']
        if state == 'unknown':
            receipts.require_unknown(receipt, scope)
        else:
            receipts.require_applied(receipt, scope)

        def recheck():
            if _fence(proposal_id, session, proposals, authority, record)[1:3] != (generation, deadline):
                raise ValueError
            return True

        def precommit():
            # No receipt reads under the write lock. The full preflight fixed
            # the scope; the generation now guards the verified destination.
            if native_admission is not None:
                native_admission()
            actor = authority.authenticate(session)
            if (not isinstance(actor, Principal) or actor.kind != 'human' or actor.authenticated is not True
                    or actor.subject != record['reviewer'] or authority.interactive(session) is not True
                    or authority.is_assistant(session) is not False
                    or authority.recovered('retain') is not True or authority.available('retain') is not True
                    or authority.can_read(actor, record['target_bank']) is not True):
                return False
            current_generation = authority.generation()
            now = authority.now()
            return current_generation == generation and _utc(now) and now < deadline

        revision = _readback(session, authority, record, generation, deadline)
        if state == 'unknown':
            recheck()
            try:
                receipts.reconcile(receipt, scope, outcome='applied', precommit=precommit)
            except ReceiptError:
                # A concurrent authorized settlement may have applied it.
                receipts.require_applied(receipt, scope)
        receipts.require_applied(receipt, scope)
        recheck()
        if observe is not None:
            observe(generation, deadline)
        return {'status': 'applied', 'receipt': receipt, 'destination_id': record['destination_id'],
                'destination_revision': revision, 'unmanaged_copies': 'unknown'}
    except Exception:
        raise LessonPublicationError('lesson publication unavailable, stale, or unresolved') from None


def publish(receipt, session, proposals, authority, receipts, *, native_admission=None):
    """Consume a receipt and dispatch once; reconcile uncertain outcomes only."""
    try:
        plan = _plan(receipts, receipt)
        record = plan['record']
        proposal_id = record['proposal_id']
        _, generation, deadline, text = _fence(proposal_id, session, proposals, authority, record)
        if generation != plan['preview_generation'] or authority.destination(
                session, record['target_bank'], record['destination_id'], generation, deadline) is not None:
            raise ValueError

        def recheck():
            if _fence(proposal_id, session, proposals, authority, record)[1:3] != (generation, deadline):
                raise ValueError

        recheck()
        scope = _scope(plan)
        receipts.begin(receipt, scope)
        try:
            receipts.require_unknown(receipt, scope)
            receipt_state = receipts.show(receipt, actor=record['reviewer'])
            if receipt_state['status'] != 'unknown' or type(receipt_state['expires_at']) is not int:
                raise ValueError
            retain_deadline = min(deadline, datetime.fromtimestamp(receipt_state['expires_at'], timezone.utc))

            def retain_guard():
                # The writer checks its own generation under its native write
                # fence. Recheck the separate proposal authority without calling
                # back into that writer while it holds the fence.
                approved = proposals.use(session, proposal_id)
                digest = proposals.store.get(proposal_id)['digest']
                now = proposals.authority.now()
                if (digest != record['proposal_digest']
                        or approved['reviewed_text'] != text
                        or not _utc(now) or now >= retain_deadline
                        or receipts._now() >= receipt_state['expires_at']):
                    raise ValueError
                return True

            recheck()
            retain_guard()
        except Exception:
            # If custody is unavailable, the receipt remains unknown and the
            # original preflight failure still stops the dispatch.
            with suppress(ReceiptError):
                receipts.reconcile(receipt, scope, outcome='not_applied')
            raise
        authority.retain(session, record['target_bank'], record['destination_id'], text,
                         proposal_id, generation, retain_deadline, guard=retain_guard)
    except Exception:
        raise LessonPublicationError('lesson publication unavailable, stale, or unresolved') from None
    return reconcile(receipt, session, proposals, authority, receipts, native_admission=native_admission)

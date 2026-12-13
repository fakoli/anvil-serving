"""Create an empty role bank from a protected, human-reviewed template.

The installed owner transport is metadata-only. A separately qualified writer
must call the supplied precommit guard under the same lock as authority, source,
screening and create-only write. Absent that capability this holds.
Its review_current must independently revalidate the original author binding,
reviewer, source revision and digest, object access and proposal audience; its
screen must positively classify the entire template as safe to reuse. Its
generation covers authority, review and policy changes, and readback must be
independent of the create acknowledgment. The adapter must not issue keys or
grants and must never adopt an existing backend bank.
"""
from copy import deepcopy
from datetime import datetime, timezone
import json
import re
import secrets
import unicodedata

from . import plans
from .policy import Bank, _utc, decide
from .proposal_store import ProposalStore, record_digest
from .proposals import _digest, _seal
from .receipts import Scope
from .store import StoreError, _hash

_IDENTIFIER = re.compile(r'[0-9a-f]{32}\Z')
_SENSITIVE = re.compile(r'(?i)(?:\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|https?://|\b(?:password|secret|api[_ -]?key|bearer|private[_ -]?key)\b)')


class _ReviewRequired(ValueError):
    pass


def _definition(text):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError
            result[key] = value
        return result
    value = json.loads(text, object_pairs_hook=unique)
    if (type(value) is not dict or set(value) != {'schema', 'instructions', 'questions'}
            or value['schema'] != 'anvil-role-template/v1'
            or type(value['questions']) is not list or not 1 <= len(value['questions']) <= 16):
        raise ValueError
    for item in [value['instructions'], *value['questions']]:
        if (type(item) is not str or not item.strip() or len(item.encode('utf-8')) > 2048
                or any(unicodedata.category(c) in {'Cc', 'Cf'} and c not in '\n\t' for c in item) or _SENSITIVE.search(item)):
            raise ValueError
    if len(set(value['questions'])) != len(value['questions']):
        raise ValueError
    return value


def _review(store, snapshot, template_id, writer, *, confirmation_guard=lambda: None):
    from .owner import _subject
    if type(template_id) is not str or not _IDENTIFIER.fullmatch(template_id):
        raise ValueError
    record = ProposalStore(store.receipts).get(template_id)
    if (record.get('id') != template_id or record.get('digest') != record_digest(record)
            or record.get('status') != 'approved' or record.get('action') != 'publish'):
        raise ValueError
    original = {key:value for key, value in record.items()
                if key not in {'reviewer', 'reviewed_text', 'receipt', 'receipt_scope', 'digest'}}
    original['status'] = 'pending'
    original = _seal(original)
    scope = Scope(**record['receipt_scope'])
    expected = Scope(record['reviewer'], 'proposal-approved', template_id, snapshot.revision,
                     original['digest'], _digest({'proposal_digest':original['digest'], 'decision':'approved',
                                                  'reviewed_text':record['reviewed_text']}))
    if scope != expected:
        raise ValueError
    store.receipts.require_applied(record['receipt'], scope)
    document = store._document()
    author = _subject(document, snapshot, record['author'])
    if (author.subject, author.kind) != (record['author'], record['author_kind']):
        raise ValueError
    reviewer = _subject(document, snapshot, record['reviewer'])
    if reviewer.kind != 'human' or reviewer.authenticated is not True:
        raise ValueError
    now = writer.now()
    if not _utc(now):
        raise ValueError
    decisions = [decide(snapshot, reviewer, bank, operation, now=now,
                        grant_id=writer.grant_reference(reviewer, bank, operation))
                 for bank, operation in ((record['source_bank'], 'source'),
                                         (record['source_bank'], 'publish'),
                                         (record['target_bank'], 'publish'))]
    decisions.append(decide(snapshot, author, record['source_bank'], 'source', now=now,
                            grant_id=record['source_grant_id']))
    if not all(item['allowed'] for item in decisions):
        raise ValueError
    base_deadline = writer.deadline()
    if not _utc(base_deadline):
        raise ValueError
    deadline = base_deadline
    for item in decisions:
        if item['valid_until'] is not None:
            deadline = min(deadline, datetime.fromisoformat(item['valid_until']))

    def check_review():
        confirmation_guard()
        if writer.review_current(deepcopy(record), reviewer, snapshot) is not True:
            raise ValueError
        current = writer.deadline()
        end = writer.now()
        if not _utc(current) or current != base_deadline or not _utc(end) or not now <= end < deadline:
            raise ValueError
        confirmation_guard()

    check_review()
    try:
        definition = _definition(record['reviewed_text'])
    except (ValueError, TypeError, KeyError):
        check_review()
        raise _ReviewRequired from None
    safe = writer.screen(deepcopy(definition))
    check_review()
    if safe is not True:
        raise _ReviewRequired
    return definition, record['digest'], reviewer.subject, deadline


def _scope(actor, plan):
    return Scope(actor.subject, 'role-create', 'role-template-' + plan['template'],
                 plan['policy'], plan['bank'], _hash(plan))


def _guard(store, snapshot, plan, writer, generation, deadline, definition, *, require_absent):
    """Recheck protected review and sample clock after every callback."""
    def check_dispatch():
        if (writer.available() is not True or writer.recovered('role_create') is not True
                or (require_absent and writer.inspect(plan['bank']) is not None)
                or writer.generation() != generation or store.snapshot() != snapshot):
            raise ValueError
        now = writer.now()
        if not _utc(now) or now >= deadline or store.receipts._now() >= deadline.timestamp():
            raise ValueError

    try:
        check_dispatch()
        reviewed, digest, reviewer, review_deadline = _review(
            store, snapshot, plan['template'], writer, confirmation_guard=check_dispatch)
        return (reviewed == definition and digest == plan['approval_digest']
                and reviewer == plan['reviewer'] and _hash(reviewed) == plan['definition_digest']
                and review_deadline >= deadline)
    except Exception:
        return False


def _fence(store, actor, snapshot, plan, writer, *, confirmation_guard=lambda: None):
    confirmation_guard()
    started = writer.now()
    generation = writer.generation()
    deadline = writer.deadline()
    base_deadline = deadline
    if (not _utc(started) or not _utc(deadline) or started >= deadline or type(generation) is not str
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', generation)
            or writer.recovered('role_create') is not True or writer.available() is not True
            or store.snapshot() != snapshot or snapshot.revision != plan['policy']
            or any(bank.bank_id == plan['bank'] for bank in snapshot.banks)
            or any(grant.bank_id == plan['bank'] for grant in snapshot.grants)
            or writer.inspect(plan['bank']) is not None):
        raise ValueError
    definition, digest, reviewer, review_deadline = _review(
        store, snapshot, plan['template'], writer, confirmation_guard=confirmation_guard)
    deadline = min(deadline, review_deadline)
    if (digest != plan['approval_digest'] or reviewer != plan['reviewer']
            or _hash(definition) != plan['definition_digest'] or writer.inspect(plan['bank']) is not None
            or writer.generation() != generation or store.snapshot() != snapshot
            or writer.recovered('role_create') is not True or writer.deadline() != base_deadline):
        raise ValueError
    end = writer.now()
    if not _utc(end) or not started <= end < deadline:
        raise ValueError
    confirmation_guard()
    return generation, deadline, definition


def create(store, actor, snapshot, now, backend, *, template=None, confirm=False, receipt=None):
    """Preview/confirm one reviewed role; never imports source content or grants."""
    dispatched = False
    try:
        if actor.kind != 'management' or actor.authenticated is not True or store.snapshot() != snapshot:
            raise ValueError
        if confirm:
            if template is not None or type(receipt) is not str:
                raise ValueError
            plan = plans.load(store.receipts, receipt)
            if plan.get('action') != 'role-template':
                raise ValueError
        else:
            if receipt is not None or type(template) is not str or not _IDENTIFIER.fullmatch(template):
                raise ValueError
            plan = None
        writer = getattr(backend, 'template_writer', None)
        ready = writer is not None and writer.available() is True and writer.recovered('role_create') is True
        if confirm:
            scope = _scope(actor, plan)
            expiry = store.receipts.show(receipt, actor=actor.subject)['expires_at']
            target = scope.target
        else:
            target = 'role-template-' + template

        def require_current_request():
            store.receipts.require_target_clear(target)
            if confirm:
                store.receipts.require_preview(receipt, scope)
                if plan['policy'] != snapshot.revision or store.receipts._now() >= expiry:
                    raise ValueError
            if store.snapshot() != snapshot:
                raise ValueError

        require_current_request()
        if not ready:
            return {'status':'held_for_recovery', 'applied':False, 'missing':['role_create']}
        generation = plan['generation'] if confirm else writer.generation()

        def check_screening():
            if writer.available() is not True or writer.recovered('role_create') is not True:
                raise ValueError
            if writer.generation() != generation:
                raise ValueError
            if confirm:
                current_time = writer.now()
                if not _utc(current_time) or current_time.timestamp() >= expiry:
                    raise ValueError
            require_current_request()
            if writer.generation() != generation:
                raise ValueError

        if not confirm:
            definition, digest, reviewer, _ = _review(
                store, snapshot, template, writer, confirmation_guard=check_screening)
            plan = {'action':'role-template', 'template':template, 'approval_digest':digest,
                    'reviewer':reviewer, 'definition_digest':_hash(definition), 'policy':snapshot.revision,
                    'bank':'role-' + secrets.token_hex(16), 'owner':'service:' + secrets.token_hex(16),
                    'generation':generation}
            gen, deadline, checked = _fence(store, actor, snapshot, plan, writer, confirmation_guard=check_screening)
            if gen != generation or checked != definition:
                raise ValueError
            expires = min(int(deadline.timestamp()), int(store.receipts._now())+300)
            receipt = store.receipts.create(_scope(actor, plan), expires_at=expires)
            plans.save(store.receipts, receipt, plan)
            if _fence(store, actor, snapshot, plan, writer, confirmation_guard=check_screening) != (gen, deadline, checked):
                raise ValueError
            store.receipts.require_target_clear(_scope(actor, plan).target)
            return {'status':'preview', 'applied':False, 'receipt':receipt, 'bank':plan['bank'],
                    'template':template, 'reviewer':reviewer, 'template_digest':plan['definition_digest'],
                    'instructions':definition['instructions'], 'questions':definition['questions'],
                    'grants':[], 'keys':[], 'starter_content':False, 'expires_at':expires}
        generation, deadline, definition = _fence(
            store, actor, snapshot, plan, writer, confirmation_guard=check_screening)
        deadline = min(deadline, datetime.fromtimestamp(expiry, timezone.utc))
        if generation != plan['generation'] or writer.now() >= deadline:
            raise ValueError
        store.receipts.begin(receipt, scope)
        if not _guard(store, snapshot, plan, writer, generation, deadline, definition, require_absent=True):
            store.receipts.reconcile(receipt, scope, outcome='not_applied')
            raise ValueError
        # Atomic create-only writer must recheck the exact protected review,
        # identity, current policy, no inherited data and deadline at commit.
        guard_calls = []
        def precommit():
            allowed = _guard(store, snapshot, plan, writer, generation, deadline, definition, require_absent=True)
            guard_calls.append(allowed)
            return allowed
        dispatched = True
        writer.create(deepcopy(plan), deepcopy(definition), generation, deadline, precommit=precommit)
        if guard_calls != [True]:
            raise ValueError
        observed = deepcopy(writer.readback(plan['bank']))
        if observed != {'bank':plan['bank'], 'instructions':definition['instructions'],
                        'questions':definition['questions'], 'documents':0, 'facts':0,
                        'grants':0, 'keys':0, 'history':0, 'webhooks':0}:
            raise ValueError
        if not _guard(store, snapshot, plan, writer, generation, deadline, definition, require_absent=False):
            raise ValueError
        bank = Bank(plan['bank'], plan['owner'], 'service')
        policy_receipt, policy_scope = store.preview(actor, 'add-bank', bank, expected_revision=snapshot.revision,
                                                    expires_at=min(expiry, int(deadline.timestamp())))
        store.apply(actor, 'add-bank', bank, receipt=policy_receipt, scope=policy_scope, now=writer.now(),
                    precommit=lambda: _guard(store, snapshot, plan, writer, generation, deadline, definition,
                                             require_absent=False))
        current = store.snapshot()
        if (bank not in current.banks or any(g.bank_id == bank.bank_id for g in current.grants)
                or writer.readback(bank.bank_id) != observed or writer.now() >= deadline):
            raise ValueError
        def current_before_commit():
            now_at_commit = writer.now()
            return (_utc(now_at_commit) and now_at_commit < deadline
                    and store.receipts._now() < deadline.timestamp())
        store.receipts.reconcile(receipt, scope, outcome='applied', precommit=current_before_commit)
        # The commit is the deadline boundary. A later clock tick must
        # not turn a verified, recorded creation into an apparent failure.
        return {'status':'verified', 'applied':True, 'receipt':receipt, 'bank':bank.bank_id,
                'policy_revision':current.revision, 'empty':True, 'starter_content':False}
    except _ReviewRequired:
        if not dispatched:
            return {'status':'held_for_review', 'applied':False}
        raise StoreError('role template unavailable, stale, or unresolved') from None
    except Exception:
        raise StoreError('role template unavailable, stale, or unresolved') from None

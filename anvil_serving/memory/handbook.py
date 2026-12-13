"""Review bounded living handbooks through existing protected publication recipes.

The adapter is installed trusted infrastructure, not caller input. Its generation
covers question approval, refreshes, history, all object rights and visibility.
Every deadline is the earliest expiry for the session and contributing objects.
No handbook operation writes to a backend except the existing publication path.
"""
from copy import deepcopy
from difflib import unified_diff
import unicodedata

from . import publication, recipes
from .policy import Principal, _utc
from .proposal_store import ProposalStore
from .receipts import ReceiptStore

_MAX_QUESTIONS = 32
_MAX_HISTORY = 20
_MAX_TEXT = 16384
_MAX_BUNDLE = recipes._MAX_TEXT


class HandbookError(ValueError):
    """The handbook is inaccessible, stale, unreviewed or unavailable."""


def _text(value, limit=_MAX_TEXT):
    return (type(value) is str and bool(value.strip()) and len(value.encode('utf-8')) <= limit
            and not any(unicodedata.category(ch) in {'Cc', 'Cf'} and ch not in '\n\t' for ch in value))


def _quote(value):
    # Treat source text as literal content, including Markdown links and fences.
    replacements = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
                    '\\': '&#92;', '`': '&#96;', '[': '&#91;', ']': '&#93;', '!': '&#33;',
                    '*': '&#42;', '_': '&#95;', '#': '&#35;', '~': '&#126;',
                    ':': '&#58;', '/': '&#47;', '(': '&#40;', ')': '&#41;'}
    value = ''.join(replacements.get(char, char) for char in value)
    return '\n'.join('> ' + line for line in value.split('\n'))


def _evidence(value):
    if (type(value) is not list or not 1 <= len(value) <= 32
            or any(type(row) is not dict or set(row) != {'bank', 'id', 'revision'}
                   or not all(recipes._id(row[key]) for key in row) for row in value)
            or len({(row['bank'], row['id'], row['revision']) for row in value}) != len(value)):
        raise ValueError
    return value


def preview(handbook_id, session, authority):
    """Preview permitted current pages, changes and visible history without writing.

    Additional adapter methods: handbook, question, refresh, previous_page,
    history_ids, history_visible, history, evidence_current, audience_can_read,
    previous_visible, screen_markdown. All return protected data and independently check its owner.
    Unauthorized history is skipped before its contents are requested. An
    unreadable current source holds the entire candidate without exposing it.
    """
    try:
        if not recipes._id(handbook_id):
            raise ValueError
        generation = authority.generation()
        actor = authority.authenticate(session)
        if (not recipes._id(generation) or not isinstance(actor, Principal) or actor.kind != 'human'
                or actor.authenticated is not True or authority.interactive(session) is not True
                or authority.is_assistant(session) is not False):
            raise ValueError
        spec = deepcopy(authority.handbook(handbook_id))
        if (type(spec) is not dict or set(spec) != {'id', 'revision', 'recipe_id', 'source_id', 'questions', 'audience'}
                or spec['id'] != handbook_id or not all(recipes._id(spec[k]) for k in ('id', 'revision', 'recipe_id', 'source_id'))
                or not recipes._ids(spec['questions'], _MAX_QUESTIONS) or not spec['questions']
                or not recipes._ids(spec['audience'], 32) or not spec['audience']):
            raise ValueError
        recipe = deepcopy(authority.recipe(spec['recipe_id']))
        start = authority.now()
        deadline = authority.deadline(actor, deepcopy(recipe))
        if not _utc(start) or not _utc(deadline) or start >= deadline:
            raise ValueError
        last = start

        def guard():
            nonlocal last
            if (authority.generation() != generation or authority.authenticate(session) != actor
                    or authority.interactive(session) is not True or authority.is_assistant(session) is not False
                    or authority.handbook(handbook_id) != spec or authority.recipe(spec['recipe_id']) != recipe
                    or authority.deadline(actor, deepcopy(recipe)) != deadline):
                raise ValueError
            final_generation = authority.generation()
            now = authority.now()
            if not _utc(now) or now < last or now >= deadline or final_generation != generation:
                raise ValueError
            last = now

        def read(callback, *args):
            guard()
            value = deepcopy(callback(*args))
            guard()
            return value

        view = read(recipes.preview, spec['recipe_id'], session, authority)
        if view['audience'] != sorted(spec['audience']):
            raise ValueError
        row = [item for item in view['items'] if item['source_id'] == spec['source_id']]
        if len(row) != 1:
            raise ValueError
        questions, refreshes, evidence_checks = [], [], []
        statuses = []
        for question_id in spec['questions']:
            question = read(authority.question, handbook_id, question_id)
            if (type(question) is not dict or set(question) != {'id', 'revision', 'question', 'approved'}
                    or question['id'] != question_id or not recipes._id(question['revision'])
                    or not _text(question['question'], 4096) or question['approved'] is not True):
                raise ValueError
            refresh = read(authority.refresh, handbook_id, question_id)
            if (type(refresh) is not dict or set(refresh) != {'question_revision', 'status', 'text', 'evidence'}
                    or not recipes._id(refresh['question_revision'])
                    or refresh['status'] not in {'success', 'failed'}):
                raise ValueError
            questions.append(question)
            refreshes.append(refresh)
            if refresh['status'] == 'failed':
                if refresh['text'] is not None or refresh['evidence'] != []:
                    raise ValueError
                statuses.append({'question': question_id, 'status': 'failed'})
                continue
            if not _text(refresh['text']):
                raise ValueError
            evidence = _evidence(refresh['evidence'])
            for item in evidence:
                if read(authority.audience_can_read, actor, sorted(spec['audience']), item) is not True:
                    raise ValueError
                evidence_checks.append(item)
            fresh = (refresh['question_revision'] == question['revision']
                     and all(read(authority.evidence_current, actor, item) is True for item in evidence))
            statuses.append({'question': question_id, 'status': 'current' if fresh else 'stale'})
        history_ids = read(authority.history_ids, handbook_id)
        if not recipes._ids(history_ids, _MAX_HISTORY):
            raise ValueError
        history = []
        for revision in history_ids:
            if read(authority.history_visible, actor, sorted(spec['audience']), handbook_id, revision) is not True:
                continue
            entry = read(authority.history, handbook_id, revision)
            if (type(entry) is not dict or set(entry) != {'revision', 'text', 'evidence'}
                    or entry['revision'] != revision or not _text(entry['text'])):
                raise ValueError
            for item in _evidence(entry['evidence']):
                if read(authority.audience_can_read, actor, sorted(spec['audience']), item) is not True:
                    raise ValueError
                evidence_checks.append(item)
            history.append(entry)
        if read(authority.previous_visible, actor, sorted(spec['audience']), handbook_id) is not True:
            raise ValueError
        old = read(authority.previous_page, handbook_id)
        if old is not None and (type(old) is not dict or set(old) != {'revision', 'markdown'}
                                or not recipes._id(old['revision']) or not _text(old['markdown'], _MAX_BUNDLE)):
            raise ValueError
        if old is not None and read(authority.screen_markdown, old['markdown']) is not True:
            raise ValueError
        lines = ['# Living handbook', '']
        for question, refresh in zip(questions, refreshes):
            if refresh['status'] == 'success':
                lines += ['## Question', '', _quote(question['question']), '', _quote(refresh['text']), '']
                for item in refresh['evidence']:
                    lines += [f"Source: `{item['bank']}/{item['id']}@{item['revision']}`", '']
        if history:
            lines += ['## Reviewed history', '']
            for item in history:
                lines += [f"### Revision `{item['revision']}`", '', _quote(item['text']), '']
                for source in item['evidence']:
                    lines += [f"Source: `{source['bank']}/{source['id']}@{source['revision']}`", '']
        markdown = '\n'.join(lines)
        if len(markdown.encode('utf-8')) > _MAX_BUNDLE or read(authority.screen_markdown, markdown) is not True:
            raise ValueError
        diff = '\n'.join(unified_diff((old['markdown'] if old else '').splitlines(), markdown.splitlines(),
                                      fromfile='reviewed', tofile='candidate', lineterm=''))
        if len(diff.encode('utf-8')) > 2 * _MAX_BUNDLE or read(authority.screen_markdown, diff or '(no changes)') is not True:
            raise ValueError
        for question, refresh in zip(questions, refreshes):
            if (read(authority.question, handbook_id, question['id']) != question
                    or read(authority.refresh, handbook_id, question['id']) != refresh):
                raise ValueError
        for entry in history:
            if (read(authority.history_visible, actor, sorted(spec['audience']), handbook_id, entry['revision']) is not True
                    or read(authority.history, handbook_id, entry['revision']) != entry):
                raise ValueError
        for item in evidence_checks:
            if read(authority.audience_can_read, actor, sorted(spec['audience']), item) is not True:
                raise ValueError
        for question, refresh, status in zip(questions, refreshes, statuses):
            if refresh['status'] == 'success':
                current = (refresh['question_revision'] == question['revision']
                           and all(read(authority.evidence_current, actor, item) is True
                                   for item in refresh['evidence']))
                if current != (status['status'] == 'current'):
                    raise ValueError
        if (read(authority.previous_visible, actor, sorted(spec['audience']), handbook_id) is not True
                or read(authority.history_ids, handbook_id) != history_ids
                or read(authority.previous_page, handbook_id) != old
                or read(recipes.preview, spec['recipe_id'], session, authority) != view):
            raise ValueError
        pointer = None
        if row[0].get('status') == 'unchanged' and row[0].get('text') == markdown:
            pointer = read(authority.publication, spec['recipe_id'], spec['source_id'])
        guard()
        review_digest = recipes._digest({'spec': spec, 'questions': questions, 'refreshes': refreshes,
                                          'history': history, 'previous_page': old})
        context = {'kind': 'handbook/v1', 'handbook_id': handbook_id,
                   'handbook_revision': spec['revision'], 'digest': review_digest}
        selection_digest = publication._selection(view, spec['source_id'], context)
        return {'schema': 'anvil-memory-handbook-preview/v1', 'handbook_id': handbook_id,
                'handbook_revision': spec['revision'], 'review_digest': review_digest,
                'selection_digest': selection_digest, 'recipe_id': spec['recipe_id'], 'source_id': spec['source_id'],
                'audience': sorted(spec['audience']), 'statuses': statuses, 'markdown': markdown, 'diff': diff,
                'publishable': (all(item['status'] == 'current' for item in statuses)
                                and row[0].get('status') in {'new', 'changed'} and row[0].get('text') == markdown),
                'requires_review': True, 'published_pointer_digest': recipes._digest(pointer) if pointer else None}
    except Exception:
        raise HandbookError('handbook unavailable or stale') from None


def _context(view):
    return {'kind': 'handbook/v1', 'handbook_id': view['handbook_id'],
            'handbook_revision': view['handbook_revision'], 'digest': view['review_digest']}


def _matches(record, view):
    same_selection = record['selection_digest'] == view['selection_digest']
    if not same_selection and view['published_pointer_digest'] is not None:
        expected = {key: record[key] for key in ('source_digest', 'output_digest', 'scope_digest', 'destination_id')}
        expected['destination_digest'] = recipes._digest(record['text'])
        same_selection = (record.get('published_selection') == view['selection_digest']
                          and view['published_pointer_digest'] == recipes._digest(expected))
    return (all(item['status'] == 'current' for item in view['statuses'])
            and record.get('context') == _context(view) and same_selection
            and record['recipe_id'] == view['recipe_id'] and record['source_id'] == view['source_id']
            and record['text'] == view['markdown'] and record['audience'] == view['audience'])


def _require_paired_stores(receipts, records):
    if not isinstance(receipts, ReceiptStore) or not isinstance(records, ProposalStore) or records.receipts is not receipts:
        raise ValueError


class _HandbookAuthority:
    """Recheck the entire reviewed handbook around every publication read/write."""

    def __init__(self, handbook_id, session, authority, view):
        self.handbook_id, self.session, self.authority, self.view = handbook_id, session, authority, view

    def __getattr__(self, name):
        return getattr(self.authority, name)

    def approved_context(self, session, record):
        return (session == self.session and _matches(record, self.view)
                and preview(self.handbook_id, self.session, self.authority) == self.view)

    def retain(self, session, record, generation, deadline):
        if preview(self.handbook_id, self.session, self.authority) != self.view:
            raise ValueError
        current = self.authority.generation()
        now = self.authority.now()
        if current != generation or not _utc(now) or now >= deadline:
            raise ValueError
        result = self.authority.retain(session, record, generation, deadline)
        # A backend may record the new exact destination pointer atomically.
        # Only this receipt's pinned successor may replace the reviewed view.
        updated = preview(self.handbook_id, self.session, self.authority)
        if updated != self.view:
            if updated['published_pointer_digest'] is None or not _matches(record, updated):
                raise ValueError
            self.view = updated
        return result

    def readback(self, *args):
        if preview(self.handbook_id, self.session, self.authority) != self.view:
            raise ValueError
        result = self.authority.readback(*args)
        if preview(self.handbook_id, self.session, self.authority) != self.view:
            raise ValueError
        return result


def prepare(handbook_id, session, authority, receipts, records, *, expires_at):
    """Prepare the exact reviewed page using the existing publication receipt."""
    try:
        _require_paired_stores(receipts, records)
        view = preview(handbook_id, session, authority)
        if not view['publishable']:
            raise ValueError
        guarded = _HandbookAuthority(handbook_id, session, authority, view)
        result = publication.prepare(view['recipe_id'], view['source_id'], session, guarded, receipts, records,
                                     expires_at=expires_at, context=_context(view))
        record = records.get(result['receipt'])
        if (result['selection_digest'] != view['selection_digest'] or not _matches(record, view)
                or preview(handbook_id, session, authority) != view):
            raise ValueError
        return result
    except Exception:
        raise HandbookError('handbook publication unavailable') from None


def publish(handbook_id, receipt, session, authority, receipts, records):
    """Publish a still-current approved page at most once via the protected recipe."""
    try:
        _require_paired_stores(receipts, records)
        view = preview(handbook_id, session, authority)
        record = records.get(receipt)
        if not view['publishable'] or not _matches(record, view):
            raise ValueError
        return publication.publish(receipt, session, _HandbookAuthority(handbook_id, session, authority, view),
                                   receipts, records)
    except Exception:
        raise HandbookError('handbook publication unavailable or unresolved') from None


def reconcile(handbook_id, receipt, session, authority, receipts, records):
    """Reconcile an uncertain publication only after fresh handbook authorization."""
    try:
        _require_paired_stores(receipts, records)
        view = preview(handbook_id, session, authority)
        record = records.get(receipt)
        if not _matches(record, view):
            raise ValueError
        return publication.reconcile(receipt, session, _HandbookAuthority(handbook_id, session, authority, view),
                                     receipts, records)
    except Exception:
        raise HandbookError('handbook publication unavailable or unresolved') from None


def serve(receipt, session, authority, receipts, records):
    """Return an applied, screened bundle to a currently authorized audience member.

    can_serve must independently authorize every cited revision and history entry
    in the exact record; deadline_for_serve includes those rights and the session.
    """
    try:
        _require_paired_stores(receipts, records)
        generation = authority.generation()
        actor = authority.authenticate(session)
        now = authority.now()
        record = publication._checked(records, receipt)
        deadline = authority.deadline_for_serve(session, deepcopy(record))
        if (not recipes._id(generation) or not isinstance(actor, Principal) or actor.authenticated is not True
                or (actor.kind == 'human' and (authority.interactive(session) is not True
                    or authority.is_assistant(session) is not False))
                or actor.subject not in record['audience'] or record['status'] != 'approved'
                or type(record.get('context')) is not dict or record['context'].get('kind') != 'handbook/v1'
                or not _utc(now) or not _utc(deadline) or now >= deadline
                or authority.can_serve(session, deepcopy(record)) is not True
                or authority.screen_markdown(record['text']) is not True):
            raise ValueError
        receipts.require_applied(receipt, publication._scope(record))
        if (authority.can_serve(session, deepcopy(record)) is not True
                or authority.deadline_for_serve(session, deepcopy(record)) != deadline
                or authority.authenticate(session) != actor or publication._checked(records, receipt) != record
                or (actor.kind == 'human' and (authority.interactive(session) is not True
                    or authority.is_assistant(session) is not False))):
            raise ValueError
        final_generation = authority.generation()
        end = authority.now()
        if not _utc(end) or end < now or end >= deadline or final_generation != generation:
            raise ValueError
        return {'markdown': record['text'], 'receipt': receipt, 'audience': list(record['audience'])}
    except Exception:
        raise HandbookError('handbook unavailable') from None

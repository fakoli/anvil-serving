"""Capability-gated citations and reviewed linked-note fallback.

The adapter is trusted installed infrastructure, never caller-supplied policy.
Its generation covers session, deployment, document revisions and object rights;
deadline is the earliest UTC expiry among all rights used in a request. Its
backend callbacks must enforce that generation and deadline at dispatch.
"""
from copy import deepcopy
import re
import unicodedata

from . import capabilities
from .policy import Principal, _utc
from .proposals import ProposalService
from .recipes import _id

_SEARCH = ('POST', '/v1/default/knowledge-banks/{bank_id}/search')
_DOCUMENT = ('GET', '/v1/default/knowledge-banks/{bank_id}/documents/{document_id}')
_FILE = ('GET', '/v1/default/knowledge-banks/{bank_id}/documents/{document_id}/file')
_HASH = re.compile(r'[0-9a-f]{64}\Z')
_MAX_RESULTS = 20
_MAX_PASSAGE = 4096
_MAX_FILE = 2 * 1024 * 1024


class ReferenceError(ValueError):
    """Reference access is unavailable or stale."""


def _text(value, size):
    return (type(value) is str and bool(value.strip()) and len(value.encode('utf-8')) <= size
            and not any(unicodedata.category(ch) in {'Cc', 'Cf'} and ch not in '\n\t' for ch in value))


def _deployment(value):
    if type(value) is not dict or set(value) != {'version', 'operations', 'recovery'}:
        raise ValueError
    return value


def _capability(deployment, operation, owner):
    result = capabilities.resolve(*operation, deployment_version=deployment['version'],
        deployment_operations=deployment['operations'], recovery_verified_operations=deployment['recovery'],
        authorized=True, owner=owner)
    return result is not None and result['status'] == 'available'


def _begin(session, authority, bank, purpose):
    if not _id(bank):
        raise ValueError
    generation = authority.generation()
    actor = authority.authenticate(session)
    deployment = deepcopy(_deployment(authority.deployment()))
    owner = authority.is_owner(actor)
    start = authority.now()
    deadline = authority.deadline(session, bank, purpose)
    if (not _id(generation) or not isinstance(actor, Principal) or actor.authenticated is not True
            or type(owner) is not bool or not _utc(start) or not _utc(deadline) or start >= deadline
            or authority.allowed(actor, purpose, bank, None, None) is not True):
        raise ValueError
    return {'generation': generation, 'actor': actor, 'deployment': deployment, 'owner': owner,
            'start': start, 'deadline': deadline, 'purpose': purpose}


def _guard(session, authority, bank, state):
    if (authority.authenticate(session) != state['actor'] or authority.is_owner(state['actor']) is not state['owner']
            or authority.deployment() != state['deployment']
            or authority.allowed(state['actor'], state['purpose'], bank, None, None) is not True
            or authority.deadline(session, bank, state['purpose']) != state['deadline']):
        raise ValueError
    generation = authority.generation()
    now = authority.now()
    if (generation != state['generation'] or not _utc(now) or now < state['start']
            or now >= state['deadline']):
        raise ValueError


def _object(authority, actor, operation, bank, identity, revision):
    if authority.allowed(actor, operation, bank, identity, revision) is not True:
        raise ValueError


def _hit(value):
    if (type(value) is not dict or set(value) != {'document_id', 'revision', 'passage', 'location'}
            or not _id(value['document_id']) or not _id(value['revision'])
            or not _text(value['passage'], _MAX_PASSAGE)):
        raise ValueError
    location = value['location']
    if (type(location) is not dict or set(location) != {'page', 'media'}
            or not ((type(location['page']) is int and 1 <= location['page'] <= 1000000) or location['page'] is None)
            or not (location['media'] is None or _id(location['media']))
            or location['page'] is None and location['media'] is None):
        raise ValueError
    return deepcopy(value)


def search(session, authority, bank, query, *, decision_id=None):
    """Find authorized citations. Unsupported deployments perform no backend call.

    Search returns bounded candidates only to this trusted adapter; object-level
    passage checks and fresh document revisions precede any client projection.
    The optional conflict label comes from an explicitly reviewed relationship,
    never from an LLM's assessment. Hidden candidates are not counted.
    """
    try:
        if not _text(query, 1024) or decision_id is not None and not _id(decision_id):
            raise ValueError
        state = _begin(session, authority, bank, 'search')
        _guard(session, authority, bank, state)
        if state['owner'] is not True:
            raise ValueError
        if decision_id is not None:
            _object(authority, state['actor'], 'decision', bank, decision_id, None)
            _guard(session, authority, bank, state)
        missing = [label for label, operation in [('knowledge_search', _SEARCH), ('document_revision', _DOCUMENT)]
                   if not _capability(state['deployment'], operation, state['owner'])]
        if missing:
            if decision_id is not None:
                _object(authority, state['actor'], 'decision', bank, decision_id, None)
            _guard(session, authority, bank, state)
            return {'status': 'held', 'missing': missing, 'results': []}
        raw = deepcopy(authority.search(state['actor'], bank, query, _MAX_RESULTS,
                                        state['generation'], state['deadline']))
        if type(raw) is not list or len(raw) > _MAX_RESULTS:
            raise ValueError
        _guard(session, authority, bank, state)
        if decision_id is not None:
            _object(authority, state['actor'], 'decision', bank, decision_id, None)
            _guard(session, authority, bank, state)
        visible = []
        for value in raw:
            hit = _hit(value)
            identity, revision = hit['document_id'], hit['revision']
            if authority.allowed(state['actor'], 'passage', bank, identity, revision) is not True:
                continue
            _guard(session, authority, bank, state)
            if authority.document_revision(state['actor'], bank, identity, state['generation'], state['deadline']) != revision:
                raise ValueError
            _guard(session, authority, bank, state)
            _object(authority, state['actor'], 'passage', bank, identity, revision)
            result = {'kind': 'manual', **hit}
            if decision_id is not None:
                _object(authority, state['actor'], 'decision', bank, decision_id, None)
                _guard(session, authority, bank, state)
                decision = deepcopy(authority.decision(state['actor'], bank, decision_id,
                                                       state['generation'], state['deadline']))
                if (type(decision) is not dict or set(decision) != {'id', 'revision', 'text'}
                        or decision['id'] != decision_id or not _id(decision['revision'])
                        or not _text(decision['text'], _MAX_PASSAGE)):
                    raise ValueError
                _object(authority, state['actor'], 'decision', bank, decision_id, decision['revision'])
                _guard(session, authority, bank, state)
                conflict = authority.reviewed_conflict(state['actor'], deepcopy(hit), deepcopy(decision))
                if conflict is not None and type(conflict) is not bool:
                    raise ValueError
                result['comparison'] = {'kind': 'fleet_decision', **decision,
                                        'relationship': ('not_assessed' if conflict is None else
                                                         'conflicts' if conflict else 'no_conflict')}
            visible.append(result)
        for item in visible:
            identity, revision = item['document_id'], item['revision']
            _object(authority, state['actor'], 'passage', bank, identity, revision)
            _guard(session, authority, bank, state)
            if authority.document_revision(state['actor'], bank, identity, state['generation'], state['deadline']) != revision:
                raise ValueError
            _guard(session, authority, bank, state)
            comparison = item.get('comparison')
            if comparison is not None:
                _object(authority, state['actor'], 'decision', bank, comparison['id'], comparison['revision'])
                _guard(session, authority, bank, state)
                current = authority.decision(state['actor'], bank, comparison['id'], state['generation'], state['deadline'])
                if current != {key: comparison[key] for key in ('id', 'revision', 'text')}:
                    raise ValueError
                _guard(session, authority, bank, state)
                relationship = authority.reviewed_conflict(state['actor'],
                    {key: item[key] for key in ('document_id', 'revision', 'passage', 'location')}, current)
                if ('not_assessed' if relationship is None else 'conflicts' if relationship is True else
                        'no_conflict' if relationship is False else 'invalid') != comparison['relationship']:
                    raise ValueError
        for item in visible:
            _object(authority, state['actor'], 'passage', bank, item['document_id'], item['revision'])
            if item.get('comparison') is not None:
                _object(authority, state['actor'], 'decision', bank, item['comparison']['id'],
                        item['comparison']['revision'])
        if decision_id is not None:
            _object(authority, state['actor'], 'decision', bank, decision_id, None)
        _guard(session, authority, bank, state)
        return {'status': 'available', 'results': visible}
    except Exception:
        raise ReferenceError('reference access unavailable or stale') from None


def original(session, authority, bank, document_id, revision):
    """Read one bounded original only with independently verified file access."""
    try:
        if not _id(document_id) or not _id(revision):
            raise ValueError
        state = _begin(session, authority, bank, 'original')
        _guard(session, authority, bank, state)
        _object(authority, state['actor'], 'original', bank, document_id, revision)
        if state['owner'] is not True:
            raise ValueError
        missing = [label for label, operation in [('document_revision', _DOCUMENT), ('original_file', _FILE)]
                   if not _capability(state['deployment'], operation, state['owner'])]
        if missing:
            _object(authority, state['actor'], 'original', bank, document_id, revision)
            _guard(session, authority, bank, state)
            return {'status': 'held', 'missing': missing}
        _guard(session, authority, bank, state)
        if authority.document_revision(state['actor'], bank, document_id, state['generation'], state['deadline']) != revision:
            raise ValueError
        _object(authority, state['actor'], 'original', bank, document_id, revision)
        _guard(session, authority, bank, state)
        data = authority.original(state['actor'], bank, document_id, revision, _MAX_FILE,
                                  state['generation'], state['deadline'])
        if type(data) is not bytes or len(data) > _MAX_FILE:
            raise ValueError
        _guard(session, authority, bank, state)
        _object(authority, state['actor'], 'original', bank, document_id, revision)
        _guard(session, authority, bank, state)
        if authority.document_revision(state['actor'], bank, document_id, state['generation'], state['deadline']) != revision:
            raise ValueError
        _object(authority, state['actor'], 'original', bank, document_id, revision)
        _guard(session, authority, bank, state)
        return {'status': 'available', 'document_id': document_id, 'revision': revision, 'content': data}
    except Exception:
        raise ReferenceError('original reference unavailable or stale') from None


def propose_linked_note(session, authority, proposals, bank, *, text):
    """Stage a linked note against an authorized source for separate human approval.

    The link and source revision come from the trusted authority, not the caller.
    The actual proposal service retains its existing source and reviewer checks.
    No indexing, publication, approval or backend fallback is performed here.
    """
    try:
        if not isinstance(proposals, ProposalService) or not _text(text, 12000):
            raise ValueError
        state = _begin(session, authority, bank, 'linked_note')
        if (not isinstance(state['actor'], Principal) or state['actor'].kind != 'human'
                or authority.interactive(session) is not True or authority.is_assistant(session) is not False):
            raise ValueError
        # Fallback depends on deployment support, never on a caller's lack
        # of owner permissions. It only stages an independently reviewed note.
        missing = [label for label, operation in [('knowledge_search', _SEARCH), ('document_revision', _DOCUMENT)]
                   if not _capability(state['deployment'], operation, owner=True)]
        if not missing or proposals._actor(session, human=True) != state['actor']:
            raise ValueError
        _guard(session, authority, bank, state)
        link = deepcopy(authority.linked_source(state['actor'], bank))
        if (type(link) is not dict or set(link) != {'document_id', 'revision', 'digest', 'label'}
                or not _id(link['document_id']) or not _id(link['revision'])
                or type(link['digest']) is not str or not _HASH.fullmatch(link['digest'])
                or not _text(link['label'], 512)):
            raise ValueError
        _object(authority, state['actor'], 'linked_source', bank, link['document_id'], link['revision'])
        _guard(session, authority, bank, state)
        def authorize_locked():
            _guard(session, authority, bank, state)
            if (authority.interactive(session) is not True or authority.is_assistant(session) is not False
                    or proposals._actor(session, human=True) != state['actor']):
                return False
            _guard(session, authority, bank, state)
            if authority.linked_source(state['actor'], bank) != link:
                return False
            _object(authority, state['actor'], 'linked_source', bank, link['document_id'], link['revision'])
            _guard(session, authority, bank, state)
            return True

        result = proposals.submit(session, action='correction', source_bank=bank,
            source_id=link['document_id'], source_revision=link['revision'], source_digest=link['digest'],
            source_grant_id=None, target_bank=bank, audience=[state['actor'].subject],
            proposed_text=(text + '\n\nReference: ' + bank + '/' + link['document_id'] + '@'
                           + link['revision'] + ' — ' + link['label']), precommit=authorize_locked)
        # The protected create has committed after its final in-lock guard.
        # Do not turn a later revocation into a false claim that no proposal
        # was staged; subsequent review independently reauthorizes it.
        return {'status': 'pending_review', 'proposal_id': result['id'], 'missing': missing}
    except Exception:
        raise ReferenceError('linked note unavailable or stale') from None

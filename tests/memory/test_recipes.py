"""Bounded, no-write publication previews over real policy decisions."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from anvil_serving.memory.policy import Bank, Grant, Policy, Principal
from anvil_serving.memory.recipes import RecipeError, _digest, preview, publication_scope

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
ACTOR = Principal('human:owner', 'human', True)
SOURCE = {'revision':'v1', 'fields':{'text':'approved text'}}


class Authority:
    def __init__(self):
        self.policy = Policy('p1', (Bank('source', ACTOR.subject, 'human'), Bank('target', 'human:other', 'human')),
            (Grant('source', ACTOR.subject, 'human', 'source', NOW, frozenset({'source', 'publish'}), permanent=True),
             Grant('target', ACTOR.subject, 'human', 'target', NOW, frozenset({'retain', 'detail'}), permanent=True)))
        self.saved = {'id':'recipe', 'revision':'r1', 'source_bank':'source', 'target_bank':'target',
            'source_ids':['one'], 'fields':['text'], 'audience':['reader'], 'transformation':'redact',
            'transformation_digest':'a'*64, 'policy_revision':'p1', 'unattended':True}
        self.members = ['one', 'unapproved']
        self.current_readers = ['reader']
        self.transform_digest = 'a'*64
        self.record = {'scope_digest':publication_scope(self.saved, 'one'), 'source_digest':_digest(SOURCE), 'output_digest':_digest('approved text'),
                       'destination_id':'copy', 'destination_digest':'b'*64}
        self.destination_digest = 'b'*64
        self.source_value = deepcopy(SOURCE)
        self.safe = True
        self.clock = NOW
        self.source_calls = []
        self.epoch = "g1"
        self.until = NOW + timedelta(minutes=5)

    def generation(self): return self.epoch
    def deadline(self, _actor, _recipe): return self.until
    def authenticate(self, session): return ACTOR if session == 'human-session' else None
    def interactive(self, session): return session == 'human-session'
    def is_assistant(self, session): return False
    def recipe(self, _id): return deepcopy(self.saved)
    def approved(self, recipe): return recipe == self.saved
    def snapshot(self): return self.policy
    def now(self): return self.clock
    def grant_reference(self, _actor, _bank, _op): return 'target'
    def available(self, _op): return True
    def readers(self, _actor, _bank): return list(self.current_readers)
    def may_review(self, _actor, _bank, _audience): return True
    def can_read(self, _actor, _bank, _id): return True
    def candidates(self, _actor, _bank, _recipe): return list(self.members)
    def transformation_digest(self, _id): return self.transform_digest
    def source(self, _actor, _bank, source_id, fields):
        self.source_calls.append(source_id)
        assert fields == ('text',)
        return deepcopy(self.source_value)
    def publication(self, _recipe, _source): return deepcopy(self.record)
    def destination(self, _actor, _bank, _id): return self.destination_digest
    def transform(self, _name, _digest, fields): return fields['text']
    def screen(self, _text): return self.safe


def test_approved_refresh_is_bounded_and_tags_do_not_expand_selection():
    auth = Authority()
    result = preview('recipe', 'human-session', auth)
    assert result['items'][0]['status'] == 'unchanged'
    assert result['items'][0]['text'] == 'approved text'
    assert result['excluded_count'] == 1 and 'unapproved' not in auth.source_calls
    assert result['automatic_refresh_eligible'] and not result['requires_review']
    auth.source_value['fields']['text'] = 'changed text'
    assert preview('recipe', 'human-session', auth)['items'][0]['status'] == 'changed'


@pytest.mark.parametrize('kind,reason', [('policy','policy_changed'), ('audience','audience_changed'),
    ('transform','transformation_changed'), ('removed','source_removed'), ('new','new_source'),
    ('conflict','destination_conflict'), ('redaction','redaction_failed')])
def test_changes_that_require_review_are_not_automatically_approved(kind, reason):
    auth = Authority()
    if kind == 'policy': auth.policy = replace(auth.policy, revision='p2')
    elif kind == 'audience': auth.current_readers = ['other']
    elif kind == 'transform': auth.transform_digest = 'c'*64
    elif kind == 'removed': auth.members = []
    elif kind == 'new': auth.record = None
    elif kind == 'conflict': auth.destination_digest = 'c'*64
    elif kind == 'redaction': auth.safe = False
    result = preview('recipe', 'human-session', auth)
    assert reason in result['review_reasons'] and result['requires_review']
    assert not result['automatic_refresh_eligible']
    if kind == 'redaction': assert 'text' not in result['items'][0]


def test_unapproved_recipe_assistant_and_borrowed_source_are_denied():
    auth = Authority()
    with pytest.raises(RecipeError): preview('recipe', 'assistant', auth)
    auth.approved = lambda _recipe: False
    with pytest.raises(RecipeError): preview('recipe', 'human-session', auth)
    auth = Authority()
    auth.policy = replace(auth.policy, banks=(Bank('source', 'human:other', 'human'), auth.policy.banks[1]))
    with pytest.raises(RecipeError): preview('recipe', 'human-session', auth)


def test_destination_requires_independent_detail_and_object_read():
    auth = Authority()
    auth.policy = replace(auth.policy, grants=(auth.policy.grants[0], replace(auth.policy.grants[1],
        operations=frozenset({'retain'}))))
    with pytest.raises(RecipeError): preview('recipe', 'human-session', auth)
    auth = Authority()
    auth.can_read = lambda _actor, bank, _id: bank != 'target'
    with pytest.raises(RecipeError): preview('recipe', 'human-session', auth)


def test_expired_destination_detail_during_read_suppresses_preview():
    auth = Authority()
    detail = Grant('detail', ACTOR.subject, 'human', 'target', NOW, frozenset({'detail'}),
                   expires_at=NOW + timedelta(seconds=1))
    auth.policy = replace(auth.policy, grants=(auth.policy.grants[0], replace(auth.policy.grants[1],
        operations=frozenset({'retain'})), detail))
    auth.grant_reference = lambda _actor, _bank, op: 'detail' if op == 'detail' else 'target'
    def destination(*_args):
        auth.clock += timedelta(seconds=1)
        return 'b'*64
    auth.destination = destination
    with pytest.raises(RecipeError): preview('recipe', 'human-session', auth)


@pytest.mark.parametrize('drift', ['source', 'policy', 'readers', 'destination', 'expiry'])
def test_drift_during_callbacks_never_returns_stale_content(drift):
    auth = Authority()
    if drift == 'expiry':
        auth.policy = replace(auth.policy, grants=(replace(auth.policy.grants[0], permanent=False,
            expires_at=NOW + timedelta(seconds=1)), auth.policy.grants[1]))
    original = auth.transform
    def transform(*args):
        if drift == 'source': auth.source_value['revision'] = 'v2'
        elif drift == 'policy': auth.policy = replace(auth.policy, revision='p2')
        elif drift == 'readers': auth.current_readers = ['other']
        elif drift == 'destination': auth.destination_digest = 'c'*64
        elif drift == 'expiry': auth.clock += timedelta(seconds=1)
        return original(*args)
    auth.transform = transform
    if drift == 'destination':
        # A concurrent edit before the first destination read is a visible conflict.
        assert preview('recipe', 'human-session', auth)['items'][0]['status'] == 'conflict'
    else:
        with pytest.raises(RecipeError): preview('recipe', 'human-session', auth)


@pytest.mark.parametrize("field", ["attachments", "credentials", "context", "metadata"])
def test_unapproved_fields_never_reach_source(field):
    auth = Authority()
    auth.saved["fields"] = [field]
    with pytest.raises(RecipeError):
        preview("recipe", "human-session", auth)
    assert not auth.source_calls


def test_removed_source_identifier_requires_object_permission():
    auth = Authority()
    auth.members = []
    auth.can_read = lambda _actor, bank, _id: bank != "source"
    with pytest.raises(RecipeError):
        preview("recipe", "human-session", auth)


@pytest.mark.parametrize("drift", ["object", "detail", "deadline"])
def test_final_screen_cannot_change_eligibility(drift):
    auth = Authority()
    calls = 0
    def screen(_text):
        nonlocal calls
        calls += 1
        if calls == 2:
            if drift == "object":
                auth.can_read = lambda *_args: False
                auth.epoch = "g2"
            elif drift == "detail":
                auth.grant_reference = lambda *_args: None
                auth.epoch = "g2"
            else:
                auth.clock = auth.until
        return True
    auth.screen = screen
    with pytest.raises(RecipeError):
        preview("recipe", "human-session", auth)
    assert calls == 2


def test_adapter_mutable_list_is_copied_for_final_comparison():
    auth = Authority()
    auth.readers = lambda *_args: auth.current_readers
    original = auth.transform
    def transform(*args):
        auth.current_readers.append("other")
        return original(*args)
    auth.transform = transform
    with pytest.raises(RecipeError):
        preview("recipe", "human-session", auth)


@pytest.mark.parametrize("previous", [{"revision": "r0"}, {"target_bank": "other"}, {"source_bank": "elsewhere"},
                                     {"audience": ["old"]}, {"transformation_digest": "c" * 64}])
def test_same_document_id_and_content_cannot_authorize_cross_scope_refresh(previous):
    auth = Authority()
    auth.record["scope_digest"] = publication_scope({**auth.saved, **previous}, "one")
    auth.destination = lambda *_: pytest.fail("prior target must not be inspected under the new approval")
    result = preview("recipe", "human-session", auth)
    assert result["items"][0]["status"] == "conflict"
    assert result["requires_review"] and not result["automatic_refresh_eligible"]
    assert "publication_scope_changed" in result["review_reasons"]

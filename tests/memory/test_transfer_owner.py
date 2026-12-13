"""Synthetic isolated installation; no live service or privileged host changes."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from types import SimpleNamespace

import pytest

from anvil_serving.memory import transfer_owner
from anvil_serving.memory.policy import Bank, Grant, Policy, Principal
from anvil_serving.memory.store import StoreError

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='protected POSIX installation')

OWNER = Principal('owner', 'management', True)
HUMAN = Principal('human:' + 'a' * 64, 'human', True)
PLAN = {'source': 'source', 'destination': 'destination', 'documents': {'doc': 'a' * 64},
        'content_sha256': 'b' * 64, 'destination_revision': 'rev1', 'principal': HUMAN.subject, 'revision': 'reviewed'}


def _bytes(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def install(tmp_path, monkeypatch, plan, owner, policy):
    """Return (authority, synthetic policy store, protected paths) for combined tests."""
    directory = tmp_path / 'transfer-install'
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(transfer_owner, '_DIRECTORY', directory)
    def private_file(path):
        info = path.lstat()
        if path.is_symlink() or not path.is_file() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise StoreError('unsafe test file')
        return path.read_bytes()
    monkeypatch.setattr(transfer_owner, '_private_file', private_file)
    paths = {}
    def write(name, value):
        path = directory / name
        path.write_bytes(value if isinstance(value, bytes) else _bytes(value)); path.chmod(0o600)
        paths[name] = path
        return sha256(path.read_bytes()).hexdigest()
    current = datetime.now(timezone.utc)
    start = (current - timedelta(minutes=1)).isoformat().replace('+00:00', 'Z')
    expires = (current + timedelta(hours=1)).isoformat().replace('+00:00', 'Z')
    destroy = (current + timedelta(hours=2)).isoformat().replace('+00:00', 'Z')
    origin = 'https://127.0.0.1:18999'
    plan_hash = write('selection.json', {'schema': 'anvil-memory-transfer-selection/v1', 'selection': plan})
    auth_hash = write('authorization.json', {'schema': 'anvil-memory-transfer-authorization/v1', 'owner': owner.subject,
        'principal': plan['principal'], 'plan_sha256': plan_hash, 'not_before': start, 'expires_at': expires,
        'grants': {'detail': 'destination-grant', 'retain': 'destination-grant', 'export': 'destination-grant'}})
    isolation_hash = write('isolation.json', {'schema': 'anvil-memory-transfer-isolation/v1', 'instance': 'isolated-1',
        'origin': origin, 'certificate_sha256': 'f' * 64, 'banks': [plan['source'], plan['destination']], 'exclusive_writer': True,
        'protected_export_storage': True, 'not_before': start, 'expires_at': expires, 'destroy_by': destroy})
    recovery = {}
    for action, restore, ack in [('subset_export', '1', '2'), ('merge_import', '3', '4')]:
        filename = action + '.json'
        digest = write(filename, {'schema': 'anvil-memory-transfer-recovery/v1', 'operation': action,
            'instance': 'isolated-1', 'origin': origin, 'certificate_sha256': 'f' * 64, 'plan_sha256': plan_hash, 'restore_sha256': restore * 64,
            'ack_sha256': ack * 64, 'verified_at': start, 'expires_at': expires})
        recovery[action] = {'file': filename, 'sha256': digest}
    write('credential.key', b'synthetic-test-token\n')
    write('selected.json', {'schema': 'anvil-memory-transfer-install/v1', 'origin': origin, 'token': 'credential.key',
        'plan': 'selection.json', 'plan_sha256': plan_hash, 'authorization': 'authorization.json',
        'authorization_sha256': auth_hash, 'isolation': 'isolation.json', 'isolation_sha256': isolation_hash,
        'recovery': recovery})
    document = {'owner': owner.subject, 'revision': int(policy.revision), 'humans': [{'subject': plan['principal']}], 'withdrawn': []}
    store = SimpleNamespace(policy=policy, document=document)
    store._root = lambda: None
    store._document = lambda: store.document
    def actor_check(actor, doc):
        if actor != owner or doc['owner'] != owner.subject:
            raise StoreError('owner unavailable')
    store._actor = actor_check
    store.snapshot = lambda: store.policy
    return transfer_owner.load(store, owner, 'selected'), store, paths


@pytest.fixture
def installed(tmp_path, monkeypatch):
    current = datetime.now(timezone.utc) - timedelta(minutes=1)
    policy = Policy('1', (Bank('source', HUMAN.subject, 'human'), Bank('destination', 'service', 'service')),
        (Grant('source-grant', HUMAN.subject, 'human', 'source', current, frozenset({'source', 'export'}), permanent=True),
         Grant('destination-grant', HUMAN.subject, 'human', 'destination', current, frozenset({'detail', 'retain', 'export'}), permanent=True)))
    return install(tmp_path, monkeypatch, deepcopy(PLAN), OWNER, policy)


def test_installed_authority_is_scoped_and_returns_no_implicit_grants(installed):
    authority, _, _ = installed
    assert authority.origin == 'https://127.0.0.1:18999' and authority.token == 'synthetic-test-token'
    assert authority.instance == 'isolated-1' and authority.certificate_sha256 == 'f' * 64
    assert authority.selection('selected') == PLAN and authority.approved(PLAN)
    assert authority.owner_valid(OWNER) and authority.principal(HUMAN.subject) == HUMAN
    assert authority.same_trust('source', 'destination') and not authority.same_trust('destination', 'source')
    assert all(authority.recovered(action) for action in ('subset_export', 'merge_import'))
    assert not authority.recovered('source_retire')
    assert authority.grant(HUMAN, 'destination', 'retain') == 'destination-grant'
    assert authority.grant(HUMAN, 'destination', 'export') == 'destination-grant'
    assert authority.authorized(HUMAN, PLAN) and authority.now() < authority.deadline(PLAN) <= authority.destroy_by
    with pytest.raises(StoreError): authority.grant(HUMAN, 'source', 'source')


@pytest.mark.parametrize('name', ['selected.json', 'selection.json', 'authorization.json', 'isolation.json',
                                  'subset_export.json', 'merge_import.json', 'credential.key'])
def test_recheck_rejects_mutated_or_unsafe_files(installed, name):
    authority, _, paths = installed
    paths[name].write_bytes(b'changed')
    with pytest.raises(Exception): authority.generation()


def test_policy_change_withdrawal_and_unknown_owner_are_denied(installed):
    authority, store, _ = installed
    assert not authority.owner_valid(Principal('other', 'management', True))
    store.document['withdrawn'].append(HUMAN.subject)
    with pytest.raises(StoreError): authority.selection('selected')
    store.document['withdrawn'].clear()
    store.policy = replace(store.policy, revision='2')
    with pytest.raises(StoreError): authority.recovered('subset_export')


def test_absent_installation_is_a_hold_and_bad_names_are_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(transfer_owner, '_DIRECTORY', tmp_path)
    assert transfer_owner.load(None, None, 'missing') is None
    with pytest.raises(StoreError): transfer_owner.load(None, None, '../escape')


def _replace_attestation(paths, kind, mutate):
    path = paths[kind + '.json']
    value = json.loads(path.read_bytes())
    mutate(value)
    path.write_bytes(_bytes(value))
    profile_path = paths['selected.json']
    profile = json.loads(profile_path.read_bytes())
    digest = sha256(path.read_bytes()).hexdigest()
    if kind in ('subset_export', 'merge_import'):
        profile['recovery'][kind]['sha256'] = digest
    else:
        profile[kind + '_sha256'] = digest
    profile_path.write_bytes(_bytes(profile))


@pytest.mark.parametrize(('kind', 'changes'), [
    ('subset_export', {'origin': 'https://127.0.0.1:9999'}),
    ('subset_export', {'certificate_sha256': 'a' * 64}),
    ('merge_import', {'certificate_sha256': 'a' * 64}),
    ('isolation', {'certificate_sha256': 'a' * 64}),
    ('isolation', {'certificate_sha256': 'invalid'}),
    ('authorization', {'grants': {'detail': 'destination-grant', 'retain': 'destination-grant'}}),
    ('merge_import', {'operation': 'subset_export'}),
    ('subset_export', {'instance': 'other'}),
    ('subset_export', {'expires_at': '2000-01-01T00:00:00Z'}),
    ('merge_import', {'verified_at': '2999-01-01T00:00:00Z'}),
    ('merge_import', {'ack_sha256': '3' * 64}),
    ('isolation', {'exclusive_writer': False}),
    ('isolation', {'protected_export_storage': False}),
    ('isolation', {'destroy_by': '2999-01-01T00:00:00Z'}),
    ('authorization', {'expires_at': '2000-01-01T00:00:00Z'}),
])
def test_wrong_or_expired_attestations_hold_even_if_profile_hash_matches(installed, kind, changes):
    _, store, paths = installed
    _replace_attestation(paths, kind, lambda value: value.update(changes))
    with pytest.raises(StoreError, match='transfer installation unavailable'):
        transfer_owner.load(store, OWNER, 'selected')


@pytest.mark.parametrize('origin', ['https://example.test:9999', 'https://192.0.2.1:9999',
                                    'https://127.0.0.1:9999/path', 'http://127.0.0.1:9999', 'https://127.0.0.1',
                                    'https://127.0.0.2:9999', 'https://[::1]:9999'])
def test_unisolated_origin_is_refused(installed, origin):
    _, store, paths = installed
    path = paths['selected.json']
    profile = json.loads(path.read_bytes()); profile['origin'] = origin; path.write_bytes(_bytes(profile))
    with pytest.raises(StoreError): transfer_owner.load(store, OWNER, 'selected')


def test_symlink_replacement_is_rejected(installed):
    authority, _, paths = installed
    credential = paths['credential.key']
    target = credential.with_name('other.key')
    credential.rename(target); credential.symlink_to(target)
    with pytest.raises(StoreError): authority.token

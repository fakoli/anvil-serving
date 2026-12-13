"""Installed authority for isolated, independently attested subset transfers.

Root-owned attestations qualify only the named isolated instance and operation;
they do not qualify a production deployment or authorize content by themselves.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import ipaddress
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from ..memory_access import BANK
from .owner_config import _private_file
from .policy import Principal
from .store import StoreError, _decode

_DIRECTORY = Path('/etc/anvil-serving/memory-transfers')
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')
_PLAN_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z')
_IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z')
_HASH = re.compile(r'[0-9a-f]{64}\Z')
_ACTIONS = ('subset_export', 'merge_import')


def _time(value):
    if type(value) is not str or not value.endswith('Z'):
        raise ValueError
    result = datetime.fromisoformat(value[:-1] + '+00:00')
    if result.utcoffset() != timezone.utc.utcoffset(result):
        raise ValueError
    return result


def _id(value):
    return type(value) is str and _IDENTIFIER.fullmatch(value) is not None


def _origin(value):
    if type(value) is not str or len(value) > 256:
        raise ValueError
    parsed = urlsplit(value)
    address = ipaddress.ip_address(parsed.hostname)
    if (parsed.scheme != 'https' or not address.is_loopback or parsed.username is not None
            or parsed.password is not None or parsed.path or parsed.query or parsed.fragment
            or parsed.port is None or not 1 <= parsed.port <= 65535
            or parsed.netloc != (f'[{address}]' if address.version == 6 else str(address)) + f':{parsed.port}'):
        raise ValueError
    return value


def _file(name):
    if type(name) is not str or _NAME.fullmatch(name) is None:
        raise ValueError
    return _DIRECTORY / name


def _doc(raw, schema, fields):
    value = _decode(raw)
    if type(value) is not dict or set(value) != fields | {'schema'} or value['schema'] != schema:
        raise ValueError
    return value


def load(store, owner, name):
    """Load root-pinned isolated inputs; absent installation is an explicit hold."""
    if type(name) is not str or _PLAN_NAME.fullmatch(name) is None:
        raise StoreError('transfer installation unavailable')
    path = _DIRECTORY / (name + '.json')
    if not os.path.lexists(path):
        return None
    try:
        return InstalledTransfer(store, owner, name, path)
    except Exception:
        raise StoreError('transfer installation unavailable') from None


class InstalledTransfer:
    def __init__(self, store, owner, name, profile_path):
        self.store, self.owner, self.name, self.profile_path = store, owner, name, profile_path
        store._root()
        document = store._document()
        store._actor(owner, document)
        self.policy_revision = store.snapshot().revision
        self.profile_raw = _private_file(profile_path)
        self.profile = _doc(self.profile_raw, 'anvil-memory-transfer-install/v1',
            {'origin', 'token', 'plan', 'plan_sha256', 'authorization', 'authorization_sha256',
             'isolation', 'isolation_sha256', 'recovery'})
        self._origin_value = _origin(self.profile['origin'])
        self.paths = {}
        self.raw = {}
        for kind in ('token', 'plan', 'authorization', 'isolation'):
            path = _file(self.profile[kind])
            self.paths[kind] = path
            self.raw[kind] = _private_file(path)
            if kind != 'token' and (type(self.profile[kind + '_sha256']) is not str or
                    sha256(self.raw[kind]).hexdigest() != self.profile[kind + '_sha256']):
                raise ValueError
        if len(set(self.paths.values()) | {profile_path}) != 5:
            raise ValueError
        self._token_value = self.raw['token'].decode('ascii').removesuffix('\n')
        if not re.fullmatch(r'[!-~]{1,8192}', self._token_value):
            raise ValueError
        self.plan = _doc(self.raw['plan'], 'anvil-memory-transfer-selection/v1', {'selection'})['selection']
        self.auth = _doc(self.raw['authorization'], 'anvil-memory-transfer-authorization/v1',
                         {'owner', 'principal', 'plan_sha256', 'not_before', 'expires_at', 'grants'})
        self.isolation = _doc(self.raw['isolation'], 'anvil-memory-transfer-isolation/v1',
                              {'instance', 'origin', 'certificate_sha256', 'banks', 'exclusive_writer', 'protected_export_storage',
                               'not_before', 'expires_at', 'destroy_by'})
        if (type(self.plan) is not dict or set(self.plan) != {'source', 'destination', 'documents', 'content_sha256',
                'destination_revision', 'principal', 'revision'} or
                not all(_id(self.plan[k]) for k in ('source', 'destination', 'destination_revision', 'revision')) or
                not all(BANK.fullmatch(self.plan[k]) for k in ('source', 'destination')) or
                type(self.plan['principal']) is not str or not re.fullmatch(r'human:[0-9a-f]{64}', self.plan['principal']) or
                self.plan['source'] == self.plan['destination'] or 'fleet-imported' in (self.plan['source'], self.plan['destination']) or
                type(self.plan['documents']) is not dict or not 1 <= len(self.plan['documents']) <= 32 or
                any(not _id(k) or type(v) is not str or not _HASH.fullmatch(v) for k, v in self.plan['documents'].items()) or
                type(self.plan['content_sha256']) is not str or not _HASH.fullmatch(self.plan['content_sha256'])):
            raise ValueError
        if (self.auth['owner'] != owner.subject or self.auth['principal'] != self.plan['principal'] or
                self.auth['plan_sha256'] != self.profile['plan_sha256'] or type(self.auth['grants']) is not dict or
                set(self.auth['grants']) != {'detail', 'retain', 'export'} or
                any(not _id(value) for value in self.auth['grants'].values())):
            raise ValueError
        if (not _id(self.isolation['instance']) or self.isolation['origin'] != self._origin_value or
                type(self.isolation['certificate_sha256']) is not str or not _HASH.fullmatch(self.isolation['certificate_sha256']) or
                self.isolation['exclusive_writer'] is not True or self.isolation['protected_export_storage'] is not True or
                type(self.isolation['banks']) is not list or
                sorted(self.isolation['banks']) != sorted([self.plan['source'], self.plan['destination']])):
            raise ValueError
        if not (_time(self.isolation['not_before']) < _time(self.isolation['expires_at']) <=
                _time(self.isolation['destroy_by']) <= _time(self.isolation['not_before']) + timedelta(hours=24)):
            raise ValueError
        proof_specs = self.profile['recovery']
        if type(proof_specs) is not dict or set(proof_specs) != set(_ACTIONS):
            raise ValueError
        self.proofs = {}
        for action in _ACTIONS:
            spec = proof_specs[action]
            if type(spec) is not dict or set(spec) != {'file', 'sha256'} or type(spec['sha256']) is not str or not _HASH.fullmatch(spec['sha256']):
                raise ValueError
            path = _file(spec['file'])
            if path in self.paths.values() or path == profile_path:
                raise ValueError
            raw = _private_file(path)
            if sha256(raw).hexdigest() != spec['sha256']:
                raise ValueError
            self.paths[action], self.raw[action] = path, raw
            proof = _doc(raw, 'anvil-memory-transfer-recovery/v1',
                         {'operation', 'instance', 'origin', 'certificate_sha256', 'plan_sha256', 'restore_sha256', 'ack_sha256', 'verified_at', 'expires_at'})
            if (proof['operation'] != action or proof['instance'] != self.isolation['instance'] or
                    proof['origin'] != self._origin_value or proof['certificate_sha256'] != self.isolation['certificate_sha256'] or
                    proof['plan_sha256'] != self.profile['plan_sha256'] or
                    any(type(proof[k]) is not str or not _HASH.fullmatch(proof[k]) for k in ('restore_sha256', 'ack_sha256')) or
                    proof['restore_sha256'] == proof['ack_sha256']):
                raise ValueError
            self.proofs[action] = proof
        if self.paths['subset_export'] == self.paths['merge_import']:
            raise ValueError
        if (self.proofs['subset_export']['restore_sha256'], self.proofs['subset_export']['ack_sha256']) == (
                self.proofs['merge_import']['restore_sha256'], self.proofs['merge_import']['ack_sha256']):
            raise ValueError
        self._check()

    def _check(self):
        self.store._root()
        document = self.store._document()
        self.store._actor(self.owner, document)
        policy = self.store.snapshot()
        now = datetime.now(timezone.utc)
        if (policy.revision != self.policy_revision or str(document['revision']) != policy.revision or
                _private_file(self.profile_path) != self.profile_raw or
                any(_private_file(path) != self.raw[kind] for kind, path in self.paths.items()) or
                not any(item['subject'] == self.plan['principal'] for item in document.get('humans', [])) or
                self.plan['principal'] in document['withdrawn'] or
                not {self.plan['source'], self.plan['destination']} <= {bank.bank_id for bank in policy.banks}):
            raise StoreError('transfer authority changed')
        windows = [(self.auth['not_before'], self.auth['expires_at']),
                   (self.isolation['not_before'], self.isolation['expires_at'])]
        windows.extend((proof['verified_at'], proof['expires_at']) for proof in self.proofs.values())
        if any(not (_time(start) <= now < _time(end)) for start, end in windows):
            raise StoreError('transfer authority expired')
        return policy, min(_time(end) for _, end in windows)

    @property
    def origin(self):
        self._check(); return self._origin_value

    @property
    def token(self):
        self._check(); return self._token_value

    @property
    def instance(self):
        self._check(); return self.isolation['instance']

    @property
    def certificate_sha256(self):
        self._check(); return self.isolation['certificate_sha256']

    @property
    def destroy_by(self):
        self._check(); return _time(self.isolation['destroy_by'])

    def owner_valid(self, owner):
        self._check(); return owner == self.owner

    def selection(self, name):
        self._check()
        if name != self.name: raise StoreError('transfer selection unavailable')
        return deepcopy(self.plan)

    def generation(self):
        self._check(); return sha256(self.profile_raw + b'\0' + self.policy_revision.encode()).hexdigest()

    def deadline(self, plan):
        _, deadline = self._check()
        if plan != self.plan: raise StoreError('transfer selection changed')
        return deadline

    def principal(self, subject):
        self._check()
        if subject != self.plan['principal']: raise StoreError('transfer principal unavailable')
        return Principal(subject, 'human', True)

    def same_trust(self, source, destination):
        self._check(); return (source, destination) == (self.plan['source'], self.plan['destination'])

    def recovered(self, action):
        self._check(); return action in self.proofs

    def grant(self, actor, bank, operation):
        self._check()
        if actor != self.principal(self.plan['principal']) or bank != self.plan['destination'] or operation not in self.auth['grants']:
            raise StoreError('transfer grant unavailable')
        return self.auth['grants'][operation]

    def approved(self, plan):
        self._check(); return plan == self.plan

    def authorized(self, actor, plan):
        self._check(); return actor == self.principal(self.plan['principal']) and plan == self.plan

    def now(self):
        self._check(); return datetime.now(timezone.utc)

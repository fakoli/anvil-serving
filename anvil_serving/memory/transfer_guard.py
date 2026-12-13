"""Admission primitive for an isolated transfer backend.

The host must use the *same* lock for authority, selection, destination state,
and enqueue. This module does not enable or advertise a backend capability.
"""
import hashlib
import json
import math
import re
import time
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from .transfer_archive import MAX_ARCHIVE_BYTES, screen_archive

_FIELDS = {'generation', 'deadline', 'instance', 'policy_revision', 'destination_revision', 'selection_digest'}
_HASH = re.compile(r'[0-9a-f]{64}\Z')


class TransferGuardError(ValueError):
    """Admission denied without exposing authority or document contents."""


class TransferGuard:
    """Guard a synchronous enqueue against state protected by a shared lock.

    snapshot() must read authoritative state while lock is held. enqueue() must
    commit the job under that same lock before returning; it must not defer its
    authorization or independently queue a later unchecked action. All state
    changes that affect admission must acquire that lock too.
    """
    def __init__(self, lock, snapshot, *, clock=time.time):
        self._lock, self._snapshot, self._clock = lock, snapshot, clock

    def admit(self, method, target, content_type, body, header, enqueue):
        try:
            if type(header) is not str or len(header) > 4096 or type(body) is not bytes or len(body) > MAX_ARCHIVE_BYTES + 2048:
                raise ValueError
            guard = json.loads(header, object_pairs_hook=_unique)
            if (type(guard) is not dict or set(guard) != _FIELDS or
                    any(type(guard[k]) is not str or not guard[k] or len(guard[k]) > 128
                        for k in ('generation', 'instance', 'policy_revision', 'destination_revision')) or
                    type(guard['selection_digest']) is not str or not _HASH.fullmatch(guard['selection_digest']) or
                    type(guard['deadline']) not in (int, float) or not math.isfinite(guard['deadline'])):
                raise ValueError
            canonical = json.dumps(guard, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)
            if header != canonical:
                raise ValueError
            with self._lock:
                state = self._snapshot()
                selection = state['selection']
                if (state['authorized'] is not True or
                        any(state[k] != guard[k] for k in ('generation', 'instance', 'policy_revision', 'destination_revision', 'selection_digest')) or
                        type(state['deadline']) not in (int, float) or not math.isfinite(state['deadline']) or
                        guard['deadline'] > state['deadline'] or
                        self._clock() >= guard['deadline']):
                    raise ValueError
                _check_request(method, target, content_type, body, selection)
                # Parsing and archive screening take time: check at actual queue boundary.
                if self._clock() >= guard['deadline']:
                    raise ValueError
                result = enqueue()
                return result, hashlib.sha256(header.encode('ascii')).hexdigest()
        except Exception:
            raise TransferGuardError('isolated transfer admission denied') from None


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _check_request(method, target, content_type, body, selection):
    if type(target) is not str or len(target) > 8192:
        raise ValueError
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc or parsed.fragment:
        raise ValueError
    source, destination, documents = selection['source'], selection['destination'], selection['documents']
    export = f'/v1/default/banks/{source}/transfer/export'
    merge = f'/v1/default/banks/{destination}/transfer/import'
    if method == 'POST' and parsed.path in {export, f'/v1/default/banks/{destination}/transfer/export'}:
        query = parse_qs(parsed.query, strict_parsing=True, keep_blank_values=True)
        if (query != {'include_data':['true'], 'include_bank_config':['false'], 'include_history':['false'],
                      'document_id': sorted(documents)} or body):
            raise ValueError
    elif method == 'POST' and parsed.path == merge:
        if parse_qs(parsed.query, strict_parsing=True, keep_blank_values=True) != {'mode':['merge'], 'document_conflict':['skip']}:
            raise ValueError
        if type(content_type) is not str or not re.fullmatch(r'multipart/form-data; boundary=anvil-[0-9a-f]{48}', content_type):
            raise ValueError
        boundary = content_type.split('=', 1)[1]
        prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="transfer.zip"\r\n'
                  'Content-Type: application/zip\r\n\r\n').encode('ascii')
        suffix = f'\r\n--{boundary}--\r\n'.encode('ascii')
        if not body.startswith(prefix) or not body.endswith(suffix):
            raise ValueError
        archive = body[len(prefix):-len(suffix)]
        if b'--' + boundary.encode('ascii') in archive:
            raise ValueError
        screen_archive(archive, source, documents)
        if hashlib.sha256(archive).hexdigest() != selection['archive_sha256']:
            raise ValueError
    elif method == 'GET' and target == selection['download_path'] and not body:
        parts = parsed.path.split('/')
        if parsed.query or parts[:5] != ['', 'v1', 'default', 'files', 'download']:
            raise ValueError
        key = parts[5:]
        if len(key) == 7 and key[0] == 'tenants' and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', key[1]):
            key = key[2:]
        if len(key) != 5 or key[0] != 'banks' or key[1] not in {source, destination} or key[2] != 'exports' or key[4] != 'transfer.zip':
            raise ValueError
        if str(UUID(key[3])) != key[3]:
            raise ValueError
    else:
        raise ValueError

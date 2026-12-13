"""Bounded loopback-only client for isolated Hindsight 1.2.1 transfer rehearsals.

The native export leaves a backend storage artifact. This client does not
establish its deletion or retention; a caller must separately prove custody.
No request is retried after an uncertain submission outcome.
"""
import hashlib
import hmac
import http.client
import json
import math
from io import BytesIO
import re
import secrets
import ssl
import time
from urllib.parse import quote, urlencode, urlsplit
from uuid import UUID
from zipfile import is_zipfile

from ..memory_access import BANK
from ..observability.dashboard.contracts import strict_json
from .transfer_archive import MAX_ARCHIVE_BYTES, MAX_DOCUMENTS

_VERSION = '1.2.1'
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z')
_MAX_JSON = 1024 * 1024
_TIMEOUT = 20.0
_MAX_POLLS = 80
_HASH = re.compile(r'[0-9a-f]{64}\Z')
_PROTOCOL = 'anvil-transfer-guard/v1'
_GUARD_FIELDS = {'generation', 'deadline', 'instance', 'policy_revision', 'destination_revision', 'selection_digest'}


class NativeTransferError(ValueError):
    """Native transfer is unavailable or requires reconciliation."""


def _uuid(value):
    if type(value) is not str:
        raise ValueError
    try:
        if str(UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise ValueError from None
    return value


def _bank(value):
    if type(value) is not str or not BANK.fullmatch(value):
        raise ValueError
    return value


def _documents(values):
    if (type(values) is not list or not 1 <= len(values) <= MAX_DOCUMENTS
            or any(type(item) is not str or not _ID.fullmatch(item) for item in values)
            or len(values) != len(set(values))):
        raise ValueError
    return list(values)


class NativeTransfer:
    """Explicitly qualified isolated backend; no discovery or address fallback."""
    def __init__(self, origin, token, *, instance, certificate_sha256):
        try:
            if type(origin) is not str:
                raise ValueError
            parsed = urlsplit(origin)
            if (parsed.scheme != 'https' or parsed.hostname != '127.0.0.1'
                    or parsed.username is not None or parsed.password is not None or parsed.path not in {'', '/'}
                    or parsed.query or parsed.fragment or parsed.port is None or not 1 <= parsed.port <= 65535
                    or parsed.netloc != f'127.0.0.1:{parsed.port}'
                    or type(token) is not str or not 1 <= len(token) <= 8192
                    or any(ord(char) < 33 or ord(char) > 126 for char in token)
                    or type(instance) is not str or not _ID.fullmatch(instance)
                    or type(certificate_sha256) is not str or not _HASH.fullmatch(certificate_sha256)):
                raise ValueError
            self._port, self._token = parsed.port, token
            self._instance, self._certificate_sha256 = instance, certificate_sha256
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            self._context = context
        except (ValueError, TypeError):
            raise NativeTransferError('isolated transfer configuration unavailable') from None

    def _request(self, method, path, *, deadline, body=None, content_type=None, guard=None, max_bytes=_MAX_JSON, expected_type="application/json", authenticated=True):
        connection = None
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            connection = http.client.HTTPSConnection('127.0.0.1', self._port, timeout=remaining, context=self._context)
            connection.connect()
            sock = connection.sock
            if sock is None:
                raise ValueError
            certificate = sock.getpeercert(binary_form=True)
            if not certificate or not hmac.compare_digest(hashlib.sha256(certificate).hexdigest(), self._certificate_sha256):
                raise ValueError
            sock.settimeout(max(0.001, deadline - time.monotonic()))
            headers = {'Accept':expected_type, 'Connection':'close'}
            if authenticated:
                headers['Authorization'] = 'Bearer ' + self._token
            if content_type is not None:
                headers['Content-Type'] = content_type
            if deadline - time.monotonic() <= 0:
                raise TimeoutError
            # This callback is the final operation before network submission.
            guard_value = None
            if guard is not None:
                if not callable(guard):
                    raise PermissionError
                value = guard()
                if (type(value) is not dict or set(value) != _GUARD_FIELDS
                        or any(type(value[key]) is not str or not _ID.fullmatch(value[key])
                               for key in ('generation', 'instance', 'policy_revision', 'destination_revision'))
                        or value['instance'] != self._instance
                        or type(value['selection_digest']) is not str or not _HASH.fullmatch(value['selection_digest'])
                        or type(value['deadline']) not in (int, float) or not math.isfinite(value['deadline'])
                        or not time.time() < value['deadline'] < 2**53):
                    raise PermissionError
                guard_value = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)
                headers['X-Anvil-Transfer-Guard'] = guard_value
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            sock.settimeout(remaining)
            if guard_value is not None and time.time() >= value['deadline']:
                raise TimeoutError
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            if response.status not in {200, 202, 404}:
                raise ValueError
            if guard_value is not None:
                acknowledgments = response.headers.get_all('X-Anvil-Transfer-Guard-SHA256') or []
                expected = hashlib.sha256(guard_value.encode('ascii')).hexdigest()
                if len(acknowledgments) != 1 or not hmac.compare_digest(acknowledgments[0], expected):
                    raise ValueError
            content_type = response.getheader('Content-Type', '').split(';', 1)[0].strip().lower()
            if response.status != 404 and content_type != expected_type:
                raise ValueError
            raw = bytearray()
            while True:
                if response.isclosed():
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                sock.settimeout(remaining)
                block = response.read1(min(65536, max_bytes + 1 - len(raw)))
                if not block:
                    break
                raw.extend(block)
                if len(raw) > max_bytes:
                    raise ValueError
            if response.length not in (None, 0):
                raise ValueError
            return response.status, bytes(raw)
        except (OSError, http.client.HTTPException, ValueError, TimeoutError, PermissionError):
            raise NativeTransferError('isolated transfer unavailable or unresolved') from None
        finally:
            if connection is not None:
                connection.close()

    def _json(self, method, path, deadline, **kwargs):
        status, raw = self._request(method, path, deadline=deadline, **kwargs)
        try:
            result = strict_json(raw)
            if type(result) is not dict:
                raise ValueError
            return status, result
        except Exception:
            raise NativeTransferError('isolated transfer response unavailable') from None

    def _version(self, deadline):
        status, data = self._json('GET', '/version', deadline, authenticated=False)
        if (status != 200 or data.get('api_version') != _VERSION
                or data.get('anvil_transfer') != {'instance':self._instance, 'protocol':_PROTOCOL}):
            raise NativeTransferError('isolated backend version differs')

    def _bank_exists(self, bank, deadline):
        status, data = self._json('GET', f'/v1/default/banks/{quote(bank, safe="")}/config', deadline)
        if (status != 200 or data.get('bank_id') != bank or type(data.get('config')) is not dict
                or type(data.get('overrides')) is not dict or type(data.get('anvil_transfer_revision')) is not str
                or not _ID.fullmatch(data['anvil_transfer_revision'])):
            raise NativeTransferError('isolated bank unavailable')
        return data['anvil_transfer_revision']

    def destination_revision(self, bank):
        try:
            bank = _bank(bank)
            deadline = time.monotonic() + _TIMEOUT
            self._version(deadline)
            return self._bank_exists(bank, deadline)
        except Exception:
            raise NativeTransferError('isolated bank unavailable') from None

    def _inventory(self, bank, document_ids, deadline):
        self._bank_exists(bank, deadline)
        found = set()
        for document_id in document_ids:
            status, raw = self._request('GET', f'/v1/default/banks/{quote(bank, safe="")}/documents/{quote(document_id, safe="")}', deadline=deadline)
            if status == 404:
                continue
            data = strict_json(raw)
            if status != 200 or type(data) is not dict or data.get('id') != document_id or data.get('bank_id') != bank:
                raise NativeTransferError('isolated document inventory unavailable')
            found.add(document_id)
        self._bank_exists(bank, deadline)
        return found

    def inventory(self, bank, document_ids):
        try:
            bank, document_ids = _bank(bank), _documents(document_ids)
            deadline = time.monotonic() + _TIMEOUT
            self._version(deadline)
            return self._inventory(bank, document_ids, deadline)
        except Exception:
            raise NativeTransferError('isolated document inventory unavailable') from None

    def _job(self, bank, job_id, deadline, *, expected_type):
        status, result = self._json('GET', f'/v1/default/banks/{quote(bank, safe="")}/operations/{_uuid(job_id)}', deadline)
        if (status != 200 or result.get('operation_id') != job_id or result.get('operation_type') != expected_type
                or result.get('status') not in {'pending', 'processing', 'completed', 'failed', 'cancelled'}):
            raise NativeTransferError('isolated transfer job unavailable')
        return result

    def status(self, bank, job_id):
        try:
            bank, job_id = _bank(bank), _uuid(job_id)
            deadline = time.monotonic() + _TIMEOUT
            self._version(deadline)
            value = self._job(bank, job_id, deadline, expected_type='import_documents')['status']
            return {'pending':'pending', 'processing':'pending', 'completed':'completed',
                    'failed':'failed', 'cancelled':'failed'}[value]
        except Exception:
            raise NativeTransferError('isolated transfer job unavailable') from None

    def export(self, bank, document_ids, *, before_dispatch):
        try:
            bank, document_ids = _bank(bank), _documents(document_ids)
            if not callable(before_dispatch):
                raise ValueError
            deadline = time.monotonic() + _TIMEOUT
            self._version(deadline)
            if self._inventory(bank, document_ids, deadline) != set(document_ids):
                raise ValueError
            self._version(deadline)
            binding = None
            def export_guard():
                nonlocal binding
                value = before_dispatch()
                encoded = json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=True, allow_nan=False)
                if binding is None:
                    binding = encoded
                elif encoded != binding:
                    raise PermissionError
                return value
            query = urlencode([('include_data','true'), ('include_bank_config','false'), ('include_history','false')]
                              + [('document_id', item) for item in document_ids])
            status, submitted = self._json('POST', f'/v1/default/banks/{quote(bank, safe="")}/transfer/export?{query}',
                                           deadline, body=b'', guard=export_guard)
            job = _uuid(submitted.get('operation_id'))
            if status != 202 or submitted.get('status') != 'pending':
                raise ValueError
            for _ in range(_MAX_POLLS):
                result = self._job(bank, job, deadline, expected_type='export_documents')
                if result['status'] == 'completed':
                    metadata = result.get('result_metadata')
                    if type(metadata) is not dict:
                        raise ValueError
                    key, byte_size = metadata.get('storage_key'), metadata.get('byte_size')
                    if (type(key) is not str or len(key) > 1024 or type(byte_size) is not int
                            or not 1 <= byte_size <= MAX_ARCHIVE_BYTES):
                        raise ValueError
                    parts = key.split('/')
                    if len(parts) == 5 and parts[:2] == ['banks', bank] and parts[2] == 'exports':
                        _uuid(parts[3])
                    elif (len(parts) == 7 and parts[0] == 'tenants' and _ID.fullmatch(parts[1])
                          and parts[2:5] == ['banks', bank, 'exports']):
                        _uuid(parts[5])
                    else:
                        raise ValueError
                    if parts[-1] != 'transfer.zip':
                        raise ValueError
                    download = '/v1/default/files/download/' + '/'.join(quote(part, safe=':') for part in parts)
                    status, raw = self._request('GET', download, deadline=deadline, guard=export_guard,
                                                max_bytes=MAX_ARCHIVE_BYTES, expected_type='application/zip')
                    if status != 200 or len(raw) != byte_size or not is_zipfile(BytesIO(raw)):
                        raise ValueError
                    return raw
                if result['status'] in {'failed', 'cancelled'}:
                    raise ValueError
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                time.sleep(min(0.1, remaining))
            raise TimeoutError
        except Exception:
            raise NativeTransferError('isolated export unavailable or unresolved') from None

    def merge(self, bank, raw, *, before_dispatch):
        try:
            bank = _bank(bank)
            if (type(raw) is not bytes or not 1 <= len(raw) <= MAX_ARCHIVE_BYTES
                    or not is_zipfile(BytesIO(raw)) or not callable(before_dispatch)):
                raise ValueError
            deadline = time.monotonic() + _TIMEOUT
            self._version(deadline)
            self._bank_exists(bank, deadline)
            self._version(deadline)
            boundary = 'anvil-' + secrets.token_hex(24)
            body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="transfer.zip"\r\n'
                    'Content-Type: application/zip\r\n\r\n').encode() + raw + f'\r\n--{boundary}--\r\n'.encode()
            status, submitted = self._json('POST', f'/v1/default/banks/{quote(bank, safe="")}/transfer/import?mode=merge&document_conflict=skip',
                deadline, body=body, content_type='multipart/form-data; boundary=' + boundary, guard=before_dispatch)
            job = _uuid(submitted.get('operation_id'))
            if status != 202 or submitted.get('status') != 'pending':
                raise ValueError
            return job
        except Exception:
            raise NativeTransferError('isolated merge unavailable or unresolved') from None

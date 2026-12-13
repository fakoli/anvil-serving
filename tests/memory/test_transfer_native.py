"""Synthetic native 1.2.1 transfer contract; no external service."""
import hashlib
import json
import shutil
import ssl
import subprocess
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from zipfile import ZipFile
from urllib.parse import parse_qs, urlsplit

import pytest

from anvil_serving.memory.transfer_native import NativeTransfer, NativeTransferError
from anvil_serving.memory.transfer_guard import TransferGuard, TransferGuardError
from tests.memory.test_transfer_archive import sample_archive

JOB = '11111111-1111-4111-8111-111111111111'
FILE_ID = '22222222-2222-4222-8222-222222222222'
_buffer = BytesIO()
with ZipFile(_buffer, 'w') as archive:
    archive.writestr('manifest.json', '{}')
ARCHIVE = _buffer.getvalue()


@pytest.fixture(scope='session')
def certificate(tmp_path_factory):
    if not shutil.which('openssl'):
        pytest.skip('synthetic TLS fixture requires openssl')
    directory = tmp_path_factory.mktemp('isolated-tls')
    cert, key = directory / 'cert.pem', directory / 'key.pem'
    subprocess.run([shutil.which('openssl'), 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-keyout', str(key), '-out', str(cert), '-days', '1', '-subj', '/CN=isolated-transfer.test'],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    return cert, key, hashlib.sha256(der).hexdigest()


def grant():
    return {'generation':'g1', 'deadline':time.time() + 60, 'instance':'isolated-1',
            'policy_revision':'p1', 'destination_revision':'d1', 'selection_digest':'a'*64}


@pytest.fixture
def backend(certificate):
    state = {'requests':[], 'version':'1.2.1', 'banks':{'source','target'}, 'documents':{'source':{'one','two'},'target':{'two'}},
             'jobs':{}, 'instance':'isolated-1', 'guarded':True, 'ack':'valid', 'expire_queue':False, 'revision':'d1', 'headers':[], 'export_status':'completed', 'size':len(ARCHIVE), 'key':f'tenants/public/banks/source/exports/{FILE_ID}/transfer.zip', 'redirect':False}
    state.update(admission=None, archive=ARCHIVE, acknowledgments=[], copied={})
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args): pass
        def reply(self, status, value, content='application/json'):
            data = json.dumps(value).encode() if content == 'application/json' else value
            self.send_response(status)
            self.send_header('Content-Type', content)
            self.send_header('Content-Length', str(len(data)))
            guard = self.headers.get('X-Anvil-Transfer-Guard')
            if guard and status in (200, 202) and state['ack'] != 'missing':
                ack = hashlib.sha256(guard.encode('ascii')).hexdigest() if state['ack'] == 'valid' else '0'*64
                self.send_header('X-Anvil-Transfer-Guard-SHA256', ack)
                state['acknowledgments'].append(ack)
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self):
            state['requests'].append(('GET', self.path))
            state['headers'].append((self.path, self.headers.get('Authorization'), self.headers.get('X-Anvil-Transfer-Guard')))
            if self.path == '/version':
                value = {'api_version':state['version']}
                if state['guarded']: value['anvil_transfer'] = {'instance':state['instance'], 'protocol':'anvil-transfer-guard/v1'}
                self.reply(200, value); return
            path = urlsplit(self.path).path.split('/')
            if len(path) >= 6 and path[1:4] == ['v1','default','banks']:
                bank = path[4]
                if path[5] == 'config':
                    self.reply(200, {'bank_id':bank, 'config':{}, 'overrides':{}, 'anvil_transfer_revision':state['revision']}) if bank in state['banks'] else self.reply(404, {'detail':'missing'})
                    return
                if path[5] == 'documents':
                    document = path[6]
                    self.reply(200, {'id':document, 'bank_id':bank}) if document in state['documents'].get(bank, set()) else self.reply(404, {'detail':'missing'})
                    return
                if path[5] == 'operations':
                    job = state['jobs'].get(path[6])
                    if job is None: self.reply(404, {'detail':'missing'}); return
                    self.reply(200, {'operation_id':path[6], 'operation_type':job['type'], 'status':job['status'],
                                     'result_metadata':{'storage_key':state['key'], 'byte_size':state['size']}})
                    return
            if self.path.startswith('/v1/default/files/download/'):
                if self.headers.get('Accept') != 'application/zip':
                    self.reply(406, {'detail':'unsupported accept'}); return
                if state['redirect']:
                    self.send_response(302); self.send_header('Location', 'http://example.test/'); self.end_headers(); return
                if state['admission']:
                    try:
                        state['admission'].admit('GET', self.path, None, b'', self.headers.get('X-Anvil-Transfer-Guard'), lambda: None)
                    except TransferGuardError:
                        self.reply(409, {'detail':'denied'}); return
                self.reply(200, state['archive'], 'application/zip'); return
            self.reply(404, {'detail':'missing'})
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get('Content-Length','0')))
            state['requests'].append(('POST',self.path,raw,self.headers.get('Content-Type')))
            state['headers'].append((self.path, self.headers.get('Authorization'), self.headers.get('X-Anvil-Transfer-Guard')))
            if state['expire_queue']:
                time.sleep(0.15)
            guard = json.loads(self.headers.get('X-Anvil-Transfer-Guard', '{}'))
            if guard.get('instance') != state['instance'] or guard.get('deadline', 0) <= time.time():
                self.reply(409, {'detail':'guard denied'}); return
            operation = 'export_documents' if '/transfer/export?' in self.path else 'import_documents'
            def enqueue():
                state['jobs'][JOB] = {'type':operation,'status':state['export_status'] if operation == 'export_documents' else 'completed'}
                if operation == 'import_documents' and state['admission']:
                    with ZipFile(BytesIO(state['archive'])) as archive:
                        item = json.loads(archive.read('documents/000000.json'))
                        state['copied'][item['id']] = item['original_text']
            if state['admission']:
                try:
                    state['admission'].admit('POST', self.path, self.headers.get('Content-Type'), raw,
                                             self.headers.get('X-Anvil-Transfer-Guard'), enqueue)
                except TransferGuardError:
                    self.reply(409, {'detail':'denied'}); return
            else:
                enqueue()
            self.reply(202, {'operation_id':JOB,'status':'pending'})
    class FixtureServer(ThreadingHTTPServer):
        def handle_error(self, *_args): pass
    server = FixtureServer(('127.0.0.1',0), Handler)
    cert, key, pin = certificate
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    state['origin'], state['pin'] = f'https://127.0.0.1:{server.server_port}', pin
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield NativeTransfer(state['origin'], 'synthetic-token', instance='isolated-1', certificate_sha256=pin), state
    finally:
        server.shutdown(); thread.join(); server.server_close()


def test_subset_export_exact_native_api_and_guard(backend):
    client, state = backend
    guards = []
    binding = grant()
    assert client.inventory('target', ['one','two']) == {'two'}
    assert client.export('source', ['one','two'], before_dispatch=lambda: guards.append('guard') or binding) == ARCHIVE
    posts = [row for row in state['requests'] if row[0] == 'POST']
    assert len(posts) == 1 and posts[0][1].startswith('/v1/default/banks/source/transfer/export?')
    assert parse_qs(urlsplit(posts[0][1]).query) == {'include_data':['true'], 'include_bank_config':['false'],
        'include_history':['false'], 'document_id':['one','two']}
    assert guards == ['guard','guard']  # submission and archive read
    assert any(row[1] == '/v1/default/files/download/' + state['key'] for row in state['requests'])


def test_merge_posts_exact_multipart_and_checks_job(backend):
    client, state = backend
    assert client.merge('target', ARCHIVE, before_dispatch=grant) == JOB
    post, = [row for row in state['requests'] if row[0] == 'POST']
    assert post[1] == '/v1/default/banks/target/transfer/import?mode=merge&document_conflict=skip'
    assert post[3].startswith('multipart/form-data; boundary=') and ARCHIVE in post[2]
    assert b'name="file"; filename="transfer.zip"' in post[2]
    assert client.status('target', JOB) == 'completed'
    state['jobs'][JOB]['status'] = 'processing'
    assert client.status('target', JOB) == 'pending'
    state['jobs'][JOB]['status'] = 'failed'
    assert client.status('target', JOB) == 'failed'


def test_version_missing_bank_and_guard_fail_closed(backend):
    client, state = backend
    state['version'] = '1.2.2'
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=grant)
    assert not [row for row in state['requests'] if row[0] == 'POST']
    state['version'] = '1.2.1'
    with pytest.raises(NativeTransferError): client.inventory('missing', ['one'])
    with pytest.raises(NativeTransferError): client.export('source', ['absent'], before_dispatch=grant)
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=lambda:None)
    with pytest.raises(NativeTransferError): client.merge('target', ARCHIVE, before_dispatch=lambda:None)
    assert not [row for row in state['requests'] if row[0] == 'POST']


def test_download_guard_redirect_and_foreign_key_hold(backend):
    client, state = backend
    calls = []
    with pytest.raises(NativeTransferError):
        client.export('source', ['one'], before_dispatch=lambda: calls.append(True) or (grant() if len(calls) == 1 else None))
    assert not any('/files/download/' in row[1] for row in state['requests'])
    state['key'] = f'tenants/public/banks/other/exports/{FILE_ID}/transfer.zip'
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=grant)
    state['key'] = f'tenants/public/banks/source/exports/{FILE_ID}/transfer.zip'
    state['redirect'] = True
    binding = grant()
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=lambda:binding)


@pytest.mark.parametrize('origin', ['http://localhost:8000', 'http://127.0.0.1:8000', 'https://127.0.0.2:8000',
                                    'http://user@127.0.0.1:8000', 'http://127.0.0.1:8000/path'])
def test_requires_exact_loopback_origin(origin):
    with pytest.raises(NativeTransferError): NativeTransfer(origin, 'token', instance='isolated-1', certificate_sha256='a'*64)


def test_bad_size_unknown_job_and_unfinished_export_hold_without_retry(backend, monkeypatch):
    from anvil_serving.memory import transfer_native
    client, state = backend
    state['size'] = len(ARCHIVE) + 1
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=grant)
    state['size'] = len(ARCHIVE)
    state['export_status'] = 'pending'
    monkeypatch.setattr(transfer_native, '_MAX_POLLS', 1)
    before = len([row for row in state['requests'] if row[0] == 'POST'])
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=grant)
    assert len([row for row in state['requests'] if row[0] == 'POST']) == before + 1
    with pytest.raises(NativeTransferError): client.status('target', '33333333-3333-4333-8333-333333333333')


@pytest.mark.parametrize('ids', [[], ['one','one'], ['../other'], ['x'] * 33])
def test_invalid_or_unbounded_selection_never_submits(backend, ids):
    client, state = backend
    with pytest.raises(NativeTransferError): client.export('source', ids, before_dispatch=grant)
    assert not [row for row in state['requests'] if row[0] == 'POST']


def test_deadline_expiring_in_guard_does_not_submit(backend, monkeypatch):
    from types import SimpleNamespace
    from anvil_serving.memory import transfer_native
    client, state = backend
    clock = {'now':0}
    monkeypatch.setattr(transfer_native, 'time', SimpleNamespace(monotonic=lambda:clock['now'], sleep=lambda _:None, time=time.time))
    def guard():
        clock['now'] = 21
        return grant()
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=guard)
    assert not [row for row in state['requests'] if row[0] == 'POST']


def test_invalid_archive_is_never_uploaded(backend):
    client, state = backend
    with pytest.raises(NativeTransferError):
        client.merge('target', b'not a zip', before_dispatch=grant)
    assert not [row for row in state['requests'] if row[0] == 'POST']


def test_certificate_pin_checked_before_any_http_or_credential(backend):
    _client, state = backend
    wrong = NativeTransfer(state['origin'], 'synthetic-token', instance='isolated-1', certificate_sha256='0'*64)
    with pytest.raises(NativeTransferError): wrong.inventory('source', ['one'])
    assert state['requests'] == [] and state['headers'] == []


def test_wrong_or_unsupported_instance_never_gets_secret_or_mutation(backend):
    client, state = backend
    for guarded, instance in ((False, 'isolated-1'), (True, 'replacement')):
        state['requests'].clear(); state['headers'].clear()
        state['guarded'], state['instance'] = guarded, instance
        with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=grant)
        assert state['requests'] == [('GET','/version')]
        assert state['headers'] == [('/version', None, None)]


def test_exact_guard_header_and_pinned_destination_revision(backend):
    client, state = backend
    assert client.destination_revision('target') == 'd1'
    bound = grant()
    assert client.merge('target', ARCHIVE, before_dispatch=lambda:bound) == JOB
    path, authorization, header = next(row for row in state['headers'] if '/transfer/import?' in row[0])
    assert path.endswith('mode=merge&document_conflict=skip') and authorization == 'Bearer synthetic-token'
    assert json.loads(header) == bound
    assert header == json.dumps(bound, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)
    assert all(authorization is None for path, authorization, _ in state['headers'] if path == '/version')
    state['revision'] = None
    with pytest.raises(NativeTransferError): client.destination_revision('target')


@pytest.mark.parametrize('ack', ['wrong', 'missing'])
def test_missing_or_wrong_guard_ack_holds_without_retry(backend, ack):
    client, state = backend
    state['ack'] = ack
    with pytest.raises(NativeTransferError): client.merge('target', ARCHIVE, before_dispatch=grant)
    assert len([row for row in state['requests'] if row[0] == 'POST']) == 1


def test_guard_expiry_at_backend_queue_is_not_accepted_or_retried(backend):
    client, state = backend
    state['expire_queue'] = True
    def expiring():
        value = grant()
        value['deadline'] = time.time() + 0.08
        return value
    with pytest.raises(NativeTransferError): client.merge('target', ARCHIVE, before_dispatch=expiring)
    assert len([row for row in state['requests'] if row[0] == 'POST']) == 1
    assert not state['jobs']


@pytest.mark.parametrize('change', [
    {'instance':'wrong'}, {'deadline':0}, {'selection_digest':'bad'}, {'generation':''},
    {'destination_revision':None}, {'unexpected':'secret'},
])
def test_invalid_guard_never_dispatches(backend, change):
    client, state = backend
    def invalid(): return {**grant(), **change}
    with pytest.raises(NativeTransferError): client.merge('target', ARCHIVE, before_dispatch=invalid)
    assert not [row for row in state['requests'] if row[0] == 'POST']


def test_changed_export_binding_never_downloads(backend):
    client, state = backend
    binding = grant()
    calls = []
    def changed():
        calls.append(True)
        return binding if len(calls) == 1 else {**binding, 'destination_revision':'d2'}
    with pytest.raises(NativeTransferError):
        client.export('source', ['one'], before_dispatch=changed)
    assert len(calls) == 2
    assert not any('/files/download/' in row[1] for row in state['requests'])


def test_managed_tls_admission_refuses_drift_and_copies_exact_subset(backend):
    client, state = backend
    raw, source, documents = sample_archive()
    state['archive'], state['size'] = raw, len(raw)
    state['documents'] = {'source': set(documents), 'target': set()}
    binding = grant()
    lock = threading.RLock()
    selection = {'source': source, 'destination':'target', 'documents':documents,
                 'archive_sha256':hashlib.sha256(raw).hexdigest(),
                 'download_path':'/v1/default/files/download/' + state['key']}
    authority = {**{key: binding[key] for key in ('generation', 'instance', 'policy_revision',
                                                    'destination_revision', 'selection_digest')},
                 'deadline':binding['deadline'], 'authorized': True, 'selection': selection}
    state['admission'] = TransferGuard(lock, lambda: authority)
    for key, changed in [('authorized', False), ('policy_revision', 'p2'),
                         ('destination_revision', 'd2'), ('generation', 'g2')]:
        with lock:
            prior, authority[key] = authority[key], changed
        before = len(state['acknowledgments'])
        with pytest.raises(NativeTransferError):
            client.export(source, sorted(documents), before_dispatch=lambda:binding)
        assert len(state['acknowledgments']) == before and not state['jobs']
        with lock:
            authority[key] = prior
    with lock:
        selection['documents'] = {'other': next(iter(documents.values()))}
    before = len(state['acknowledgments'])
    with pytest.raises(NativeTransferError):
        client.export(source, sorted(documents), before_dispatch=lambda:binding)
    assert len(state['acknowledgments']) == before and not state['jobs']
    with lock:
        selection['documents'] = documents
    exported = client.export(source, sorted(documents), before_dispatch=lambda:binding)
    assert exported == raw
    with lock:
        selection['archive_sha256'] = '0' * 64
    before = len(state['acknowledgments'])
    with pytest.raises(NativeTransferError):
        client.merge('target', exported, before_dispatch=lambda:binding)
    assert len(state['acknowledgments']) == before and not state['copied']
    with lock:
        selection['archive_sha256'] = hashlib.sha256(raw).hexdigest()
        authority['authorized'] = False
    with pytest.raises(NativeTransferError):
        client.merge('target', exported, before_dispatch=lambda:binding)
    assert len(state['acknowledgments']) == before and not state['copied']
    with lock:
        authority['authorized'] = True
    assert client.merge('target', exported, before_dispatch=lambda:binding) == JOB
    assert state['copied'] == {'note-1':'A reusable note.'}
    assert client.status('target', JOB) == 'completed'


@pytest.mark.parametrize('origin', [None, 1, [], {}, b'https://127.0.0.1:443'])
def test_non_string_origin_raises_safe_configuration_error(origin):
    with pytest.raises(NativeTransferError):
        NativeTransfer(origin, 'token', instance='isolated-1', certificate_sha256='a'*64)


def test_colon_tenant_download_passes_native_client_and_guard(backend):
    client, state = backend
    raw, source, documents = sample_archive()
    state['key'] = f'tenants/org:1/banks/source/exports/{FILE_ID}/transfer.zip'
    state['archive'], state['size'] = raw, len(raw)
    state['documents']['source'] = set(documents)
    binding = grant()
    selection = {'source':source, 'destination':'target', 'documents':documents,
                 'archive_sha256':hashlib.sha256(raw).hexdigest(),
                 'download_path':'/v1/default/files/download/' + state['key']}
    authority = {**binding, 'authorized':True, 'selection':selection}
    state['admission'] = TransferGuard(threading.RLock(), lambda:authority)
    assert client.export(source, sorted(documents), before_dispatch=lambda:binding) == raw
    assert ('GET', selection['download_path']) in state['requests']

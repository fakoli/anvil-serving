"""Synthetic native 1.2.1 transfer contract; no external service."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from zipfile import ZipFile
from urllib.parse import parse_qs, urlsplit

import pytest

from anvil_serving.memory.transfer_native import NativeTransfer, NativeTransferError

JOB = '11111111-1111-4111-8111-111111111111'
FILE_ID = '22222222-2222-4222-8222-222222222222'
_buffer = BytesIO()
with ZipFile(_buffer, 'w') as archive:
    archive.writestr('manifest.json', '{}')
ARCHIVE = _buffer.getvalue()


@pytest.fixture
def backend():
    state = {'requests':[], 'version':'1.2.1', 'banks':{'source','target'}, 'documents':{'source':{'one','two'},'target':{'two'}},
             'jobs':{}, 'export_status':'completed', 'size':len(ARCHIVE), 'key':f'tenants/public/banks/source/exports/{FILE_ID}/transfer.zip', 'redirect':False}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args): pass
        def reply(self, status, value, content='application/json'):
            data = json.dumps(value).encode() if content == 'application/json' else value
            self.send_response(status)
            self.send_header('Content-Type', content)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self):
            state['requests'].append(('GET', self.path))
            if self.path == '/version': self.reply(200, {'api_version':state['version']}); return
            path = urlsplit(self.path).path.split('/')
            if len(path) >= 6 and path[1:4] == ['v1','default','banks']:
                bank = path[4]
                if path[5] == 'config':
                    self.reply(200, {'bank_id':bank, 'config':{}, 'overrides':{}}) if bank in state['banks'] else self.reply(404, {'detail':'missing'})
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
                if state['redirect']:
                    self.send_response(302); self.send_header('Location', 'http://example.test/'); self.end_headers(); return
                self.reply(200, ARCHIVE, 'application/zip'); return
            self.reply(404, {'detail':'missing'})
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get('Content-Length','0')))
            state['requests'].append(('POST',self.path,raw,self.headers.get('Content-Type')))
            operation = 'export_documents' if '/transfer/export?' in self.path else 'import_documents'
            state['jobs'][JOB] = {'type':operation,'status':state['export_status'] if operation == 'export_documents' else 'completed'}
            self.reply(202, {'operation_id':JOB,'status':'pending'})
    server = ThreadingHTTPServer(('127.0.0.1',0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield NativeTransfer(f'http://127.0.0.1:{server.server_port}', 'synthetic-token'), state
    finally:
        server.shutdown(); thread.join(); server.server_close()


def test_subset_export_exact_native_api_and_guard(backend):
    client, state = backend
    guards = []
    assert client.inventory('target', ['one','two']) == {'two'}
    assert client.export('source', ['one','two'], before_dispatch=lambda: guards.append('guard') or True) == ARCHIVE
    posts = [row for row in state['requests'] if row[0] == 'POST']
    assert len(posts) == 1 and posts[0][1].startswith('/v1/default/banks/source/transfer/export?')
    assert parse_qs(urlsplit(posts[0][1]).query) == {'include_data':['true'], 'include_bank_config':['false'],
        'include_history':['false'], 'document_id':['one','two']}
    assert guards == ['guard','guard']  # submission and archive read
    assert any(row[1] == '/v1/default/files/download/' + state['key'] for row in state['requests'])


def test_merge_posts_exact_multipart_and_checks_job(backend):
    client, state = backend
    assert client.merge('target', ARCHIVE, before_dispatch=lambda:True) == JOB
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
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=lambda:True)
    assert not [row for row in state['requests'] if row[0] == 'POST']
    state['version'] = '1.2.1'
    with pytest.raises(NativeTransferError): client.inventory('missing', ['one'])
    with pytest.raises(NativeTransferError): client.export('source', ['absent'], before_dispatch=lambda:True)
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=lambda:False)
    with pytest.raises(NativeTransferError): client.merge('target', ARCHIVE, before_dispatch=lambda:False)
    assert not [row for row in state['requests'] if row[0] == 'POST']


def test_download_guard_redirect_and_foreign_key_hold(backend):
    client, state = backend
    calls = []
    with pytest.raises(NativeTransferError):
        client.export('source', ['one'], before_dispatch=lambda: calls.append(True) or len(calls) == 1)
    assert not any('/files/download/' in row[1] for row in state['requests'])
    state['key'] = f'tenants/public/banks/other/exports/{FILE_ID}/transfer.zip'
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=lambda:True)
    state['key'] = f'tenants/public/banks/source/exports/{FILE_ID}/transfer.zip'
    state['redirect'] = True
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=lambda:True)


@pytest.mark.parametrize('origin', ['http://localhost:8000', 'https://127.0.0.1:8000', 'http://127.0.0.2:8000',
                                    'http://user@127.0.0.1:8000', 'http://127.0.0.1:8000/path'])
def test_requires_exact_loopback_origin(origin):
    with pytest.raises(NativeTransferError): NativeTransfer(origin, 'token')


def test_bad_size_unknown_job_and_unfinished_export_hold_without_retry(backend, monkeypatch):
    from anvil_serving.memory import transfer_native
    client, state = backend
    state['size'] = len(ARCHIVE) + 1
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=lambda:True)
    state['size'] = len(ARCHIVE)
    state['export_status'] = 'pending'
    monkeypatch.setattr(transfer_native, '_MAX_POLLS', 1)
    before = len([row for row in state['requests'] if row[0] == 'POST'])
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=lambda:True)
    assert len([row for row in state['requests'] if row[0] == 'POST']) == before + 1
    with pytest.raises(NativeTransferError): client.status('target', '33333333-3333-4333-8333-333333333333')


@pytest.mark.parametrize('ids', [[], ['one','one'], ['../other'], ['x'] * 33])
def test_invalid_or_unbounded_selection_never_submits(backend, ids):
    client, state = backend
    with pytest.raises(NativeTransferError): client.export('source', ids, before_dispatch=lambda:True)
    assert not [row for row in state['requests'] if row[0] == 'POST']


def test_deadline_expiring_in_guard_does_not_submit(backend, monkeypatch):
    from types import SimpleNamespace
    from anvil_serving.memory import transfer_native
    client, state = backend
    clock = {'now':0}
    monkeypatch.setattr(transfer_native, 'time', SimpleNamespace(monotonic=lambda:clock['now'], sleep=lambda _:None))
    def guard():
        clock['now'] = 21
        return True
    with pytest.raises(NativeTransferError): client.export('source', ['one'], before_dispatch=guard)
    assert not [row for row in state['requests'] if row[0] == 'POST']


def test_invalid_archive_is_never_uploaded(backend):
    client, state = backend
    with pytest.raises(NativeTransferError):
        client.merge('target', b'not a zip', before_dispatch=lambda:True)
    assert not [row for row in state['requests'] if row[0] == 'POST']

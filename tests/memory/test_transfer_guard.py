"""Isolated guarded queue checks; no live backend."""
import hashlib
import json
import threading
import time

import pytest

from anvil_serving.memory.transfer_guard import TransferGuard, TransferGuardError
from tests.memory.test_transfer_archive import sample_archive


def test_queue_rechecks_deadline_after_screening():
    raw, source, documents = sample_archive()
    binding = {'generation':'g1', 'instance':'i1', 'policy_revision':'p1', 'destination_revision':'d1',
               'selection_digest':'a'*64, 'deadline':100.0}
    state = {**binding, 'authorized':True,
             'selection':{'source':source, 'destination':'target', 'documents':documents,
                          'archive_sha256':hashlib.sha256(raw).hexdigest(), 'download_path':'/download'}}
    clock = iter([99.0, 100.0])
    guard = TransferGuard(threading.Lock(), lambda:state, clock=lambda:next(clock))
    header = json.dumps(binding, sort_keys=True, separators=(',', ':'))
    queue = []
    target = '/v1/default/banks/source/transfer/export?include_data=true&include_bank_config=false&include_history=false&document_id=note-1'
    with pytest.raises(TransferGuardError):
        guard.admit('POST', target, None, b'', header, lambda:queue.append(True))
    assert not queue


def test_archive_body_mismatch_rejected():
    raw, source, documents = sample_archive()
    binding = {'generation':'g1', 'instance':'i1', 'policy_revision':'p1', 'destination_revision':'d1',
               'selection_digest':'a'*64, 'deadline':time.time()+60}
    state = {**binding, 'authorized':True,
             'selection':{'source':source, 'destination':'target', 'documents':documents,
                          'archive_sha256':'0'*64, 'download_path':'/download'}}
    guard = TransferGuard(threading.Lock(), lambda:state)
    body = (b'--anvil-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\r\nContent-Disposition: form-data; name="file"; filename="transfer.zip"\r\n'
            b'Content-Type: application/zip\r\n\r\n' + raw + b'\r\n--anvil-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa--\r\n')
    header = json.dumps(binding, sort_keys=True, separators=(',', ':'))
    queue = []
    with pytest.raises(TransferGuardError):
        guard.admit('POST', '/v1/default/banks/target/transfer/import?mode=merge&document_conflict=skip',
                    'multipart/form-data; boundary=anvil-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', body, header, lambda:queue.append(True))
    assert not queue


def test_withdrawal_under_lock_precedes_waiting_enqueue():
    raw, source, documents = sample_archive()
    binding = {'generation':'g1', 'instance':'i1', 'policy_revision':'p1', 'destination_revision':'d1',
               'selection_digest':'a'*64, 'deadline':time.time()+60}
    state = {**binding, 'authorized':True,
             'selection':{'source':source, 'destination':'target', 'documents':documents,
                          'archive_sha256':hashlib.sha256(raw).hexdigest(), 'download_path':'/download'}}
    lock = threading.Lock()
    guard = TransferGuard(lock, lambda:state)
    header = json.dumps(binding, sort_keys=True, separators=(',', ':'))
    target = '/v1/default/banks/source/transfer/export?include_data=true&include_bank_config=false&include_history=false&document_id=note-1'
    outcomes = []
    def submit():
        try:
            guard.admit('POST', target, None, b'', header, lambda:outcomes.append('queued'))
        except TransferGuardError:
            outcomes.append('denied')
    with lock:
        worker = threading.Thread(target=submit)
        worker.start()
        state['authorized'] = False
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert outcomes == ['denied']


def test_trusted_deadline_and_ambiguous_query_are_rejected():
    raw, source, documents = sample_archive()
    binding = {'generation':'g1', 'instance':'i1', 'policy_revision':'p1', 'destination_revision':'d1',
               'selection_digest':'a'*64, 'deadline':time.time()+60}
    state = {**binding, 'authorized':True,
             'selection':{'source':source, 'destination':'target', 'documents':documents,
                          'archive_sha256':hashlib.sha256(raw).hexdigest(), 'download_path':'/download'}}
    guard = TransferGuard(threading.Lock(), lambda:state)
    header = json.dumps(binding, sort_keys=True, separators=(',', ':'))
    target = '/v1/default/banks/source/transfer/export?include_data=true&include_bank_config=false&include_history=false&document_id=note-1'
    state['deadline'] -= 1
    with pytest.raises(TransferGuardError):
        guard.admit('POST', target, None, b'', header, lambda:None)
    state['deadline'] = binding['deadline']
    with pytest.raises(TransferGuardError):
        guard.admit('POST', target + '&include_data=', None, b'', header, lambda:None)
    with pytest.raises(TransferGuardError):
        guard.admit('GET', '/download', None, b'', header, lambda:None)


@pytest.mark.parametrize('tenant', ['.', '..', '-prefix'])
def test_download_rejects_unsafe_tenant_path(tenant):
    raw, source, documents = sample_archive()
    binding = {'generation':'g1', 'instance':'i1', 'policy_revision':'p1', 'destination_revision':'d1',
               'selection_digest':'a'*64, 'deadline':time.time()+60}
    path = f'/v1/default/files/download/tenants/{tenant}/banks/source/exports/11111111-1111-4111-8111-111111111111/transfer.zip'
    state = {**binding, 'authorized':True,
             'selection':{'source':source, 'destination':'target', 'documents':documents,
                          'archive_sha256':hashlib.sha256(raw).hexdigest(), 'download_path':path}}
    guard = TransferGuard(threading.Lock(), lambda:state)
    header = json.dumps(binding, sort_keys=True, separators=(',', ':'))
    with pytest.raises(TransferGuardError):
        guard.admit('GET', path, None, b'', header, lambda:None)


def test_multipart_boundary_inside_screened_zip_is_refused():
    from copy import deepcopy
    from io import BytesIO, UnsupportedOperation
    from zipfile import ZIP_STORED, ZipFile
    from anvil_serving.memory.transfer_archive import screen_archive
    from tests.memory.test_transfer_archive import _DOCUMENT, _UTF8Entry, _BASE_MANIFEST

    boundary = 'anvil-' + 'a'*48
    document = deepcopy(_DOCUMENT)
    document['original_text'] = 'approved note --' + boundary
    document['chunks'], document['facts'] = [], []
    manifest = {**_BASE_MANIFEST, 'document_count':1, 'fact_count':0}
    class Stream(BytesIO):
        def seek(self, *_args): raise UnsupportedOperation
    output = Stream()
    with ZipFile(output, 'w') as archive:
        for name, value in [('documents/000000.json', document), ('manifest.json', manifest)]:
            archive.writestr(_UTF8Entry(name), json.dumps(value).encode(), compress_type=ZIP_STORED)
    raw = output.getvalue()
    documents = {document['id']:hashlib.sha256(document['original_text'].encode()).hexdigest()}
    assert screen_archive(raw, 'source', documents)['document_count'] == 1
    binding = {'generation':'g1', 'instance':'i1', 'policy_revision':'p1', 'destination_revision':'d1',
               'selection_digest':'a'*64, 'deadline':time.time()+60}
    state = {**binding, 'authorized':True,
             'selection':{'source':'source', 'destination':'target', 'documents':documents,
                          'archive_sha256':hashlib.sha256(raw).hexdigest(), 'download_path':'/download'}}
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="transfer.zip"\r\n'
            'Content-Type: application/zip\r\n\r\n').encode() + raw + f'\r\n--{boundary}--\r\n'.encode()
    queued = []
    with pytest.raises(TransferGuardError):
        TransferGuard(threading.Lock(), lambda:state).admit('POST',
            '/v1/default/banks/target/transfer/import?mode=merge&document_conflict=skip',
            'multipart/form-data; boundary=' + boundary, body,
            json.dumps(binding, sort_keys=True, separators=(',', ':')), lambda:queued.append(True))
    assert not queued

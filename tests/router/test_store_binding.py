"""A store binding survives device renumbering and still refuses another file."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import sqlite3
import sys

import pytest

from anvil_serving.router import container_owner as custody, keys, maintenance
from anvil_serving.router.keys import KeyStore, KeyStoreError, _bind_router_store
from tests.router.test_container_owner import record as record
from tests.router.test_owner_recovery import config as config

pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='native custody uses POSIX fences')


def marker_of(store):
    return Path(str(store.path) + '.router-owner')


def earlier_boot(store, *, store_shift=1, gate_shift=1):
    """Leave the marker as another boot wrote it: same inodes, other device numbers.

    A test cannot make the kernel renumber a mounted device. Changing the
    recorded number instead gives the validator the same disagreement.
    """
    marker = marker_of(store)
    value = json.loads(marker.read_text())
    value['store_identity'][0] += store_shift
    value['gate_identity'][0] += gate_shift
    marker.write_text(json.dumps(value, sort_keys=True, separators=(',', ':')))
    return value


def run_row(store):
    with store._connect() as db:
        db.row_factory = sqlite3.Row
        return db.execute('SELECT * FROM usage_runs').fetchone()


def anchored(store, value):
    """Anchor one incarnation record to the marker bytes on disk, as its writer did."""
    value = deepcopy(value)
    value['anchor']['store_binding_sha256'] = custody.digest(json.loads(marker_of(store).read_text()))
    custody.write(store, value, None)
    return value


def test_renumbered_device_keeps_binding_marker_bytes_and_ledger_digest(record, capfd):
    store, _, value = record
    current = json.loads(marker_of(store).read_text())
    recorded = earlier_boot(store)
    written = marker_of(store).read_bytes()
    # The old writer's exact format is the stable form: no field is added or rewritten.
    assert written == json.dumps({
        'gate_identity': [current['gate_identity'][0] + 1, current['gate_identity'][1]], 'owner_id': 'fixture',
        'schema': 'router-store-owner/v1', 'state_path': current['state_path'],
        'store_identity': [current['store_identity'][0] + 1, current['store_identity'][1]],
    }, sort_keys=True, separators=(',', ':')).encode()
    value = anchored(store, value)

    assert custody.binding(store) == recorded
    assert custody.read(store, run_row(store), value['anchor']['configuration_revision']) == value
    store.create('admin_fixture', ['llm.primary'], ['/v1/chat/completions'])
    assert KeyStore(store.path).list_keys()[0]['name'] == 'admin_fixture'

    capfd.readouterr()
    observe = _bind_router_store(store.path, recorded['state_path'], 'fixture')  # The next router start.
    assert observe() == (0, False)
    assert ('[anvil] event=store_binding_device_renumbered recorded_device=%d current_device=%d\n' % (
        recorded['store_identity'][0], current['store_identity'][0])) in capfd.readouterr().err
    assert marker_of(store).read_bytes() == written
    assert custody.digest(custody.binding(store)) == value['anchor']['store_binding_sha256']


def test_unchanged_device_numbers_report_no_renumbering(record, capfd):
    store, _, _ = record
    state = custody.binding(store)['state_path']
    capfd.readouterr()
    assert _bind_router_store(store.path, state, 'fixture')() == (0, False)
    assert 'store_binding_device_renumbered' not in capfd.readouterr().err


@pytest.mark.parametrize('change', ['replaced_directory', 'copied_store', 'replaced_store', 'replaced_gate'])
def test_renumbered_binding_still_refuses_another_file(record, change):
    store, _, _ = record
    earlier_boot(store)
    custody.binding(store)  # The untouched store is accepted across the renumbering.
    parent = store.path.parent
    target = store
    if change == 'replaced_directory':
        shutil.copytree(parent, parent.with_name('copy'))
        parent.rename(parent.with_name('aside'))
        parent.with_name('copy').rename(parent)
    elif change == 'copied_store':
        copy = parent.with_name('elsewhere')
        copy.mkdir(mode=0o700)
        for suffix in ('', '.router-owner', '.router-writers.lock'):
            shutil.copy2(str(store.path) + suffix, str(copy / store.path.name) + suffix)
        target = KeyStore(copy / store.path.name, _defer_open=True)
    else:
        path = store.path if change == 'replaced_store' else Path(str(store.path) + '.router-writers.lock')
        replacement = path.with_name(path.name + '.replacement')
        shutil.copy2(path, replacement)
        replacement.replace(path)
    with pytest.raises(KeyStoreError):
        custody.binding(target)
    with pytest.raises(KeyStoreError):
        KeyStore(target.path).list_keys()
    with pytest.raises(KeyStoreError):
        _bind_router_store(target.path, json.loads(marker_of(target).read_text())['state_path'], 'fixture')


@pytest.mark.parametrize('change', ['store_inode', 'gate_inode', 'one_device', 'owner', 'devices_after_anchor'])
def test_renumbered_binding_still_refuses_a_tampered_marker(record, change):
    store, _, value = record
    recorded = earlier_boot(store)
    value = anchored(store, value)
    revision = value['anchor']['configuration_revision']
    assert custody.read(store, run_row(store), revision) == value
    tampered = deepcopy(recorded)
    if change == 'store_inode':
        tampered['store_identity'][1] += 1
    elif change == 'gate_inode':
        tampered['gate_identity'][1] += 1
    elif change == 'one_device':
        # The two files shared a device when bound; a record that says otherwise is not a renumbering.
        tampered['store_identity'][0] += 1
    elif change == 'owner':
        tampered['owner_id'] = 'other'
    else:
        tampered['store_identity'][0] += 7
        tampered['gate_identity'][0] += 7
    marker_of(store).write_text(json.dumps(tampered, sort_keys=True, separators=(',', ':')))
    if change in {'store_inode', 'gate_inode', 'one_device'}:
        with pytest.raises(KeyStoreError):
            custody.binding(store)
        with pytest.raises(KeyStoreError):
            KeyStore(store.path).list_keys()
    if change != 'devices_after_anchor':
        with pytest.raises(KeyStoreError):
            _bind_router_store(store.path, recorded['state_path'], 'fixture')
    # Every edit, even one to a number that is no longer compared, breaks the ledger's digest.
    with pytest.raises(KeyStoreError):
        custody.read(store, run_row(store), revision)


def test_storage_policy_and_legacy_frontier_follow_the_inode(record, monkeypatch):
    store, _, _ = record
    info = store.path.stat()
    policy = Path(str(store.path) + '.sqlite-policy')
    frontier = Path(str(store.path) + '.maintenance-legacy.json')
    receipt = {'synthetic_receipt': True}
    monkeypatch.setattr(maintenance, 'validate_legacy', lambda value: value)

    def publish(device, inode):
        policy.write_text(json.dumps({'schema': 'router-sqlite-policy/v1', 'journal_mode': 'wal',
                                      'store_identity': [device, inode]}))
        frontier.write_text(json.dumps({'schema': 'router-legacy-frontier/v1', 'receipt': receipt,
                                        'store_identity': [device, inode], 'configuration_revision': 'a' * 64}))
        policy.chmod(0o600); frontier.chmod(0o600)

    publish(info.st_dev + 1, info.st_ino)
    assert keys._storage_policy(store.path)['store_identity'] == [info.st_dev + 1, info.st_ino]
    assert maintenance.legacy_frontier(store) == custody.digest(receipt)
    publish(info.st_dev, info.st_ino + 1)
    with pytest.raises(KeyStoreError):
        keys._storage_policy(store.path)
    with pytest.raises(KeyStoreError):
        maintenance.legacy_frontier(store)

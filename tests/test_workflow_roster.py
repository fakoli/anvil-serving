"""Synthetic Docker and mountinfo proofs for workflow writer custody."""

import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from anvil_serving import router_current_stop as bootstrap, router_manage

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='Linux mount namespace')

WORKFLOW = '/fixture/workflows'
OBSERVER = 'a' * 64
WRITER = 'b' * 64
SERVICE_UID = 2001
ROOT_DEVICE = os.makedev(8, 1) if sys.platform == 'linux' else 0


def mount(source, target='/fixture-target', *, readonly=False, kind='bind'):
    return {'Source': source, 'Destination': target, 'RW': not readonly, 'Type': kind}


def row(identity, *mounts):
    return {'id': identity, 'status': 'running', 'mounts': list(mounts), 'pid': 10,
            'privileged': False, 'readonly': True, 'cap_drop': ['ALL'], 'cap_add': None,
            'security_opt': ['no-new-privileges:true'], 'user': 'nobody'}


@pytest.fixture
def roster(monkeypatch):
    root = b'12 1 8:1 / / rw - ext4 /dev/synthetic rw\n'
    fixture = SimpleNamespace(rows=[], table=root, tables=[], samples=[], projections=[], inspect_calls=0,
                              lineages={}, observer_proofs=[])
    fixture.lineages[WORKFLOW] = (WORKFLOW, ((ROOT_DEVICE, 100, stat.S_IFDIR),))
    fixture.lineages['/same-device-alias'] = ('/same-device-alias', fixture.lineages[WORKFLOW][1])

    def mountinfo():
        fixture.samples.append(True)
        return fixture.tables.pop(0) if fixture.tables else fixture.table

    def lineage(path):
        return fixture.lineages.get(path, (path, ((ROOT_DEVICE, 10, stat.S_IFDIR),)))

    def verify_observer(container, bind, source, uid):
        assert container['id'] == OBSERVER and bind == mount('/', readonly=True)
        assert source == Path(WORKFLOW) and uid == SERVICE_UID
        fixture.observer_proofs.append(uid)
        return {'observer': container['id'], 'proof_revision': len(fixture.observer_proofs) if fixture.drift else 1}

    def run(argv, **_kwargs):
        if argv[:2] == ['docker', 'ps']:
            payload = '\n'.join(item['id'] for item in fixture.rows)
        else:
            assert argv[:3] == ['docker', 'inspect', '--format']
            fixture.inspect_calls += 1
            fixture.projections.append(argv[3])
            payload = '\n'.join(json.dumps(item) for item in fixture.rows)
        return SimpleNamespace(returncode=0, stdout=payload + '\n' if payload else '')

    fixture.drift = False
    fixture.run = run
    monkeypatch.setattr(bootstrap, '_mountinfo', mountinfo)
    monkeypatch.setattr(router_manage, '_storage_lineage', lineage)
    monkeypatch.setitem(sys.modules, 'anvil_serving.router.workflow_observer',
                        SimpleNamespace(verify_root_observer=verify_observer))
    return fixture


def proof(roster, **options):
    return bootstrap._workflow_writer_roster(WORKFLOW, _run=roster.run, execution_env=None, **options)


@pytest.mark.parametrize(('filesystem', 'nested_filesystem'), [
    ('xfs', 'ext4'),
    ('ext4', 'fuse.synthetic'),
    ('tmpfs', 'fuse.synthetic'),
])
def test_nonordinary_mount_with_disjoint_devices_can_coexist(roster, filesystem, nested_filesystem):
    source = '/fixture-home/disjoint'
    roster.table += (f'13 12 8:2 / /fixture-home rw - {filesystem} /dev/synthetic rw\n'
                     f'14 13 8:3 / {source}/nested rw - {nested_filesystem} /dev/synthetic rw\n').encode()
    roster.lineages[source] = (source, ((os.makedev(8, 2), 20, stat.S_IFDIR),))
    baseline = proof(roster)
    roster.rows.append(row(OBSERVER, mount(source)))
    assert proof(roster) == baseline  # Unrelated containers stay outside the returned custody digest.


@pytest.mark.parametrize(('source', 'filesystem'), [('/proc', 'proc'), ('/sys', 'sysfs')])
def test_exact_pseudo_bind_requires_readonly_verified_root_in_same_row(roster, source, filesystem):
    roster.table += f'13 12 0:20 / {source} rw - {filesystem} none rw\n'.encode()
    roster.lineages[source] = (source, ((os.makedev(0, 20), 20, stat.S_IFDIR),))
    read_only = mount(source, '/fixture-pseudo', readonly=True)
    root = mount('/', readonly=True)
    roster.rows = [row(WRITER, read_only)]
    with pytest.raises(ValueError):
        proof(roster, service_uid=SERVICE_UID)
    roster.rows = [row(OBSERVER, root), row(WRITER, read_only)]
    with pytest.raises(ValueError):
        proof(roster, service_uid=SERVICE_UID)
    roster.rows = [row(OBSERVER, root, mount(source, '/fixture-pseudo'))]
    with pytest.raises(ValueError):
        proof(roster, service_uid=SERVICE_UID)
    roster.rows = [row(OBSERVER, read_only, root)]
    assert proof(roster, service_uid=SERVICE_UID)['observers'] == ({'observer': OBSERVER, 'proof_revision': 1},)


@pytest.mark.parametrize('source', ['/fixture-proc', '/fixture-proc/children', '/fixture-local'])
def test_procfs_alias_covering_or_nested_mount_is_refused(roster, source):
    roster.table += (b'13 12 0:20 / /fixture-proc rw - proc none rw\n'
                     b'14 12 8:2 / /fixture-local rw - ext4 /dev/synthetic rw\n'
                     b'15 14 0:20 / /fixture-local/nested rw - proc none rw\n')
    device = os.makedev(8, 2) if source == '/fixture-local' else os.makedev(0, 20)
    roster.lineages[source] = (source, ((device, 20, stat.S_IFDIR),))
    roster.rows = [row(OBSERVER, mount(source, readonly=True))]
    with pytest.raises(ValueError):
        proof(roster, service_uid=SERVICE_UID)


def test_procfs_source_cannot_escape_validation_through_resolved_path(roster):
    source = '/fixture-proc/self/root/fixture-other'
    roster.table += b'13 12 0:20 / /fixture-proc rw - proc none rw\n'
    roster.lineages[source] = ('/fixture-other', ((ROOT_DEVICE, 20, stat.S_IFDIR),))
    roster.rows = [row(OBSERVER, mount(source, readonly=True))]
    with pytest.raises(ValueError):
        proof(roster, service_uid=SERVICE_UID)


def test_nested_same_device_blocks_nonordinary_mount(roster):
    source = '/fixture-home/disjoint'
    roster.table += (b'13 12 8:2 / /fixture-home rw - ext4 /dev/synthetic rw\n'
                     b'14 13 8:1 /fixture /fixture-home/disjoint/alias rw - ext4 /dev/synthetic rw\n')
    roster.lineages[source] = (source, ((os.makedev(8, 2), 20, stat.S_IFDIR),))
    roster.rows = [row(OBSERVER, mount(source))]
    with pytest.raises(ValueError):
        proof(roster)


def test_disjoint_device_proof_must_match_storage_lineage_and_second_mountinfo(roster):
    source = '/fixture-home'
    separate = roster.table + b'13 12 8:2 / /fixture-home rw - ext4 /dev/synthetic rw\n'
    alias = separate + b'14 13 8:1 /fixture /fixture-home/alias rw - ext4 /dev/synthetic rw\n'
    roster.rows = [row(OBSERVER, mount(source))]
    roster.table = separate
    with pytest.raises(ValueError):
        proof(roster)  # Synthetic stat device still reports the protected device.
    roster.lineages[source] = (source, ((os.makedev(8, 2), 20, stat.S_IFDIR),))
    roster.tables[:] = [separate, alias]
    with pytest.raises(ValueError):
        proof(roster)


def test_root_observer_is_sampled_twice_and_bound_in_roster(roster):
    roster.rows = [row(OBSERVER, mount('/', readonly=True))]
    observed = proof(roster, service_uid=SERVICE_UID)
    assert roster.observer_proofs == [SERVICE_UID, SERVICE_UID]
    assert roster.inspect_calls == 2
    assert observed['observers'] == ({'observer': OBSERVER, 'proof_revision': 1},)
    for field in ('pid', 'privileged', 'readonly', 'cap_drop', 'cap_add', 'security_opt', 'user'):
        assert f'"{field}":' in roster.projections[0]


def test_root_observer_proof_drift_is_rejected(roster):
    roster.rows = [row(OBSERVER, mount('/', readonly=True))]
    roster.drift = True
    with pytest.raises(ValueError):
        proof(roster, service_uid=SERVICE_UID)
    assert roster.observer_proofs == [SERVICE_UID, SERVICE_UID]


def test_unverified_root_observer_is_rejected(roster, monkeypatch):
    roster.rows = [row(OBSERVER, mount('/', readonly=True))]

    def refuse_observer(*_args):
        raise ValueError('unverified observer')

    helper = sys.modules['anvil_serving.router.workflow_observer']
    monkeypatch.setattr(helper, 'verify_root_observer', refuse_observer)
    with pytest.raises(ValueError, match='unverified observer'):
        proof(roster, service_uid=SERVICE_UID)


@pytest.mark.parametrize('wrong_mount', [mount('/'), mount('/.', readonly=True), mount('/', readonly=True, kind='volume')])
def test_root_observer_exception_requires_exact_bind_and_read_only(roster, wrong_mount):
    roster.rows = [row(OBSERVER, wrong_mount)]
    with pytest.raises(ValueError):
        proof(roster)
    assert not roster.observer_proofs


def test_root_observer_uid_defaults_to_path_owner_and_running_uid_must_match(roster, monkeypatch):
    roster.rows = [row(OBSERVER, mount('/', readonly=True))]
    owner = [SERVICE_UID]
    stat_path = Path.stat

    def stat_owner(path, *args, **kwargs):
        if str(path) == WORKFLOW:
            return SimpleNamespace(st_uid=owner[0])
        return stat_path(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'stat', stat_owner)
    assert proof(roster)['writer'] is None
    roster.rows.append(row(WRITER, mount(WORKFLOW, '/fixture-workflows')))
    assert proof(roster, service_uid=SERVICE_UID, allowed_id=WRITER, allowed_target='/fixture-workflows')['writer'] == WRITER
    owner[0] = SERVICE_UID + 1
    with pytest.raises(ValueError):
        proof(roster, service_uid=SERVICE_UID, allowed_id=WRITER, allowed_target='/fixture-workflows')


def test_readonly_observer_does_not_authorize_a_separate_alias(roster):
    roster.rows = [row(OBSERVER, mount('/', readonly=True), mount('/same-device-alias', readonly=True))]
    with pytest.raises(ValueError):
        proof(roster, service_uid=SERVICE_UID)


def test_running_writer_requires_exact_physical_source(roster):
    alias = '/writer-alias'
    target = '/fixture-workflows'
    roster.lineages[alias] = roster.lineages[WORKFLOW]
    roster.rows = [row(WRITER, mount(alias, target))]
    with pytest.raises(ValueError):
        proof(roster, allowed_id=WRITER, allowed_target=target)


@pytest.mark.parametrize('user', [None, 'observer', '0:1', '1:0', '1:4294967295', '1' * 5000 + ':1'])
def test_workflow_identity_requires_nonroot_numeric_user_and_group(user):
    with pytest.raises(ValueError, match='router container custody unavailable'):
        bootstrap._workflow_service_identity(user)

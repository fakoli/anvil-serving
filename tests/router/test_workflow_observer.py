"""Synthetic process and mount custody fixtures for the read-only host observer."""
import json
import os
from pathlib import Path, PurePosixPath
import sys
from types import SimpleNamespace

import pytest

from anvil_serving.router import workflow_observer as observer

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='Linux process-root and mount custody')
PID = 123
DESTINATION = '/host/root'


@pytest.fixture
def proof_fixture(tmp_path, monkeypatch):
    source = tmp_path / 'protected-workflow'
    source.mkdir(mode=0o700)
    metadata = source.lstat()
    service_uid = metadata.st_uid or 1000
    observer_uid = 65534 if service_uid != 65534 else 65533
    original_stat = Path.stat

    def host_device(path, *args, **kwargs):
        if path == Path('/'):
            return SimpleNamespace(st_dev=metadata.st_dev)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'stat', host_device)
    proc = tmp_path / 'proc'
    process = proc / str(PID)
    process.mkdir(parents=True)
    (process / 'ns').mkdir()
    (process / 'ns/mnt').touch()
    process_stat = f'{PID} (observer ) name) S ' + '0 ' * 18 + '1234567 0\n'
    (process / 'stat').write_text(process_stat)
    status = (f'Pid:\t{PID}\nUid:\t' + '\t'.join([str(observer_uid)] * 4) + '\n'
              + ''.join(f'Cap{field}:\t0000000000000000\n' for field in ('Inh', 'Prm', 'Eff', 'Bnd', 'Amb'))
              + 'NoNewPrivs:\t1\n')
    (process / 'status').write_text(status)
    device = f'{os.major(metadata.st_dev)}:{os.minor(metadata.st_dev)}'
    mountinfo = (f'1 0 0:1 / / rw - overlay overlay rw\n'
                 f'2 1 {device} / {DESTINATION} ro,relatime - ext4 synthetic rw\n'
                 '3 1 0:2 / /host/proc ro - proc proc rw\n'
                 '4 1 0:3 / /host/sys ro - sysfs sysfs rw\n')
    (process / 'mountinfo').write_text(mountinfo)
    root = {'Type':'bind', 'Source':'/', 'Destination':DESTINATION, 'RW':False}
    row = {'status':'running', 'id':'a'*64, 'pid':PID, 'privileged':False, 'readonly':True,
           'cap_drop':['ALL'], 'cap_add':None, 'security_opt':['no-new-privileges:true', 'label=disable'], 'user':'nobody',
           'mounts':[root, {'Type':'bind', 'Source':'/proc', 'Destination':'/host/proc', 'RW':False},
                     {'Type':'bind', 'Source':'/sys', 'Destination':'/host/sys', 'RW':False}]}
    monkeypatch.setattr(observer, '_PROC', proc)

    def visible(_fd, target):
        assert target == PurePosixPath(DESTINATION + str(source))
        return metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_uid, metadata.st_gid

    monkeypatch.setattr(observer, '_visible_directory', visible)
    return SimpleNamespace(row=row, mount=root, source=source, service_uid=service_uid,
                           process=process, device=device, stat=process_stat, status=status, mounts=mountinfo)


def verify(fixture):
    return observer.verify_root_observer(fixture.row, fixture.mount, fixture.source, fixture.service_uid)


def test_exact_readonly_observer_has_stable_json_proof(proof_fixture):
    proof = verify(proof_fixture)
    assert verify(proof_fixture) == proof
    assert json.loads(json.dumps(proof))['process'][0] == 1234567
    assert [item[0] for item in proof['pseudo_mounts']] == ['/proc', '/sys']


@pytest.mark.parametrize('field,value', [
    ('privileged', True), ('readonly', False), ('security_opt', ['label=disable']),
    ('user', 'root'), ('cap_drop', []), ('status', 'restarting'), ('pid', True),
])
def test_declared_observer_must_be_unprivileged(proof_fixture, field, value):
    proof_fixture.row[field] = value
    with pytest.raises(ValueError):
        verify(proof_fixture)


def test_explicit_empty_capability_add_is_supported(proof_fixture):
    proof = verify(proof_fixture)
    proof_fixture.row['cap_add'] = []
    assert verify(proof_fixture) == proof


@pytest.mark.parametrize('cap_add', [False, '', ['SYS_ADMIN'], ['DAC_OVERRIDE']])
def test_refuses_unknown_or_added_capability_configuration(proof_fixture, cap_add):
    proof_fixture.row['cap_add'] = cap_add
    with pytest.raises(ValueError):
        verify(proof_fixture)


def test_requires_capability_add_configuration(proof_fixture):
    del proof_fixture.row['cap_add']
    with pytest.raises(ValueError):
        verify(proof_fixture)


@pytest.mark.parametrize('field,value', [
    ('CapBnd', '0000000000000001'), ('CapPrm', '0000000000000001'), ('CapEff', '0000000000000001'),
    ('NoNewPrivs', '0'), ('Pid', '99'), ('Uid', '65534 65534 65534 0'),
    ('Uid', '65534 65534 65534 {service_uid}'),
    ('Uid', '65534 65534 65534 65533'),
    ('Uid', '4294967295 4294967295 4294967295 4294967295'),
])
def test_kernel_identity_must_match_observer_fence(proof_fixture, field, value):
    status = '\n'.join(f'{field}:\t{value.format(service_uid=proof_fixture.service_uid)}'
                       if line.startswith(field + ':') else line
                       for line in proof_fixture.status.splitlines()) + '\n'
    (proof_fixture.process / 'status').write_text(status)
    with pytest.raises(ValueError):
        verify(proof_fixture)


@pytest.mark.parametrize('damage', ['writable', 'wrong_root', 'nested', 'ancestor', 'alias', 'stacked', 'malformed',
                                    'writable_proc', 'foreign_inode', 'unsafe_source'])
def test_refuses_unknown_or_aliased_mount_custody(proof_fixture, monkeypatch, damage):
    f = proof_fixture
    mountinfo = f.mounts
    projected = DESTINATION + str(f.source)
    if damage == 'writable':
        mountinfo = mountinfo.replace(f'{DESTINATION} ro,', f'{DESTINATION} rw,')
    elif damage == 'wrong_root':
        mountinfo = mountinfo.replace(f'{f.device} / {DESTINATION}', f'{f.device} /elsewhere {DESTINATION}')
    elif damage == 'nested':
        mountinfo += f'5 2 0:9 / {projected}/child rw - tmpfs tmpfs rw\n'
    elif damage == 'ancestor':
        mountinfo += f'5 2 0:9 / {projected.rsplit("/", 1)[0]} ro - tmpfs tmpfs rw\n'
    elif damage == 'alias':
        mountinfo += f'5 1 {f.device} {f.source} /alternate rw - ext4 synthetic rw\n'
    elif damage == 'stacked':
        mountinfo += f'5 1 {f.device} / {DESTINATION} ro - ext4 synthetic rw\n'
    elif damage == 'malformed':
        mountinfo += 'truncated record\n'
    elif damage == 'writable_proc':
        mountinfo = mountinfo.replace('/host/proc ro ', '/host/proc rw ')
    elif damage == 'foreign_inode':
        monkeypatch.setattr(observer, '_visible_directory', lambda *_: (0, 0, 0, 0, 0))
    else:
        f.source.chmod(0o750)
    (f.process / 'mountinfo').write_text(mountinfo)
    with pytest.raises(ValueError):
        verify(f)


def test_refuses_process_start_drift_during_kernel_observation(proof_fixture, monkeypatch):
    f = proof_fixture
    visible = observer._visible_directory

    def replace_process(*args):
        (f.process / 'stat').write_text(f.stat.replace('1234567', '1234568'))
        return visible(*args)

    monkeypatch.setattr(observer, '_visible_directory', replace_process)
    with pytest.raises(ValueError):
        verify(f)


def test_visible_path_follows_process_root_but_refuses_inner_symlinks(tmp_path):
    process, jail = tmp_path / 'process', tmp_path / 'jail'
    process.mkdir()
    jail.mkdir()
    (jail / 'data').mkdir()
    (jail / 'alias').symlink_to(jail / 'data', target_is_directory=True)
    (process / 'root').symlink_to(jail, target_is_directory=True)
    fd = os.open(process, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert observer._visible_directory(fd, PurePosixPath('/data'))[1] == (jail / 'data').stat().st_ino
        with pytest.raises(OSError):
            observer._visible_directory(fd, PurePosixPath('/alias'))
    finally:
        os.close(fd)

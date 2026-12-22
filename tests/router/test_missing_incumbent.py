"""Missing-incumbent custody and fenced maintenance, using only owned synthetic state."""
from copy import deepcopy
from dataclasses import asdict, replace
import hashlib
import io
import json
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid

import pytest

from anvil_serving.router import (
    container_owner as custody,
    maintenance,
    missing_incumbent,
    usage_store as ledger,
)
from anvil_serving.router.config import load_server_config
from anvil_serving.router.keys import KeyStoreError
from tests.router.key_fixtures import tmp_path as tmp_path
from tests.router.test_container_owner import record as record
from tests.router.test_owner_recovery import config as config


def _extinction(owner, *, processes_scanned=412, inaccessible=0, matches=0):
    return {
        'boot_id': owner.boot_id,
        'pid_namespace_device': owner.pid_namespace_device,
        'pid_namespace_inode': owner.pid_namespace_inode,
        'processes_scanned': processes_scanned,
        'inaccessible': inaccessible,
        'matches': matches,
    }


def _base_auth(
    *,
    container_id='1' * 64,
    image_id='sha256:' + '2' * 64,
    revision='3' * 64,
    boot_id=None,
    sidecar_snapshot='4' * 64,
    legacy_receipt='f' * 64,
    preview_sha256=None,
):
    return {
        'schema': 'router-missing-incumbent-authorization/v1',
        'operation_id': 'a' * 64,
        'phase': 'missing-incumbent-stop',
        'authorization_sha256': 'b' * 64,
        'expected_container_id': container_id,
        'expected_image_id': image_id,
        'expected_configuration_revision': revision,
        'preview_sha256': preview_sha256,
        'expires_at': int(time.time()) + 300,
        'legacy_receipt_sha256': legacy_receipt,
        'acknowledge_uncertainty': 'remote-memory-terminal-only',
        'ingress_barrier': 'missing-incumbent-extinction-proof',
        'boot_id': boot_id or str(uuid.uuid4()),
        'sidecar_snapshot_sha256': sidecar_snapshot,
        'successor': {
            'image_id': 'sha256:' + 'e' * 64,
            'configuration_revision': revision,
            'compose': '/synthetic/router.json',
            'compose_sha256': 'c' * 64,
        },
    }


def test_authorization_accepts_missing_incumbent_and_rejects_mismatches():
    valid = _base_auth()
    assert maintenance.authorization(valid)['phase'] == 'missing-incumbent-stop'

    bad_schema = {**valid, 'schema': 'router-same-boot-restart-authorization/v1'}
    with pytest.raises(KeyStoreError):
        maintenance.authorization(bad_schema)

    bad_barrier = {**valid, 'ingress_barrier': 'same-boot-restarted-exact-container-stop'}
    with pytest.raises(KeyStoreError):
        maintenance.authorization(bad_barrier)

    bad_rev = {
        **valid,
        'successor': {**valid['successor'], 'configuration_revision': '9' * 64},
    }
    with pytest.raises(KeyStoreError):
        maintenance.authorization(bad_rev)

    missing_legacy_with_preview = {**valid, 'preview_sha256': 'd' * 64, 'legacy_receipt_sha256': None}
    with pytest.raises(KeyStoreError):
        maintenance.authorization(missing_legacy_with_preview)


def test_assert_incumbent_absent_and_replacement_state():
    cid = '1' * 64
    other_cid = '2' * 64

    def fake_run_absent(argv, **_kw):
        if argv[:2] == ['docker', 'inspect'] and argv[-1] == cid:
            return subprocess.CompletedProcess(argv, 1, '', f'Error: No such container: {cid}\n')
        if argv[:3] == ['docker', 'ps', '-aq']:
            return subprocess.CompletedProcess(argv, 0, other_cid + '\n', '')
        raise AssertionError(argv)

    missing_incumbent._assert_incumbent_absent(cid, fake_run_absent)

    def fake_run_present(argv, **_kw):
        if argv[:2] == ['docker', 'inspect'] and argv[-1] == cid:
            return subprocess.CompletedProcess(argv, 0, cid + '\n', '')
        raise AssertionError(argv)

    with pytest.raises(KeyStoreError):
        missing_incumbent._assert_incumbent_absent(cid, fake_run_present)

    def fake_run_ps_leak(argv, **_kw):
        if argv[:2] == ['docker', 'inspect'] and argv[-1] == cid:
            return subprocess.CompletedProcess(argv, 1, '', 'Error: No such object\n')
        if argv[:3] == ['docker', 'ps', '-aq']:
            return subprocess.CompletedProcess(argv, 0, cid + '\n', '')
        raise AssertionError(argv)

    with pytest.raises(KeyStoreError):
        missing_incumbent._assert_incumbent_absent(cid, fake_run_ps_leak)

    # Replacement state: absent is accepted
    def fake_rep_absent(argv, **_kw):
        return subprocess.CompletedProcess(argv, 1, '', 'Error: No such container: anvil-router\n')

    assert missing_incumbent._replacement_state('anvil-router', cid, fake_rep_absent) is None

    # Replacement state: exited unanchored container is accepted
    stopped_payload = json.dumps({
        'id': other_cid,
        'status': 'exited',
        'running': False,
        'paused': False,
        'restarting': False,
        'pid': 0,
        'project': 'anvil-serving',
        'service': 'router',
    })

    def fake_rep_exited(argv, **_kw):
        return subprocess.CompletedProcess(argv, 0, stopped_payload, '')

    state = missing_incumbent._replacement_state('anvil-router', cid, fake_rep_exited)
    assert state['id'] == other_cid

    # Replacement state: running, restarting, dead, matching expected_container_id, bad id/pid, or wrong project is refused
    for bad in (
        {**json.loads(stopped_payload), 'running': True, 'status': 'running', 'pid': 123},
        {**json.loads(stopped_payload), 'restarting': True, 'status': 'restarting'},
        {**json.loads(stopped_payload), 'status': 'dead'},
        {**json.loads(stopped_payload), 'id': cid},
        {**json.loads(stopped_payload), 'id': 'not-a-hex-id'},
        {**json.loads(stopped_payload), 'pid': False},
        {**json.loads(stopped_payload), 'project': 'other-project'},
    ):
        with pytest.raises(KeyStoreError):
            missing_incumbent._replacement_state(
                'anvil-router', cid, lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps(bad), '')
            )


def test_v4_validation_rejects_stopped_identity_or_nonzero_extinction():
    boot = str(uuid.uuid4())
    owner = ledger.RunOwner(
        host_domain_id='anvil-router',
        boot_id=boot,
        pid=1,
        start_ticks=100,
        pid_namespace_device=4,
        pid_namespace_inode=4026532000,
        procfs_pid_namespace_device=4,
        procfs_pid_namespace_inode=4026532000,
        uid=1000,
        user_namespace_device=4,
        user_namespace_inode=4026531837,
    )
    anchor = {
        'owner_backend': 'managed-container',
        'owner_id': 'anvil-router',
        'domain_id': 'anvil-router',
        'run_id': str(uuid.uuid4()),
        'run_owner': asdict(owner),
        'store_binding_sha256': '1' * 64,
        'configuration_revision': '2' * 64,
        'roster_revision': custody.roster(owner),
        'docker': {
            'daemon_id': 'daemon-synthetic-1',
            'container_id': '3' * 64,
            'image_id': 'sha256:' + '4' * 64,
            'started_at': '2026-01-01T00:00:00Z',
            'restart_count': 0,
            'compose_project': 'anvil-serving',
            'compose_service': 'router',
        },
        'native_view': {
            'boot_id': boot,
            'pid_namespace_device': 4,
            'pid_namespace_inode': 4026532000,
            'procfs_pid_namespace_device': 4,
            'procfs_pid_namespace_inode': 4026532000,
            'uid': 1000,
            'user_namespace_device': 4,
            'user_namespace_inode': 4026531837,
            'container_init_start_ticks': 100,
        },
    }
    prior = {
        'schema': 'router-managed-incarnation/v1',
        'phase': 'live',
        'anchor': anchor,
        'sequence': 0,
        'death': None,
        'transfer': None,
    }
    v4 = {
        'schema': 'router-managed-incarnation/v4',
        'phase': 'ready',
        'anchor': anchor,
        'sequence': 1,
        'death': {
            'anchor_sha256': custody.digest(anchor),
            'closure_sha256': '5' * 64,
            'closure_generation': 1,
            'closure_consumed': False,
            'stopped': None,
            'implementation_sha256': '6' * 64,
            'missing_incumbent': {
                'boot_id': boot,
                'daemon_id': 'daemon-synthetic-1',
                'missing_container_id': '3' * 64,
                'prior_record_sha256': custody.digest(prior),
                'sidecar_snapshot_sha256': '7' * 64,
                'ledger_snapshot_sha256': '8' * 64,
                'intent_sha256': '9' * 64,
                'acknowledged_at': 1700000000,
                'extinction': _extinction(owner),
            },
        },
        'transfer': None,
    }
    assert custody.validate(v4)['schema'] == 'router-managed-incarnation/v4'

    bad_stopped = deepcopy(v4)
    bad_stopped['death']['stopped'] = {
        **anchor['docker'],
        'finished_at': '2026-01-01T00:01:00Z',
        'status': 'exited',
        'running': False,
        'paused': False,
        'restarting': False,
        'pid': 0,
    }
    with pytest.raises(KeyStoreError):
        custody.validate(bad_stopped)

    bad_ext = deepcopy(v4)
    bad_ext['death']['missing_incumbent']['extinction']['matches'] = 1
    with pytest.raises(KeyStoreError):
        custody.validate(bad_ext)

    bad_boot = deepcopy(v4)
    bad_boot['death']['missing_incumbent']['boot_id'] = str(uuid.uuid4())
    with pytest.raises(KeyStoreError):
        custody.validate(bad_boot)

    bad_cid = deepcopy(v4)
    bad_cid['death']['missing_incumbent']['missing_container_id'] = 'f' * 64
    with pytest.raises(KeyStoreError):
        custody.validate(bad_cid)


@pytest.fixture
def linux_retained(record, config, monkeypatch):
    if not sys.platform.startswith('linux'):
        pytest.skip('native custody store tests require Linux')
    store, usage, value = record
    value = deepcopy(value)
    current = ledger.RunOwner.observe('fixture')
    anchored = replace(current, pid_namespace_inode=current.pid_namespace_inode + 1)
    config.write_text(config.read_text() + '\nrouter_owner_backend="managed-container"\n')
    settings = load_server_config(str(config))
    revision = hashlib.sha256(config.read_bytes()).hexdigest()
    usage.owner_config = settings
    value.update(phase='live')
    value['anchor'].update(
        configuration_revision=revision,
        run_owner=asdict(anchored),
        roster_revision=custody.roster(anchored),
    )
    value['anchor']['docker'].update(compose_project='anvil-serving', compose_service='router')
    value['anchor']['native_view'].update(
        boot_id=anchored.boot_id,
        pid_namespace_inode=anchored.pid_namespace_inode,
    )
    with store._connect() as db:
        db.execute(
            'UPDATE usage_runs SET boot_id=?, pid_namespace_inode=?',
            (anchored.boot_id, anchored.pid_namespace_inode),
        )
        db.execute('UPDATE usage_domains SET configuration_revision=?', (revision,))
        db.execute('UPDATE usage_coverage_segments SET configuration_revision=?', (revision,))
    custody.write(store, value, None)
    monkeypatch.setattr(ledger.RunOwner, 'observe', classmethod(lambda cls, *a, **kw: current))
    monkeypatch.setattr(ledger, '_linux_managed_owner', lambda *a, **kw: (current, ()))
    monkeypatch.setattr(ledger, 'observe_run', lambda owner, **kw: 'live' if owner == current else 'dead')
    monkeypatch.setattr(maintenance, 'legacy_frontier', lambda store: 'f' * 64)
    auth = _base_auth(
        container_id=value['anchor']['docker']['container_id'],
        image_id=value['anchor']['docker']['image_id'],
        revision=revision,
        boot_id=current.boot_id,
        sidecar_snapshot=custody.digest({value['anchor']['run_id'] + '.json': custody.digest(value)}),
        legacy_receipt='f' * 64,
    )
    return SimpleNamespace(
        store=store,
        usage=usage,
        value=value,
        settings=settings,
        auth=auth,
        daemon_id=value['anchor']['docker']['daemon_id'],
        current=current,
        anchored=anchored,
        revision=revision,
        config=config,
    )


def _linux_ack(f, observed):
    preview = {
        'schema': 'router-missing-incumbent-preview/v1',
        'daemon_id': f.daemon_id,
        'missing_container_id': f.auth['expected_container_id'],
        'replacement_container_id': None,
        'native': deepcopy(observed),
        'compose_path': '/synthetic/router.json',
        'compose_sha256': 'c' * 64,
        'successor': f.auth['successor'],
        'local_frontier': 'missing-incumbent-owner',
        'remote_memory_terminal': 'UNKNOWN',
        'drained': False,
    }
    auth = {**f.auth, 'preview_sha256': custody.digest(preview)}
    pending = {
        'schema': 'router-missing-incumbent-pending/v1',
        'authorization': auth,
        'preview': preview,
        'acknowledged_at': int(time.time()),
    }
    return auth, preview, pending


def test_compose_helper_mounts_extracts_uid_config_and_external_volume(tmp_path):
    cfg = tmp_path / 'router.toml'
    cfg.write_text(
        '[server]\n'
        'auth_env = "ANVIL_ROUTER_TOKEN"\n'
        'api_keys_path = "/var/lib/anvil-serving/router-keys/keys.sqlite3"\n'
        'admission_state_path = "/var/lib/anvil-serving/router-keys/admission.json"\n',
        encoding='utf-8',
    )
    rev = hashlib.sha256(cfg.read_bytes()).hexdigest()
    rendered = {
        'name': 'anvil-serving',
        'services': {
            'router': {
                'container_name': 'anvil-router',
                'user': '1000:1000',
                'volumes': [
                    {'type': 'bind', 'source': str(cfg), 'target': '/etc/anvil/config.toml', 'read_only': True},
                    {'type': 'volume', 'source': 'anvil-router-keys', 'target': '/var/lib/anvil-serving/router-keys'},
                ],
            },
        },
        'volumes': {
            'anvil-router-keys': {'external': True, 'name': 'anvil-serving_anvil-router-keys'},
        },
    }

    def fake_run(argv, **_kw):
        return subprocess.CompletedProcess(argv, 0, json.dumps(rendered), '')

    user, config_mount, storage, raw = missing_incumbent._compose_helper_mounts(
        '/synthetic/successor.json', rev, lambda p, *, max_bytes: cfg.read_bytes(), fake_run
    )
    assert user == '1000:1000'
    assert config_mount == {'type': 'bind', 'source': str(cfg), 'destination': '/etc/anvil/config.toml', 'read_only': True}
    assert storage == {
        'type': 'volume',
        'name': 'anvil-serving_anvil-router-keys',
        'destination': '/var/lib/anvil-serving/router-keys',
        'read_only': False,
    }
    assert raw == cfg.read_bytes()

    # Malformed compose JSON fails closed with KeyStoreError (never AttributeError or silent coercion)
    for bad_rendered in (
        {'name': 'anvil-serving', 'services': None},
        {'name': 'anvil-serving', 'services': {'router': 'not-a-dict'}},
        {'name': 'anvil-serving', 'services': {'router': {**rendered['services']['router'], 'volumes': [
            {'type': 'bind', 'source': str(cfg), 'target': '/etc/anvil/config.toml', 'read_only': 'false'},
            {'type': 'volume', 'source': 'anvil-router-keys', 'target': '/var/lib/anvil-serving/router-keys'},
        ]}}, 'volumes': rendered['volumes']},
        {'name': 'anvil-serving', 'services': rendered['services'], 'volumes': {}},
        {'name': 'anvil-serving', 'services': rendered['services'], 'volumes': {'anvil-router-keys': {'name': ''}}},
    ):
        with pytest.raises(KeyStoreError):
            missing_incumbent._compose_helper_mounts(
                '/synthetic/successor.json',
                rev,
                lambda p, *, max_bytes: cfg.read_bytes(),
                lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps(bad_rendered), ''),
            )


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='native custody store tests require Linux')
def test_linux_fenced_session_and_stopped_record_for_v4(linux_retained, monkeypatch):
    f = linux_retained
    with f.store._offline_custody(f.settings, allow_retained=True):
        observed, _, _ = missing_incumbent.fenced_candidate(f.usage, f.auth, f.daemon_id)
    assert observed['schema'] == 'router-missing-incumbent-fenced/v1'

    auth, _preview, pending = _linux_ack(f, observed)
    ext = _extinction(f.anchored)
    lines = iter([
        json.dumps({'authorization': auth, 'daemon_id': f.daemon_id, 'intent': None}).encode() + b'\n',
        json.dumps({'fenced_sha256': custody.digest(observed), 'intent': pending, 'extinction': ext}).encode() + b'\n',
    ])
    sent = []

    def fake_run_session():
        # Stage + commit via native_session stdio
        monkeypatch.setattr(missing_incumbent.signal, 'alarm', lambda *a: None)
        monkeypatch.setattr(missing_incumbent.select, 'select', lambda *a: ([True], [], []))
        from anvil_serving import router_manage
        monkeypatch.setattr(router_manage, 'DEFAULT_INSTALLED_CONFIG', str(f.config))

        staged_box = {}
        out = io.StringIO()

        def read_line(_limit=-1):
            try:
                return next(lines)
            except StopIteration:
                # Parse pending_sha256 from stdout lines written so far
                parsed = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
                sent[:] = parsed
                staged_box['pending'] = parsed[-1]['pending_sha256']
                return json.dumps({'commit': staged_box['pending'], 'extinction': ext}).encode() + b'\n'

        monkeypatch.setattr(missing_incumbent.sys, 'stdin', SimpleNamespace(buffer=SimpleNamespace(readline=read_line)))
        monkeypatch.setattr(missing_incumbent.sys, 'stdout', out)
        missing_incumbent.native_session()
        return [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]

    transcript = fake_run_session()
    assert transcript[-1]['finalized'] == 'missing-incumbent-dead'

    saved = custody.read(f.store, {'run_id': f.value['anchor']['run_id'], 'domain_id': f.settings.usage_domain_id,
                                   **asdict(f.anchored)}, f.revision)
    assert saved['schema'] == 'router-managed-incarnation/v4'
    assert saved['phase'] == 'ready'
    assert saved['death']['stopped'] is None

    # Ready transfers accepts v4 ready cleanly
    ready = custody.ready_transfers(f.usage)
    assert len(ready) == 1 and ready[0][0]['schema'] == 'router-managed-incarnation/v4'

    # stopped_record accepts an unanchored exited replacement container on the same daemon
    replacement = {
        **f.value['anchor']['docker'],
        'container_id': '9' * 64,
        'finished_at': '2026-01-02T00:01:00Z',
        'status': 'exited',
        'running': False,
        'paused': False,
        'restarting': False,
        'pid': 0,
    }
    with f.store._offline_custody(f.settings, allow_retained=True):
        rechecked = custody.stopped_record(f.usage, replacement)
        assert rechecked == saved
        # Refuses if stopped container claims the missing anchored container_id or wrong project/service
        with pytest.raises(KeyStoreError):
            custody.stopped_record(f.usage, {**replacement, 'container_id': f.value['anchor']['docker']['container_id']})
        with pytest.raises(KeyStoreError):
            custody.stopped_record(f.usage, {**replacement, 'compose_project': 'foreign-project'})
        with pytest.raises(KeyStoreError):
            custody.stopped_record(f.usage, {**replacement, 'compose_service': 'foreign-service'})


@pytest.mark.parametrize('has_replacement', [False, True])
def test_missing_incumbent_run_preview_confirm_and_pending_retry(tmp_path, monkeypatch, has_replacement):
    """End-to-end host orchestration through real _offline_compose_roster for absent and exited replacement."""
    from contextlib import contextmanager
    from pathlib import Path
    from anvil_serving.router import reboot

    boot_id = str(uuid.uuid4())
    daemon_id = 'daemon-synthetic-run'
    anchored_cid = '1' * 64
    replacement_cid = '9' * 64
    helper_cid = '8' * 64
    image_id = 'sha256:' + '2' * 64
    succ_image_id = 'sha256:' + 'e' * 64
    vol_name = 'anvil-serving_anvil-router-keys'
    vol_mountpoint = tmp_path / 'vol'
    vol_mountpoint.mkdir(mode=0o700)

    owner = ledger.RunOwner(
        host_domain_id='anvil-router',
        boot_id=boot_id,
        pid=1,
        start_ticks=100,
        pid_namespace_device=4,
        pid_namespace_inode=4026532000,
        procfs_pid_namespace_device=4,
        procfs_pid_namespace_inode=4026532000,
        uid=1000,
        user_namespace_device=4,
        user_namespace_inode=4026531837,
    )
    cfg = tmp_path / 'router.toml'
    cfg.write_text(
        '[server]\n'
        'auth_env = "ANVIL_ROUTER_TOKEN"\n'
        'api_keys_path = "/var/lib/anvil-serving/router-keys/keys.sqlite3"\n'
        'admission_state_path = "/var/lib/anvil-serving/router-keys/admission.json"\n',
        encoding='utf-8',
    )
    cfg.chmod(0o600)
    revision = hashlib.sha256(cfg.read_bytes()).hexdigest()

    compose_doc = {
        'name': 'anvil-serving',
        'services': {
            'router': {
                'container_name': 'anvil-router',
                'image': succ_image_id,
                'user': '1000:1000',
                'volumes': [
                    {'type': 'bind', 'source': str(cfg), 'target': '/etc/anvil/config.toml', 'read_only': True},
                    {'type': 'volume', 'source': 'anvil-router-keys', 'target': '/var/lib/anvil-serving/router-keys'},
                ],
            },
        },
        'volumes': {
            'anvil-router-keys': {'external': True, 'name': vol_name},
        },
    }
    compose_path = tmp_path / 'successor.json'
    compose_path.write_text(json.dumps(compose_doc), encoding='utf-8')
    compose_path.chmod(0o600)
    compose_sha = hashlib.sha256(compose_path.read_bytes()).hexdigest()

    sidecar_snap = '4' * 64
    legacy_sha = 'f' * 64
    auth = _base_auth(
        container_id=anchored_cid,
        image_id=image_id,
        revision=revision,
        boot_id=boot_id,
        sidecar_snapshot=sidecar_snap,
        legacy_receipt=legacy_sha,
    )
    auth['successor'] = {
        'image_id': succ_image_id,
        'configuration_revision': revision,
        'compose': str(compose_path),
        'compose_sha256': compose_sha,
    }
    auth_path = tmp_path / 'auth.json'
    auth_path.write_text(json.dumps(auth), encoding='utf-8')
    auth_path.chmod(0o600)

    receipt_path = tmp_path / 'stop.json'
    preview_path = tmp_path / 'preview.json'
    maint_cfg = {
        'schema': 'router-maintenance-config/v1',
        'compose': str(compose_path),
        'compose_sha256': compose_sha,
        'authorization': str(auth_path),
        'receipt_out': str(receipt_path),
    }
    maint_path = tmp_path / 'maint.json'
    maint_path.write_text(json.dumps(maint_cfg), encoding='utf-8')
    maint_path.chmod(0o600)

    native_observed = {
        'schema': 'router-missing-incumbent-fenced/v1',
        'run_id': str(uuid.uuid4()),
        'boot_id': boot_id,
        'daemon_id': daemon_id,
        'missing_container_id': anchored_cid,
        'run_owner': asdict(owner),
        'prior_record_sha256': '5' * 64,
        'sidecar_snapshot_sha256': sidecar_snap,
        'ledger_snapshot_sha256': '6' * 64,
        'closure_sha256': '7' * 64,
        'store_binding_sha256': '8' * 64,
        'legacy_receipt_sha256': legacy_sha,
    }
    helper_name = 'router-recovery-reader-synthetic'
    session_cmds = []

    @contextmanager
    def fake_native_container(img, usr, mounts, program, *, _run):
        assert img == succ_image_id and usr == '1000:1000'
        assert 'missing_incumbent' in program
        yield helper_cid, helper_name, lambda status: None

    @contextmanager
    def fake_session(helper, request):
        assert helper == helper_cid
        def exchange(cmd):
            session_cmds.append(cmd)
            if cmd == {'release': True}:
                return {'released': True}
            if 'fenced_sha256' in cmd:
                return {'pending_sha256': 'a' * 64}
            if 'commit' in cmd:
                return {'finalized': 'missing-incumbent-dead', 'death_sha256': 'b' * 64}
            raise AssertionError(cmd)
        yield native_observed, None, exchange, lambda: None

    def fake_run(argv, **_kw):
        if argv[:3] == ['docker', 'info', '--format']:
            return subprocess.CompletedProcess(argv, 0, daemon_id + '\n', '')
        if argv[:2] == ['docker', 'compose'] and 'config' in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps(compose_doc), '')
        if argv[:3] == ['docker', 'image', 'inspect']:
            return subprocess.CompletedProcess(argv, 0, succ_image_id + '\n', '')
        if argv[:3] == ['docker', 'volume', 'inspect']:
            return subprocess.CompletedProcess(argv, 0, str(vol_mountpoint) + '\n', '')
        if argv[:2] == ['docker', 'ps']:
            if any('label=com.docker.compose.service=' in a for a in argv):
                out = (replacement_cid + '\n') if has_replacement else ''
                return subprocess.CompletedProcess(argv, 0, out, '')
            ids = [helper_cid] + ([replacement_cid] if has_replacement else [])
            return subprocess.CompletedProcess(argv, 0, '\n'.join(ids) + '\n', '')
        if argv[:2] == ['docker', 'inspect']:
            target = argv[-1]
            fmt = argv[argv.index('--format') + 1] if '--format' in argv else ''
            if target == anchored_cid:
                return subprocess.CompletedProcess(argv, 1, '', f'Error: No such container: {anchored_cid}\n')
            if target == helper_name:
                return subprocess.CompletedProcess(argv, 0, json.dumps({
                    'container_id': helper_cid, 'image_id': succ_image_id, 'image_reference': succ_image_id,
                    'started_at': '2026-01-01T00:00:00Z', 'restart_count': 0,
                    'compose_project': '', 'compose_service': '', 'mounts': [],
                }), '')
            if target == 'anvil-router':
                if not has_replacement:
                    return subprocess.CompletedProcess(argv, 1, '', 'Error: No such container: anvil-router\n')
                if 'container_id' in fmt:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({
                        'container_id': replacement_cid, 'image_id': image_id, 'image_reference': image_id,
                        'started_at': '2026-01-02T00:00:00Z', 'restart_count': 1,
                        'compose_project': 'anvil-serving', 'compose_service': 'router',
                        'mounts': [
                            {'Type': 'bind', 'Source': str(cfg), 'Destination': '/etc/anvil/config.toml', 'RW': False},
                            {'Type': 'volume', 'Name': vol_name, 'Source': str(vol_mountpoint),
                             'Destination': '/var/lib/anvil-serving/router-keys', 'RW': True},
                        ],
                    }), '')
                if '"id":' in fmt:
                    return subprocess.CompletedProcess(argv, 0, json.dumps({
                        'id': replacement_cid, 'status': 'exited', 'running': False, 'paused': False,
                        'restarting': False, 'pid': 0, 'project': 'anvil-serving', 'service': 'router',
                    }), '')
                if 'com.docker.compose.project' in fmt:
                    return subprocess.CompletedProcess(argv, 0, 'anvil-serving\n', '')
                return subprocess.CompletedProcess(argv, 0, 'exited\n', '')
            # Batch inspect of ps ids
            batch = [{
                'id': helper_cid, 'status': 'running', 'mounts': [],
            }]
            if has_replacement:
                batch.append({
                    'id': replacement_cid, 'status': 'exited',
                    'mounts': [
                        {'Type': 'bind', 'Source': str(cfg), 'Destination': '/etc/anvil/config.toml', 'RW': False},
                        {'Type': 'volume', 'Name': vol_name, 'Source': str(vol_mountpoint),
                         'Destination': '/var/lib/anvil-serving/router-keys', 'RW': True},
                    ],
                })
            return subprocess.CompletedProcess(argv, 0, '\n'.join(json.dumps(b) for b in batch) + '\n', '')
        raise AssertionError(f'unexpected argv: {argv}')

    orig_read_text = Path.read_text

    def fake_read_text(self, *a, **kw):
        if str(self) == '/proc/sys/kernel/random/boot_id':
            return boot_id + '\n'
        return orig_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, 'read_text', fake_read_text)
    monkeypatch.setattr(missing_incumbent, '_require_root', lambda: None)
    from anvil_serving import router_recovery_status
    monkeypatch.setattr(router_recovery_status, '_native_container', fake_native_container)
    monkeypatch.setattr(reboot, '_session', fake_session)
    from anvil_serving import router_startup_abort
    monkeypatch.setattr(router_startup_abort, 'namespace_scan', lambda o: _extinction(o))

    # 1. Non-root guard check
    monkeypatch.setattr(missing_incumbent, '_require_root', lambda: custody.require(False))
    with pytest.raises(KeyStoreError):
        maintenance.run(str(maint_path), confirm=False, preview_out=str(preview_path), _run=fake_run)
    monkeypatch.setattr(missing_incumbent, '_require_root', lambda: None)

    # 2. Preview via maintenance.run() -> publishes preview.json and releases native session
    preview = maintenance.run(str(maint_path), confirm=False, preview_out=str(preview_path), _run=fake_run)
    assert preview['schema'] == 'router-missing-incumbent-preview/v1'
    assert preview['local_frontier'] == 'missing-incumbent-owner'
    assert preview['replacement_container_id'] == (replacement_cid if has_replacement else None)
    assert preview_path.exists() and session_cmds == [{'release': True}]

    # 3. Bind preview digest and confirm via maintenance.run() -> writes pending, commits, publishes receipt
    auth['preview_sha256'] = custody.digest(preview)
    auth_path.write_text(json.dumps(auth), encoding='utf-8')
    session_cmds.clear()
    result = maintenance.run(str(maint_path), confirm=True, _run=fake_run)
    assert result['applied'] is True and result['stopped'] is True and result['drained'] is False
    assert receipt_path.exists()
    saved_receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
    assert saved_receipt['schema'] == 'router-missing-incumbent-stop/v1'
    assert saved_receipt['missing_container_id'] == anchored_cid
    assert Path(str(receipt_path) + '.pending').exists()

    # 4. Retained .pending retry after authorization expiry still succeeds using acknowledged_at
    receipt_path.unlink()
    pending_path = Path(str(receipt_path) + '.pending')
    pending_obj = json.loads(pending_path.read_text(encoding='utf-8'))
    past = int(time.time()) - 1000
    expired_auth = {**auth, 'expires_at': past + 300}
    auth_path.write_text(json.dumps(expired_auth), encoding='utf-8')
    pending_obj['authorization'] = expired_auth
    pending_obj['acknowledged_at'] = past + 10
    pending_path.write_text(json.dumps(pending_obj), encoding='utf-8')
    retry_result = maintenance.run(str(maint_path), confirm=True, _run=fake_run)
    assert retry_result['applied'] is True and receipt_path.exists()

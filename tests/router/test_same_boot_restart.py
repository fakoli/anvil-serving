"""Same-boot restarted-incarnation custody and fenced maintenance, using only owned synthetic state."""
from copy import deepcopy
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import uuid

import pytest

from anvil_serving.router import (
    container_owner as custody,
    maintenance,
    reboot,
    same_boot_restart,
    usage_store as ledger,
)
from anvil_serving.router.config import load_server_config
from anvil_serving.router.keys import KeyStoreError
from tests.router.key_fixtures import tmp_path as tmp_path
from tests.router.test_container_owner import record as record
from tests.router.test_container_owner_docker import docker_owner as docker_owner
from tests.router.test_owner_recovery import config as config

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith('linux'), reason='native recovery requires Linux custody'
)


def _extinction(owner, *, processes_scanned=412, inaccessible=0, matches=0):
    return {
        'boot_id': owner.boot_id,
        'pid_namespace_device': owner.pid_namespace_device,
        'pid_namespace_inode': owner.pid_namespace_inode,
        'processes_scanned': processes_scanned,
        'inaccessible': inaccessible,
        'matches': matches,
    }


@pytest.fixture
def retained(record, config, monkeypatch):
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
    from tests.router.test_maintenance import authorization

    auth = {
        **authorization(),
        'schema': 'router-same-boot-restart-authorization/v1',
        'phase': 'same-boot-restart-stop',
        'acknowledge_uncertainty': 'remote-memory-terminal-only',
        'ingress_barrier': 'same-boot-restarted-exact-container-stop',
        'expected_container_id': value['anchor']['docker']['container_id'],
        'expected_image_id': value['anchor']['docker']['image_id'],
        'successor': {
            'image_id': 'sha256:' + 'f' * 64,
            'configuration_revision': revision,
            'compose': '/synthetic/router.json',
            'compose_sha256': 'a' * 64,
        },
        'boot_id': current.boot_id,
        'expected_configuration_revision': revision,
        'sidecar_snapshot_sha256': custody.digest(
            {value['anchor']['run_id'] + '.json': custody.digest(value)}
        ),
        'legacy_receipt_sha256': 'f' * 64,
    }
    incumbent = {
        k: v for k, v in value['anchor']['docker'].items() if k not in {'started_at', 'restart_count'}
    }
    stopped = {
        **value['anchor']['docker'],
        'started_at': '2026-01-02T00:00:00Z',
        'restart_count': 10,
        'finished_at': '2026-01-02T00:01:00Z',
        'status': 'exited',
        'running': False,
        'paused': False,
        'restarting': False,
        'pid': 0,
    }
    return SimpleNamespace(
        store=store,
        usage=usage,
        value=value,
        settings=settings,
        auth=auth,
        incumbent=incumbent,
        stopped=stopped,
        current=current,
        anchored=anchored,
        revision=revision,
        config=config,
    )


def acknowledgment(f, observed):
    preview = {
        'schema': 'router-same-boot-restart-preview/v1',
        'incumbent': f.incumbent,
        'native': deepcopy(observed),
        'compose_path': '/synthetic/router.json',
        'compose_sha256': 'a' * 64,
        'successor': f.auth['successor'],
        'local_frontier': 'same-boot-restarted-owner',
        'remote_memory_terminal': 'UNKNOWN',
        'drained': False,
    }
    f.auth['preview_sha256'] = custody.digest(preview)
    return {
        'schema': 'router-same-boot-restart-pending/v1',
        'authorization': deepcopy(f.auth),
        'preview': preview,
        'acknowledged_at': int(time.time()),
    }


@pytest.mark.parametrize(
    'change',
    [
        'none',
        'no_fence',
        'different_boot',
        'live_veto',
        'snapshot',
        'unanchored',
        'different_image',
        'different_daemon',
        'partial',
        'v2_sidecar',
        'coverage',
        'legacy',
    ],
)
def test_fenced_candidate_refuses_unknown_ownership_before_mutation(retained, monkeypatch, change):
    f = retained
    if change == 'different_boot':
        other = replace(f.current, boot_id=str(uuid.uuid4()))
        monkeypatch.setattr(ledger.RunOwner, 'observe', classmethod(lambda cls, *a, **kw: other))
        f.auth['boot_id'] = other.boot_id
    elif change == 'live_veto':
        monkeypatch.setattr(ledger, 'observe_run', lambda *a, **k: 'live')
    elif change == 'snapshot':
        f.auth['sidecar_snapshot_sha256'] = '0' * 64
    elif change == 'different_image':
        f.incumbent['image_id'] = 'sha256:' + '0' * 64
    elif change == 'different_daemon':
        f.incumbent['daemon_id'] = 'another-daemon'
    elif change == 'legacy':
        monkeypatch.setattr(maintenance, 'legacy_frontier', lambda store: None)
    elif change == 'partial':
        custody.write(f.store, {**f.value, 'phase': 'live-pending'}, custody.digest(f.value))
    elif change == 'v2_sidecar':
        v2 = {
            **f.value,
            'schema': 'router-managed-incarnation/v2',
            'phase': 'ready',
            'sequence': 1,
            'death': {
                'anchor_sha256': custody.digest(f.value['anchor']),
                'closure_sha256': '1' * 64,
                'closure_generation': None,
                'closure_consumed': None,
                'stopped': f.stopped,
                'implementation_sha256': '2' * 64,
                'reboot': {
                    'boot_id': str(uuid.uuid4()),
                    'prior_record_sha256': custody.digest(f.value),
                    'sidecar_snapshot_sha256': '3' * 64,
                    'ledger_snapshot_sha256': '4' * 64,
                    'intent_sha256': '5' * 64,
                    'acknowledged_at': 1,
                },
            },
        }
        custody.write(f.store, v2, custody.digest(f.value))
    elif change == 'coverage':
        with f.store._connect() as db:
            db.execute('DELETE FROM usage_coverage_segments')
    elif change == 'unanchored':
        with f.store._connect() as db:
            db.execute(
                'INSERT INTO usage_runs SELECT ?,domain_id,started_at,ended_at,state,host_domain_id,boot_id,'
                'pid_namespace_device,pid_namespace_inode,procfs_pid_namespace_device,procfs_pid_namespace_inode,'
                'uid,user_namespace_device,user_namespace_inode,pid,start_ticks FROM usage_runs',
                (str(uuid.uuid4()),),
            )
    before = f.store.path.read_bytes()
    path = custody.location(f.store, f.value['anchor']['run_id'])
    original = path.read_bytes()
    if change == 'no_fence':
        with pytest.raises(ValueError):
            same_boot_restart.fenced_candidate(f.usage, f.auth, f.incumbent)
    else:
        with f.store._offline_custody(f.settings, allow_retained=True):
            if change == 'none':
                observed, record, state = same_boot_restart.fenced_candidate(f.usage, f.auth, f.incumbent)
                assert observed['schema'] == 'router-same-boot-restart-fenced/v1'
                assert observed['prior_record_sha256'] == custody.digest(f.value)
                assert record == f.value and state['closure'] is None
            else:
                with pytest.raises(ValueError):
                    same_boot_restart.fenced_candidate(f.usage, f.auth, f.incumbent)
    assert f.store.path.read_bytes() == before and path.read_bytes() == original


@pytest.mark.parametrize(
    'change',
    [
        'none',
        'unknown',
        'same_config_required',
        'boot',
        'snapshot',
        'wrong_gap',
        'wrong_barrier',
        'confirm_without_history',
    ],
)
def test_same_boot_authorization_is_narrow(retained, change):
    from tests.router.test_maintenance import authorization

    f = retained
    auth = {
        **authorization(),
        **f.auth,
        'schema': 'router-same-boot-restart-authorization/v1',
        'phase': 'same-boot-restart-stop',
        'acknowledge_uncertainty': 'remote-memory-terminal-only',
        'ingress_barrier': 'same-boot-restarted-exact-container-stop',
        'successor': {
            'image_id': 'sha256:' + 'f' * 64,
            'configuration_revision': f.revision,
            'compose': '/synthetic/router.json',
            'compose_sha256': 'a' * 64,
        },
    }
    if change == 'unknown':
        auth['force'] = True
    elif change == 'same_config_required':
        auth['successor']['configuration_revision'] = '0' * 64
    elif change == 'boot':
        auth['boot_id'] = 'not-a-boot'
    elif change == 'snapshot':
        auth['sidecar_snapshot_sha256'] = False
    elif change == 'wrong_gap':
        auth['acknowledge_uncertainty'] = 'local-and-remote'
    elif change == 'wrong_barrier':
        auth['ingress_barrier'] = 'previous-boot-exact-container-stop'
    elif change == 'confirm_without_history':
        auth.update(preview_sha256='0' * 64, legacy_receipt_sha256=None)
    if change == 'none':
        assert maintenance.authorization(auth) == auth
    else:
        with pytest.raises(ValueError):
            maintenance.authorization(auth)


@pytest.mark.parametrize(
    'fault',
    [
        'none',
        'different_boot',
        'v2_same_boot',
        'live_match',
        'inaccessible_proc',
        'zero_scanned',
        'wrong_ns',
        'unrestarted_count',
        'unrestarted_started_at',
    ],
)
def test_container_owner_validates_v3_and_rejects_live_or_wrong_boot(retained, fault):
    f = retained
    with f.store._offline_custody(f.settings, allow_retained=True):
        observed, record, state = same_boot_restart.fenced_candidate(f.usage, f.auth, f.incumbent)
    pending = acknowledgment(f, observed)
    extinction = _extinction(f.anchored)
    if fault == 'live_match':
        extinction['matches'] = 1
    elif fault == 'inaccessible_proc':
        extinction['inaccessible'] = 1
    elif fault == 'zero_scanned':
        extinction['processes_scanned'] = 0
    elif fault == 'wrong_ns':
        extinction['pid_namespace_inode'] += 99
    if fault in {'live_match', 'inaccessible_proc', 'zero_scanned', 'wrong_ns'}:
        with pytest.raises(KeyStoreError):
            same_boot_restart.recovered_record(record, state, observed, f.stopped, pending, extinction)
        return
    proposed = same_boot_restart.recovered_record(record, state, observed, f.stopped, pending, extinction)
    assert proposed['schema'] == 'router-managed-incarnation/v3'
    assert proposed['phase'] == 'dead-pending'
    if fault == 'none':
        custody.validate(proposed)
        ready = {**proposed, 'phase': 'ready', 'sequence': 1}
        custody.validate(ready)
        transferred = {
            **ready,
            'phase': 'transferred',
            'sequence': 2,
            'transfer': {
                'successor_run_id': str(uuid.uuid4()),
                'successor_roster_revision': '1' * 64,
                'successor_configuration_revision': '2' * 64,
                'successor_generation': 1,
            },
        }
        custody.validate(transferred)
        return
    if fault == 'different_boot':
        proposed['death']['same_boot_restart']['boot_id'] = str(uuid.uuid4())
    elif fault == 'v2_same_boot':
        proposed['schema'] = 'router-managed-incarnation/v2'
        sb = proposed['death'].pop('same_boot_restart')
        sb.pop('extinction')
        proposed['death']['reboot'] = sb
    elif fault == 'unrestarted_count':
        proposed['death']['stopped']['restart_count'] = proposed['anchor']['docker']['restart_count']
    elif fault == 'unrestarted_started_at':
        proposed['death']['stopped']['started_at'] = proposed['anchor']['docker']['started_at']
    with pytest.raises(KeyStoreError):
        custody.validate(proposed)


@pytest.mark.parametrize(
    'break_at',
    ['none', 'release', 'after_stage', 'bad_commit', 'bad_commit_extinction', 'expired_after_ack'],
)
def test_native_protocol_holds_real_fences_and_never_finalizes_without_commit(
    retained, monkeypatch, break_at
):
    import fcntl
    import io
    from anvil_serving import router_manage

    f = retained
    with f.store._offline_custody(f.settings, allow_retained=True):
        observed, _, _ = same_boot_restart.fenced_candidate(f.usage, f.auth, f.incumbent)
    pending = acknowledgment(f, observed)
    output = io.StringIO()
    reads = 0

    def read(size):
        nonlocal reads
        reads += 1
        if reads == 1:
            value = {'authorization': f.auth, 'incumbent': f.incumbent, 'intent': None}
        else:
            for path in [
                str(f.store.path) + '.router-writers.lock',
                f.settings.admission_state_path + '.router.lock',
            ]:
                with open(path, 'rb') as lock:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if reads == 2:
                if break_at == 'release':
                    value = {'release': True}
                else:
                    if break_at == 'expired_after_ack':
                        monkeypatch.setattr(maintenance.time, 'time', lambda: f.auth['expires_at'] + 100)
                    value = {
                        'stopped': f.stopped,
                        'fenced_sha256': custody.digest(observed),
                        'intent': pending,
                        'extinction': _extinction(f.anchored, processes_scanned=310),
                    }
            else:
                if break_at == 'after_stage':
                    raise EOFError('interrupted peer')
                staged = json.loads(output.getvalue().splitlines()[-1])['pending_sha256']
                extinction = _extinction(
                    f.anchored,
                    processes_scanned=315,
                    matches=1 if break_at == 'bad_commit_extinction' else 0,
                )
                value = {
                    'commit': '0' * 64 if break_at == 'bad_commit' else staged,
                    'extinction': extinction,
                }
        return json.dumps(value).encode() + b'\n'

    monkeypatch.setattr(router_manage, 'DEFAULT_INSTALLED_CONFIG', str(f.config))
    monkeypatch.setattr(same_boot_restart.signal, 'alarm', lambda *a: None)
    monkeypatch.setattr(same_boot_restart.select, 'select', lambda *a: ([True], [], []))
    monkeypatch.setattr(
        same_boot_restart.sys, 'stdin', SimpleNamespace(buffer=SimpleNamespace(readline=read))
    )
    monkeypatch.setattr(same_boot_restart.sys, 'stdout', output)
    if break_at in {'after_stage', 'bad_commit', 'bad_commit_extinction'}:
        with pytest.raises((EOFError, ValueError)):
            same_boot_restart.native_session()
    else:
        same_boot_restart.native_session()
    saved = custody.validate(
        json.loads(custody.location(f.store, f.value['anchor']['run_id']).read_text())
    )
    assert saved['phase'] == (
        'live'
        if break_at == 'release'
        else 'dead-pending'
        if break_at in {'after_stage', 'bad_commit', 'bad_commit_extinction'}
        else 'ready'
    )
    if saved['death']:
        assert saved['schema'] == 'router-managed-incarnation/v3'
        assert saved['death']['same_boot_restart']['intent_sha256'] == custody.digest(pending)
        assert saved['death']['same_boot_restart']['acknowledged_at'] == pending['acknowledged_at']
    with f.store._offline_custody(f.settings, allow_retained=True):
        pass


@pytest.fixture
def same_boot_host(retained, monkeypatch):
    from contextlib import contextmanager
    from anvil_serving import router_manage, router_recovery_status

    f = retained
    folder = f.config.parent / 'maintenance'
    folder.mkdir(mode=0o700)
    f.stopped_now = False
    f.stops = 0
    f.stage = None
    f.fenced = False
    f.scan_calls = 0
    f.live_matches = 0

    def protected(path, value):
        path.write_text(json.dumps(value))
        path.chmod(0o600)
        return path

    f.protected = protected
    monkeypatch.setattr(router_manage, 'DEFAULT_COMPOSE_PROJECT', 'fixture')
    monkeypatch.setattr(same_boot_restart, '_require_root', lambda: None)
    mounted = {
        'type': 'bind',
        'source': str(f.config),
        'destination': router_manage.DEFAULT_INSTALLED_CONFIG,
        'read_only': True,
    }
    volume = {
        'type': 'volume',
        'source': 'synthetic-store',
        'destination': str(f.store.path.parent),
        'read_only': False,
    }
    compose = {
        'name': 'fixture',
        'services': {
            'router': {
                'container_name': router_manage.DEFAULT_CONTAINER,
                'image': 'fixture:successor',
                'volumes': [{**mounted, 'target': mounted['destination']}],
            }
        },
    }
    old = protected(folder / 'old.json', compose)
    new = protected(folder / 'new.json', compose)
    f.auth['successor'].update(
        compose=str(new), compose_sha256=hashlib.sha256(new.read_bytes()).hexdigest()
    )
    auth_file = protected(folder / 'authorization.json', f.auth)
    f.values = {
        'schema': 'router-maintenance-config/v1',
        'compose': str(old),
        'compose_sha256': hashlib.sha256(old.read_bytes()).hexdigest(),
        'authorization': str(auth_file),
        'receipt_out': str(folder / 'receipt.json'),
    }
    f.declaration = protected(folder / 'declaration.json', f.values)
    f.unrestarted = False

    def inspect(*a):
        docker = f.value['anchor']['docker'] if f.unrestarted else f.stopped
        return {'available': True, **{k: v for k, v in docker.items() if k in f.value['anchor']['docker']}, 'mounts': [mounted, volume]}

    def incarnation(*a, stopped=False, **kw):
        custody.require(not stopped or f.stopped_now)
        return deepcopy(f.stopped)

    def roster(*a, live_target=False, **kw):
        custody.require(live_target or f.stopped_now)
        return {'rendered': compose, 'roster': [], 'owner_storage': {'synthetic': True}}

    monkeypatch.setattr(router_manage, '_restart_custody', inspect)
    monkeypatch.setattr(router_manage, '_container_incarnation', incarnation)
    monkeypatch.setattr(router_manage, '_offline_compose_roster', roster)

    @contextmanager
    def helper(*a, **kw):
        yield 'a' * 64, 'synthetic-helper', lambda state: custody.require(state == 'exited')

    monkeypatch.setattr(router_recovery_status, '_native_container', helper)

    def scan(owner):
        f.scan_calls += 1
        return _extinction(owner, processes_scanned=400 + f.scan_calls, matches=f.live_matches)

    monkeypatch.setattr(same_boot_restart, 'namespace_scan', scan, raising=False)
    from anvil_serving import router_startup_abort

    monkeypatch.setattr(router_startup_abort, 'namespace_scan', scan)

    @contextmanager
    def session(identity, request):
        with f.store._offline_custody(f.settings, allow_retained=True):
            observed, record, state = same_boot_restart.fenced_candidate(f.usage, f.auth, f.incumbent)
            f.fenced = True
            proposed = None

            def exchange(value):
                nonlocal proposed
                assert f.fenced
                if 'release' in value:
                    return {'released': True}
                if 'stopped' in value:
                    assert f.stopped_now
                    proposed = same_boot_restart.recovered_record(
                        record, state, observed, value['stopped'], value['intent'], value['extinction']
                    )
                    if proposed != record:
                        custody.write(f.store, proposed, custody.digest(record))
                    if f.stage == 'after_stage':
                        raise OSError('interrupted after pending proof')
                    return {'pending_sha256': custody.digest(proposed)}
                assert set(value) == {'commit', 'extinction'}
                assert value['commit'] == custody.digest(proposed)
                same_boot_restart.validate_extinction(
                    value['extinction'], ledger.RunOwner(**record['anchor']['run_owner'])
                )
                ready = {**proposed, 'phase': 'ready', 'sequence': 1}
                if ready != proposed:
                    custody.write(f.store, ready, custody.digest(proposed))
                if f.stage == 'after_ready':
                    raise OSError('interrupted after finalized proof')
                return {'finalized': 'same-boot-restart-dead', 'death_sha256': custody.digest(ready['death'])}

            try:
                yield (
                    observed,
                    record['death']['stopped'] if record['death'] else None,
                    exchange,
                    lambda: custody.require(f.fenced),
                )
            finally:
                f.fenced = False

    monkeypatch.setattr(reboot, '_session', session)

    def run(argv, **kw):
        if argv[:2] == ['docker', 'info']:
            result = f.incumbent['daemon_id']
        elif argv[:3] == ['docker', 'image', 'inspect']:
            result = f.auth['successor']['image_id']
        elif 'config' in argv:
            assert '--no-env-resolution' in argv and '--no-interpolate' in argv
            result = json.dumps(compose)
        elif argv[:2] == ['docker', 'inspect']:
            result = json.dumps('1000:1000' if '.Config.User' in argv[3] else str(old))
        else:
            assert argv == ['docker', 'stop', f.auth['expected_container_id']]
            assert f.fenced and Path(f.values['receipt_out'] + '.pending').exists()
            if f.stage == 'before_stop':
                raise OSError('interrupted before stop')
            f.stops += 1
            f.stopped_now = True
            if f.stage == 'after_stop':
                raise OSError('interrupted after stop')
            result = ''
        return SimpleNamespace(returncode=0, stdout=result)

    f.run = lambda **kw: maintenance.run(f.declaration, _run=run, **kw)

    def approve():
        preview = f.run()
        f.auth['preview_sha256'] = custody.digest(preview)
        protected(auth_file, f.auth)
        return preview

    f.approve = approve
    f.auth_file = auth_file
    return f


@pytest.mark.parametrize('stage', ['none', 'before_stop', 'after_stop', 'after_stage', 'after_ready'])
def test_host_retry_after_interrupt_and_expiry_keeps_exact_intent(same_boot_host, monkeypatch, stage):
    f = same_boot_host
    preview = f.approve()
    assert f.stops == 0 and preview['drained'] is False
    assert preview['local_frontier'] == 'same-boot-restarted-owner'
    assert f.scan_calls == 1
    if stage != 'none':
        f.stage = stage
        with pytest.raises(OSError):
            f.run(confirm=True)
        pending = json.loads(Path(f.values['receipt_out'] + '.pending').read_text())
        f.stage = None
        monkeypatch.setattr(maintenance.time, 'time', lambda: f.auth['expires_at'] + 100)
    result = f.run(confirm=True)
    assert result['stopped'] and not result['drained'] and result['remote_memory_terminal'] == 'UNKNOWN'
    assert not f.fenced and f.stopped_now
    receipt = json.loads(Path(f.values['receipt_out']).read_text())
    assert receipt['schema'] == 'router-same-boot-restart-stop/v1'
    assert receipt['extinction']['matches'] == 0
    if stage != 'none':
        assert receipt['acknowledged_at'] == pending['acknowledged_at']
    with pytest.raises(ValueError):
        f.run(confirm=True)


@pytest.mark.parametrize('fault', ['non_root', 'live_process', 'unrestarted', 'tampered_preview'])
def test_host_refuses_unsafe_or_tampered_same_boot_recovery(same_boot_host, monkeypatch, fault):
    f = same_boot_host
    if fault == 'non_root':
        monkeypatch.setattr(same_boot_restart, '_require_root', lambda: custody.require(os.geteuid() == 0))
        if os.geteuid() != 0:
            with pytest.raises(KeyStoreError):
                f.run()
        monkeypatch.setattr(same_boot_restart, 'os', SimpleNamespace(geteuid=lambda: 1000))
        with pytest.raises(KeyStoreError):
            same_boot_restart._require_root()
    elif fault == 'live_process':
        f.live_matches = 1
        with pytest.raises(KeyStoreError):
            f.run()
    elif fault == 'unrestarted':
        f.unrestarted = True
        with pytest.raises(KeyStoreError):
            f.run()
    elif fault == 'tampered_preview':
        f.approve()
        f.auth['preview_sha256'] = '0' * 64
        f.protected(f.auth_file, f.auth)
        with pytest.raises(KeyStoreError):
            f.run(confirm=True)


def test_full_transfer_to_successor_preserves_accounting(same_boot_host, monkeypatch):
    f = same_boot_host
    f.approve()
    result = f.run(confirm=True)
    assert result['applied'] is True
    # Simulate successor startup under offline custody transferring the v3 ready record.
    with f.store._offline_custody(f.settings, allow_retained=True):
        transfers = custody.ready_transfers(f.usage)
        assert len(transfers) == 1
        ready_record, _ = transfers[0]
        assert ready_record['schema'] == 'router-managed-incarnation/v3'
        assert ready_record['phase'] == 'ready'
        retained_runs = f.usage.inactive_native_runs(f.current, domain_id=f.settings.usage_domain_id)
        assert retained_runs == (f.value['anchor']['run_id'],)
        recovery = f.usage.recover(retained_runs, host_domain_id=f.settings.router_owner_id)
        assert not recovery['live_runs'] and not recovery['unknown_runs']
        successor_run_id = f.usage.register_run(
            f.current,
            domain_id=f.settings.usage_domain_id,
            configuration_revision=f.revision,
            enabled=f.settings.usage_enabled,
            previous_revision=f.revision,
        )
        closure_state = {
            'barrier_token': 'b' * 64,
            'configuration_revision': f.revision,
            'roster_revision': custody.roster(f.current),
            'policy_revision': f.revision,
            'generation': 1,
            'consumed': False,
        }
        Path(custody.binding(f.store)['state_path']).write_text(
            json.dumps(
                {
                    'schema': 'router-admission/v1',
                    'owner_id': f.settings.router_owner_id,
                    'closure': closure_state,
                }
            )
        )
        custody.finish_transfers(
            f.usage, transfers, successor_run_id, f.current, f.revision, closure_state
        )
    transferred = custody.validate(
        json.loads(custody.location(f.store, f.value['anchor']['run_id']).read_text())
    )
    assert transferred['schema'] == 'router-managed-incarnation/v3'
    assert transferred['phase'] == 'transferred'
    assert transferred['sequence'] == 2
    assert transferred['transfer']['successor_run_id'] == successor_run_id
    with f.store._connect() as db:
        prior_row = db.execute(
            'SELECT state FROM usage_runs WHERE run_id=?', (f.value['anchor']['run_id'],)
        ).fetchone()
        succ_row = db.execute(
            'SELECT state FROM usage_runs WHERE run_id=?', (successor_run_id,)
        ).fetchone()
        assert prior_row[0] == 'dead' and succ_row[0] == 'live'


@pytest.mark.parametrize('missing_intent', [False, True])
def test_native_session_resumes_retained_v3_dead_pending_and_ready(retained, monkeypatch, missing_intent):
    import io
    from anvil_serving import router_manage

    f = retained
    with f.store._offline_custody(f.settings, allow_retained=True):
        observed, record, state = same_boot_restart.fenced_candidate(f.usage, f.auth, f.incumbent)
    pending = acknowledgment(f, observed)
    dead_pending = same_boot_restart.recovered_record(
        record, state, observed, f.stopped, pending, _extinction(f.anchored, processes_scanned=300)
    )
    custody.write(f.store, dead_pending, custody.digest(record))

    monkeypatch.setattr(router_manage, 'DEFAULT_INSTALLED_CONFIG', str(f.config))
    monkeypatch.setattr(same_boot_restart.signal, 'alarm', lambda *a: None)
    monkeypatch.setattr(same_boot_restart.select, 'select', lambda *a: ([True], [], []))

    def run_native(intent_value):
        output = io.StringIO()
        reads = 0

        def read(size):
            nonlocal reads
            reads += 1
            if reads == 1:
                value = {'authorization': f.auth, 'incumbent': f.incumbent, 'intent': intent_value}
            elif reads == 2:
                value = {
                    'stopped': f.stopped,
                    'fenced_sha256': custody.digest(observed),
                    'intent': pending,
                    'extinction': _extinction(f.anchored, processes_scanned=310),
                }
            else:
                staged = json.loads(output.getvalue().splitlines()[-1])['pending_sha256']
                value = {
                    'commit': staged,
                    'extinction': _extinction(f.anchored, processes_scanned=320),
                }
            return json.dumps(value).encode() + b'\n'

        monkeypatch.setattr(
            same_boot_restart.sys, 'stdin', SimpleNamespace(buffer=SimpleNamespace(readline=read))
        )
        monkeypatch.setattr(same_boot_restart.sys, 'stdout', output)
        same_boot_restart.native_session()
        return [json.loads(line) for line in output.getvalue().splitlines()]

    if missing_intent:
        with pytest.raises(KeyStoreError):
            run_native(None)
        return

    # First resume promotes retained v3 dead-pending -> ready.
    first_lines = run_native(pending)
    assert first_lines[0]['stopped'] == f.stopped
    assert first_lines[-1]['finalized'] == 'same-boot-restart-dead'
    saved = custody.validate(
        json.loads(custody.location(f.store, f.value['anchor']['run_id']).read_text())
    )
    assert saved['phase'] == 'ready' and saved['sequence'] == 1

    # Second resume on retained v3 ready completes idempotently without rewriting.
    before_bytes = custody.location(f.store, f.value['anchor']['run_id']).read_bytes()
    second_lines = run_native(pending)
    assert second_lines[-1] == first_lines[-1]
    assert custody.location(f.store, f.value['anchor']['run_id']).read_bytes() == before_bytes


def test_maintenance_dispatch_redacts_errors_and_confirm_false_refuses_after_pending(
    same_boot_host, monkeypatch, capsys
):
    import subprocess
    f = same_boot_host
    f.approve()
    f.stage = 'before_stop'
    with pytest.raises(OSError):
        f.run(confirm=True)
    # Preview (confirm=False) must refuse once .pending exists.
    with pytest.raises(KeyStoreError):
        f.run(confirm=False)
    # maintenance.dispatch must redact SubprocessError/TimeoutExpired without a traceback.
    monkeypatch.setattr(
        maintenance,
        'run',
        lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(['docker', 'stop'], 30)),
    )
    rc = maintenance.dispatch(['--config', str(f.declaration)])
    captured = capsys.readouterr()
    assert rc == 1
    assert 'router maintenance HOLD' in captured.err
    assert 'Traceback' not in captured.err


@pytest.mark.skipif(
    os.environ.get('ANVIL_ROUTER_DOCKER_TESTS') != '1',
    reason='explicit owned Docker qualification required',
)
def test_owned_docker_same_boot_crash_loop_stops_and_starts_closed(docker_owner, monkeypatch):
    """Real Docker incarnations, volume, fences, and host PID-namespace scan on the same boot."""
    import subprocess
    from anvil_serving import router_manage
    from tests.router.test_container_owner_docker import MAIN
    from tests.router.test_maintenance_docker import auth, protected

    original_session = reboot._session

    def diagnostic_popen(argv, **kw):
        kw['stderr'] = None
        return subprocess.Popen(argv, **kw)

    monkeypatch.setattr(
        reboot,
        '_session',
        lambda identity, request: original_session(identity, request, _popen=diagnostic_popen),
    )
    f = docker_owner
    volume = 'ruu-sameboot-' + uuid.uuid4().hex
    consumers = []
    original_roster = router_manage._offline_compose_roster

    def owned_roster(*a, **kw):
        result = original_roster(*a, **kw)
        result['roster'] = [
            r for r in result['roster'] if any(m.get('Name') == volume for m in r['mounts'])
        ]
        return result

    monkeypatch.setattr(router_manage, '_offline_compose_roster', owned_roster)
    compose = json.loads(f['compose'].read_text())
    service = compose['services']['router']
    image = service['image']
    service['user'] = '1000:1000'
    service['volumes'][0] = {'type': 'volume', 'source': 'store', 'target': '/fixture/private'}
    media = f['private'].parent / 'media'
    media.mkdir()
    service['volumes'].append({'type': 'bind', 'source': str(media), 'target': '/fixture/media'})
    compose['volumes'] = {'store': {'name': volume, 'external': True}}
    protected(f['compose'], compose)
    subprocess.run(['docker', 'volume', 'create', volume], check=True, capture_output=True)

    def owned(source, user='1000:1000'):
        name = 'ruu-sameboot-setup-' + uuid.uuid4().hex
        try:
            return subprocess.check_output(
                [
                    'docker',
                    'run',
                    '--name',
                    name,
                    '--network=none',
                    '--memory=256m',
                    '--cpus=1',
                    '--pids-limit=32',
                    '--user',
                    user,
                    '--mount',
                    'type=volume,src=' + volume + ',dst=/fixture/private',
                    '--entrypoint',
                    'python',
                    image,
                    '-c',
                    source,
                ],
                text=True,
                timeout=20,
            )
        finally:
            subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=15)
            assert subprocess.run(['docker', 'inspect', name], capture_output=True, timeout=5).returncode != 0

    def consumer(mount):
        name = 'ruu-sameboot-consumer-' + uuid.uuid4().hex
        consumers.append(name)
        subprocess.run(
            [
                'docker',
                'run',
                '--detach',
                '--name',
                name,
                '--network=none',
                '--memory=128m',
                '--cpus=1',
                '--pids-limit=32',
                '--read-only',
                '--cap-drop=ALL',
                '--security-opt=no-new-privileges:true',
                '--user=1000:1000',
                '--mount',
                mount,
                '--entrypoint=python',
                image,
                '-c',
                'import time;time.sleep(600)',
            ],
            check=True,
            capture_output=True,
            timeout=15,
        )
        return name

    try:
        if os.geteuid() != 0:
            pytest.skip('root privileges required for unrestricted same-boot namespace_scan')
        owned("import os;os.chown('/fixture/private',1000,1000);os.chmod('/fixture/private',0o700)", user='0:0')
        f['start']()
        f['custody']('live')
        incarnation = router_manage._container_incarnation(f['name'], _run=f['run'])
        subprocess.run(['docker', 'stop', f['name']], check=True, capture_output=True)
        revision = hashlib.sha256(f['config'].read_bytes()).hexdigest()
        setup = r'''
import json
from pathlib import Path
from anvil_serving.router.keys import KeyStore
from anvil_serving.router import container_owner as c, maintenance as m
s=KeyStore('/fixture/private/keys.sqlite3',_defer_open=True)
p=next(Path(str(s.path)+'.router-incarnations').glob('*.json'));v=json.loads(p.read_text())
a=AUTH
preview={'schema':'router-legacy-maintenance-preview/v1','incarnation':v['anchor']['docker'],
 'configuration_revision':REVISION,'local_frontier':'UNKNOWN; legacy lacks complete all-path instrumentation',
 'remote_frontier':'UNKNOWN','drained':False,'compose_path':'/fixture/legacy.json','compose_sha256':'a'*64}
a['preview_sha256']=c.digest(preview)
stopped={**v['anchor']['docker'],'finished_at':v['anchor']['docker']['started_at'],
 'status':'exited','running':False,'paused':False,'restarting':False,'pid':0}
r={'schema':'router-legacy-maintenance/v1','authorization':a,'preview':preview,'stopped':stopped,
 'acknowledged_at':ACK,'drained':False,'legacy_coverage':'uninstrumented UNKNOWN','remote_memory_terminal':'UNKNOWN'}
m.validate_legacy(r)
i=s.path.stat();m._publish(Path(str(s.path)+'.maintenance-legacy.json'),{'schema':'router-legacy-frontier/v1',
 'receipt':r,'store_identity':[i.st_dev,i.st_ino],'configuration_revision':REVISION})
print(json.dumps({'snapshot':c.digest({p.name:c.digest(v)}),'legacy':c.digest(r)}))
'''
        source = (
            'AUTH='
            + repr(auth('legacy-stop', incarnation, revision))
            + '\nREVISION='
            + repr(revision)
            + '\nACK='
            + str(int(time.time()))
            + '\n'
            + setup
        )
        history = json.loads(owned(source))
        f['main'].write_text('import time\ntime.sleep(.2)\nraise SystemExit(1)\n')
        subprocess.run(['docker', 'update', '--restart=always', f['name']], check=True, capture_output=True)
        subprocess.run(['docker', 'start', f['name']], check=True, capture_output=True)
        count = 0
        for _ in range(100):
            count = int(
                subprocess.check_output(['docker', 'inspect', '--format', '{{.RestartCount}}', f['name']], text=True)
            )
            if count > 0:
                break
            time.sleep(0.05)
        assert count > 0
        candidate = protected(f['private'] / 'candidate.json', compose)
        image_id = subprocess.check_output(
            ['docker', 'image', 'inspect', '--format', '{{.Id}}', image], text=True
        ).strip()
        authorization = auth(
            'same-boot-restart-stop',
            incarnation,
            revision,
            schema='router-same-boot-restart-authorization/v1',
            acknowledge_uncertainty='remote-memory-terminal-only',
            ingress_barrier='same-boot-restarted-exact-container-stop',
            boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
            sidecar_snapshot_sha256=history['snapshot'],
            legacy_receipt_sha256=history['legacy'],
            successor={
                'image_id': image_id,
                'configuration_revision': revision,
                'compose': str(candidate),
                'compose_sha256': hashlib.sha256(candidate.read_bytes()).hexdigest(),
            },
        )
        permission = protected(f['private'] / 'authorization.json', authorization)
        values = {
            'schema': 'router-maintenance-config/v1',
            'compose': str(f['compose']),
            'compose_sha256': hashlib.sha256(f['compose'].read_bytes()).hexdigest(),
            'authorization': str(permission),
            'receipt_out': str(f['private'] / 'same-boot-receipt.json'),
        }
        declaration = protected(f['private'] / 'same-boot-config.json', values)
        media_consumer = consumer('type=bind,src=' + str(media) + ',dst=/media')
        writer = consumer('type=volume,src=' + volume + ',dst=/store')
        with pytest.raises(ValueError, match='router_offline_storage_busy'):
            maintenance.run(declaration, _run=f['run'])
        subprocess.run(['docker', 'rm', '-f', writer], check=True, capture_output=True, timeout=15)
        preview = maintenance.run(declaration, _run=f['run'])
        assert preview['local_frontier'] == 'same-boot-restarted-owner'
        authorization['preview_sha256'] = custody.digest(preview)
        protected(permission, authorization)
        result = maintenance.run(declaration, confirm=True, _run=f['run'])
        assert result['stopped'] and not result['drained']
        f['main'].write_text(MAIN)
        assert router_manage.cmd_up(str(f['compose']), service='router', container=f['name'], _run=f['run']) == 0
        f['start']()
        assert f['transition']('status')['state'] == 'quiesced'
        records = f['code'](
            "import json;from pathlib import Path;print(json.dumps([json.loads(p.read_text()) for p in Path('/fixture/private/keys.sqlite3.router-incarnations').glob('*.json')]))"
        )
        assert sorted(r['phase'] for r in records) == ['live', 'transferred']
        previous = next(r for r in records if r['phase'] == 'transferred')
        assert previous['schema'] == 'router-managed-incarnation/v3'
        assert previous['anchor']['run_owner']['boot_id'] == Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        assert (
            subprocess.check_output(
                ['docker', 'inspect', '--format', '{{.State.Running}}', media_consumer], text=True, timeout=5
            ).strip()
            == 'true'
        )
    finally:
        for name in consumers:
            subprocess.run(['docker', 'rm', '-f', name], capture_output=True, timeout=15)
        subprocess.run(['docker', 'rm', '-f', f['name']], capture_output=True, timeout=15)
        subprocess.run(['docker', 'volume', 'rm', volume], check=True, capture_output=True, timeout=15)

"""Exact missing-incumbent recovery under native exclusion, Docker absence, and PID-namespace extinction."""
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import sqlite3
import sys

from . import container_owner as custody
from .keys import KeyStore, _private_json, _secure_database
from .startup_abort import _scan as validate_extinction
from .usage_store import RunOwner, UsageStore, _validate_schema


def intent(value, auth):
    """A durable exact operation keeps its original acknowledgment on retry."""
    from .maintenance import authorization
    custody.require(
        type(value) is dict
        and set(value) == {'schema', 'authorization', 'preview', 'acknowledged_at'}
        and value['schema'] == 'router-missing-incumbent-pending/v1'
        and value['authorization'] == auth
        and type(value['acknowledged_at']) is int
        and value['acknowledged_at'] > 0
        and type(value['preview']) is dict
        and custody.digest(value['preview']) == auth['preview_sha256']
    )
    authorization(auth, at=value['acknowledged_at'])
    return value


def retained_intent(values, auth):
    path = Path(values['receipt_out'] + '.pending')
    return intent(_private_json(path), auth) if os.path.lexists(path) else None


def fenced_candidate(usage, auth, daemon_id):
    """Correlate every retained row on the same boot while this process owns both actual fences."""
    from ..router_manage import DEFAULT_COMPOSE_PROJECT, DEFAULT_SERVICE

    store = usage.key_store
    custody.require(getattr(store._writer_context, 'offline_custody', False))
    owner = RunOwner.observe(usage.owner_config.router_owner_id, managed=True)
    custody.require(owner.boot_id == auth['boot_id'])
    from ..router_recovery_status import _names
    folder = Path(str(store.path) + '.router-incarnations')
    names = _names(folder)
    with store._connect() as db:
        db.execute('PRAGMA query_only=ON')
        custody.require(db.execute('PRAGMA query_only').fetchone() == (1,))
        db.execute('BEGIN')
        _validate_schema(db)
        db.row_factory = sqlite3.Row
        rows = db.execute('SELECT * FROM usage_runs ORDER BY run_id LIMIT 1025').fetchall()
        domains = db.execute('SELECT * FROM usage_domains LIMIT 2').fetchall()
        custody.require(
            0 < len(rows) <= 1024
            and len(domains) == 1
            and domains[0]['domain_id'] == usage.owner_config.usage_domain_id
            and domains[0]['configuration_revision'] == auth['expected_configuration_revision']
            and names == sorted(row['run_id'] + '.json' for row in rows)
        )
        snapshots, coverage, live, records = {}, [], [], {}
        for row in rows:
            first = db.execute(
                'SELECT * FROM usage_coverage_segments WHERE run_id=? '
                'ORDER BY started_at,segment_id LIMIT 1',
                (row['run_id'],),
            ).fetchone()
            custody.require(first is not None and row['domain_id'] == domains[0]['domain_id'] == first['domain_id'])
            record = custody.read(store, row, first['configuration_revision'])
            records[row['run_id']] = record
            coverage.append(dict(first))
            if row['state'] == 'live':
                custody.require(record['schema'] != 'router-managed-startup-abort/v1')
                custody.require(
                    record['phase'] == 'live' and record['schema'] == 'router-managed-incarnation/v1'
                    or record['schema'] == 'router-managed-incarnation/v4'
                    and record['phase'] in {'dead-pending', 'ready'}
                )
                prior = {
                    **record,
                    'schema': 'router-managed-incarnation/v1',
                    'phase': 'live',
                    'sequence': 0,
                    'death': None,
                    'transfer': None,
                }
                anchor = prior['anchor']
                custody.require(
                    anchor['run_owner']['boot_id'] == owner.boot_id
                    and usage._physical_owner(usage._run_owner(row)) != 'live'
                    and anchor['configuration_revision'] == auth['expected_configuration_revision']
                    and anchor['docker']['container_id'] == auth['expected_container_id']
                    and anchor['docker']['image_id'] == auth['expected_image_id']
                    and anchor['docker']['daemon_id'] == daemon_id
                    and anchor['docker']['compose_project'] == DEFAULT_COMPOSE_PROJECT
                    and anchor['docker']['compose_service'] == DEFAULT_SERVICE
                )
                live.append((record, prior))
                snapshots[row['run_id'] + '.json'] = custody.digest(prior)
            else:
                custody.require(row['state'] == 'dead' and record['phase'] in {'transferred', 'aborted'})
                snapshots[row['run_id'] + '.json'] = custody.digest(record)
        for record in records.values():
            transfer = record.get('transfer')
            if transfer is not None:
                successor = records.get(transfer['successor_run_id'])
                target = custody.successor_identity(successor) if successor is not None else None
                custody.require(
                    target is not None
                    and all(
                        transfer['successor_' + k] == target[k]
                        for k in ('configuration_revision', 'roster_revision')
                    )
                )
        custody.require(len(live) == 1 and custody.digest(snapshots) == auth['sidecar_snapshot_sha256'])
        record, prior = live[0]
        state = custody.closure(store)
        if state['closure'] is not None:
            custody.require(
                all(
                    state['closure'][k] == prior['anchor'][k]
                    for k in ('configuration_revision', 'roster_revision')
                )
            )
        from .maintenance import legacy_frontier
        legacy = legacy_frontier(store)
        custody.require(
            legacy is not None
            and (auth['legacy_receipt_sha256'] is None or auth['legacy_receipt_sha256'] == legacy)
        )
        observed = {
            'schema': 'router-missing-incumbent-fenced/v1',
            'run_id': prior['anchor']['run_id'],
            'boot_id': owner.boot_id,
            'daemon_id': daemon_id,
            'missing_container_id': prior['anchor']['docker']['container_id'],
            'run_owner': prior['anchor']['run_owner'],
            'prior_record_sha256': custody.digest(prior),
            'sidecar_snapshot_sha256': custody.digest(snapshots),
            'ledger_snapshot_sha256': custody.digest(
                {'rows': [dict(r) for r in rows], 'domain': dict(domains[0]), 'coverage': coverage}
            ),
            'closure_sha256': custody.digest(state),
            'store_binding_sha256': custody.digest(custody.binding(store)),
            'legacy_receipt_sha256': legacy,
        }
        if record['schema'] == 'router-managed-incarnation/v4':
            custody.require(
                all(
                    record['death']['missing_incumbent'][k] == observed[k]
                    for k in (
                        'boot_id', 'daemon_id', 'missing_container_id',
                        'prior_record_sha256', 'sidecar_snapshot_sha256', 'ledger_snapshot_sha256',
                    )
                )
                and record['death']['closure_sha256'] == observed['closure_sha256']
            )
        db.execute('ROLLBACK')
    custody.require(RunOwner.observe(usage.owner_config.router_owner_id, managed=True) == owner)
    return observed, record, state


def recovered_record(record, state, observed, pending, extinction):
    intent(pending, pending['authorization'])
    custody.require(pending['preview']['native'] == observed)
    owner = RunOwner(**record['anchor']['run_owner'])
    validate_extinction(extinction, owner)
    c = state['closure']
    proposed = {
        **record,
        'schema': 'router-managed-incarnation/v4',
        'phase': 'dead-pending',
        'sequence': 0,
        'death': {
            'anchor_sha256': custody.digest(record['anchor']),
            'closure_sha256': custody.digest(state),
            'closure_generation': c['generation'] if c else None,
            'closure_consumed': c['consumed'] if c else None,
            'stopped': None,
            'implementation_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            'missing_incumbent': {
                **{
                    k: observed[k]
                    for k in (
                        'boot_id', 'daemon_id', 'missing_container_id',
                        'prior_record_sha256', 'sidecar_snapshot_sha256', 'ledger_snapshot_sha256',
                    )
                },
                'intent_sha256': custody.digest(pending),
                'acknowledged_at': pending['acknowledged_at'],
                'extinction': extinction,
            },
        },
        'transfer': None,
    }
    custody.validate(proposed)
    if record['schema'] == 'router-managed-incarnation/v4':
        custody.require(
            all(
                record['death'][k] == v
                for k, v in proposed['death'].items()
                if k not in {'implementation_sha256', 'missing_incumbent'}
            )
        )
        old_mi = record['death']['missing_incumbent']
        new_mi = proposed['death']['missing_incumbent']
        custody.require(all(old_mi[k] == v for k, v in new_mi.items() if k != 'extinction'))
        custody.require(
            all(
                old_mi['extinction'][k] == v
                for k, v in new_mi['extinction'].items()
                if k != 'processes_scanned'
            )
        )
        return record
    return proposed


def native_session():
    """Fenced -> Docker absence + extinction proof -> pending -> commit, on private stdio only."""
    from .config import load_server_config
    from .maintenance import authorization
    from ..observability.dashboard.contracts import strict_json
    from ..router_manage import DEFAULT_INSTALLED_CONFIG

    signal.alarm(150)

    def receive():
        custody.require(bool(select.select([sys.stdin], [], [], 60)[0]))
        raw = sys.stdin.buffer.readline(16385)
        custody.require(len(raw) <= 16384)
        return strict_json(raw)

    def send(value):
        print(json.dumps(value, sort_keys=True, allow_nan=False), flush=True)

    request = receive()
    custody.require(type(request) is dict and set(request) == {'authorization', 'daemon_id', 'intent'})
    pending = intent(request['intent'], request['authorization']) if request['intent'] is not None else None
    auth = authorization(request['authorization'], at=pending['acknowledged_at'] if pending else None)
    custody.require(auth['phase'] == 'missing-incumbent-stop')
    daemon_id = request['daemon_id']
    custody.require(type(daemon_id) is str and bool(daemon_id) and len(daemon_id) <= 128)
    settings = load_server_config(DEFAULT_INSTALLED_CONFIG)
    custody.require(
        settings.router_owner_backend == 'managed-container'
        and settings.router_owner_roster == (settings.router_owner_id,)
    )
    raw = Path(DEFAULT_INSTALLED_CONFIG).read_bytes()
    custody.require(hashlib.sha256(raw).hexdigest() == auth['expected_configuration_revision'])
    store = KeyStore(settings.api_keys_path, _defer_open=True)
    for suffix in ('.router-writers.lock', '.router-owner'):
        _secure_database(Path(str(store.path) + suffix), exists=True)
    _secure_database(Path(settings.admission_state_path + '.router.lock'), exists=True)
    usage = UsageStore(store)
    usage.owner_config = settings
    with store._offline_custody(settings, allow_retained=True):
        observed, record, state = fenced_candidate(usage, auth, daemon_id)
        retained = record['schema'] == 'router-managed-incarnation/v4'
        custody.require(
            not retained
            or pending is not None
            and record['death']['missing_incumbent']['intent_sha256'] == custody.digest(pending)
        )
        send({'fenced': observed, 'stopped': None})
        command = receive()
        if command == {'release': True}:
            send({'released': True})
            return
        custody.require(
            type(command) is dict
            and set(command) == {'fenced_sha256', 'intent', 'extinction'}
            and command['fenced_sha256'] == custody.digest(observed)
        )
        acknowledged = intent(command['intent'], auth)
        custody.require(
            (pending is None or pending == acknowledged)
            and acknowledged['preview']['native'] == observed
            and acknowledged['preview']['successor'] == auth['successor']
        )
        custody.require(
            Path(DEFAULT_INSTALLED_CONFIG).read_bytes() == raw
            and fenced_candidate(usage, auth, daemon_id) == (observed, record, state)
        )
        proposed = recovered_record(record, state, observed, acknowledged, command['extinction'])
        path = custody.location(store, record['anchor']['run_id'])
        if proposed != record:
            custody.write(store, proposed, custody.digest(record))
        pending_digest = custody.digest(proposed)
        send({'pending_sha256': pending_digest})
        commit_cmd = receive()
        custody.require(
            type(commit_cmd) is dict
            and set(commit_cmd) == {'commit', 'extinction'}
            and commit_cmd['commit'] == pending_digest
        )
        validate_extinction(commit_cmd['extinction'], RunOwner(**record['anchor']['run_owner']))
        authorization(auth, at=acknowledged['acknowledged_at'])
        custody.require(
            Path(DEFAULT_INSTALLED_CONFIG).read_bytes() == raw
            and fenced_candidate(usage, auth, daemon_id) == (observed, proposed, state)
            and custody.digest(_private_json(path)) == pending_digest
        )
        ready = {**proposed, 'phase': 'ready', 'sequence': 1}
        if ready != proposed:
            custody.write(store, ready, pending_digest)
        send({'finalized': 'missing-incumbent-dead', 'death_sha256': custody.digest(ready['death'])})


def _require_root():
    custody.require(os.geteuid() == 0)


def _assert_incumbent_absent(container_id, _run):
    """Prove the anchored container ID no longer exists on the Docker daemon."""
    inspected = _run(
        ['docker', 'inspect', '--type', 'container', '--format', '{{.Id}}', container_id],
        capture_output=True,
        text=True,
        timeout=5,
    )
    stderr = inspected.stderr or ''
    custody.require(inspected.returncode != 0 and ('No such container' in stderr or 'No such object' in stderr))
    listed = _run(['docker', 'ps', '-aq', '--no-trunc'], capture_output=True, text=True, timeout=5)
    custody.require(listed.returncode == 0 and container_id not in (listed.stdout or '').splitlines())


def _replacement_state(container_name, expected_container_id, _run):
    """Observe any unanchored container holding the router name; it must not be running."""
    from ..observability.dashboard.contracts import strict_json
    from ..router_manage import DEFAULT_COMPOSE_PROJECT, DEFAULT_SERVICE

    projection = (
        '{"id":{{json .Id}},"status":{{json .State.Status}},'
        '"running":{{json .State.Running}},"paused":{{json .State.Paused}},'
        '"restarting":{{json .State.Restarting}},"pid":{{json .State.Pid}},'
        '"project":{{json (index .Config.Labels "com.docker.compose.project")}},'
        '"service":{{json (index .Config.Labels "com.docker.compose.service")}}}'
    )
    inspected = _run(
        ['docker', 'inspect', '--type', 'container', '--format', projection, container_name],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if inspected.returncode != 0:
        stderr = inspected.stderr or ''
        custody.require('No such container' in stderr or 'No such object' in stderr)
        return None
    custody.require(len(inspected.stdout or '') <= 4096)
    state = strict_json(inspected.stdout)
    custody.require(type(state) is dict)
    custody.hex_id(state.get('id'))
    custody.require(
        state['id'] != expected_container_id
        and state.get('project') == DEFAULT_COMPOSE_PROJECT
        and state.get('service') == DEFAULT_SERVICE
        and state.get('running') is False
        and state.get('paused') is False
        and state.get('restarting') is False
        and state.get('status') in {'exited', 'created'}
        and type(state.get('pid')) is int
        and state['pid'] == 0
    )
    return state


def _compose_helper_mounts(compose_path, expected_revision, read_config, _run):
    """Extract service UID, config bind mount, and RW owner volume from the declared compose."""
    from pathlib import PurePosixPath
    import re
    import tomllib
    from .. import router_manage
    from ..observability.dashboard.contracts import strict_json
    from ..router_recovery_status import _covering_mount

    result = _run(
        [*router_manage._compose_argv(compose_path, env_file=os.devnull),
         'config', '--no-env-resolution', '--no-interpolate', '--format', 'json'],
        capture_output=True,
        text=True,
        timeout=10,
    )
    custody.require(result.returncode == 0 and len(result.stdout or '') <= 2 * 1024**2)
    rendered = strict_json(result.stdout)
    custody.require(
        type(rendered) is dict
        and rendered.get('name') == router_manage.DEFAULT_COMPOSE_PROJECT
        and type(rendered.get('services')) is dict
        and type(rendered.get('volumes', {})) is dict
    )
    service = rendered['services'].get(router_manage.DEFAULT_SERVICE)
    custody.require(type(service) is dict and service.get('container_name') == router_manage.DEFAULT_CONTAINER)
    user = service.get('user')
    custody.require(type(user) is str and re.fullmatch('[1-9][0-9]*:[1-9][0-9]*', user) is not None)
    volumes = service.get('volumes')
    custody.require(type(volumes) is list and all(type(v) is dict for v in volumes))

    normalized = []
    declared_volumes = rendered.get('volumes', {})
    for item in volumes:
        mtype = item.get('type')
        target = item.get('target')
        source = item.get('source')
        read_only = item.get('read_only', False)
        custody.require(type(read_only) is bool)
        if mtype == 'bind' and type(source) is str and source and type(target) is str and target:
            normalized.append({'type': 'bind', 'source': source, 'destination': target, 'read_only': read_only})
        elif mtype == 'volume' and type(source) is str and source and type(target) is str and target:
            spec = declared_volumes.get(source)
            custody.require(type(spec) is dict)
            actual_name = spec.get('name')
            custody.require(type(actual_name) is str and bool(actual_name))
            normalized.append({'type': 'volume', 'name': actual_name, 'destination': target, 'read_only': read_only})

    mounted = [m for m in normalized if m['destination'] == router_manage.DEFAULT_INSTALLED_CONFIG]
    custody.require(len(mounted) == 1 and mounted[0]['type'] == 'bind' and mounted[0]['read_only'])
    raw = read_config(mounted[0]['source'], max_bytes=1024**2)
    custody.require(hashlib.sha256(raw).hexdigest() == expected_revision)
    settings = tomllib.loads(raw.decode())['server']
    key = PurePosixPath(settings['api_keys_path'])
    state = PurePosixPath(settings['admission_state_path'] + '.router')
    storage = _covering_mount(normalized, key)
    custody.require(
        key.is_absolute()
        and state.is_absolute()
        and '..' not in key.parts + state.parts
        and storage['type'] == 'volume'
        and not storage['read_only']
        and _covering_mount(normalized, state) == storage
    )
    return user, mounted[0], storage, raw


def run(values, auth, config, *, confirm, preview_out, _run, _namespace_scan=None):
    """Root-owned intent + Docker absence + host PID-namespace extinction recover a removed incumbent."""
    import re
    import time
    from .. import operator_config, router_manage
    from ..control_plane.mcp.auth_file import read_private_auth_file
    from ..observability.dashboard.contracts import strict_json
    from ..router_recovery_status import _native_container
    from ..router_startup_abort import namespace_scan
    from .maintenance import _current_successor, _publish, authorization

    require, digest = custody.require, custody.digest
    _require_root()
    scan = namespace_scan if _namespace_scan is None else _namespace_scan
    container = router_manage.DEFAULT_CONTAINER
    receipt = Path(values['receipt_out'])
    pending_path = Path(str(receipt) + '.pending')
    require(not os.path.lexists(receipt))
    successor = auth['successor']
    pending = retained_intent(values, auth)
    require(pending is None or confirm)

    def read_config(path, *, max_bytes):
        require(Path(path).is_absolute() and Path(path).resolve() != Path.home() / '.env')
        return operator_config._read_bounded(Path(path), max_bytes=max_bytes)

    compose_raw = read_config(values['compose'], max_bytes=2 * 1024**2)

    def unchanged():
        require(
            strict_json(read_private_auth_file(str(config), max_bytes=16384)) == values
            and strict_json(read_private_auth_file(values['authorization'], max_bytes=16384)) == auth
            and read_config(values['compose'], max_bytes=2 * 1024**2) == compose_raw
            and hashlib.sha256(compose_raw).hexdigest() == values['compose_sha256']
            and hashlib.sha256(read_config(successor['compose'], max_bytes=2 * 1024**2)).hexdigest()
            == successor['compose_sha256']
            and Path('/proc/sys/kernel/random/boot_id').read_text().strip() == auth['boot_id']
        )
        require(retained_intent(values, auth) == pending)
        authorization(auth, at=pending['acknowledged_at'] if pending else None)

    unchanged()
    observed = _run(['docker', 'info', '--format', '{{.ID}}'], capture_output=True, text=True, timeout=5)
    require(observed.returncode == 0 and len(observed.stdout or '') <= 129)
    daemon = observed.stdout.strip()
    require(re.fullmatch('[A-Za-z0-9:._-]{1,128}', daemon))

    _assert_incumbent_absent(auth['expected_container_id'], _run)
    baseline_replacement = _replacement_state(container, auth['expected_container_id'], _run)
    user, config_mount, storage, raw = _compose_helper_mounts(
        values['compose'], auth['expected_configuration_revision'], read_config, _run
    )
    _current_successor(
        successor,
        {'compose_project': router_manage.DEFAULT_COMPOSE_PROJECT},
        _run=_run,
        _read_config=read_config,
    )

    from .reboot import _session

    program = 'from anvil_serving.router.missing_incumbent import native_session; native_session()'
    with _native_container(
        successor['image_id'], user, [(config_mount, True), (storage, False)], program, _run=_run
    ) as (helper, helper_name, observe):
        def roster():
            return router_manage._offline_compose_roster(
                values['compose'],
                router_manage.DEFAULT_SERVICE,
                container,
                _run=_run,
                live_target=False,
                _metadata_only=True,
                _reboot_helper=(helper_name, helper, successor['image_id']),
                _owner_state_only=True,
            )

        baseline = roster()

        def recheck():
            unchanged()
            _assert_incumbent_absent(auth['expected_container_id'], _run)
            require(_replacement_state(container, auth['expected_container_id'], _run) == baseline_replacement)
            require(read_config(config_mount['source'], max_bytes=1024**2) == raw)
            current_daemon = _run(['docker', 'info', '--format', '{{.ID}}'], capture_output=True, text=True, timeout=5)
            require(current_daemon.returncode == 0 and current_daemon.stdout.strip() == daemon)
            _current_successor(
                successor,
                {'compose_project': router_manage.DEFAULT_COMPOSE_PROJECT},
                _run=_run,
                _read_config=read_config,
            )
            require(roster() == baseline)

        request = {'authorization': auth, 'daemon_id': daemon, 'intent': pending}
        with _session(helper, request) as (native, _retained_stopped, exchange, alive):
            require(
                type(native) is dict
                and set(native)
                == {
                    'schema',
                    'run_id',
                    'boot_id',
                    'daemon_id',
                    'missing_container_id',
                    'run_owner',
                    'prior_record_sha256',
                    'sidecar_snapshot_sha256',
                    'ledger_snapshot_sha256',
                    'closure_sha256',
                    'store_binding_sha256',
                    'legacy_receipt_sha256',
                }
                and native['schema'] == 'router-missing-incumbent-fenced/v1'
                and native['boot_id'] == auth['boot_id']
                and native['daemon_id'] == daemon
                and native['missing_container_id'] == auth['expected_container_id']
                and native['sidecar_snapshot_sha256'] == auth['sidecar_snapshot_sha256']
            )
            from .usage_store import _uuid

            _uuid(native['run_id'])
            for k in native:
                if k.endswith('_sha256'):
                    custody.hex_id(native[k])
            require(type(native['run_owner']) is dict)
            owner = RunOwner(**native['run_owner'])
            require(owner.boot_id == auth['boot_id'])
            validate_extinction(scan(owner), owner)
            preview = {
                'schema': 'router-missing-incumbent-preview/v1',
                'daemon_id': daemon,
                'missing_container_id': auth['expected_container_id'],
                'replacement_container_id': baseline_replacement['id'] if baseline_replacement else None,
                'native': native,
                'compose_path': values['compose'],
                'compose_sha256': values['compose_sha256'],
                'successor': successor,
                'local_frontier': 'missing-incumbent-owner',
                'remote_memory_terminal': 'UNKNOWN',
                'drained': False,
            }
            recheck()
            alive()
            if not confirm:
                if preview_out:
                    _publish(Path(preview_out), preview)
                require(exchange({'release': True}) == {'released': True})
            else:
                require(
                    auth['preview_sha256'] == digest(preview)
                    and auth['legacy_receipt_sha256'] == native['legacy_receipt_sha256']
                )
                if pending is None:
                    pending = {
                        'schema': 'router-missing-incumbent-pending/v1',
                        'authorization': auth,
                        'preview': preview,
                        'acknowledged_at': int(time.time()),
                    }
                    intent(pending, auth)
                    _publish(pending_path, pending)
                require(pending['preview'] == preview)
                recheck()
                alive()
                extinction = validate_extinction(scan(owner), owner)
                staged = exchange(
                    {
                        'fenced_sha256': digest(native),
                        'intent': pending,
                        'extinction': extinction,
                    }
                )
                require(type(staged) is dict and set(staged) == {'pending_sha256'})
                custody.hex_id(staged['pending_sha256'])
                recheck()
                alive()
                commit_extinction = validate_extinction(scan(owner), owner)
                final = exchange({'commit': staged['pending_sha256'], 'extinction': commit_extinction})
                require(
                    type(final) is dict
                    and set(final) == {'finalized', 'death_sha256'}
                    and final['finalized'] == 'missing-incumbent-dead'
                )
                custody.hex_id(final['death_sha256'])
                recheck()
        observe('exited')
    if not confirm:
        return preview
    result = {
        'schema': 'router-missing-incumbent-stop/v1',
        'authorization': auth,
        'preview': preview,
        'acknowledged_at': pending['acknowledged_at'],
        'daemon_id': daemon,
        'missing_container_id': auth['expected_container_id'],
        'extinction': commit_extinction,
        'death_sha256': final['death_sha256'],
        'drained': False,
        'remote_memory_terminal': 'UNKNOWN',
    }
    _publish(receipt, result)
    return {
        'applied': True,
        'stopped': True,
        'drained': False,
        'remote_memory_terminal': 'UNKNOWN',
        'receipt_sha256': digest(result),
        'death_sha256': final['death_sha256'],
    }

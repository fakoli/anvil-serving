"""Receipt-bound successor bootstrap; no live Docker or ownership mutations."""
from copy import deepcopy
import ast
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from anvil_serving import router_current_stop as bootstrap, router_manage
from anvil_serving.router import maintenance
from tests.router.test_maintenance import current_stop as current_stop


@pytest.fixture
def successor(current_stop, monkeypatch):
    f = current_stop
    root = f['old'].parent
    storage = root / 'storage'; storage.mkdir()
    raw = Path('configs/example.toml').read_text().replace('[server]\nauth_env = "ANVIL_ROUTER_TOKEN"\n', '') + '''
[server]
auth_env="SYNTHETIC_AUTH"
api_keys_path="/fixture/state/keys.sqlite3"
admission_state_path="/fixture/state/admission.json"
router_owner_id="fixture"
router_owner_roster=["fixture"]
router_owner_backend="managed-container"
usage_domain_id="fixture"
'''
    f['router_config'].write_text(raw)
    candidate_config = root / 'successor.toml'
    candidate_config.write_text(raw); candidate_config.chmod(0o600)
    revision = hashlib.sha256(f['router_config'].read_bytes()).hexdigest()
    f['auth']['expected_configuration_revision'] = revision
    native = f['native']; native['record']['anchor']['configuration_revision'] = revision
    native['observation']['closure']['configuration_revision'] = revision
    native['observation']['anchor_sha256'] = maintenance.digest(native['record']['anchor'])
    # The stop fixture owns publication. Its simulated successor reader uses
    # the old config; switch to the declared successor after that publication.
    f['auth']['successor']['configuration_revision'] = revision
    f['protected'](Path(f['values']['authorization']), f['auth'])
    f['approve'](); f['run'](confirm=True)
    stopped = router_manage._container_incarnation('anvil-router', _run=None, stopped=True)
    receipt_path = Path(f['values']['receipt_out'])
    receipt = json.loads(receipt_path.read_text())
    def rendered(source):
        return {'name':'fixture', 'services':{'router':{
            'container_name':'anvil-router', 'image':'fixture:new', 'user':f'{os.geteuid()}:{os.getegid()}',
            'volumes':[
                {'type':'bind','source':str(source),'target':router_manage.DEFAULT_INSTALLED_CONFIG,'read_only':True},
                {'type':'bind','source':str(source),'target':'/fixture/consumer/router.toml','read_only':True},
                {'type':'bind','source':str(storage),'target':'/fixture/state'}]}}}
    old, candidate = rendered(f['router_config']), rendered(candidate_config)
    old['services']['router']['image'] = 'fixture:old'
    f['protected'](f['old'], old); f['protected'](f['new'], candidate)
    receipt['preview']['compose_sha256'] = hashlib.sha256(f['old'].read_bytes()).hexdigest()
    declared = receipt['authorization']['successor']
    declared['image_id'] = 'sha256:' + '7'*64
    assert declared['image_id'] != stopped['image_id']
    declared['compose_sha256'] = hashlib.sha256(f['new'].read_bytes()).hexdigest()
    declared['configuration_revision'] = hashlib.sha256(candidate_config.read_bytes()).hexdigest()
    receipt['preview']['successor'] = deepcopy(declared)
    receipt['authorization']['preview_sha256'] = maintenance.digest(receipt['preview'])
    f['protected'](receipt_path, receipt)
    scope = router_manage._owner_storage_scope(old, old['services']['router']['volumes'],
        old['services']['router']['volumes'][0], {}, None)
    calls = []
    def roster(*args, **kwargs):
        assert args[0] == str(f['old'])
        calls.append('old-roster')
        return {'rendered':old,'owner_storage':scope,'roster':[], 'target':{'container_id':stopped['container_id']}}
    monkeypatch.setattr(router_manage, '_offline_compose_roster', roster)
    def run(argv, **kwargs):
        calls.append(argv)
        if 'config' in argv:
            assert '-f' in argv and argv[argv.index('-f')+1] == str(f['new'])
            assert '--no-env-resolution' in argv
            return SimpleNamespace(returncode=0, stdout=json.dumps(candidate))
        if argv[:3] == ['docker','image','inspect']:
            return SimpleNamespace(returncode=0, stdout=declared['image_id'])
        if 'up' in argv:
            return SimpleNamespace(returncode=0, stdout='')
        pytest.fail(str(argv))
    proof = f['proof']()
    proof_composes = []
    def native(compose, service, container, code, **kwargs):
        assert kwargs['_owner_state_only']
        if compose == str(f['old']):
            rendered = old
        else:
            rendered = json.loads(Path(compose).read_bytes())
            expected = deepcopy(old)
            expected['services'][service]['image'] = candidate['services'][service]['image']
            assert rendered == expected and Path(compose).stat().st_mode & 0o777 == 0o600
        assert '_offline_router_start()' in code and 'native_transaction' not in code
        helper = ast.parse(code)
        custody_block = next(node for node in ast.walk(helper)
                             if isinstance(node, ast.With)
                             and ast.unparse(node.items[0].context_expr)
                             == 'store._offline_custody(settings, allow_retained=True)')
        start_call = next(node for node in ast.walk(helper)
                          if isinstance(node, ast.Call) and ast.unparse(node.func) == '_offline_router_start')
        assert start_call not in ast.walk(custody_block)
        proof_composes.append(rendered)
        calls.append('native-read')
        return deepcopy(proof)
    monkeypatch.setattr(router_manage, '_offline_compose_run', native)
    def candidate_offline(compose, service, *, container, **kwargs):
        assert (service, container) == ('router', 'anvil-router')
        probe = json.loads(Path(compose).read_bytes())
        expected = deepcopy(old); expected['services'][service]['image'] = candidate['services'][service]['image']
        assert probe == expected and Path(compose).stat().st_mode & 0o777 == 0o600
        calls.append('candidate-offline')
    monkeypatch.setattr(router_manage, 'require_router_offline', candidate_offline)
    monkeypatch.setattr(router_manage, '_managed_container_custody', lambda kind, *a, **k: calls.append(kind))
    return SimpleNamespace(path=receipt_path, receipt=receipt, stopped=stopped, old=old,
        candidate=candidate, config=candidate_config, compose=f['new'], proof=proof, calls=calls, run=run,
        old_compose=f['old'], router_config=f['router_config'], scope=scope, protected=f['protected'],
        proof_composes=proof_composes)


def invoke(f, **kwargs):
    return router_manage.cmd_up(str(f.compose), 'router', current_stop_receipt=str(f.path),
                               _run=f.run, **kwargs)


def prepare_running_successor(f, monkeypatch, *, phases=('absent', 'live')):
    authorization = f.receipt['authorization']
    original_run = f.run
    running = dict(f.stopped)
    running.update(container_id='8' * 64, image_id=authorization['successor']['image_id'],
                   started_at='2026-10-26T18:00:00Z', restart_count=0)
    calls = []

    def incarnation(container, *, _run, stopped=False):
        assert container == 'anvil-router'
        if stopped:
            raise ValueError('router_container_custody_unknown')
        return deepcopy(running)

    def roster(compose, service, container, **kwargs):
        assert service == 'router' and container == 'anvil-router'
        assert kwargs.get('live_target') is True
        if compose == str(f.old_compose):
            assert kwargs.get('_metadata_only') is True
            rendered = f.old
        else:
            assert compose == str(f.compose)
            assert kwargs.get('_metadata_only') is not True
            rendered = f.candidate
        return {'rendered': rendered, 'owner_storage': f.scope,
                'roster': [], 'target': deepcopy(running)}

    def current_successor(target, incarnation, *, _run, _read_config=None):
        return deepcopy(f.old if target['compose'] == str(f.old_compose) else f.candidate)

    def run(argv, **kwargs):
        if argv[:3] == ['docker', 'exec', running['container_id']]:
            code = argv[-1]
            assert 'with live_writer(store)' in code
            assert 'native_transaction' not in code and 'write(' not in code
            compile(code, '<running-successor-proof>', 'exec')
            calls.append('native-proof')
            phase = phases[min(calls.count('native-proof') - 1, len(phases) - 1)]
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                {'ok': True, 'phase': phase, 'run_id': '12345678-1234-4234-8234-123456789abc'}))
        return original_run(argv, **kwargs)

    monkeypatch.setattr(router_manage, '_container_incarnation', incarnation)
    monkeypatch.setattr(router_manage, '_offline_compose_roster', roster)
    monkeypatch.setattr(router_manage, '_owner_storage_scope', lambda *a, **k: f.scope)
    monkeypatch.setattr(bootstrap, '_current_successor', current_successor)
    f.run = run
    return running, calls


def enable_predecessor_runtime(f, monkeypatch):
    f.compose = f.old_compose
    original = f.run
    def run(argv, **kwargs):
        if 'config' in argv and '-f' in argv and argv[argv.index('-f') + 1] == str(f.old_compose):
            return SimpleNamespace(returncode=0, stdout=json.dumps(f.old), stderr='')
        if argv[:3] == ['docker', 'image', 'inspect'] and argv[-1] == f.old['services']['router']['image']:
            return SimpleNamespace(returncode=0, stdout=f.stopped['image_id'], stderr='')
        return original(argv, **kwargs)
    f.run = run
    offline = []
    def require_offline(compose, service, **kwargs):
        assert compose == str(f.old_compose)
        assert service == 'router'
        offline.append((compose, kwargs))
        return {'schema':'router-offline-start/v1','offline':True,'schema_version':3}
    monkeypatch.setattr(router_manage, 'require_router_offline', require_offline)
    return offline


def test_explicit_rollback_starts_only_frozen_predecessor_closed(successor, monkeypatch):
    f = successor
    offline = enable_predecessor_runtime(f, monkeypatch)
    assert invoke(f, rollback_current_stop=True, dry_run=True) == 0
    assert offline and 'native-read' in f.calls
    assert not any(isinstance(call, list) and 'up' in call for call in f.calls)
    assert 'live' not in f.calls

    assert invoke(f, rollback_current_stop=True) == 0
    up_calls = [call for call in f.calls if isinstance(call, list) and 'up' in call]
    assert len(up_calls) == 1 and str(f.old_compose) in up_calls[0]
    assert f.calls[-1] == 'live'


@pytest.mark.parametrize('damage', ['wrong-compose', 'stale-compose', 'wrong-image', 'wrong-config',
                                    'wrong-environment', 'consumed-proof'])
def test_explicit_rollback_refuses_changed_or_consumed_predecessor(successor, monkeypatch, damage):
    f = successor
    enable_predecessor_runtime(f, monkeypatch)
    if damage == 'wrong-compose':
        f.compose = f.compose.parent / 'other.json'
    elif damage == 'stale-compose':
        f.old_compose.write_text('{}')
    elif damage == 'wrong-image':
        original = f.run
        def run(argv, **kwargs):
            result = original(argv, **kwargs)
            if argv[:3] == ['docker', 'image', 'inspect'] and argv[-1] == f.old['services']['router']['image']:
                return SimpleNamespace(returncode=0, stdout='sha256:'+'0'*64, stderr='')
            return result
        f.run = run
    elif damage == 'wrong-config':
        f.router_config.write_text(f.router_config.read_text() + '\n# drift\n')
    elif damage == 'wrong-environment':
        env_file = f.path.parent / 'declared.env'
        env_file.write_text('SYNTHETIC_AUTH=fixture\n'); env_file.chmod(0o600)
        f.receipt['preview']['environment'] = {
            'file':str(env_file), 'sha256':hashlib.sha256(env_file.read_bytes()).hexdigest()}
        f.receipt['authorization']['preview_sha256'] = maintenance.digest(f.receipt['preview'])
        f.protected(f.path, f.receipt)
        f.env_file = f.path.parent / 'other.env'
        f.env_file.write_bytes(env_file.read_bytes()); f.env_file.chmod(0o600)
    elif damage == 'consumed-proof':
        f.proof['phase'] = 'transferred'
    assert invoke(f, rollback_current_stop=True,
                  **({'env_file':str(f.env_file)} if damage == 'wrong-environment' else {})) == 1
    assert 'live' not in f.calls
    assert not any(isinstance(call, list) and 'up' in call for call in f.calls)


def test_rollback_mode_requires_completed_stop_receipt(capsys):
    calls = []
    assert router_manage.cmd_up('compose.json', 'router', rollback_current_stop=True,
        _run=lambda *args, **kwargs: calls.append(args) or pytest.fail('unexpected runner call')) == 1
    assert not calls
    assert 'HOLD' in capsys.readouterr().err


def test_changed_image_and_source_require_exact_receipt_and_preview_is_read_only(successor, monkeypatch):
    f = successor
    monkeypatch.setenv('UNAPPROVED_COMPOSE_OVERRIDE', 'must-not-propagate')
    original=f.run
    def run(argv, **kwargs):
        if 'up' in argv:
            assert kwargs['env'] == {'PATH':os.defpath}
        return original(argv, **kwargs)
    f.run=run
    assert bootstrap.completed_receipt(f.path, f.stopped) == f.receipt
    bootstrap.require_successor(str(f.path), str(f.compose), 'router', 'anvil-router', f.stopped, _run=f.run)
    expected_probe = deepcopy(f.old)
    expected_probe['services']['router']['image'] = f.candidate['services']['router']['image']
    assert f.proof_composes == [expected_probe]
    assert invoke(f, dry_run=True) == 0
    assert 'native-read' in f.calls and 'candidate-offline' in f.calls and 'live' not in f.calls
    assert not any(isinstance(c, list) and 'up' in c for c in f.calls)
    assert invoke(f) == 0
    assert f.calls[-1] == 'live'
    assert sum(isinstance(c, list) and 'up' in c for c in f.calls) == 1
    # Expiry after the completed physical stop does not invalidate its receipt.
    monkeypatch.setattr(bootstrap.time, 'time', lambda: f.receipt['authorization']['expires_at'] + 10)
    assert invoke(f, dry_run=True) == 0


def test_running_exact_successor_resumes_native_custody_without_compose_up(successor, monkeypatch):
    f = successor
    running, proof_calls = prepare_running_successor(f, monkeypatch)
    custody = []
    monkeypatch.setattr(router_manage, '_managed_container_custody',
        lambda kind, *a, **k: custody.append(kind) or
            {'finalized': 'live', 'run_id': '12345678-1234-4234-8234-123456789abc'})

    assert invoke(f) == 0
    assert custody == ['live'] and proof_calls == ['native-proof', 'native-proof']
    assert not any(isinstance(call, list) and 'up' in call for call in f.calls)
    assert running['image_id'] == f.receipt['authorization']['successor']['image_id']


def test_running_exact_successor_dry_run_only_validates(successor, monkeypatch):
    f = successor
    prepare_running_successor(f, monkeypatch, phases=('live-pending',))
    custody = []
    monkeypatch.setattr(router_manage, '_managed_container_custody',
        lambda *a, **k: custody.append(a) or pytest.fail('dry-run must not finalize custody'))

    assert invoke(f, dry_run=True) == 0
    assert not custody
    assert not any(isinstance(call, list) and 'up' in call for call in f.calls)


def test_exact_live_anchor_is_idempotent_without_native_helper(successor, monkeypatch):
    f = successor
    prepare_running_successor(f, monkeypatch, phases=('live',))
    monkeypatch.setattr(router_manage, '_managed_container_custody',
        lambda *a, **k: pytest.fail('exact live anchor must not run a helper'))

    assert invoke(f) == 0
    assert not any(isinstance(call, list) and 'up' in call for call in f.calls)


@pytest.mark.parametrize('damage', ['wrong-image', 'bad-anchor-phase', 'postcheck-pending'])
def test_running_successor_resume_fails_closed_without_restarting(successor, monkeypatch, capsys, damage):
    f = successor
    phases = ('other', 'live') if damage == 'bad-anchor-phase' else (
        ('absent', 'live-pending') if damage == 'postcheck-pending' else ('absent', 'live'))
    running, proof_calls = prepare_running_successor(f, monkeypatch, phases=phases)
    if damage == 'wrong-image':
        running['image_id'] = 'sha256:' + '0' * 64
        monkeypatch.setattr(router_manage, '_container_incarnation',
            lambda container, *, _run, stopped=False: (_ for _ in ()).throw(ValueError('router_container_custody_unknown'))
            if stopped else deepcopy(running))
    custody = []
    monkeypatch.setattr(router_manage, '_managed_container_custody',
        lambda *a, **k: custody.append(a) or
            {'finalized': 'live', 'run_id': '12345678-1234-4234-8234-123456789abc'})

    assert invoke(f) == 1
    assert not any(isinstance(call, list) and 'up' in call for call in f.calls)
    assert 'docker exec' not in ' '.join(str(call) for call in f.calls)
    if damage != 'wrong-image':
        assert bool(custody) is (damage == 'postcheck-pending')
        if custody:
            assert custody[0][0] == 'live'
    err = capsys.readouterr().err
    assert 'stage=' in err and 'code=' in err
    assert 'fixture' not in err and 'successor.toml' not in err


@pytest.mark.parametrize('damage', ['ack', 'preview', 'death', 'stopped', 'image', 'compose', 'config',
    'owner', 'writable', 'user', 'command', 'environment', 'entrypoint', 'extra-service', 'candidate-offline', 'image-and-config', 'extra-alias', 'lineage', 'active', 'transferred', 'closure', 'receipt-race'])
def test_changed_authority_refuses_before_start(successor, monkeypatch, damage):
    f = successor
    if damage == 'ack': f.receipt['acknowledged_at'] = f.receipt['authorization']['expires_at']
    elif damage == 'preview': f.receipt['preview']['native']['observation']['counts']['chat'] = 1
    elif damage == 'death': f.proof['death']['implementation_sha256'] = '0'*64
    elif damage == 'stopped':
        f.stopped['restart_count'] += 1
        monkeypatch.setattr(router_manage, '_container_incarnation', lambda *a, **k: f.stopped)
    elif damage == 'image':
        original = f.run
        def run(argv, **kw):
            result = original(argv, **kw)
            return SimpleNamespace(returncode=0, stdout='sha256:'+'0'*64) if argv[:3] == ['docker','image','inspect'] else result
        f.run = run
    elif damage == 'compose': f.compose.write_text('{}')
    elif damage == 'config': f.config.write_text(f.config.read_text()+'\n# drift\n')
    elif damage == 'owner':
        f.config.write_text(f.config.read_text().replace('router_owner_id="fixture"','router_owner_id="other"'))
        declared=f.receipt['authorization']['successor']; declared['configuration_revision']=hashlib.sha256(f.config.read_bytes()).hexdigest()
        f.receipt['preview']['successor']=deepcopy(declared)
        f.receipt['authorization']['preview_sha256']=maintenance.digest(f.receipt['preview'])
    elif damage == 'writable': f.candidate['services']['router']['volumes'][-1]['target'] = '/different'
    elif damage == 'user': f.candidate['services']['router']['user'] = '123:123'
    elif damage == 'command': f.candidate['services']['router']['command'] = ['unexpected']
    elif damage == 'environment': f.candidate['services']['router']['environment'] = {'UNAPPROVED': 'value'}
    elif damage == 'entrypoint': f.candidate['services']['router']['entrypoint'] = ['unexpected']
    elif damage == 'extra-service': f.candidate['services']['unexpected'] = {}
    elif damage == 'candidate-offline':
        monkeypatch.setattr(router_manage, 'require_router_offline', lambda *a, **k: (_ for _ in ()).throw(ValueError('incompatible_candidate')))
    elif damage == 'image-and-config':
        f.config.write_text(f.config.read_text()+'\n# simultaneous config change\n')
        declared=f.receipt['authorization']['successor']; declared['configuration_revision']=hashlib.sha256(f.config.read_bytes()).hexdigest()
        f.receipt['preview']['successor']=deepcopy(declared)
        f.receipt['authorization']['preview_sha256']=maintenance.digest(f.receipt['preview'])
    elif damage == 'extra-alias':
        for rendered in (f.old, f.candidate):
            mounts=rendered['services']['router']['volumes']
            mounts.append({**mounts[0], 'target':'/third/router.toml'})
    elif damage == 'lineage': f.scope['lineages'] = []
    elif damage == 'active':
        monkeypatch.setattr(router_manage, '_offline_compose_roster', lambda *a, **k: (_ for _ in ()).throw(ValueError('router_offline_storage_busy')))
    elif damage == 'transferred': f.proof['phase'] = 'transferred'
    elif damage == 'closure': f.proof['death']['closure_consumed'] = True
    elif damage == 'receipt-race':
        original = router_manage._offline_compose_run
        def native(*a, **kw):
            result = original(*a, **kw)
            f.path.write_text('{}'); f.path.chmod(0o600)
            return result
        monkeypatch.setattr(router_manage, '_offline_compose_run', native)
    f.protected(f.path, f.receipt)
    assert invoke(f) == 1
    assert 'live' not in f.calls
    assert not any(isinstance(c, list) and 'up' in c for c in f.calls)


def test_recovery_flags_are_exclusive_and_registered_preview_validates(successor, monkeypatch):
    from anvil_serving import cli
    f = successor
    assert invoke(f, startup_abort_config='other.json') == 1
    calls=[]
    def cmd(*a, **kw): calls.append(kw); return 1
    monkeypatch.setattr(router_manage, 'cmd_up', cmd)
    assert cli.main(['router','up','--compose',str(f.compose),'--env-file','/dev/null',
                     '--current-stop-receipt',str(f.path),'--dry-run']) == 1
    assert calls[0]['dry_run'] is True and calls[0]['current_stop_receipt'] == str(f.path)
    assert cli.main(['router','up','--compose',str(f.old_compose),
                     '--current-stop-receipt',str(f.path),'--rollback-current-stop','--dry-run']) == 1
    assert calls[-1]['rollback_current_stop'] is True
    assert cli.main(['router','up','--current-stop-receipt',str(f.path),
                     '--startup-abort-config','other.json','--dry-run']) == 2
    assert cli.main(['router','up','--rollback-current-stop','--dry-run']) == 1
    for action in ('down', 'restart', 'reload'):
        assert cli.main(['router', action, '--dry-run']) == 0


_ROOT_MOUNTINFO = b'12 1 8:1 / / rw - ext4 /dev/example rw\n'


@pytest.fixture
def ordinary_policy_mountinfo(monkeypatch):
    monkeypatch.setattr(bootstrap, '_mountinfo', lambda: _ROOT_MOUNTINFO)


def test_current_stop_accepts_only_exact_protected_policy_pair(successor, monkeypatch, ordinary_policy_mountinfo):
    f = successor
    f.config.write_text(f.config.read_text() + '''
[router.memory_policy]
directory="/run/anvil-policy"
witness_directory="/run/anvil-witness"
reader_gid=1000
''')
    f.candidate['services']['router']['image'] = f.old['services']['router']['image']
    f.candidate['services']['router']['volumes'].extend([
        {'type':'bind', 'source':'/protected/policy', 'target':'/run/anvil-policy', 'read_only':True},
        {'type':'bind', 'source':'/protected/witness', 'target':'/run/anvil-witness', 'read_only':True},
    ])
    declared = f.receipt['authorization']['successor']
    declared['image_id'] = f.stopped['image_id']
    declared['configuration_revision'] = hashlib.sha256(f.config.read_bytes()).hexdigest()
    f.protected(f.compose, f.candidate)
    declared['compose_sha256'] = hashlib.sha256(f.compose.read_bytes()).hexdigest()
    f.receipt['preview']['successor'] = deepcopy(declared)
    f.receipt['authorization']['preview_sha256'] = maintenance.digest(f.receipt['preview'])
    f.protected(f.path, f.receipt)
    checked = []
    monkeypatch.setattr(bootstrap, '_protected_policy_source', lambda source, gid: checked.append((source, gid)) or ((source, 0, source),))
    result = bootstrap._snapshot(str(f.path), str(f.compose), 'router', 'anvil-router', f.stopped,
                                 _run=f.run, env_file=None, execution_env=None)
    assert result[2] == f.candidate
    assert checked == [('/protected/policy', 1000), ('/protected/witness', 1000)]


@pytest.mark.parametrize('damage', ['writable', 'missing', 'extra', 'target-shadow', 'source-shadow',
                                   'same-source', 'other-config', 'policy-replacement', 'autocreate'])
def test_policy_mount_delta_rejects_unrelated_or_unsafe_changes(successor, monkeypatch, damage,
                                                              ordinary_policy_mountinfo):
    f = successor
    f.config.write_text(f.config.read_text() + '''
[router.memory_policy]
directory="/run/anvil-policy"
witness_directory="/run/anvil-witness"
reader_gid=1000
''')
    mounts = f.candidate['services']['router']['volumes']
    mounts.extend([{'type':'bind', 'source':'/protected/policy', 'target':'/run/anvil-policy', 'read_only':True},
                   {'type':'bind', 'source':'/protected/witness', 'target':'/run/anvil-witness', 'read_only':True}])
    if damage == 'writable': mounts[-1]['read_only'] = False
    elif damage == 'missing': mounts.pop()
    elif damage == 'extra': mounts.append({'type':'bind', 'source':'/extra', 'target':'/extra', 'read_only':True})
    elif damage == 'target-shadow': mounts.append({'type':'bind', 'source':'/extra', 'target':'/run', 'read_only':True})
    elif damage == 'source-shadow': mounts.append({'type':'bind', 'source':'/protected', 'target':'/extra', 'read_only':True})
    elif damage == 'same-source': mounts[-1]['source'] = mounts[-2]['source']
    elif damage == 'other-config': f.config.write_text(f.config.read_text().replace('router_owner_id="fixture"', 'router_owner_id="other"'))
    elif damage == 'policy-replacement': f.router_config.write_text(f.config.read_text().replace('/run/anvil-policy', '/run/old-policy'))
    elif damage == 'autocreate': mounts[-1]['bind'] = {'create_host_path': True}
    monkeypatch.setattr(bootstrap, '_protected_policy_source', lambda source, gid: ((source, 0, source),))
    if damage == 'extra':
        monkeypatch.setattr(router_manage, '_storage_lineage', lambda path: (path, ((1, path, 0),)))
        added, selected, _ = bootstrap._policy_mount_delta(f.old, f.candidate, 'router')
        assert added and len(selected) == 2
        # The enclosing normalized Compose comparison rejects the extra mount.
        remainder = [m for m in mounts if m not in selected]
        assert remainder != f.old['services']['router']['volumes']
    else:
        with pytest.raises((ValueError, OSError)):
            bootstrap._policy_mount_delta(f.old, f.candidate, 'router')


def test_policy_mount_delta_allows_exact_inverse(successor, monkeypatch, ordinary_policy_mountinfo):
    f = successor
    f.router_config.write_text(f.router_config.read_text() + '''
[router.memory_policy]
directory="/run/anvil-policy"
witness_directory="/run/anvil-witness"
reader_gid=1000
''')
    f.old['services']['router']['volumes'].extend([
        {'type':'bind', 'source':'/protected/policy', 'target':'/run/anvil-policy', 'read_only':True},
        {'type':'bind', 'source':'/protected/witness', 'target':'/run/anvil-witness', 'read_only':True}])
    monkeypatch.setattr(bootstrap, '_protected_policy_source', lambda source, gid: ((source, 0, source),))
    added, selected, _ = bootstrap._policy_mount_delta(f.old, f.candidate, 'router')
    assert added is False and len(selected) == 2


@pytest.mark.parametrize('damage', ['uid', 'gid', 'mode', 'symlink', 'unsafe-ancestor'])
def test_policy_source_checks_directory_and_ancestry(monkeypatch, damage):
    import stat
    def metadata(path):
        leaf = str(path) == '/protected/policy'
        info = SimpleNamespace(st_mode=stat.S_IFDIR | (0o750 if leaf else 0o755),
                               st_uid=0, st_gid=1000 if leaf else 0, st_dev=1, st_ino=2)
        if leaf and damage == 'uid': info.st_uid = 1
        if leaf and damage == 'gid': info.st_gid = 1
        if leaf and damage == 'mode': info.st_mode = stat.S_IFDIR | 0o755
        if leaf and damage == 'symlink': info.st_mode = stat.S_IFLNK | 0o777
        if str(path) == '/protected' and damage == 'unsafe-ancestor': info.st_mode = stat.S_IFDIR | 0o777
        return info
    monkeypatch.setattr(Path, 'lstat', metadata)
    with pytest.raises(ValueError):
        bootstrap._protected_policy_source('/protected/policy', 1000)


@pytest.mark.parametrize('alias', ['same', 'nested', 'other-bind'])
def test_policy_custody_rejects_physical_aliases(successor, monkeypatch, alias, ordinary_policy_mountinfo):
    f = successor
    f.config.write_text(f.config.read_text() + '''
[router.memory_policy]
directory="/run/anvil-policy"
witness_directory="/run/anvil-witness"
reader_gid=1000
''')
    f.candidate['services']['router']['volumes'].extend([
        {'type':'bind', 'source':'/protected/policy', 'target':'/run/anvil-policy', 'read_only':True},
        {'type':'bind', 'source':'/protected/witness', 'target':'/run/anvil-witness', 'read_only':True}])
    def ancestry(source, gid):
        if source.endswith('/policy') or alias == 'same':
            return ((source, 11, 10),)
        return ((source, 11, 12), ('/protected', 11, 10 if alias == 'nested' else 1))
    monkeypatch.setattr(bootstrap, '_protected_policy_source', ancestry)
    if alias == 'other-bind':
        monkeypatch.setattr(router_manage, '_storage_lineage', lambda path: (path, ((11, 10, 0),)))
    with pytest.raises(ValueError):
        bootstrap._policy_mount_delta(f.old, f.candidate, 'router')


@pytest.mark.parametrize('layout', ['sibling-aliases', 'nested-alias', 'embedded-mount',
                                   'old-resolved-alias', 'new-resolved-alias'])
def test_policy_delta_rejects_aliases_and_boundaries_in_either_compose(successor, monkeypatch, layout):
    f = successor
    f.config.write_text(f.config.read_text() + '''
[router.memory_policy]
directory="/run/anvil-policy"
witness_directory="/run/anvil-witness"
reader_gid=1000
''')
    f.candidate['services']['router']['volumes'].extend([
        {'type':'bind', 'source':'/protected/policy', 'target':'/run/anvil-policy', 'read_only':True},
        {'type':'bind', 'source':'/protected/witness', 'target':'/run/anvil-witness', 'read_only':True},
    ])
    mountinfo = {
        'sibling-aliases': b'13 12 8:1 /forest/one /protected/policy rw - ext4 /dev/example rw\n'
                           b'14 12 8:1 /forest/two /protected/witness rw - ext4 /dev/example rw\n',
        'nested-alias': b'13 12 8:1 /forest /protected/policy rw - ext4 /dev/example rw\n'
                        b'14 12 8:1 /forest/child /protected/witness rw - ext4 /dev/example rw\n',
        'embedded-mount': b'13 12 8:2 / /protected/policy/child rw - ext4 /dev/child rw\n',
        'old-resolved-alias': b'13 12 8:1 /forest/configs /config\\040alias rw - ext4 /dev/example rw\n',
        'new-resolved-alias': b'13 12 8:1 /forest/configs /config\\040alias rw - ext4 /dev/example rw\n',
    }[layout]
    special = {'old-resolved-alias': str(f.router_config), 'new-resolved-alias': str(f.config)}.get(layout)

    def lineage(source):
        resolved = '/config alias/router.toml' if source == special else source
        return resolved, ((2, source, 0),)

    calls = []
    monkeypatch.setattr(bootstrap, '_mountinfo', lambda: calls.append(1) or _ROOT_MOUNTINFO + mountinfo)
    monkeypatch.setattr(bootstrap, '_protected_policy_source', lambda source, gid: ((source, 1, source),))
    monkeypatch.setattr(router_manage, '_storage_lineage', lineage)
    with pytest.raises(ValueError):
        bootstrap._policy_mount_delta(f.old, f.candidate, 'router')
    assert calls == [1]


def test_policy_mountinfo_accepts_root_filesystems_and_decodes_kernel_escapes(monkeypatch):
    data = (b'13 12 8:2 / /data\\040with\\134slash\\011tab\\012line rw shared:1 - xfs /dev/data rw\n'
            b'14 12 0:4 net:[4026531833] /run/netns/fixture rw - nsfs nsfs rw\n')
    monkeypatch.setattr(bootstrap, '_mountinfo', lambda: _ROOT_MOUNTINFO + data)
    source = '/data with\\slash\ttab\nline/policy'
    proof = bootstrap._ordinary_bind_sources([source, '/protected/witness'])
    assert proof[0][0] == source
    assert [mount[0] for mount in proof[0][1]] == ['13', '12']
    assert [mount[0] for mount in proof[1][1]] == ['12']
    with pytest.raises(ValueError):
        bootstrap._ordinary_bind_sources(['/run/netns/fixture/child'])


@pytest.mark.parametrize('raw', [b'', b'bad\n', b'13 12 8:2 / /data\\05Z rw - xfs /dev/data rw\n',
                                 b'13 12 8:2 / / rw - xfs /dev/data rw\n'])
def test_policy_mountinfo_refuses_unknown_or_stacked_mounts(monkeypatch, raw):
    data = _ROOT_MOUNTINFO + raw if raw else raw
    monkeypatch.setattr(bootstrap, '_mountinfo', lambda: data)
    with pytest.raises(ValueError):
        bootstrap._ordinary_bind_sources(['/protected/policy'])


def test_policy_mountinfo_refuses_unavailable_or_oversized_table(monkeypatch):
    monkeypatch.setattr(bootstrap, 'sys', SimpleNamespace(platform='darwin'))
    with pytest.raises(ValueError):
        bootstrap._ordinary_bind_sources(['/protected/policy'])
    monkeypatch.setattr(bootstrap, '_MAX_MOUNTINFO_BYTES', len(_ROOT_MOUNTINFO) - 1)
    monkeypatch.setattr(bootstrap, '_mountinfo', lambda: _ROOT_MOUNTINFO)
    with pytest.raises(ValueError):
        bootstrap._ordinary_bind_sources(['/protected/policy'])


def workflow_delta_fixture(f, monkeypatch):
    policy = '''
[router.memory_policy]
directory="/run/anvil-policy"
witness_directory="/run/anvil-witness"
reader_gid=1000
'''
    f.router_config.write_text(f.router_config.read_text() + policy)
    f.config.write_text(f.config.read_text() + policy + 'workflow_directory="/run/anvil-workflows"\n')
    for rendered in (f.old, f.candidate):
        rendered['services']['router']['user'] = f'{os.geteuid()}:{os.getegid()}'
        rendered['services']['router']['volumes'].extend([
            {'type':'bind','source':'/protected/policy','target':'/run/anvil-policy','read_only':True},
            {'type':'bind','source':'/protected/witness','target':'/run/anvil-witness','read_only':True}])
    f.candidate['services']['router']['volumes'].append(
        {'type':'bind','source':'/protected/workflows','target':'/run/anvil-workflows','read_only':False,
         'bind':{'create_host_path':False}})
    identities = {'/protected/policy': 101, '/protected/witness': 102, '/protected/workflows': 103}
    monkeypatch.setattr(bootstrap, '_protected_policy_source',
                        lambda source, _gid: ((source, 42, identities[source]),))
    monkeypatch.setattr(bootstrap, '_protected_workflow_source',
                        lambda source, _uid, _gid: ((source, 42, identities[source]),))
    monkeypatch.setattr(router_manage, '_storage_lineage', lambda path: (path, ((44, hash(path), __import__('stat').S_IFDIR),)))
    return f


def test_workflow_mount_delta_add_remove_and_binding_only(successor, monkeypatch, ordinary_policy_mountinfo):
    f = workflow_delta_fixture(successor, monkeypatch)
    added, changed, custody = bootstrap._workflow_mount_delta(f.old, f.candidate, 'router')
    assert added and len(changed) == 1 and changed[0]['target'] == '/run/anvil-workflows'
    assert len(custody[0]) == 3
    removed, changed, _ = bootstrap._workflow_mount_delta(f.candidate, f.old, 'router')
    assert not removed and len(changed) == 1
    f.router_config.write_text(f.router_config.read_text() + 'workflow_directory="/run/anvil-workflows"\n')
    f.old['services']['router']['volumes'].append(deepcopy(f.candidate['services']['router']['volumes'][-1]))
    f.config.write_text(f.config.read_text() + ('bot_workflows=[{bot_subject="bot:one",source_bank="bot-bank",'
        'reviewer_subject="human:' + 'a'*64 + '",target_bank="human-bank"}]\n'))
    _, changed, custody = bootstrap._workflow_mount_delta(f.old, f.candidate, 'router')
    assert changed == [] and len(custody[0]) == 3


@pytest.mark.parametrize('damage', ['readonly_workflow', 'writable_policy', 'missing', 'autocreate', 'missing_bind', 'empty_bind', 'numeric_false',
                                   'source_overlap', 'target_overlap', 'changed_policy', 'changed_user',
                                   'replace_workflow', 'physical_alias'])
def test_workflow_mount_delta_rejects_unsafe_or_unrelated_changes(successor, monkeypatch, damage,
                                                               ordinary_policy_mountinfo):
    f = workflow_delta_fixture(successor, monkeypatch)
    mounts = f.candidate['services']['router']['volumes']
    if damage == 'readonly_workflow': mounts[-1]['read_only'] = True
    elif damage == 'writable_policy': mounts[-3]['read_only'] = False
    elif damage == 'missing': mounts.pop()
    elif damage == 'autocreate': mounts[-1]['bind'] = {'create_host_path': True}
    elif damage == 'missing_bind': mounts[-1].pop('bind')
    elif damage == 'empty_bind': mounts[-1]['bind'] = {}
    elif damage == 'numeric_false': mounts[-1]['bind'] = {'create_host_path': 0}
    elif damage == 'source_overlap': mounts.append({'type':'bind','source':'/protected','target':'/extra','read_only':True})
    elif damage == 'target_overlap': mounts.append({'type':'bind','source':'/extra','target':'/run','read_only':True})
    elif damage == 'changed_policy': f.config.write_text(f.config.read_text().replace('reader_gid=1000', 'reader_gid=1001'))
    elif damage == 'changed_user': f.candidate['services']['router']['user'] = f'{os.geteuid() + 1}:{os.getegid()}'
    elif damage == 'replace_workflow':
        f.router_config.write_text(f.router_config.read_text() + 'workflow_directory="/run/old-workflows"\n')
    else:
        monkeypatch.setattr(bootstrap, '_protected_workflow_source', lambda source, _uid, _gid: ((source, 42, 101),))
    with pytest.raises((ValueError, OSError)):
        bootstrap._workflow_mount_delta(f.old, f.candidate, 'router')


@pytest.mark.parametrize('damage', ['uid', 'gid', 'mode', 'symlink', 'unsafe_ancestor'])
def test_workflow_source_requires_service_ownership_and_safe_ancestry(monkeypatch, damage):
    import stat
    def metadata(path):
        leaf = str(path) == '/protected/workflows'
        info = SimpleNamespace(st_mode=stat.S_IFDIR | (0o700 if leaf else 0o755),
                               st_uid=1000 if leaf else 0, st_gid=1000 if leaf else 0, st_dev=1, st_ino=2)
        if leaf and damage == 'uid': info.st_uid = 0
        if leaf and damage == 'gid': info.st_gid = 1
        if leaf and damage == 'mode': info.st_mode = stat.S_IFDIR | 0o750
        if leaf and damage == 'symlink': info.st_mode = stat.S_IFLNK | 0o777
        if str(path) == '/protected' and damage == 'unsafe_ancestor': info.st_mode = stat.S_IFDIR | 0o777
        return info
    monkeypatch.setattr(Path, 'lstat', metadata)
    with pytest.raises(ValueError):
        bootstrap._protected_workflow_source('/protected/workflows', 1000, 1000)


@pytest.mark.parametrize('workflow_directory', [None, '/run/anvil-workflows/', '/run/./anvil-workflows'])
def test_workflow_delta_is_bound_by_successor_snapshot(successor, monkeypatch, ordinary_policy_mountinfo,
                                                      workflow_directory):
    f = workflow_delta_fixture(successor, monkeypatch)
    if workflow_directory is not None:
        f.config.write_text(f.config.read_text().replace('workflow_directory="/run/anvil-workflows"',
                                                          f'workflow_directory="{workflow_directory}"'))
    f.candidate['services']['router']['image'] = f.old['services']['router']['image']
    old_revision = hashlib.sha256(f.router_config.read_bytes()).hexdigest()
    successor_revision = hashlib.sha256(f.config.read_bytes()).hexdigest()
    current_scope = router_manage._owner_storage_scope(f.old, f.old['services']['router']['volumes'],
        f.old['services']['router']['volumes'][0], {}, None)
    f.scope.clear()
    f.scope.update(current_scope)
    f.protected(f.old_compose, f.old)
    f.protected(f.compose, f.candidate)
    f.receipt['preview']['compose_sha256'] = hashlib.sha256(f.old_compose.read_bytes()).hexdigest()
    auth = f.receipt['authorization']
    auth['expected_configuration_revision'] = old_revision
    auth['successor'].update(image_id=f.stopped['image_id'], configuration_revision=successor_revision,
                             compose_sha256=hashlib.sha256(f.compose.read_bytes()).hexdigest())
    native = f.receipt['preview']['native']
    native['record']['anchor']['configuration_revision'] = old_revision
    native['observation']['closure']['configuration_revision'] = old_revision
    native['observation']['anchor_sha256'] = maintenance.digest(native['record']['anchor'])
    f.receipt['preview']['successor'] = deepcopy(auth['successor'])
    auth['preview_sha256'] = maintenance.digest(f.receipt['preview'])
    f.protected(f.path, f.receipt)
    if workflow_directory is not None:
        original_storage_scope = router_manage._owner_storage_scope
        running, _ = prepare_running_successor(f, monkeypatch, phases=('live',))
        monkeypatch.setattr(router_manage, '_owner_storage_scope', original_storage_scope)
        run_successor = f.run

        def run(argv, **kwargs):
            if argv[:2] == ['docker', 'ps']:
                return SimpleNamespace(returncode=0, stdout=running['container_id'] + '\n')
            if argv[:2] == ['docker', 'inspect']:
                row = {'id':running['container_id'], 'status':'running', 'mounts':[
                    {'Type':'bind', 'Source':'/protected/workflows', 'Destination':'/run/anvil-workflows', 'RW':True}]}
                return SimpleNamespace(returncode=0, stdout=json.dumps(row) + '\n')
            return run_successor(argv, **kwargs)

        proof = bootstrap.require_running_successor(str(f.path), str(f.compose), 'router', 'anvil-router',
                                                    _run=run, require_live_anchor=True)
        assert proof['incarnation'] == running and proof['phase'] == 'live'
        return

    monkeypatch.setattr(bootstrap, '_workflow_writer_roster', lambda *_a, **_k: {'containers': ()})
    receipt, _, rendered, scope = bootstrap._snapshot(str(f.path), str(f.compose), 'router', 'anvil-router',
        f.stopped, _run=f.run, env_file=None, execution_env=None)
    assert rendered == f.candidate and receipt['authorization']['successor']['configuration_revision'] == successor_revision
    assert len(scope['policy_custody'][0]) == 3


def test_workflow_roster_rejects_active_alias_and_changed_inventory(monkeypatch, ordinary_policy_mountinfo):
    identity = 'a' * 64
    lines = {'/protected/workflows': ('/protected/workflows', ((1, 3, 16384), (1, 2, 16384))),
             '/elsewhere': ('/elsewhere', ((1, 4, 16384), (1, 2, 16384))),
             '/alias': ('/alias', ((1, 3, 16384), (1, 2, 16384)))}
    monkeypatch.setattr(router_manage, '_storage_lineage', lambda path: lines[path])
    row = {'id': identity, 'status': 'running', 'mounts': [
        {'Type': 'bind', 'Source': '/elsewhere', 'Destination': '/external', 'RW': True}]}
    def run(argv, **_kwargs):
        if argv[:2] == ['docker', 'ps']:
            return SimpleNamespace(returncode=0, stdout=identity + '\n')
        return SimpleNamespace(returncode=0, stdout=json.dumps(row) + '\n')
    proof = bootstrap._workflow_writer_roster('/protected/workflows', _run=run, execution_env=None)
    assert proof['writer'] is None
    row['mounts'][0]['Source'] = '/alias'
    with pytest.raises(ValueError):
        bootstrap._workflow_writer_roster('/protected/workflows', _run=run, execution_env=None)
    row['mounts'][0]['Source'] = '/elsewhere'
    count = [0]
    def changed(argv, **kwargs):
        result = run(argv, **kwargs)
        if argv[:2] == ['docker', 'inspect']:
            count[0] += 1
            if count[0] == 2:
                result.stdout = json.dumps({**row, 'status': 'paused'}) + '\n'
        return result
    with pytest.raises(ValueError):
        bootstrap._workflow_writer_roster('/protected/workflows', _run=changed, execution_env=None)


def test_workflow_roster_allows_only_exact_running_successor(monkeypatch, ordinary_policy_mountinfo):
    identity = 'a' * 64
    monkeypatch.setattr(router_manage, '_storage_lineage', lambda path: (path, ((1, hash(path), 16384),)))
    row = {'id': identity, 'status': 'running', 'mounts': [
        {'Type': 'bind', 'Source': '/protected/workflows', 'Destination': '/run/workflows', 'RW': True}]}
    def run(argv, **_kwargs):
        return SimpleNamespace(returncode=0, stdout=(identity + '\n' if argv[:2] == ['docker', 'ps'] else json.dumps(row) + '\n'))
    bootstrap._workflow_writer_roster('/protected/workflows', _run=run, execution_env=None,
                                      allowed_id=identity, allowed_target='/run/workflows')
    with pytest.raises(ValueError):
        bootstrap._workflow_writer_roster('/protected/workflows', _run=run, execution_env=None)
    row['mounts'][0]['RW'] = False
    with pytest.raises(ValueError):
        bootstrap._workflow_writer_roster('/protected/workflows', _run=run, execution_env=None,
                                          allowed_id=identity, allowed_target='/run/workflows')


def test_workflow_roster_proof_ignores_exited_native_helper_churn(monkeypatch, ordinary_policy_mountinfo):
    helper = 'b' * 64
    ids = []
    row = {'id': helper, 'status': 'exited', 'mounts': []}
    monkeypatch.setattr(router_manage, '_storage_lineage', lambda path: (path, ((1, hash(path), 16384),)))

    def run(argv, **kwargs):
        assert kwargs['encoding'] == 'utf-8'
        if argv[:2] == ['docker', 'ps']:
            return SimpleNamespace(returncode=0, stdout=''.join(identity + '\n' for identity in ids))
        return SimpleNamespace(returncode=0, stdout=json.dumps(row) + '\n')

    before = bootstrap._workflow_writer_roster('/protected/workflows', _run=run, execution_env=None)
    ids.append(helper)  # _native_container leaves an exited helper until cleanup.
    after = bootstrap._workflow_writer_roster('/protected/workflows', _run=run, execution_env=None)
    assert after == before
    row.update(status='running', mounts=[{'Type':'bind', 'Source':'/unrelated',
                                          'Destination':'/data', 'RW':True}])
    assert bootstrap._workflow_writer_roster('/protected/workflows', _run=run, execution_env=None) == before
    ids.clear()
    assert bootstrap._workflow_writer_roster('/protected/workflows', _run=run, execution_env=None) == before


def test_workflow_rebase_cannot_mix_a_new_image(successor, monkeypatch, ordinary_policy_mountinfo):
    f = workflow_delta_fixture(successor, monkeypatch)
    old_revision = hashlib.sha256(f.router_config.read_bytes()).hexdigest()
    successor_revision = hashlib.sha256(f.config.read_bytes()).hexdigest()
    current_scope = router_manage._owner_storage_scope(f.old, f.old['services']['router']['volumes'],
        f.old['services']['router']['volumes'][0], {}, None)
    f.scope.clear()
    f.scope.update(current_scope)
    f.protected(f.old_compose, f.old)
    f.protected(f.compose, f.candidate)
    f.receipt['preview']['compose_sha256'] = hashlib.sha256(f.old_compose.read_bytes()).hexdigest()
    auth = f.receipt['authorization']
    auth['expected_configuration_revision'] = old_revision
    auth['successor'].update(configuration_revision=successor_revision,
                             compose_sha256=hashlib.sha256(f.compose.read_bytes()).hexdigest())
    native = f.receipt['preview']['native']
    native['record']['anchor']['configuration_revision'] = old_revision
    native['observation']['closure']['configuration_revision'] = old_revision
    native['observation']['anchor_sha256'] = maintenance.digest(native['record']['anchor'])
    f.receipt['preview']['successor'] = deepcopy(auth['successor'])
    auth['preview_sha256'] = maintenance.digest(f.receipt['preview'])
    f.protected(f.path, f.receipt)
    with pytest.raises(ValueError):
        bootstrap._snapshot(str(f.path), str(f.compose), 'router', 'anvil-router', f.stopped,
                            _run=f.run, env_file=None, execution_env=None)

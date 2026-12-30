"""Registration follows exact lifecycle ownership, never a reusable port alone."""
import json

import pytest

from anvil_serving import recipe_monitoring as m, serve_recipes


@pytest.fixture(autouse=True)
def local_docker(monkeypatch):
    monkeypatch.setattr(serve_recipes.recipe_memory, '_docker_endpoint',
                        lambda run: 'unix:///var/run/docker.sock')


def monitoring_slot(tmp_path, monkeypatch, engine='ignis'):
    monkeypatch.setattr(serve_recipes.recipe_memory, '_docker_endpoint', lambda run: 'unix:///var/run/docker.sock')
    monkeypatch.setenv('ANVIL_SERVING_HOME', str(tmp_path))
    (tmp_path / 'recipe-monitoring.json').write_text(json.dumps({
        'schema': m.SCHEMA, 'ports': [30000], 'engine_contracts': {engine: engine}}))
    recipe = {'model': 'example/model', 'serve': {'engine': engine, 'port': 30000}}
    row = {'container': 'candidate', 'container_id': 'a' * 64, 'model': recipe['model'],
           'image_digest': 'sha256:' + 'b' * 64, 'recipe_digest': serve_recipes.recipe_digest(recipe),
           'registry_digest': 'c' * 64, 'served_identity': 'served', 'bound_port': 30000,
           'bound_ports': [30000], 'gpu_selection': ['GPU-example'], 'running': True,
           'started_at': '2026-10-24T00:00:00Z',
           'bound_endpoints': [{'host_ip': '127.0.0.1', 'host_port': 30000, 'container_port': 30000}]}
    monkeypatch.setattr(serve_recipes, 'discover_recipe_containers', lambda **kw: {'containers': [row]})
    m.withdraw(port=30000, container='candidate', pending=True)
    return recipe, row


@pytest.mark.parametrize('field,value', [
    ('container_id', 'd' * 64), ('image_digest', 'sha256:' + 'd' * 64),
    ('recipe_digest', 'd' * 64), ('registry_digest', 'd' * 64),
    ('served_identity', 'another-model'), ('started_at', '2026-10-24T00:01:00Z'),
    ('gpu_selection', ['GPU-other']),
    ('bound_endpoints', [{'host_ip': '127.0.0.2', 'host_port': 30000, 'container_port': 30000}]),
])
def test_identity_changes_during_probe_withhold_publication(tmp_path, monkeypatch, field, value):
    recipe, row = monitoring_slot(tmp_path, monkeypatch)
    def fetch(path):
        if path == '/v1/models':
            row[field] = value
        return b'{"data":[{"id":"served"}]}'
    with pytest.raises(ValueError):
        m.publish(recipe, 'candidate', registry_digest='c' * 64, _fetch=fetch)
    assert m.read_json(m.receipt_path())['state'] == 'pending'


def test_monitor_sync_preview_and_confirmation(tmp_path, monkeypatch, capsys):
    from anvil_serving import cli
    recipe, row = monitoring_slot(tmp_path, monkeypatch)
    registry = tmp_path / 'recipes.toml'
    registry.write_text(serve_recipes.format_recipe(recipe))
    row['registry_digest'] = serve_recipes.registry_digest(registry)
    before = m.read_json(m.receipt_path())
    real_publish = m.publish
    monkeypatch.setattr(m, 'publish', lambda *a, **kw: real_publish(*a, **kw,
        _fetch=lambda path: b'{"data":[{"id":"served"}]}'))
    args = ['models', 'recipes', 'monitor-sync', recipe['model'], '--container', 'candidate',
            '--registry', str(registry)]
    assert cli.main(args + ['--dry-run']) == 0
    assert m.read_json(m.receipt_path()) == before
    assert cli.main(args + ['--confirm']) == 0
    assert m.read_json(m.receipt_path())['state'] == 'active'
    assert m.read_json(m.receipt_path())['generation'] != before['generation']


def test_remote_docker_cannot_attest_local_binding(tmp_path, monkeypatch):
    recipe, row = monitoring_slot(tmp_path, monkeypatch)
    monkeypatch.setattr(serve_recipes.recipe_memory, '_docker_endpoint', lambda run: 'ssh://example.test')
    with pytest.raises(ValueError, match='local Linux Docker'):
        m.publish(recipe, 'candidate', registry_digest='c' * 64,
                  _fetch=lambda path: pytest.fail('remote ownership must not be probed'))


@pytest.mark.parametrize('valid_contract', [True, False])
def test_tensorfold_registration_checks_shared_ABI_without_requiring_complete_streams(tmp_path, monkeypatch, valid_contract):
    from tests.test_tensorfold_telemetry import metrics
    recipe, row = monitoring_slot(tmp_path, monkeypatch, engine='tensorfold')
    calls = []
    def fetch(path):
        calls.append(path)
        if path == '/v1/models':
            return b'{"data":[{"id":"served"}]}'
        if path == '/metrics':
            return (metrics(active=1, complete=0) + 'tensorfold:requests_waiting 0\n').encode() if valid_contract else b'tensorfold:requests_running 1\n'
        assert path == '/health'
        return b'ok'
    if valid_contract:
        result = m.publish(recipe, 'candidate', registry_digest='c' * 64, _fetch=fetch)
        assert result['metrics_contract'] == 'tensorfold' and result['model'] == 'served'
    else:
        with pytest.raises(ValueError, match='TensorFold v1'):
            m.publish(recipe, 'candidate', registry_digest='c' * 64, _fetch=fetch)
        assert m.read_json(m.receipt_path())['state'] == 'pending'
    assert calls == ['/health', '/v1/models', '/metrics']


@pytest.mark.parametrize('kind', ['malformed', 'wrong-schema', 'symlink'])
def test_disabled_monitoring_refuses_unsafe_retained_receipt(tmp_path, monkeypatch, kind):
    recipe, row = monitoring_slot(tmp_path, monkeypatch)
    (tmp_path / 'recipe-monitoring.json').unlink()
    if kind == 'malformed':
        m.receipt_path().write_text('[]')
    elif kind == 'wrong-schema':
        m.receipt_path().write_text(json.dumps({'schema': 'other', 'container': 'candidate'}))
    else:
        source = tmp_path / 'other.json'
        source.write_bytes(m.receipt_path().read_bytes())
        m.receipt_path().unlink()
        m.receipt_path().symlink_to(source)
    with pytest.raises((ValueError, OSError)):
        m.withdraw(port=30000, container='candidate')


def _make_row(recipe, *, container, port, served_identity='served', container_id=None, registry_digest='c' * 64):
    return {
        'container': container,
        'container_id': container_id or ('a' * 64),
        'model': recipe['model'],
        'image_digest': 'sha256:' + 'b' * 64,
        'recipe_digest': serve_recipes.recipe_digest(recipe),
        'registry_digest': registry_digest,
        'served_identity': served_identity,
        'bound_port': port,
        'bound_ports': [port],
        'gpu_selection': ['GPU-example'],
        'running': True,
        'started_at': '2026-10-24T00:00:00Z',
        'bound_endpoints': [{'host_ip': '127.0.0.1', 'host_port': port, 'container_port': port}],
    }


def _multi_slot_env(tmp_path, monkeypatch, *, ports=(30000, 30001), engine_contracts=None):
    monkeypatch.setenv('ANVIL_SERVING_HOME', str(tmp_path))
    config = {'schema': m.SCHEMA, 'ports': list(ports)}
    if engine_contracts is not None:
        config['engine_contracts'] = engine_contracts
    (tmp_path / 'recipe-monitoring.json').write_text(json.dumps(config))
    rows = []
    monkeypatch.setattr(serve_recipes, 'discover_recipe_containers', lambda **kw: {'containers': list(rows)})
    return rows


@pytest.mark.parametrize('engine,expected', [
    ('vllm-20261201', 'vllm'),
    ('SGLang-v0.4.3-custom', 'sglang'),
    ('flare-47581cca', 'flare'),
    ('HyperFlare-v0.8.0', 'flare'),
    ('llama.cpp-b5000', 'llamacpp'),
    ('llama-cpp-nightly', 'llamacpp'),
    ('ignis-beta', 'ignis'),
])
def test_engine_family_prefix_resolves_without_exact_config_key(tmp_path, monkeypatch, engine, expected):
    rows = _multi_slot_env(tmp_path, monkeypatch, ports=(30000,))
    recipe = {'model': 'example/model', 'serve': {'engine': engine, 'port': 30000}}
    rows.append(_make_row(recipe, container='cand-a', port=30000))
    m.withdraw(port=30000, container='cand-a', pending=True)
    result = m.publish(recipe, 'cand-a', registry_digest='c' * 64,
                       _fetch=lambda path: b'{"data":[{"id":"served"}]}')
    assert result['engine'] == engine
    assert result['metrics_contract'] == expected
    assert result['slot'] == '30000'
    assert m.read_json(m.receipt_path())['metrics_contract'] == expected
    assert m.read_serves()['slots']['30000']['metrics_contract'] == expected


def test_engine_family_metadata_and_explicit_override_precedence():
    assert m.resolve_metrics_contract('custom-build-1', {'engine_contracts': {}}, engine_family='flare') == 'flare'
    assert m.resolve_metrics_contract('custom-build-1', {}, engine_family='llama.cpp-v1') == 'llamacpp'
    assert m.resolve_metrics_contract('vllm-special', {'engine_contracts': {'vllm-special': 'ignis'}}) == 'ignis'
    assert m.resolve_metrics_contract('vllm-20261201', {'engine_contracts': {'vllm': 'sglang'}}) == 'sglang'
    assert m.resolve_metrics_contract('vllm-20261201', None) == 'vllm'


@pytest.mark.parametrize('engine,engine_family', [
    ('mystery-engine', None),
    ('none', None),
    ('', None),
    ('custom-build', 'unknown-family'),
    ('custom-build', 'none'),
    ('custom-build', ''),
    ('custom-build', 123),
    ('vllm-20261201', 'sglang'),
])
def test_unknown_or_conflicting_engine_family_fails_closed(tmp_path, monkeypatch, engine, engine_family):
    rows = _multi_slot_env(tmp_path, monkeypatch, ports=(30000,))
    serve = {'engine': engine, 'port': 30000}
    if engine_family is not None:
        serve['engine_family'] = engine_family
    recipe = {'model': 'example/model', 'serve': serve}
    rows.append(_make_row(recipe, container='cand-a', port=30000))
    m.withdraw(port=30000, container='cand-a', pending=True)
    with pytest.raises(ValueError):
        m.publish(recipe, 'cand-a', registry_digest='c' * 64,
                  _fetch=lambda path: pytest.fail('invalid engine family must not be probed'))
    assert m.read_json(m.receipt_path())['state'] == 'pending'


def test_configuration_accepts_llamacpp_and_rejects_invalid_contract(tmp_path, monkeypatch):
    monkeypatch.setenv('ANVIL_SERVING_HOME', str(tmp_path))
    cfg_path = tmp_path / 'recipe-monitoring.json'
    cfg_path.write_text(json.dumps({
        'schema': m.SCHEMA, 'ports': [30000], 'engine_contracts': {'custom': 'llamacpp'},
    }))
    assert m.configuration()['engine_contracts'] == {'custom': 'llamacpp'}
    cfg_path.write_text(json.dumps({
        'schema': m.SCHEMA, 'ports': [30000], 'engine_contracts': {'custom': 'unknown'},
    }))
    with pytest.raises(ValueError, match='invalid recipe-monitoring.json'):
        m.configuration()


def test_multi_slot_lifecycle_preserves_other_slots_and_legacy_receipt(tmp_path, monkeypatch):
    rows = _multi_slot_env(tmp_path, monkeypatch, ports=(30000, 30001), engine_contracts={})
    recipe_a = {'model': 'example/primary', 'serve': {'engine': 'vllm-20261201', 'port': 30000}}
    recipe_b = {'model': 'example/secondary', 'serve': {'engine': 'flare-20261201', 'port': 30001}}
    rows.append(_make_row(recipe_a, container='primary', port=30000, served_identity='primary-id', container_id='1' * 64))
    rows.append(_make_row(recipe_b, container='secondary', port=30001, served_identity='secondary-id', container_id='2' * 64))

    m.withdraw(port=30000, container='primary', pending=True)
    pub_a = m.publish(recipe_a, 'primary', registry_digest='c' * 64,
                      _fetch=lambda path: b'{"data":[{"id":"primary-id"}]}')
    assert m.read_json(m.receipt_path()) == pub_a

    # Registering secondary slot preserves primary slot untouched and keeps active-recipe.json on primary.
    m.withdraw(port=30001, container='secondary', pending=True)
    assert m.read_serves()['slots']['30000'] == pub_a
    assert m.read_serves()['slots']['30001']['state'] == 'pending'
    assert m.read_json(m.receipt_path()) == pub_a

    pub_b = m.publish(recipe_b, 'secondary', registry_digest='c' * 64,
                      _fetch=lambda path: b'{"data":[{"id":"secondary-id"}]}')
    serves = m.read_serves()
    assert serves['schema'] == m.MULTI_SLOT_SCHEMA
    assert serves['slots']['30000'] == pub_a
    assert serves['slots']['30001'] == pub_b
    assert m.read_json(m.receipt_path()) == pub_a

    # Withdrawing primary preserves secondary and promotes active-recipe.json to secondary.
    m.withdraw(container='primary')
    serves = m.read_serves()
    assert serves['slots']['30000']['state'] == 'withdrawn'
    assert serves['slots']['30001'] == pub_b
    assert m.read_json(m.receipt_path()) == pub_b

    # Withdrawing secondary leaves no active slot, so active-recipe.json becomes withdrawn.
    m.withdraw(port=30001, container='secondary')
    assert m.read_serves()['slots']['30001']['state'] == 'withdrawn'
    assert m.read_json(m.receipt_path())['state'] == 'withdrawn'


def test_multi_slot_concurrent_update_of_other_slot_does_not_block_publish(tmp_path, monkeypatch):
    rows = _multi_slot_env(tmp_path, monkeypatch, ports=(30000, 30001))
    recipe_a = {'model': 'example/primary', 'serve': {'engine': 'vllm-20261201', 'port': 30000}}
    recipe_b = {'model': 'example/secondary', 'serve': {'engine': 'sglang-20261201', 'port': 30001}}
    rows.append(_make_row(recipe_a, container='primary', port=30000, served_identity='primary-id', container_id='1' * 64))
    rows.append(_make_row(recipe_b, container='secondary', port=30001, served_identity='secondary-id', container_id='2' * 64))

    m.withdraw(port=30000, container='primary', pending=True)
    m.withdraw(port=30001, container='secondary', pending=True)

    def fetch_b(path):
        if path == '/v1/models':
            # Simulate slot 30000 completing while slot 30001 is still probing.
            m.publish(recipe_a, 'primary', registry_digest='c' * 64,
                      _fetch=lambda p: b'{"data":[{"id":"primary-id"}]}')
            return b'{"data":[{"id":"secondary-id"}]}'
        return b'ok'

    pub_b = m.publish(recipe_b, 'secondary', registry_digest='c' * 64, _fetch=fetch_b)
    serves = m.read_serves()
    assert serves['slots']['30000']['state'] == 'active'
    assert serves['slots']['30001'] == pub_b
    assert m.read_json(m.receipt_path()) == serves['slots']['30000']


def test_explicit_slot_ids_and_container_relocation(tmp_path, monkeypatch):
    rows = _multi_slot_env(tmp_path, monkeypatch, ports=(30000, 30001))
    recipe_a = {'model': 'example/model', 'serve': {'engine': 'vllm-20261201', 'port': 30000}}
    recipe_b = {'model': 'example/model', 'serve': {'engine': 'vllm-20261201', 'port': 30001}}
    rows.append(_make_row(recipe_a, container='movable', port=30000, served_identity='m-id'))
    m.withdraw(port=30000, container='movable', slot='primary', pending=True)
    m.publish(recipe_a, 'movable', registry_digest='c' * 64, slot='primary',
              _fetch=lambda path: b'{"data":[{"id":"m-id"}]}')
    assert 'primary' in m.read_serves()['slots']

    rows[0] = _make_row(recipe_b, container='movable', port=30001, served_identity='m-id')
    m.withdraw(port=30001, container='movable', slot='secondary', pending=True)
    serves = m.read_serves()
    assert serves['slots']['primary']['state'] == 'withdrawn'
    assert serves['slots']['secondary']['state'] == 'pending'

    with pytest.raises(ValueError, match='slot identifier'):
        m.withdraw(port=30000, container='bad', slot='../escape')


def test_legacy_active_recipe_migrated_when_second_slot_registers(tmp_path, monkeypatch):
    rows = _multi_slot_env(tmp_path, monkeypatch, ports=(30000, 30001))
    legacy_path = m.receipt_path()
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy = {
        'schema': m.SCHEMA, 'state': 'active', 'generation': 'f' * 64,
        'container': 'legacy-cand', 'bound_port': 30000, 'engine': 'vllm-legacy',
        'metrics_contract': 'vllm', 'model': 'legacy-model', 'updated': 1.0,
    }
    legacy_path.write_text(json.dumps(legacy))
    assert not m.serves_receipt_path().exists()

    recipe_b = {'model': 'example/b', 'serve': {'engine': 'flare-20261201', 'port': 30001}}
    rows.append(_make_row(recipe_b, container='cand-b', port=30001, served_identity='b-id'))
    m.withdraw(port=30001, container='cand-b', pending=True)
    serves = m.read_serves()
    assert serves['slots']['30000']['container'] == 'legacy-cand'
    assert serves['slots']['30000']['state'] == 'active'
    assert serves['slots']['30001']['state'] == 'pending'
    assert m.read_json(legacy_path)['container'] == 'legacy-cand'


def test_disabled_monitoring_multi_slot_withdraw_preserves_other_active_slot(tmp_path, monkeypatch):
    rows = _multi_slot_env(tmp_path, monkeypatch, ports=(30000, 30001))
    recipe_a = {'model': 'example/a', 'serve': {'engine': 'vllm-20261201', 'port': 30000}}
    recipe_b = {'model': 'example/b', 'serve': {'engine': 'flare-20261201', 'port': 30001}}
    rows.append(_make_row(recipe_a, container='cand-a', port=30000, served_identity='a-id', container_id='1' * 64))
    rows.append(_make_row(recipe_b, container='cand-b', port=30001, served_identity='b-id', container_id='2' * 64))
    m.withdraw(port=30000, container='cand-a', pending=True)
    pub_a = m.publish(recipe_a, 'cand-a', registry_digest='c' * 64, _fetch=lambda p: b'{"data":[{"id":"a-id"}]}')
    m.withdraw(port=30001, container='cand-b', pending=True)
    pub_b = m.publish(recipe_b, 'cand-b', registry_digest='c' * 64, _fetch=lambda p: b'{"data":[{"id":"b-id"}]}')

    (tmp_path / 'recipe-monitoring.json').unlink()
    assert m.withdraw(port=39999, container='unregistered') is None
    assert m.read_serves()['slots']['30000'] == pub_a
    assert m.read_serves()['slots']['30001'] == pub_b

    m.withdraw(port=30000, container='cand-a')
    assert m.read_serves()['slots']['30000']['state'] == 'withdrawn'
    assert m.read_serves()['slots']['30001'] == pub_b
    assert m.read_json(m.receipt_path()) == pub_b


@pytest.mark.parametrize('kind', [
    'malformed', 'wrong-schema', 'oversized', 'symlink',
    'slot-mismatch', 'bad-state', 'bad-port', 'too-many-slots',
])
def test_unsafe_serves_receipt_fails_closed(tmp_path, monkeypatch, kind):
    _multi_slot_env(tmp_path, monkeypatch, ports=(30000,))
    serves_path = m.serves_receipt_path()
    serves_path.parent.mkdir(parents=True, exist_ok=True)
    if kind == 'malformed':
        serves_path.write_text('[]')
    elif kind == 'wrong-schema':
        serves_path.write_text(json.dumps({'schema': 'other', 'slots': {}}))
    elif kind == 'oversized':
        serves_path.write_bytes(b'{' + b' ' * (m.MAX_BYTES + 10) + b'}')
    elif kind == 'symlink':
        source = tmp_path / 'other-serves.json'
        source.write_text(json.dumps({'schema': m.MULTI_SLOT_SCHEMA, 'slots': {}}))
        serves_path.symlink_to(source)
    elif kind == 'slot-mismatch':
        serves_path.write_text(json.dumps({
            'schema': m.MULTI_SLOT_SCHEMA,
            'slots': {'30000': {'schema': m.SCHEMA, 'slot': '30001', 'state': 'pending'}},
        }))
    elif kind == 'bad-state':
        serves_path.write_text(json.dumps({
            'schema': m.MULTI_SLOT_SCHEMA,
            'slots': {'30000': {'schema': m.SCHEMA, 'slot': '30000', 'state': 'bogus'}},
        }))
    elif kind == 'bad-port':
        serves_path.write_text(json.dumps({
            'schema': m.MULTI_SLOT_SCHEMA,
            'slots': {'30000': {'schema': m.SCHEMA, 'slot': '30000', 'state': 'pending', 'bound_port': True}},
        }))
    elif kind == 'too-many-slots':
        slots = {str(30000 + i): {'schema': m.SCHEMA, 'slot': str(30000 + i), 'state': 'withdrawn'}
                 for i in range(m.MAX_SLOTS + 1)}
        serves_path.write_text(json.dumps({'schema': m.MULTI_SLOT_SCHEMA, 'slots': slots}))

    with pytest.raises((ValueError, OSError)):
        m.withdraw(port=30000, container='cand-a', pending=True)
    assert not m.receipt_path().exists()


def test_symlinked_monitoring_dir_and_slot_overflow_fail_closed(tmp_path, monkeypatch):
    _multi_slot_env(tmp_path, monkeypatch, ports=tuple(range(30000, 30016)))
    real_dir = tmp_path / 'real-mon'
    real_dir.mkdir()
    m.receipt_path().parent.symlink_to(real_dir)
    with pytest.raises((ValueError, OSError)):
        m.withdraw(port=30000, container='cand-a', pending=True)
    m.receipt_path().parent.unlink()

    slots = {
        str(30000 + i): {'schema': m.SCHEMA, 'slot': str(30000 + i), 'state': 'withdrawn',
                         'container': f'c-{i}', 'bound_port': 30000 + i, 'generation': f'{i:064x}'}
        for i in range(m.MAX_SLOTS)
    }
    m.receipt_path().parent.mkdir(parents=True, exist_ok=True)
    m.serves_receipt_path().write_text(json.dumps({'schema': m.MULTI_SLOT_SCHEMA, 'updated': 1.0, 'slots': slots}))
    with pytest.raises(ValueError, match='slot bound'):
        m.withdraw(port=30015, container='cand-extra', slot='extra', pending=True)


def test_oversized_write_and_symlink_legacy_receipt_fail_closed(tmp_path, monkeypatch):
    rows = _multi_slot_env(tmp_path, monkeypatch, ports=(30000, 30001))
    serves_path = m.serves_receipt_path()
    serves_path.parent.mkdir(parents=True, exist_ok=True)
    serves_path.write_text(json.dumps({'schema': m.MULTI_SLOT_SCHEMA, 'updated': 1.0, 'slots': {}}))
    source = tmp_path / 'other.json'
    source.write_text(json.dumps({'schema': m.SCHEMA, 'state': 'withdrawn'}))
    m.receipt_path().symlink_to(source)
    with pytest.raises((ValueError, OSError)):
        m.withdraw(port=30000, container='cand-a', pending=True)

    m.receipt_path().unlink()
    huge_identity = 'x' * m.MAX_BYTES
    recipe = {'model': 'example/huge', 'serve': {'engine': 'vllm-20261201', 'port': 30000}}
    rows.append(_make_row(recipe, container='cand-a', port=30000, served_identity=huge_identity))
    m.withdraw(port=30000, container='cand-a', pending=True)
    with pytest.raises(ValueError, match='byte bound'):
        m.publish(recipe, 'cand-a', registry_digest='c' * 64,
                  _fetch=lambda path: json.dumps({'data': [{'id': huge_identity}]}).encode())
    assert m.read_json(m.receipt_path())['state'] == 'pending'


def test_boolean_port_rejected_fail_closed(tmp_path, monkeypatch):
    _multi_slot_env(tmp_path, monkeypatch, ports=(1,))
    with pytest.raises(ValueError, match='invalid monitoring port'):
        m.withdraw(port=True, container='cand-a', pending=True)
    recipe = {'model': 'example/a', 'serve': {'engine': 'vllm-20261201', 'port': True}}
    assert m.publish(recipe, 'cand-a', registry_digest='c' * 64) is None


def test_publish_rejects_pending_slot_bound_port_mismatch(tmp_path, monkeypatch):
    rows = _multi_slot_env(tmp_path, monkeypatch, ports=(30000, 30001))
    recipe_other = {'model': 'example/other', 'serve': {'engine': 'vllm-20261201', 'port': 30001}}
    recipe_b = {'model': 'example/b', 'serve': {'engine': 'flare-20261201', 'port': 30001}}
    rows.append(_make_row(recipe_other, container='cand-other', port=30001, served_identity='other-id'))

    m.withdraw(port=30001, container='cand-other', slot='secondary', pending=True)
    pub_other = m.publish(recipe_other, 'cand-other', registry_digest='c' * 64, slot='secondary',
                          _fetch=lambda path: b'{"data":[{"id":"other-id"}]}')
    # Pending slot 'primary' belongs to port 30000 for 'cand-b' (state=='pending', container=='cand-b').
    m.withdraw(port=30000, container='cand-b', slot='primary', pending=True)
    assert m.read_serves()['slots']['primary']['state'] == 'pending'
    rows[0] = _make_row(recipe_b, container='cand-b', port=30001, served_identity='b-id')

    with pytest.raises(ValueError, match='withdrawn or superseded'):
        m.publish(recipe_b, 'cand-b', registry_digest='c' * 64, slot='primary',
                  _fetch=lambda path: pytest.fail('mismatched slot bound_port must not be probed'))
    serves = m.read_serves()
    assert serves['slots']['secondary'] == pub_other
    assert serves['slots']['primary']['state'] == 'pending'
    assert serves['slots']['primary']['bound_port'] == 30000


def test_write_encoded_uses_dir_fd_and_cleans_temp_on_failure(tmp_path, monkeypatch):
    mon_dir = tmp_path / 'monitoring'
    mon_dir.mkdir()
    target = mon_dir / 'active-serves.json'
    real_replace = m.os.replace
    calls = []

    def tracking_replace(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        calls.append((src, dst, src_dir_fd, dst_dir_fd))
        if src_dir_fd is None or dst_dir_fd is None:
            raise AssertionError('os.replace must use dir_fd')
        raise OSError('simulated replace failure')

    monkeypatch.setattr(m.os, 'replace', tracking_replace)
    dir_fd = m.os.open(mon_dir, m.os.O_RDONLY | m.os.O_DIRECTORY | m.os.O_NOFOLLOW)
    try:
        with pytest.raises(OSError, match='simulated replace failure'):
            m._write_encoded(dir_fd, target.name, b'{"ok": true}\n')
    finally:
        m.os.close(dir_fd)
    monkeypatch.setattr(m.os, 'replace', real_replace)
    assert len(calls) == 1
    assert calls[0][1] == target.name
    assert list(mon_dir.iterdir()) == []


def test_configuration_docs_match_metrics_adapters_and_multi_slot_monitoring():
    from pathlib import Path
    from anvil_serving.observability import engine_adapters

    repo_root = Path(__file__).resolve().parents[1]
    config_doc = (repo_root / 'docs' / 'CONFIGURATION.md').read_text(encoding='utf-8')

    # Front-door metrics and scrape token file config.
    for token in (
        'metrics_scrape_token_file',
        'anvil_router_requests_total',
        'anvil_router_redirects_total',
        'anvil_router_admission_rejections_total',
        'anvil_router_prompt_tokens_total',
        'anvil_router_completion_tokens_total',
        'anvil_router_ttft_seconds',
        'anvil_router_e2e_seconds',
        '127.0.0.1:8000/metrics',
        'O_NOFOLLOW',
        'ALLOWED_SCOPES',
    ):
        assert token in config_doc, f'missing {token} in docs/CONFIGURATION.md'

    # Unified engine telemetry adapters.
    for family in engine_adapters.ENGINE_FAMILIES:
        assert family in config_doc, f'missing engine family {family}'
    for metric in engine_adapters.CANONICAL_METRICS:
        assert metric in config_doc, f'missing canonical metric {metric}'
    assert engine_adapters.CAPABILITY_METRIC_NAME in config_doc

    # Multi-slot recipe monitoring.
    for token in (
        m.MULTI_SLOT_SCHEMA,
        'active-serves.json',
        'active-recipe.json',
        f'MAX_SLOTS = {m.MAX_SLOTS}',
        f'MAX_BYTES = {m.MAX_BYTES}',
        'resolve_metrics_contract',
    ):
        assert token in config_doc, f'missing {token} in docs/CONFIGURATION.md'
    for contract in m.SUPPORTED_CONTRACTS:
        assert contract in config_doc, f'missing contract {contract}'

"""Offline rehearsal uses only synthetic fixtures and independent expectations."""
from copy import deepcopy
import json

import pytest

from anvil_serving.memory import owner, rehearsal
from anvil_serving.memory.store import StoreError

pytest_plugins = ('tests.memory.test_owner',)


def fixture():
    return {'schema':'anvil-extraction-rehearsal/v1', 'id':'fixture', 'revision':'r1', 'data_kind':'synthetic',
            'before':[{'contains':'red', 'fact':'red-fact', 'observation':'red-observation'}],
            'after':[{'contains':'red', 'fact':'red-fact', 'observation':'red-observation'},
                     {'contains':'blue', 'fact':'blue-fact', 'observation':'blue-observation'}],
            'samples':[{'id':'sample1', 'text':'red blue', 'expected_facts':['red-fact','blue-fact'],
                        'expected_observations':['red-observation','blue-observation'],
                        'questions':[{'id':'q1', 'fact':'blue-fact', 'expected':True},
                                     {'id':'q2', 'fact':'unknown', 'expected':False}]}]}


def test_owner_command_runs_only_approved_synthetic_fixture(environment, monkeypatch):
    store, _, module = environment
    value = fixture()
    module._private_file = lambda _path:json.dumps(value).encode()
    before = store.snapshot()
    result = owner.run('bank create', rehearsal='fixture')
    assert result['status'] == 'held_for_recovery' and not result['quality_regressed']
    assert result['before']['fact_missing'] == 1 and result['after']['fact_missing'] == 0
    assert result['before']['questions_correct'] == 1 and result['after']['questions_correct'] == 2
    assert result['after']['observation_missing'] == 0 and result['changed_samples'] == 1
    assert result['observations_added'] == 1 and result['observations_removed'] == 0
    assert result['before']['elapsed_seconds'] >= 0 and result['after']['cpu_seconds'] >= 0
    assert result['after']['external_calls'] == result['after']['model_tokens'] == 0
    assert result['production_operations'] == 0 and not result['production_inspected']
    assert result['external_delivery'] is False and store.snapshot() == before
    assert 'red blue' not in str(result)


def test_regression_is_held_for_quality(environment):
    _, _, module = environment
    value = fixture()
    value['before'], value['after'] = value['after'], value['before']
    module._private_file = lambda _path:json.dumps(value).encode()
    result = owner.run('bank create', rehearsal='fixture')
    assert result['status'] == 'held_for_quality' and result['quality_regressed']
    assert result['recovery'] == 'unverified'


@pytest.mark.parametrize('mutation', ['personal', 'url', 'too-many', 'unexpected-field', 'oracle', 'unsafe-id'])
def test_invalid_or_non_synthetic_fixture_is_rejected(environment, mutation):
    _, _, module = environment
    value = fixture()
    if mutation == 'personal': value['data_kind'] = 'production'
    elif mutation == 'url': value['after'][0]['url'] = 'https://example.test'
    elif mutation == 'too-many': value['samples'] *= 33
    elif mutation == 'unexpected-field': value['samples'][0]['key'] = 'secret'
    elif mutation == 'oracle': value['samples'][0]['questions'][0]['expected'] = False
    else: value['id'] = '../escape'
    module._private_file = lambda _path:json.dumps(value).encode()
    with pytest.raises(StoreError): owner.run('bank create', rehearsal='fixture')


def test_changed_fixture_during_run_does_not_return_result(environment):
    _, _, module = environment
    value = fixture()
    calls = []
    def read(_path):
        calls.append(True)
        current = deepcopy(value)
        if len(calls) > 1: current['revision'] = 'r2'
        return json.dumps(current).encode()
    module._private_file = read
    with pytest.raises(StoreError): owner.run('bank create', rehearsal='fixture')


def test_unsafe_rehearsal_name_never_reads_a_file(environment):
    _, _, module = environment
    module._private_file = lambda _path:pytest.fail('invalid fixture identifier reached file access')
    with pytest.raises(StoreError): rehearsal.run('../escape')


def test_regression_not_hidden_by_gain_on_another_sample(environment):
    _, _, module = environment
    value = fixture()
    value['before'] = [{'contains':'red', 'fact':'red-fact', 'observation':'red-observation'}]
    value['after'] = [{'contains':'blue', 'fact':'blue-fact', 'observation':'blue-observation'}]
    value['samples'] = [
        {'id':'one', 'text':'red', 'expected_facts':['red-fact'], 'expected_observations':['red-observation'],
         'questions':[{'id':'q1', 'fact':'red-fact', 'expected':True}]},
        {'id':'two', 'text':'blue', 'expected_facts':['blue-fact'], 'expected_observations':['blue-observation'],
         'questions':[{'id':'q2', 'fact':'blue-fact', 'expected':True}]},
    ]
    module._private_file = lambda _path:json.dumps(value).encode()
    result = owner.run('bank create', rehearsal='fixture')
    assert result['before']['fact_missing'] == result['after']['fact_missing'] == 1
    assert result['before']['questions_correct'] == result['after']['questions_correct'] == 1
    assert result['status'] == 'held_for_quality'
    assert result['new_failures']['fact_missing'] == result['new_failures']['questions_incorrect'] == 1
    assert result['new_failures']['observation_missing'] == 1


def test_new_unexpected_fact_cannot_be_offset_by_removed_unexpected_fact(environment):
    _, _, module = environment
    value = fixture()
    value['before'] = [{'contains':'red', 'fact':'old-false', 'observation':'old-false'}]
    value['after'] = [{'contains':'red', 'fact':'new-false', 'observation':'new-false'}]
    value['samples'] = [{'id':'one', 'text':'red', 'expected_facts':[], 'expected_observations':[],
                         'questions':[{'id':'q1', 'fact':'old-false', 'expected':False},
                                      {'id':'q2', 'fact':'new-false', 'expected':False}]}]
    module._private_file = lambda _path:json.dumps(value).encode()
    result = owner.run('bank create', rehearsal='fixture')
    assert result['before']['fact_unexpected'] == result['after']['fact_unexpected'] == 1
    assert result['before']['questions_correct'] == result['after']['questions_correct'] == 1
    assert result['status'] == 'held_for_quality'
    assert result['new_failures']['fact_unexpected'] == 1
    assert result['new_failures']['observation_unexpected'] == 1
    assert result['new_failures']['questions_incorrect'] == 1

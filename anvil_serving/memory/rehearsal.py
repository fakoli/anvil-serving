"""Offline, deterministic extraction-rule rehearsal over installed synthetic data.

This engine executes no model, network client or user-supplied code. Expected
facts, observations and question answers are independent fixture oracles. The
result is an offline comparison, never production reprocessing authorization.
"""
from pathlib import Path
import re
import time

from .store import StoreError, _decode, _hash

_DIRECTORY = Path('/etc/anvil-serving/memory-rehearsals')
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z')
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z')


def _ids(values, *, limit):
    return (type(values) is list and len(values) <= limit and len(values) == len(set(values))
            and all(type(value) is str and _ID.fullmatch(value) for value in values))


def _fixture(name):
    from .owner_config import _private_file
    if type(name) is not str or not _NAME.fullmatch(name):
        raise ValueError
    value = _decode(_private_file(_DIRECTORY / (name + '.json')))
    if (type(value) is not dict or set(value) != {'schema', 'id', 'revision', 'data_kind', 'before', 'after', 'samples'}
            or value['schema'] != 'anvil-extraction-rehearsal/v1' or value['id'] != name
            or type(value['revision']) is not str or not _ID.fullmatch(value['revision'])
            or value['data_kind'] != 'synthetic'):
        raise ValueError
    for version in ('before', 'after'):
        rules = value[version]
        if type(rules) is not list or not 1 <= len(rules) <= 64:
            raise ValueError
        for rule in rules:
            if (type(rule) is not dict or set(rule) != {'contains', 'fact', 'observation'}
                    or type(rule['contains']) is not str or not rule['contains']
                    or len(rule['contains'].encode('utf-8')) > 256
                    or any(type(rule[field]) is not str or not _ID.fullmatch(rule[field]) for field in ('fact', 'observation'))):
                raise ValueError
    samples = value['samples']
    if type(samples) is not list or not 1 <= len(samples) <= 32:
        raise ValueError
    sample_ids, total_questions = [], 0
    for sample in samples:
        if (type(sample) is not dict or set(sample) != {'id', 'text', 'expected_facts', 'expected_observations', 'questions'}
                or type(sample['id']) is not str or not _ID.fullmatch(sample['id'])
                or type(sample['text']) is not str or not sample['text']
                or len(sample['text'].encode('utf-8')) > 4096
                or not _ids(sample['expected_facts'], limit=64)
                or not _ids(sample['expected_observations'], limit=64)
                or type(sample['questions']) is not list or not 1 <= len(sample['questions']) <= 16):
            raise ValueError
        sample_ids.append(sample['id'])
        question_ids = []
        for question in sample['questions']:
            if (type(question) is not dict or set(question) != {'id', 'fact', 'expected'}
                    or type(question['id']) is not str or not _ID.fullmatch(question['id'])
                    or type(question['fact']) is not str or not _ID.fullmatch(question['fact'])
                    or type(question['expected']) is not bool
                    or question['expected'] != (question['fact'] in sample['expected_facts'])):
                raise ValueError
            question_ids.append(question['id'])
        if len(question_ids) != len(set(question_ids)):
            raise ValueError
        total_questions += len(question_ids)
    if len(sample_ids) != len(set(sample_ids)) or total_questions > 128:
        raise ValueError
    return value


def _evaluate(rules, samples):
    started = time.perf_counter()
    cpu_started = time.process_time()
    totals = {'fact_missing':0, 'fact_unexpected':0, 'observation_missing':0, 'observation_unexpected':0,
              'questions_correct':0, 'questions_total':0}
    projections = []
    for sample in samples:
        facts = {rule['fact'] for rule in rules if rule['contains'] in sample['text']}
        observations = {rule['observation'] for rule in rules if rule['contains'] in sample['text']}
        totals['fact_missing'] += len(set(sample['expected_facts']) - facts)
        totals['fact_unexpected'] += len(facts - set(sample['expected_facts']))
        totals['observation_missing'] += len(set(sample['expected_observations']) - observations)
        totals['observation_unexpected'] += len(observations - set(sample['expected_observations']))
        totals['questions_total'] += len(sample['questions'])
        totals['questions_correct'] += sum((question['fact'] in facts) == question['expected'] for question in sample['questions'])
        projections.append((facts, observations))
    elapsed = time.perf_counter() - started
    cpu = time.process_time() - cpu_started
    if elapsed < 0 or cpu < 0:
        raise ValueError
    return {**totals, 'elapsed_seconds':elapsed, 'cpu_seconds':cpu,
            'external_calls':0, 'model_tokens':0, 'metered_cost':'not_applicable'}, projections


def run(name):
    """Run one installed, owner-reviewed synthetic fixture without effects."""
    try:
        fixture = _fixture(name)
        before, before_items = _evaluate(fixture['before'], fixture['samples'])
        after, after_items = _evaluate(fixture['after'], fixture['samples'])
        # Re-read the protected fixture to avoid reporting mixed revisions.
        if _fixture(name) != fixture:
            raise ValueError
        failures = {'fact_missing':0, 'fact_unexpected':0, 'observation_missing':0,
                    'observation_unexpected':0, 'questions_incorrect':0}
        for sample, old, new in zip(fixture['samples'], before_items, after_items):
            expected_facts = set(sample['expected_facts'])
            expected_observations = set(sample['expected_observations'])
            failures['fact_missing'] += len((old[0] & expected_facts) - new[0])
            failures['fact_unexpected'] += len((new[0] - expected_facts) - old[0])
            failures['observation_missing'] += len((old[1] & expected_observations) - new[1])
            failures['observation_unexpected'] += len((new[1] - expected_observations) - old[1])
            failures['questions_incorrect'] += sum(
                ((question['fact'] in old[0]) == question['expected']
                 and (question['fact'] in new[0]) != question['expected'])
                for question in sample['questions'])
        regressed = any(failures.values())
        changed = sum(left != right for left, right in zip(before_items, after_items))
        observations_added = sum(len(right[1] - left[1]) for left, right in zip(before_items, after_items))
        observations_removed = sum(len(left[1] - right[1]) for left, right in zip(before_items, after_items))
        return {'status':'held_for_quality' if regressed else 'held_for_recovery',
                'fixture':name, 'revision':fixture['revision'], 'fixture_digest':_hash(fixture),
                'sample_count':len(fixture['samples']), 'before':before, 'after':after,
                'changed_samples':changed, 'observations_added':observations_added,
                'observations_removed':observations_removed, 'new_failures':failures,
                'quality_regressed':regressed, 'recovery':'unverified',
                'production_inspected':False, 'production_operations':0, 'external_delivery':False,
                'next':'Owner review and independently verified recovery are required before production reprocessing.'}
    except Exception:
        raise StoreError('rehearsal unavailable or invalid') from None

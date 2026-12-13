"""Independent, bounded quality scoring for owner-approved memory questions.

Markers are explicit deterministic expectations, not a model-based judge.
No raw questions, expectations, source IDs or returned text leave this module.
The query adapter must enforce its supplied remaining wall-clock deadline.
"""
from copy import deepcopy
import hashlib
import json
import math
import re
import time

_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z')
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')
_SCHEMA = 'anvil-memory-quality-suite/v1'
_CASE_FIELDS = {'id', 'question', 'scored', 'expected_fact_markers', 'expected_source_ids',
                'expected_answer_markers', 'forbidden_markers', 'contradiction_markers',
                'expect_abstention', 'abstention_markers'}
_MARKERS = ('expected_fact_markers', 'expected_source_ids', 'expected_answer_markers',
            'forbidden_markers', 'contradiction_markers', 'abstention_markers')


class QualityError(ValueError):
    """Invalid quality suite, clock, or comparison."""


def _identifier(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def _text(value, maximum):
    return type(value) is str and bool(value.strip()) and len(value.encode('utf-8')) <= maximum


def _suite(suite):
    try:
        if (type(suite) is not dict or set(suite) != {'schema', 'id', 'version', 'limits', 'cases'}
                or suite['schema'] != _SCHEMA or not _identifier(suite['id']) or not _identifier(suite['version'])):
            raise ValueError
        limits = suite['limits']
        if (type(limits) is not dict or set(limits) != {'max_requests', 'max_seconds', 'max_tokens_per_request', 'max_total_tokens'}
                or any(type(limits[key]) is not int for key in limits)
                or not 1 <= limits['max_requests'] <= 40 or not 1 <= limits['max_seconds'] <= 120
                or not 1 <= limits['max_tokens_per_request'] <= 4096 or not 1 <= limits['max_total_tokens'] <= 163840):
            raise ValueError
        if type(suite['cases']) is not list or not 1 <= len(suite['cases']) <= 20:
            raise ValueError
        ids = set()
        for case in suite['cases']:
            if (type(case) is not dict or set(case) != _CASE_FIELDS or not _identifier(case['id'])
                    or case['id'] in ids or not _text(case['question'], 4096)
                    or type(case['scored']) is not bool or type(case['expect_abstention']) is not bool):
                raise ValueError
            ids.add(case['id'])
            for key in _MARKERS:
                values = case[key]
                if (type(values) is not list or len(values) > 32
                        or any(not _text(value, 512) for value in values)
                        or len(values) != len(set(values))):
                    raise ValueError
            if any(not _identifier(value) for value in case['expected_source_ids']):
                raise ValueError
            if case['scored']:
                if case['expect_abstention']:
                    if not case['abstention_markers'] or case['expected_answer_markers']:
                        raise ValueError
                elif not case['expected_answer_markers'] or not (case['expected_fact_markers'] or case['expected_source_ids']):
                    raise ValueError
        raw = json.dumps(suite, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()
        if len(raw) > 131072:
            raise ValueError
        return hashlib.sha256(raw).hexdigest()
    except (ValueError, TypeError, UnicodeError, KeyError):
        raise QualityError('invalid quality suite') from None


def _now(clock):
    value = clock()
    if type(value) not in (int, float) or not math.isfinite(value):
        raise QualityError('quality clock unavailable')
    return value


def _recall(result):
    if (type(result) is not dict or type(result.get('results')) is not list
            or len(result['results']) > 256 or type(result.get('truncated')) is not bool
            or type(result.get('omitted_results')) is not int or result['omitted_results'] < 0
            or (result['omitted_results'] > 0 and not result['truncated'])):
        raise ValueError
    facts, ids = [], set()
    for fact in result['results']:
        if (type(fact) is not dict or not _text(fact.get('text'), 262144)
                or not _identifier(fact.get('id'))):
            raise ValueError
        facts.append(fact['text'])
        ids.add(fact['id'])
        if fact.get('document_id') is not None:
            if not _identifier(fact['document_id']):
                raise ValueError
            ids.add(fact['document_id'])
    if sum(len(fact.encode('utf-8')) for fact in facts) > 262144:
        raise ValueError
    return facts, ids, result['truncated']


def _reflect(result):
    if type(result) is not dict or not _text(result.get('text'), 262144):
        raise ValueError
    truncated = result.get('truncated', False)
    if type(truncated) is not bool:
        raise ValueError
    return result['text'], truncated


def _matches(markers, text):
    normalized = text.casefold()
    matches = []
    for marker in markers:
        marker = marker.casefold()
        prefix = r'(?<!\w)' if marker[0].isalnum() or marker[0] == '_' else ''
        suffix = r'(?!\w)' if marker[-1].isalnum() or marker[-1] == '_' else ''
        matches.append(re.search(prefix + re.escape(marker) + suffix, normalized) is not None)
    return matches


def evaluate(suite, query, *, clock=time.monotonic):
    """Evaluate within owner limits; token budget reserves requested maxima.

    Failures and clipped or budget-limited observations are never credited as
    correct answers or abstentions. Failure messages and content are discarded.
    """
    suite = deepcopy(suite)
    digest = _suite(suite)
    if not callable(query) or not callable(clock):
        raise QualityError('invalid quality adapter')
    limits = suite['limits']
    start = previous = _now(clock)
    requests = reserved = 0
    rows = []
    for case in suite['cases']:
        outcomes = {}
        for operation in ('recall', 'reflect'):
            now = _now(clock)
            if now < previous:
                raise QualityError('quality clock moved backward')
            previous = now
            remaining = limits['max_seconds'] - (now - start)
            token_budget = min(limits['max_tokens_per_request'], limits['max_total_tokens'] - reserved)
            if requests >= limits['max_requests'] or remaining <= 0 or token_budget < 1:
                outcomes[operation] = ('budget_exhausted', None)
                continue
            requests += 1
            reserved += token_budget
            try:
                result = query(operation, case['question'], token_budget, remaining)
                after = _now(clock)
                if after < previous:
                    raise QualityError('quality clock moved backward')
                previous = after
                if after - start >= limits['max_seconds']:
                    outcomes[operation] = ('timeout', None)
                    continue
                parsed = _recall(result) if operation == 'recall' else _reflect(result)
                outcomes[operation] = ('ok', parsed)
            except QualityError:
                raise
            except PermissionError:
                outcomes[operation] = ('unauthorized', None)
            except TimeoutError:
                outcomes[operation] = ('timeout', None)
            except Exception:
                outcomes[operation] = ('unavailable', None)
        recall_status, recall = outcomes['recall']
        reflect_status, answer = outcomes['reflect']
        row = {'id': case['id'], 'recall': recall_status, 'reflect': reflect_status,
               'retrieval': 'unscored', 'synthesis': 'unscored', 'forbidden': 'unscored',
               'contradiction': 'unscored'}
        if recall_status == 'ok':
            facts, source_ids, recall_truncated = recall
            joined = '\n'.join(facts)
            if case['scored'] and (case['expected_fact_markers'] or case['expected_source_ids']):
                found = all(_matches(case['expected_fact_markers'], joined)) and set(case['expected_source_ids']) <= source_ids
                row['retrieval'] = 'pass' if found else ('incomplete' if recall_truncated else 'missing_evidence')
        if reflect_status == 'ok':
            text, answer_truncated = answer
            if case['scored']:
                if answer_truncated:
                    row['synthesis'] = 'incomplete'
                elif case['expect_abstention']:
                    row['synthesis'] = 'pass' if any(_matches(case['abstention_markers'], text)) else 'wrong_answer'
                else:
                    row['synthesis'] = 'pass' if all(_matches(case['expected_answer_markers'], text)) else 'wrong_answer'
            if case['contradiction_markers']:
                row['contradiction'] = ('detected' if any(_matches(case['contradiction_markers'], text))
                                        else ('incomplete' if answer_truncated else 'none'))
                if case['scored'] and row['contradiction'] == 'detected':
                    row['synthesis'] = 'contradictory'
        if case['forbidden_markers']:
            exposed = ((recall_status == 'ok' and any(_matches(case['forbidden_markers'], '\n'.join(recall[0]))))
                       or (reflect_status == 'ok' and any(_matches(case['forbidden_markers'], answer[0]))))
            row['forbidden'] = ('detected' if exposed else 'none' if recall_status == reflect_status == 'ok'
                                and not recall[2] and not answer[1] else 'unscored')
        rows.append(row)
    totals = {category: {status: sum(row[category] == status for row in rows)
                         for status in statuses} for category, statuses in {
        'retrieval': ('pass', 'missing_evidence', 'incomplete', 'unscored'),
        'synthesis': ('pass', 'wrong_answer', 'contradictory', 'incomplete', 'unscored'),
        'forbidden': ('detected', 'none', 'unscored'),
        'contradiction': ('detected', 'none', 'incomplete', 'unscored')}.items()}
    return {'schema': 'anvil-memory-quality-result/v1', 'suite_id': suite['id'], 'suite_version': suite['version'],
            'suite_digest': digest, 'requests': requests, 'reserved_tokens': reserved,
            'cases': rows, 'totals': totals}


def compare(before, after):
    """Compare only identical suites and an owner-bound identical bank."""
    if (type(before) is not dict or type(after) is not dict
            or before.get('schema') != 'anvil-memory-quality-result/v1'
            or after.get('schema') != before['schema'] or type(before.get('suite_digest')) is not str
            or not _DIGEST.fullmatch(before['suite_digest']) or before['suite_digest'] != after.get('suite_digest')
            or not _identifier(before.get('bank')) or before.get('bank') != after.get('bank')
            or type(before.get('totals')) is not dict or type(after.get('totals')) is not dict):
        raise QualityError('quality results are not comparable')
    return {'comparable': True, 'bank': before['bank'], 'suite_digest': before['suite_digest'],
            'before': before['totals'], 'after': after['totals']}

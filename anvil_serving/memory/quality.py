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
_MAX_EXPECTATION_BYTES = 512
_CASE_FIELDS = {'id', 'question', 'scored', 'expected_fact_markers', 'expected_source_ids',
                'expected_answer_markers', 'forbidden_markers', 'contradiction_markers',
                'expect_abstention', 'abstention_markers'}
_MARKERS = ('expected_fact_markers', 'expected_source_ids', 'expected_answer_markers',
            'forbidden_markers', 'contradiction_markers', 'abstention_markers')


_STATUSES = {
    'retrieval': ('pass', 'missing_evidence', 'incomplete', 'unscored'),
    'synthesis': ('pass', 'wrong_answer', 'contradictory', 'incomplete', 'unscored'),
    'forbidden': ('detected', 'none', 'unscored'),
    'contradiction': ('detected', 'none', 'incomplete', 'unscored')}


def _disclosed(marker_strings, result):
    """Inspect the complete bounded response, including citations and metadata."""
    if not marker_strings:
        return False
    pending = [result]
    needles = [marker.casefold() for marker in marker_strings]
    while pending:
        item = pending.pop()
        if type(item) is dict:
            pending.extend(item.keys())
            pending.extend(item.values())
        elif type(item) is list:
            pending.extend(item)
        elif type(item) is str:
            value = item.casefold()
            if any(needle in value for needle in needles):
                return True
    return False


class QualityError(ValueError):
    """Suite, authority, clock, or comparison failure that aborts scoring."""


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
                        or any(not _text(value, _MAX_EXPECTATION_BYTES) for value in values)
                        or len(values) != len(set(values))):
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
            or (result['omitted_results'] > 0) != result['truncated']):
        raise ValueError
    facts, documents = [], []
    for fact in result['results']:
        if (type(fact) is not dict or not _text(fact.get('text'), 262144)
                or not _identifier(fact.get('id'))):
            raise ValueError
        document_id = fact.get('document_id')
        if document_id is not None and type(document_id) is not str:
            raise ValueError
        facts.append(fact['text'])
        documents.append(document_id if _text(document_id, _MAX_EXPECTATION_BYTES) else None)
    if sum(len(fact.encode('utf-8')) for fact in facts) > 262144:
        raise ValueError
    return facts, documents, result['truncated']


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
        exposed = False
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
                exposed |= _disclosed(case["forbidden_markers"], result)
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
            facts, documents, recall_truncated = recall
            required = set(case['expected_source_ids'])
            if recall_truncated:
                row['recall'] = 'truncated'
            if case['scored'] and (case['expected_fact_markers'] or required):
                selected = [text for text, doc in zip(facts, documents) if not required or doc in required]
                found = required <= set(documents) and all(_matches(case['expected_fact_markers'], '\n'.join(selected)))
                row['retrieval'] = 'incomplete' if recall_truncated else ('pass' if found else 'missing_evidence')
        if reflect_status == 'ok':
            text, answer_truncated = answer
            if answer_truncated:
                row['reflect'] = 'truncated'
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
            row['forbidden'] = ('detected' if exposed else 'none' if recall_status == reflect_status == 'ok'
                                and not recall[2] and not answer[1] else 'unscored')
        rows.append(row)
    totals = {category: {status: sum(row[category] == status for row in rows)
                         for status in statuses} for category, statuses in _STATUSES.items()}
    return {'schema': 'anvil-memory-quality-result/v1', 'suite_id': suite['id'], 'suite_version': suite['version'],
            'suite_digest': digest, 'requests': requests, 'reserved_tokens': reserved,
            'cases': rows, 'totals': totals}


def _checked_totals(report):
    totals = report.get('totals')
    if type(totals) is not dict or set(totals) != set(_STATUSES):
        raise QualityError('invalid quality totals')
    counts = set()
    for category, allowed in _STATUSES.items():
        values = totals[category]
        if (type(values) is not dict or set(values) != set(allowed)
                or any(type(value) is not int or not 0 <= value <= 20 for value in values.values())):
            raise QualityError('invalid quality totals')
        counts.add(sum(values.values()))
    if len(counts) != 1:
        raise QualityError('invalid quality totals')
    case_count = counts.pop()
    if not 1 <= case_count <= 20:
        raise QualityError('invalid quality totals')
    return {category: dict(values) for category, values in totals.items()}, case_count


def compare(before, after):
    """Compare only identical suites and an owner-bound identical bank."""
    if (type(before) is not dict or type(after) is not dict
            or before.get('schema') != 'anvil-memory-quality-result/v1'
            or after.get('schema') != before['schema'] or type(before.get('suite_digest')) is not str
            or not _DIGEST.fullmatch(before['suite_digest']) or before['suite_digest'] != after.get('suite_digest')
            or not _identifier(before.get('bank')) or before.get('bank') != after.get('bank')):
        raise QualityError('quality results are not comparable')
    before_totals, before_count = _checked_totals(before)
    after_totals, after_count = _checked_totals(after)
    if before_count != after_count:
        raise QualityError('quality results are not comparable')
    return {'comparable': True, 'bank': before['bank'], 'suite_digest': before['suite_digest'],
            'before': before_totals, 'after': after_totals}

"""Independent evidence, synthesis and abstention scoring; no live service."""
from copy import deepcopy

import pytest

from anvil_serving.memory.quality import QualityError, compare, evaluate


def case(identity, **changes):
    value = {'id':identity, 'question':'question ' + identity, 'scored':True,
        'expected_fact_markers':['fact'], 'expected_source_ids':['doc-1'],
        'expected_answer_markers':['correct'], 'forbidden_markers':['private-secret'],
        'contradiction_markers':['wrong'], 'expect_abstention':False, 'abstention_markers':[]}
    value.update(changes)
    return value


def suite():
    return {'schema':'anvil-memory-quality-suite/v1', 'id':'regression', 'version':'v1',
        'limits':{'max_requests':10, 'max_seconds':30, 'max_tokens_per_request':128, 'max_total_tokens':1280},
        'cases':[case('missing'), case('wrong'), case('unknown', expected_fact_markers=[],
            expected_source_ids=[], expected_answer_markers=[], expect_abstention=True,
            abstention_markers=['not known']), case('restricted'), case('unscored', scored=False)]}


def recall(text='fact', identity='doc-1', *, truncated=False):
    return {'results':[{'id':'memory-1', 'document_id':identity, 'text':text}], 'truncated':truncated, 'omitted_results':1 if truncated else 0}


def test_five_questions_distinguish_evidence_synthesis_and_disclosure():
    def query(operation, question, _tokens, _remaining):
        name = question.split()[-1]
        if operation == 'recall':
            return recall(identity='different' if name == 'missing' else 'doc-1',
                          text='fact private-secret' if name == 'restricted' else 'fact')
        return {'text': 'incorrect' if name == 'wrong' else 'not known' if name == 'unknown' else 'correct'}
    result = evaluate(suite(), query)
    rows = {row['id']:row for row in result['cases']}
    assert rows['missing']['retrieval'] == 'missing_evidence' and rows['missing']['synthesis'] == 'pass'
    assert rows['wrong']['retrieval'] == 'pass' and rows['wrong']['synthesis'] == 'wrong_answer'
    assert rows['wrong']['contradiction'] == 'none'
    assert rows['unknown']['synthesis'] == 'pass' and rows['unknown']['retrieval'] == 'unscored'
    assert rows['restricted']['forbidden'] == 'detected'
    assert rows['unscored']['retrieval'] == rows['unscored']['synthesis'] == 'unscored'
    assert result['totals']['retrieval']['missing_evidence'] == 1 and result['requests'] == 10
    assert 'private-secret' not in str(result) and 'question ' not in str(result) and 'doc-1' not in str(result)


@pytest.mark.parametrize('failure,status', [(PermissionError,'unauthorized'), (TimeoutError,'timeout'), (OSError,'unavailable')])
def test_outages_are_not_abstentions_or_clean_disclosure_checks(failure, status):
    spec = suite()
    spec['cases'] = [spec['cases'][2]]
    def query(*_args): raise failure('private input')
    row = evaluate(spec, query)['cases'][0]
    assert row['recall'] == row['reflect'] == status
    assert row['synthesis'] == row['forbidden'] == 'unscored'


def test_limits_count_reserved_maxima_and_stop_work():
    spec = suite()
    spec['limits'].update(max_requests=3, max_total_tokens=300)
    calls = []
    def query(operation, question, tokens, remaining):
        calls.append((operation, tokens, remaining))
        return recall() if operation == 'recall' else {'text':'correct'}
    result = evaluate(spec, query, clock=lambda: 100)
    assert [item[1] for item in calls] == [128, 128, 44]
    assert result['reserved_tokens'] == 300 and result['requests'] == 3
    assert result['cases'][1]['reflect'] == 'budget_exhausted'
    assert result['cases'][2]['synthesis'] == 'unscored'


def test_truncation_and_deadline_never_credit_missing_or_abstention():
    spec = suite()
    spec['cases'] = [spec['cases'][0]]
    def query(operation, *_args):
        return recall(identity='other', truncated=True) if operation == 'recall' else {'text':'correct', 'truncated':True}
    row = evaluate(spec, query)['cases'][0]
    assert (row['retrieval'], row['synthesis'], row['forbidden']) == ('incomplete', 'incomplete', 'unscored')
    ticks = iter([0, 0, 30, 30])
    row = evaluate(spec, lambda *_args: recall(), clock=lambda: next(ticks))['cases'][0]
    assert row['recall'] == 'timeout' and row['reflect'] == 'budget_exhausted'


def test_comparison_requires_identical_suite_and_explicit_same_bank():
    spec = suite()
    result = evaluate(spec, lambda operation, *_args: recall() if operation == 'recall' else {'text':'correct'})
    with pytest.raises(QualityError): compare(result, result)
    before = {**result, 'bank':'personal'}
    after = deepcopy(before)
    assert compare(before, after)['comparable']
    after['bank'] = 'other'
    with pytest.raises(QualityError): compare(before, after)
    after['bank'] = 'personal'
    after['suite_digest'] = '0'*64
    with pytest.raises(QualityError): compare(before, after)


@pytest.mark.parametrize('change', ['missing_expectation', 'unknown_field', 'duplicate_id', 'bad_budget'])
def test_invalid_suites_are_rejected_before_any_query(change):
    spec = suite()
    if change == 'missing_expectation': spec['cases'][0]['expected_source_ids'] = []; spec['cases'][0]['expected_fact_markers'] = []
    elif change == 'unknown_field': spec['cases'][0]['secret'] = 'x'
    elif change == 'duplicate_id': spec['cases'][1]['id'] = spec['cases'][0]['id']
    else: spec['limits']['max_seconds'] = True
    with pytest.raises(QualityError): evaluate(spec, lambda *_args: pytest.fail('must not query'))


def test_expected_word_does_not_override_contradiction():
    spec = suite()
    spec['cases'] = [spec['cases'][0]]
    row = evaluate(spec, lambda op, *_args: recall() if op == 'recall' else {'text':'correct but wrong'})['cases'][0]
    assert row['contradiction'] == 'detected' and row['synthesis'] == 'contradictory'


@pytest.mark.parametrize("document_id", [None, "other"])
def test_fact_identifier_cannot_substitute_for_provenance(document_id):
    result = recall()
    result["results"][0].update(id="doc-1", document_id=document_id)
    row = evaluate(suite(), lambda op, *_: result if op == "recall" else {"text": "correct"})["cases"][0]
    assert row["retrieval"] == "missing_evidence"


def test_matching_fact_from_unrelated_source_does_not_prove_the_expected_claim():
    result = recall(text="unrelated")
    result["results"].append({"id": "different", "document_id": "other", "text": "fact private-secret"})
    row = evaluate(suite(), lambda op, *_: result if op == "recall" else {"text": "correct"})["cases"][0]
    assert row["retrieval"] == "missing_evidence"
    assert row["forbidden"] == "detected"


@pytest.mark.parametrize("document_id", ["notes/Project Plan.md", "https://docs.example.test/" + "x" * 140])
def test_document_paths_and_urls_are_opaque_exact_provenance(document_id):
    spec = suite()
    spec["cases"] = [case("opaque", expected_source_ids=[document_id])]
    result = recall(identity=document_id)
    result["results"].append({"id": "unrelated", "document_id": "Other plan.md", "text": "unrelated"})

    def query(operation, *_args):
        return result if operation == "recall" else {"text": "correct"}

    report = evaluate(spec, query)
    assert report["cases"][0]["retrieval"] == "pass"
    assert document_id not in str(report)
    result["results"][0]["document_id"] = document_id.upper()
    assert evaluate(spec, query)["cases"][0]["retrieval"] == "missing_evidence"


@pytest.mark.parametrize("document_id", ["", "é" * 257])
def test_unusable_unrelated_provenance_does_not_invalidate_recall(document_id):
    result = recall()
    result["results"].append({"id": "unrelated", "document_id": document_id, "text": "unrelated"})
    row = evaluate(suite(), lambda op, *_: result if op == "recall" else {"text": "correct"})["cases"][0]
    assert (row["recall"], row["retrieval"], row["forbidden"]) == ("ok", "pass", "none")


def test_expected_provenance_is_bounded_in_utf8_bytes():
    spec = suite()
    spec["cases"] = [case("oversized", expected_source_ids=["é" * 257])]
    with pytest.raises(QualityError):
        evaluate(spec, lambda *_: pytest.fail("must not query"))


def test_clipped_matching_document_remains_incomplete():
    row = evaluate(suite(), lambda op, *_: recall(truncated=True) if op == "recall" else {"text": "correct"})["cases"][0]
    assert row["retrieval"] == "incomplete"
    assert row["recall"] == "truncated"


@pytest.mark.parametrize("operation", ["recall", "reflect"])
def test_forbidden_markers_in_nested_context_and_citations(operation):
    def observe(op, *_):
        if op == "reflect":
            return {"text": "correct", "citations": [{"note": "private-secret" if operation == op else "public"}]}
        result = recall()
        if operation == op:
            result["results"][0]["context"] = "private-secret"
        return result
    row = evaluate(suite(), observe)["cases"][0]
    assert row["forbidden"] == "detected"
    assert "private-secret" not in str(row)


def test_comparison_rejects_untrusted_totals():
    a = {**evaluate(suite(), lambda op, *_: recall() if op == "recall" else {"text":"correct"}), "bank":"personal"}
    b = deepcopy(a)
    b["totals"]["retrieval"]["pass"] = {"private":"content"}
    with pytest.raises(QualityError):
        compare(a, b)


def test_comparison_requires_same_total_case_count():
    before = {**evaluate(suite(), lambda op, *_: recall() if op == "recall" else {"text": "correct"}),
              "bank": "personal"}
    after = deepcopy(before)
    for category in after["totals"].values():
        category["unscored"] += 1
    with pytest.raises(QualityError):
        compare(before, after)


def test_inconsistent_truncation_counts_are_unavailable():
    result = recall()
    result['truncated'] = True
    row = evaluate(suite(), lambda op, *_: result if op == 'recall' else {'text': 'correct'})['cases'][0]
    assert row['recall'] == 'unavailable' and row['retrieval'] == 'unscored'


@pytest.mark.parametrize('operation', ['recall', 'reflect'])
def test_late_disclosure_still_counts_without_quality_credit(operation):
    spec = suite()
    spec['cases'] = spec['cases'][:1]
    ticks = iter([0, 0, 30, 30] if operation == 'recall' else [0, 0, 0, 0, 30])

    def query(kind, *_args):
        if kind == 'recall':
            return recall('fact private-secret' if operation == kind else 'fact')
        return {'text': 'correct private-secret'}

    row = evaluate(spec, query, clock=lambda: next(ticks))['cases'][0]
    assert row[operation] == 'timeout'
    assert row['forbidden'] == 'detected' and row['synthesis'] == 'unscored'

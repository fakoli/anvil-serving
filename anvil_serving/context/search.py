"""Deterministic owner-local lexical retrieval. No answer labels enter ranking."""

from __future__ import annotations

import heapq
import re
import time
from dataclasses import asdict, dataclass

from . import ranking, sections
from .authority import Permit
from .export import ContextError, canonical, digest
from .index import WORD

_STOP = set(b"a the of in to for is and how does what this on with from".split())


@dataclass(frozen=True, repr=False)
class Excerpt:
    label: str
    start: int
    end: int
    text: str
    sha256: str
    manifest: str


@dataclass(frozen=True, repr=False)
class Result:
    permit: Permit
    records: tuple[Excerpt, ...]
    candidates: int
    saturated: bool

    @property
    def status(self):
        return "matched" if self.records else "missing"

    def wire(self):
        grant = self.permit.grant
        return canonical(
            dict(
                manifest=grant.manifest,
                epoch=grant.epoch,
                expires=grant.expires,
                nonce="0" * 32,
                records=[asdict(r) for r in self.records],
            )
        )

    def verify(self, permit):
        def validate(files):
            if self.permit is not permit or len(self.records) > 6 or len(self.wire()) > 32768:
                raise ContextError("invalid_result")
            for record in self.records:
                data = files.get(record.label, b"")
                start, end = record.start, record.end
                if not (
                    record.manifest == permit.grant.manifest
                    and 0 <= start < end <= len(data)
                    and end - start <= 4096
                    and (start == 0 or data[start - 1] == 10)
                    and (end == len(data) or data[end - 1] == 10)
                    and data[start:end] == record.text.encode()
                    and digest(data[start:end]) == record.sha256
                ):
                    raise ContextError("invalid_result")

        permit.evaluate(validate)


def excerpt(permit, label, data, start, end):
    chunk = data[start:end]
    return Excerpt(label, start, end, chunk.decode(), digest(chunk), permit.grant.manifest)


def _windows(ranked, files):
    windows = []
    for *_, label, start, end in ranked:
        data = files[label]
        # Include adjacent context only on complete lines.
        previous = data.rfind(b"\n", 0, max(0, start - 1)) + 1
        if end - previous <= 4096:
            start = previous
        for _ in range(3):
            following = data.find(b"\n", end) + 1 or len(data)
            if following - start > 4096:
                break
            end = following
        overlap = [
            i
            for i, (name, left, right) in enumerate(windows)
            if name == label and start < right and end > left
        ]
        if not overlap:
            windows.append((label, start, end))
            continue
        left = min(start, *(windows[i][1] for i in overlap))
        right = max(end, *(windows[i][2] for i in overlap))
        if right - left <= 4096:
            windows[overlap[0]] = (label, left, right)
            for i in reversed(overlap[1:]):
                windows.pop(i)
    return windows


def _query_terms(question, hints):
    """Reserve hints, then prefer code identifiers anywhere in the bounded question."""
    terms = {hint.encode() for hint in hints}
    words = {}
    for match in WORD.finditer(question.encode()):
        word = match.group()
        if len(word) <= 64 and word.lower() not in _STOP:
            words[word] = None

    # Keep both the subject and trailing task details when instructions are long.
    ordered = list(words)
    # Stable sort keeps the alternating order within each priority class.
    outside_in = []
    for index in range((len(ordered) + 1) // 2):
        outside_in.append(ordered[index])
        if index != len(ordered) - index - 1:
            outside_in.append(ordered[-1 - index])

    def is_symbol(word):
        return word.isupper() or bool(re.search(rb"_|[a-z][A-Z]|[0-9]", word))

    for word in sorted(outside_in, key=is_symbol, reverse=True):
        terms.add(word)
        if len(terms) == 32:
            break
    return terms


def _v5_query_terms(question, hints):
    """Prioritize dotted API paths, calls, and code identifiers within the 32-term cap."""
    terms = {hint.encode() for hint in hints}
    raw = question.encode()
    dotted = set()
    for match in re.finditer(rb"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)+", raw):
        for part in match.group().split(b"."):
            if 2 <= len(part) <= 64 and part.lower() not in _STOP:
                dotted.add(part)
    called = {
        m.group(1)
        for m in re.finditer(rb"\b([A-Za-z_][A-Za-z_0-9]{1,63})\s*\(", raw)
        if m.group(1).lower() not in _STOP
    }
    words = {}
    for match in WORD.finditer(raw):
        word = match.group()
        if len(word) <= 64 and word.lower() not in _STOP:
            words[word] = None
    ordered = list(words)

    def priority(word):
        if word in dotted or word in called:
            return 0
        if word.isupper() or re.search(rb"_|[a-z][A-Z]|[0-9]", word):
            return 1
        return 2

    # Preserve document order within each class so subject API symbols precede trailing prose.
    for word in sorted(ordered, key=priority):
        terms.add(word)
        if len(terms) == 32:
            break
    return terms


def _rank_candidates(files, index, terms, question, strategy, check):
    all_python = all(label.endswith((".py", ".pyi")) for label in files)
    use_v2 = strategy == "v2" and all_python
    signals = None
    if strategy in ("v3", "v4"):
        if not hasattr(index, "fields"):
            raise ContextError("field_index_unavailable")
        query = b" ".join(sorted(terms))
        candidates = index.fields.rank(index, query, check)
    elif strategy == "v5":
        if all_python:
            signals = ranking.code_signals(question, terms)
            candidates = ranking.rank(files, index, terms, signals, check)
        else:
            if not hasattr(index, "fields"):
                raise ContextError("field_index_unavailable")
            query = b" ".join(sorted(terms))
            candidates = index.fields.rank(index, query, check)
    elif use_v2:
        signals = ranking.code_signals(question, terms)
        candidates = ranking.rank(files, index, terms, signals, check)
    else:
        candidates = index.rank(terms, check)
    total = 0

    def metadata():
        nonlocal total
        for candidate in candidates:
            total += 1
            yield candidate

    ranked = heapq.nsmallest(256, metadata())
    check()
    return ranked, total > 256, use_v2, signals


def _validate_query(question, hints, strategy):
    if not isinstance(question, str) or len(question) > 8192:
        raise ContextError("invalid_query")
    try:
        size = len(question.encode())
    except UnicodeEncodeError:
        raise ContextError("invalid_query") from None
    if (
        size > 8192
        or not isinstance(hints, (list, tuple))
        or len(hints) > 8
        or any(
            not isinstance(hint, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,63}", hint)
            for hint in hints
        )
    ):
        raise ContextError("invalid_query")
    if strategy not in ("v1", "v2", "v3", "v4", "v5"):
        raise ContextError("invalid_strategy")
    terms = _query_terms(question, hints)
    return terms


def search(
    permit: Permit,
    question: str,
    *,
    hints=(),
    strategy="v1",
    timeout=0.25,
    cancelled=lambda: False,
    _deadline=None,
    _max_timeout=0.25,
):
    cap = min(1.2, max(0.0, _max_timeout))
    deadline = time.monotonic() + min(cap, timeout)
    if _deadline is not None:
        deadline = min(deadline, _deadline)

    def check():
        if cancelled():
            raise ContextError("cancelled")
        if not time.monotonic() < deadline:
            raise ContextError("deadline")

    check()
    terms = _validate_query(question, hints, strategy)
    if strategy == "v5":
        terms = _v5_query_terms(question, hints)

    def select(files, index):
        ranked, saturated, use_v2, signals = _rank_candidates(
            files, index, terms, question, strategy, check
        )
        query = b" ".join(sorted(terms))
        result = Result(permit, (), len(ranked), saturated)
        if strategy == "v5":
            windows = sections.select_v5(
                ranked, files, query, check, _windows, signals=signals
            )
        elif strategy == "v4":
            windows = sections.select(ranked, files, query, check, _windows)
        else:
            windows = _windows(ranked, files)
        if use_v2:
            windows = ranking.prioritize(windows, files, index, terms, signals, check, _windows)
        for label, start, end in windows:
            check()
            record = excerpt(permit, label, files[label], start, end)
            trial = Result(permit, (*result.records, record), len(ranked), saturated)
            if len(trial.wire()) <= 32768:
                result = trial
                if len(result.records) == 6:
                    break
        if ranked and not result.records:
            raise ContextError("overflow")
        return result

    result = permit.evaluate_indexed(select)
    result.verify(permit)
    check()
    return result

"""Deterministic owner-local lexical retrieval. No answer labels enter ranking."""

from __future__ import annotations

import heapq
import re
import time
from dataclasses import asdict, dataclass

from .authority import Permit
from .export import ContextError, canonical, digest

_WORD = re.compile(rb"[A-Za-z_][A-Za-z_0-9]*")
_DEFINITION = re.compile(rb"\b(?:def|class|function|struct|fn|const|interface|type)\s+(\w+)")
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


def _rank(files, terms, check):
    for label, data in files.items():
        path_hits = terms.intersection(_WORD.findall(label.encode()))
        test = "test" in label.lower()
        start = 0
        while start < len(data):
            check()
            end = data.find(b"\n", start) + 1 or len(data)
            if end - start <= 4096:
                line = data[start:end]
                hits = terms.intersection(_WORD.findall(line))
                if hits or (path_hits and not start):
                    definition = bool(hits.intersection(_DEFINITION.findall(line)))
                    yield (
                        -int(definition),
                        -len(hits | path_hits),
                        -len(hits),
                        -int(test),
                        label,
                        start,
                        end,
                    )
            start = end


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
    for match in _WORD.finditer(question.encode()):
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


def search(permit: Permit, question: str, *, hints=(), timeout=0.25, cancelled=lambda: False):
    deadline = time.monotonic() + min(0.25, timeout)

    def check():
        if cancelled():
            raise ContextError("cancelled")
        if not time.monotonic() < deadline:
            raise ContextError("deadline")

    check()
    if (
        len(question) > 8192
        or len(question.encode()) > 8192
        or len(hints) > 8
        or any(not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,63}", hint) for hint in hints)
    ):
        raise ContextError("invalid_query")
    terms = _query_terms(question, hints)

    def select(files):
        total = 0

        def metadata():
            nonlocal total
            for candidate in _rank(files, terms, check):
                total += 1
                yield candidate

        ranked = heapq.nsmallest(256, metadata())
        check()
        result = Result(permit, (), len(ranked), total > 256)
        for label, start, end in _windows(ranked, files):
            check()
            record = excerpt(permit, label, files[label], start, end)
            trial = Result(permit, (*result.records, record), len(ranked), total > 256)
            if len(trial.wire()) <= 32768:
                result = trial
                if len(result.records) == 6:
                    break
        if ranked and not result.records:
            raise ContextError("overflow")
        return result

    result = permit.evaluate(select)
    result.verify(permit)
    check()
    return result

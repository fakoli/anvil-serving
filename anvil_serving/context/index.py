"""In-memory lexical postings for exactly one authorized file set."""

from __future__ import annotations

import re
from array import array

from .export import ContextError

WORD = re.compile(rb"[A-Za-z_][A-Za-z_0-9]*")
_DEFINITION = re.compile(rb"\b(?:def|class|function|struct|fn|const|interface|type)\s+(\w+)")

# Bound expansion even for inputs consisting entirely of unique identifiers.
_MAX_TERMS = 262144
_MAX_LINES = 4_000_000
_MAX_POSTINGS = 8_000_000
# A query contains at most 32 terms. Six bits each hold line hits and
# additional hits outside the path. The high bit flags a definition.
_HIT_MASK = 63
_NON_PATH = 1 << 6
_DEFINES = 1 << 12


class LexicalIndex:
    def __init__(self, files, cancelled):
        self.postings = {}
        self.paths = []
        self.file_ids = array("H")
        self.starts = array("I")
        self.lengths = array("H")
        total = 0
        for file_id, (label, data) in enumerate(sorted(files.items())):
            # Each approved file is bounded to 256 KiB.
            if cancelled():
                raise ContextError("denied")
            path = frozenset(WORD.findall(label.encode()))
            first = None
            start = 0
            while start < len(data):
                end = data.find(b"\n", start) + 1 or len(data)
                if end - start <= 4096:
                    line = data[start:end]
                    words = {w for w in WORD.findall(line) if len(w) <= 64}
                    if words or not start:
                        position = len(self.starts)
                        total += len(words)
                        if position >= _MAX_LINES or total > _MAX_POSTINGS:
                            raise ContextError("index_too_large")
                        if not start:
                            first = position
                        self.starts.append(start)
                        self.lengths.append(end - start)
                        self.file_ids.append(file_id)
                        definitions = set(_DEFINITION.findall(line))
                        for word in words:
                            entries = self.postings.get(word)
                            if entries is None:
                                if len(self.postings) >= _MAX_TERMS:
                                    raise ContextError("index_too_large")
                                entries = self.postings[word] = array("I")
                            # Two low bits encode definition and non-path flags.
                            entries.append(
                                (position << 2) | ((word not in path) << 1) | (word in definitions)
                            )
                start = end
            self.paths.append((label, path, first, -int("test" in label.lower())))

    def rank(self, terms, check):
        """Accumulate per query using six bytes of packed scratch data per matched line at most."""
        check()
        scores = array("H", [0]) * len(self.starts)
        matched = array("I")
        for term in sorted(terms):
            check()
            for i, entry in enumerate(self.postings.get(term, ())):
                if i % 128 == 0:
                    check()
                position = entry >> 2
                score = scores[position]
                if not score:
                    matched.append(position)
                score += 1
                if entry & 2:
                    score += _NON_PATH
                if entry & 1:
                    score |= _DEFINES
                scores[position] = score

        path_hits = []
        for _, path, first, _ in self.paths:
            check()
            hits = len(terms.intersection(path))
            path_hits.append(hits)
            if hits and first is not None and not scores[first]:
                matched.append(first)

        for position in matched:
            check()
            file_id = self.file_ids[position]
            label, _, _, test = self.paths[file_id]
            start = self.starts[position]
            score = scores[position]
            yield (
                -int(bool(score & _DEFINES)),
                -(path_hits[file_id] + ((score >> 6) & _HIT_MASK)),
                -(score & _HIT_MASK),
                test,
                label,
                start,
                start + self.lengths[position],
            )

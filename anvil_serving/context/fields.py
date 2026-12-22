"""Bounded field-aware lexical signals for mixed source collections."""

import math
import re
from array import array

from .export import ContextError
from .index import WORD

_PARTS = re.compile(rb"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[0-9]+")
_DECL = re.compile(
    rb"^\s*(?:async\s+)?(?:def|class|function|struct|fn|const|interface|type|let|export)\s+"
)
_HEADING = re.compile(rb"^\s*(?:#{1,6}\s+|\[[^]]+\]\s*$)")


def tokens(text):
    result = set()
    for word in WORD.findall(text):
        if len(word) <= 64:
            result.add(word.lower())
            for part in word.split(b"_"):
                result.update(p.lower() for p in _PARTS.findall(part) if len(p) > 1)
    return result


class FieldIndex:
    def __init__(self, files, index, cancelled):
        self.postings = {}
        self.paths = []
        count = 0
        for label, _, _, _ in index.paths:
            self.paths.append(tokens(label.encode()))
        for position, start in enumerate(index.starts):
            if position % 128 == 0 and cancelled():
                raise ContextError("denied")
            label = index.paths[index.file_ids[position]][0]
            line = files[label][start : start + index.lengths[position]]
            kind = 3 if _DECL.match(line) else 2 if _HEADING.match(line) else 1
            words = tokens(line)
            count += len(words)
            if count > 8_000_000:
                raise ContextError("index_too_large")
            for word in words:
                if word not in self.postings:
                    if len(self.postings) >= 262144:
                        raise ContextError("index_too_large")
                    self.postings[word] = array("I")
                self.postings[word].append((position << 2) | kind)

    def rank(self, index, query, check):
        full = {word.lower() for word in WORD.findall(query) if len(word) <= 64}
        # Preserve every selected identifier before adding bounded split terms.
        terms = sorted(full) + sorted(tokens(query) - full)[:64]
        scores = array("d", [0]) * len(index.starts)
        matched = array("I")
        seen = bytearray(len(index.starts))
        weights = {}
        for word in terms:
            check()
            entries = self.postings.get(word, ())
            weight = 1 + math.log((len(index.starts) + 1) / (len(entries) + 1))
            weights[word] = weight
            for i, entry in enumerate(entries):
                if i % 128 == 0:
                    check()
                position, kind = entry >> 2, entry & 3
                if not seen[position]:
                    seen[position] = 1
                    matched.append(position)
                # Binary term frequency saturates repeats; normalize long lines.
                norm = 1 + math.log1p(index.lengths[position] / 80)
                scores[position] += weight * (1, 2.5, 3.5)[kind - 1] / norm
        bonuses = []
        for file_id, path in enumerate(self.paths):
            check()
            hits = path.intersection(terms)
            bonuses.append(sum(weights[w] for w in sorted(hits)) * 2)
            first = index.paths[file_id][2]
            if hits and first is not None:
                if not seen[first]:
                    seen[first] = 1
                    matched.append(first)
        for position in matched:
            check()
            file_id = index.file_ids[position]
            start = index.starts[position]
            yield (
                -(scores[position] + bonuses[file_id]),
                index.paths[file_id][0],
                start,
                start + index.lengths[position],
            )

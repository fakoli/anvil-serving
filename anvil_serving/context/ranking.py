"""Opt-in, grant-scoped Python ranking for the retrieval experiment."""

import ast
import math
import re
import textwrap
import warnings
from array import array

_DECLARATION = re.compile(
    rb"^[ \t]*(?:async[ \t]+)?(?:class|def)[ \t]+([A-Za-z_]\w*)[ \t]*(?:[:(]|$)", re.M
)


def code_signals(question, terms):
    query = question.encode()
    signals = set(re.findall(rb"\b([A-Za-z_]\w*)\s*\(", query))
    signals.update(re.findall(rb"\.([A-Za-z_]\w*)", query))
    signals.update(re.findall(rb"\x60([A-Za-z_]\w*)\x60", query))
    signals.update(w for w in terms if b"_" in w or re.search(rb"[a-z][A-Z]", w))
    return signals & terms


def _declares(files, index, position, word):
    label = index.paths[index.file_ids[position]][0]
    start = index.starts[position]
    match = _DECLARATION.match(files[label], start, start + index.lengths[position])
    return match and match[1] == word


def rank(files, index, terms, signals, check):
    """Weight rare code names and declarations, with partial credit for paths."""
    size = len(index.starts)
    scores = array("d", [-1.0]) * size
    defined = bytearray(size)
    matched = array("I")
    weights = {}
    for word in sorted(terms):
        occurrences = index.postings.get(word, ())
        weight = math.log((size + 1) / (len(occurrences) + 1)) * (3 if word in signals else 1)
        weights[word] = weight
        for i, entry in enumerate(occurrences):
            if not i % 128:
                check()
            position = entry >> 2
            if scores[position] < 0:
                matched.append(position)
                scores[position] = 0
            scores[position] += weight
            if entry & 1 and _declares(files, index, position, word):
                defined[position] = 1
                scores[position] += weight
    bonuses = []
    for _, path, first, _ in index.paths:
        check()
        hits = terms & path
        bonuses.append(sum(weights[w] for w in sorted(hits)) * 0.5)
        if hits and first is not None and scores[first] < 0:
            matched.append(first)
            scores[first] = 0
    for position in matched:
        check()
        file_id = index.file_ids[position]
        start = index.starts[position]
        yield (
            -(scores[position] + bonuses[file_id]),
            -defined[position],
            index.paths[file_id][0],
            start,
            start + index.lengths[position],
        )


def _body(data, start):
    """Extract return names and first non-docstring line without executing source."""
    lines = data[start : start + 8192].splitlines(keepends=True)[:96]
    indent = len(lines[0]) - len(lines[0].lstrip())
    end = 1
    for line in lines[1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        end += 1
    # A dedent inside a multiline string can look like the end of a method.
    for limit in dict.fromkeys((end, len(lines))):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                tree = ast.parse(textwrap.dedent(b"".join(lines[:limit]).decode())).body[0]
            break
        except (IndexError, SyntaxError, ValueError, UnicodeDecodeError, RecursionError):
            continue
    else:
        return set(), None
    if not isinstance(tree, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return set(), None
    refs = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Return):
            for child in ast.walk(node):
                if isinstance(child, ast.Attribute):
                    refs.add(child.attr.encode())
                elif isinstance(child, ast.Call) and isinstance(child.func, ast.Name):
                    refs.add(child.func.id.encode())
    for node in tree.body:
        if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
            offset = start + sum(map(len, lines[: node.lineno - 1]))
            if offset == start or data[offset - 1] == 10:
                return refs, offset
            break
    return refs, None


def _neighbors(files, index, front, terms, signals, check):
    for label, left, right in front:
        for match in _DECLARATION.finditer(files[label], left, right):
            check()
            if match[1] not in signals:
                continue
            refs, _ = _body(files[label], match.start())
            for word in sorted(refs - terms, key=lambda w: (len(index.postings.get(w, ())), w))[:8]:
                hits = index.postings.get(word, ())
                if len(hits) > 512 or len(word) < 4:
                    continue
                for entry in hits:
                    check()
                    position = entry >> 2
                    if not (entry & 1 and _declares(files, index, position, word)):
                        continue
                    target = index.paths[index.file_ids[position]][0]
                    if target.rpartition("/")[0] == label.rpartition("/")[0]:
                        start = index.starts[position]
                        yield (
                            target == label,
                            len(hits),
                            word,
                            target,
                            start,
                            start + index.lengths[position],
                        )


def prioritize(windows, files, index, terms, signals, check, expand):
    """Lead with up to three distinct declarations and two one-hop implementations."""
    front = []
    seen = set()
    for label, left, right in windows:
        check()
        names = set(_DECLARATION.findall(files[label], left, right)) & signals
        if names - seen:
            front.append((label, left, right))
            seen.update(names)
            if len(front) == 3:
                break
    neighbors = set(_neighbors(files, index, front, terms, signals, check))
    added = []
    covered = set()
    for _, _, word, label, start, end in sorted(neighbors):
        check()
        if word in covered:
            continue
        covered.add(word)
        _, body = _body(files[label], start)
        if body is not None:
            start = body
            end = files[label].find(b"\n", start) + 1 or len(files[label])
        if 0 < end - start <= 4096:
            added.extend(expand([(label, start, end)], files))
        if len(added) >= 2:
            break
    return list(dict.fromkeys(front + added + windows))

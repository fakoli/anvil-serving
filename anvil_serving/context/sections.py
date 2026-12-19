"""Bounded section selection and one-hop references inside a checked grant."""

import re
from posixpath import dirname, join, normpath

from .fields import tokens

_NONCURRENT = set(
    b"archive archived deprecated example examples fixture fixtures legacy obsolete preview sample samples template templates".split()
)
_TABLE = re.compile(rb"^[ \t]*\[.+?\][ \t]*(?:[#;].*)?$", re.M)
_HEADING = re.compile(rb"^#{1,6}[ \t]+", re.M)
_YAML = re.compile(rb"^[\w.-]+:[ \t]*(?:#.*)?$", re.M)
_REFERENCE = re.compile(
    rb"(?<![\w./:-])(?:\.{1,2}/)*[\w-][\w./-]{0,247}\.[A-Za-z0-9]{1,8}(?![\w/-])"
)


def _section(label, data, start, end, expand, files):
    # Small sources are cheaper to include whole than several labelled excerpts.
    if len(data) <= 1024:
        return label, 0, len(data)
    suffix = label.lower().rpartition(".")[2]
    marker = {
        "md": _HEADING,
        "yaml": _YAML,
        "yml": _YAML,
        "toml": _TABLE,
        "ini": _TABLE,
        "cfg": _TABLE,
    }.get(suffix)
    if marker:
        # No fitting section can start more than 4096 bytes before the hit.
        left = 0 if end <= 4096 else None
        for match in marker.finditer(data, max(0, end - 4096), end):
            if match.start() <= start:
                left = match.start()
        if left is not None:
            # Read one additional bounded line so the next header may cross the cutoff.
            following = marker.search(data, end, left + 8192)
            right = following.start() if following else len(data)
            if right - left <= 4096:
                return label, left, right
    return expand([(label, start, end)], files)[0]


def _references(window, files):
    label, left, right = window
    for match in _REFERENCE.finditer(files[label], left, right):
        path = match.group().decode("ascii")
        relative = normpath(join(dirname(label), path))
        choices = {relative} if path.startswith(("./", "../")) else {relative, path}
        allowed = [name for name in choices if name in files]
        if len(allowed) == 1 and allowed[0] != label:
            yield allowed[0]


def select(ranked, files, query, check, expand):
    """Prefer distinct sources. Spend at most two slots on explicit source links."""

    def noncurrent(label, left):
        first_line = files[label][left : left + 256].partition(b"\n")[0].strip()
        header = first_line if first_line.startswith((b"#", b"[", b";")) else b""
        return bool(((tokens(label.encode()) | tokens(header)) & _NONCURRENT) - requested)

    def adjust(row):
        score, label, start, end = row
        check()
        window = _section(label, files[label], start, end, expand, files)
        return score * (0.25 if noncurrent(label, window[1]) else 1), window

    requested = tokens(query)
    best = {}
    extra = []
    for _, window in sorted(map(adjust, ranked)):
        label = window[0]
        if label not in best:
            best[label] = window
        elif window != best[label]:
            extra.append(window)

    windows = []
    visited = set()
    links = 0
    for ordinal, (label, window) in enumerate(best.items()):
        check()
        if label not in visited:
            visited.add(label)
            windows.append(window)
        if ordinal >= 3 or links >= 2 or noncurrent(label, window[1]):
            continue
        for target in _references(window, files):
            check()
            if target in visited:
                continue
            target_window = best.get(target)
            if target_window is None:
                data = files[target]
                end = data.find(b"\n") + 1 or len(data)
                if not 0 < end <= 4096:
                    continue
                target_window = _section(target, data, 0, end, expand, files)
            if noncurrent(target, target_window[1]):
                continue
            visited.add(target)
            windows.append(target_window)
            links += 1
            if links == 2:
                break
    return list(dict.fromkeys(windows + extra))


def ranges(label, data):
    """Return ordered byte ranges, including a preamble and repeated headers."""
    suffix = label.lower().rpartition(".")[2]
    marker = {
        "md": _HEADING,
        "yaml": _YAML,
        "yml": _YAML,
        "toml": _TABLE,
        "ini": _TABLE,
        "cfg": _TABLE,
    }.get(suffix)
    matches = list(marker.finditer(data)) if marker else []
    if len(matches) > 128:
        from .export import ContextError

        raise ContextError("section_overflow")
    starts = [match.start() for match in matches]
    if not starts or starts[0] != 0:
        starts.insert(0, 0)
    result = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(data)
        if start == end:
            continue
        title = data[start : data.find(b"\n", start) if b"\n" in data[start:] else end].decode(
            "utf-8"
        )
        if len(title.encode("utf-8")) > 1024:
            from .export import ContextError

            raise ContextError("section_overflow")
        result.append((title, start, end))
    return tuple(result)

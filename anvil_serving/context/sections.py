"""Bounded section selection and one-hop references inside a checked grant."""

import ast
import hashlib
import re
import warnings
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from itertools import islice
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
    matches = list(islice(marker.finditer(data), 129)) if marker else []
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
        title = (
            "preamble"
            if start == 0 and (not matches or matches[0].start() != 0)
            else f"section {index + 1}"
        )
        result.append((title, start, end))
    return tuple(result)


_CODE_PY = frozenset({"py", "pyi"})
_CODE_BRACE = frozenset(
    {
        "rs",
        "ts",
        "tsx",
        "js",
        "jsx",
        "mjs",
        "cjs",
        "go",
        "c",
        "h",
        "cc",
        "cpp",
        "hpp",
        "java",
        "kt",
        "swift",
        "cs",
        "php",
        "scala",
        "zig",
        "css",
        "scss",
    }
)
_CODE_LIMIT = 4096
_SCOPE_CACHE_MAX = 128
_scope_cache: OrderedDict[tuple[int, bytes], tuple[tuple[int, ...], tuple[tuple[int, int, int, str], ...]]] = OrderedDict()
_CONFIG_MARKERS = {
    "md": _HEADING,
    "yaml": _YAML,
    "yml": _YAML,
    "toml": _TABLE,
    "ini": _TABLE,
    "cfg": _TABLE,
}
_BRACE_HEADER = re.compile(
    rb"^[ \t]*(?:pub(?:\([^)]*\))?[ \t]+)?(?:export[ \t]+)?(?:default[ \t]+)?(?:async[ \t]+)?"
    rb"(?:fn|func|function|class|struct|enum|trait|impl|interface|type|namespace|module|void|int|const|let|var)\b"
)
_INDENT_HEADER = re.compile(
    rb"^[ \t]*(?:async[ \t]+)?(?:def|class|function|sub|module|end)\b"
)


def _line_offsets(data):
    """Return byte offset of each line start followed by len(data)."""
    offsets = [0]
    pos = 0
    size = len(data)
    while pos < size:
        nl = data.find(b"\n", pos)
        if nl == -1:
            offsets.append(size)
            break
        pos = nl + 1
        offsets.append(pos)
    return offsets


def _complete_line_window(data, offsets, start, end, bound_left=0, bound_right=None, limit=_CODE_LIMIT):
    """Center a complete-line window around [start, end] inside [bound_left, bound_right]."""
    if bound_right is None:
        bound_right = len(data)
    last_idx = len(offsets) - 1
    lo = max(0, bisect_right(offsets, start) - 1)
    hi = min(last_idx, bisect_left(offsets, end))
    if hi <= lo:
        hi = min(last_idx, lo + 1)
    b_lo = min(lo, bisect_left(offsets, bound_left))
    b_hi = max(hi, bisect_right(offsets, bound_right) - 1)
    b_hi = min(last_idx, b_hi)
    if offsets[hi] - offsets[lo] > limit:
        # Single-line overflow cannot satisfy both <= limit and newline boundaries.
        return None
    # Expand symmetrically from the hit line until hitting bounds or byte limit.
    while True:
        grew = False
        if lo > b_lo and offsets[hi] - offsets[lo - 1] <= limit:
            lo -= 1
            grew = True
        if hi < b_hi and offsets[hi + 1] - offsets[lo] <= limit:
            hi += 1
            grew = True
        if not grew:
            break
    return offsets[lo], offsets[hi]


def _python_scopes_for(data):
    """Parse Python AST into content-addressed (offsets, scopes) tuples of ints."""
    key = (len(data), hashlib.blake2b(data, digest_size=16).digest())
    cached = _scope_cache.get(key)
    if cached is not None:
        _scope_cache.move_to_end(key)
        return cached
    offsets = tuple(_line_offsets(data))
    last_idx = len(offsets) - 1
    scopes = []
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(data)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                s_ln = getattr(node, "lineno", None)
                e_ln = getattr(node, "end_lineno", None)
                if s_ln is None or e_ln is None:
                    continue
                dec_ln = min((d.lineno for d in node.decorator_list), default=s_ln)
                body_start = offsets[max(0, min(last_idx, s_ln - 1))]
                dec_start = offsets[max(0, min(last_idx, dec_ln - 1))]
                end_byte = offsets[max(0, min(last_idx, e_ln))]
                if 0 <= dec_start <= body_start < end_byte <= len(data):
                    kind = "class" if isinstance(node, ast.ClassDef) else "def"
                    scopes.append((body_start, dec_start, end_byte, kind))
    except (SyntaxError, ValueError, UnicodeDecodeError, RecursionError):
        scopes = []
    scopes.sort(key=lambda s: (s[2] - s[0], s[0]))
    entry = (offsets, tuple(scopes))
    _scope_cache[key] = entry
    while len(_scope_cache) > _SCOPE_CACHE_MAX:
        _scope_cache.popitem(last=False)
    return entry


def _indent_enclosing_scope(data, offsets, start, end, limit=_CODE_LIMIT):
    """Fallback enclosing block finder using indentation levels."""
    last_idx = len(offsets) - 1
    lo = max(0, bisect_right(offsets, start) - 1)
    hi = min(last_idx, bisect_left(offsets, end))
    if hi <= lo:
        hi = min(last_idx, lo + 1)

    def line_info(idx):
        line = data[offsets[idx] : offsets[idx + 1]]
        stripped = line.lstrip(b" \t")
        if not stripped or stripped.startswith((b"\n", b"\r\n", b"#")):
            return None, line
        return len(line) - len(stripped), line

    hit_indent, hit_line = line_info(lo)
    if hit_indent is None:
        return _complete_line_window(data, offsets, start, end, limit=limit)
    # If hit line itself is a header, expand its indented body downward.
    if _INDENT_HEADER.match(hit_line) or hit_line.rstrip().endswith(b":"):
        scope_lo = lo
        base_indent = hit_indent
    else:
        scope_lo = lo
        base_indent = hit_indent
        for idx in range(lo - 1, -1, -1):
            ind, line = line_info(idx)
            if ind is None:
                continue
            if ind < base_indent:
                scope_lo = idx
                base_indent = ind
                break
            if offsets[lo] - offsets[idx] > limit * 2:
                break
    scope_hi = hi
    for idx in range(hi, last_idx):
        ind, _ = line_info(idx)
        if ind is None:
            continue
        if ind <= base_indent:
            break
        scope_hi = idx + 1
        if offsets[scope_hi] - offsets[scope_lo] > limit * 2:
            break
    # Trim trailing blank lines inside the block.
    while scope_hi > hi and not data[offsets[scope_hi - 1] : offsets[scope_hi]].strip():
        scope_hi -= 1
    b_left, b_right = offsets[scope_lo], offsets[scope_hi]
    if b_right - b_left <= limit:
        return b_left, b_right
    return _complete_line_window(data, offsets, start, end, b_left, b_right, limit)


def _brace_enclosing_scope(data, offsets, start, end, limit=_CODE_LIMIT, *, is_rust=False):
    """Best-effort enclosing { ... } block finder for brace-delimited code files."""
    size = len(data)
    scan_from = max(0, start - limit * 2)
    if scan_from > 0:
        # Start on a clean line boundary to avoid beginning mid-comment or mid-string.
        nl = data.find(b"\n", scan_from - 1)
        if nl != -1 and nl + 1 <= start:
            scan_from = nl + 1
    stack = []
    open_pos = None
    close_pos = None
    target_depth = None
    j = scan_from
    in_line_comment = False
    in_block_comment = False
    in_quote = 0
    while j < size and j - start <= limit * 2:
        if target_depth is None and j >= start:
            if not stack:
                return _indent_enclosing_scope(data, offsets, start, end, limit)
            open_pos = stack[-1]
            target_depth = len(stack) - 1
        ch = data[j]
        nxt = data[j + 1] if j + 1 < size else 0
        if in_line_comment:
            if ch == 10:
                in_line_comment = False
        elif in_block_comment:
            if ch == 42 and nxt == 47:
                in_block_comment = False
                j += 1
        elif in_quote:
            if ch == 92:
                j += 1
            elif ch == in_quote:
                in_quote = 0
        else:
            if ch == 47 and nxt == 47:
                in_line_comment = True
                j += 1
            elif ch == 47 and nxt == 42:
                in_block_comment = True
                j += 1
            elif is_rust and ch == 39:
                # Only skip genuine Rust char literals ('x' or '\...'); ignore lifetimes like 'a.
                if j + 2 < size and nxt != 92 and nxt != 10 and data[j + 2] == 39:
                    j += 2
                elif nxt == 92:
                    close_q = data.find(b"'", j + 2, min(size, j + 8))
                    if close_q != -1 and b"\n" not in data[j + 2 : close_q]:
                        j = close_q
            elif ch in (34, 39, 96):
                in_quote = ch
            elif ch == 123:
                stack.append(j)
            elif ch == 125 and stack:
                stack.pop()
                if target_depth is not None and len(stack) == target_depth:
                    close_pos = j + 1
                    break
        j += 1
    if open_pos is None or close_pos is None or close_pos < end:
        return _complete_line_window(data, offsets, start, end, limit=limit)
    last_idx = len(offsets) - 1
    open_line = max(0, bisect_right(offsets, open_pos) - 1)
    # Include up to 2 preceding signature lines when they look like a declaration.
    sig_line = open_line
    for back in range(1, 3):
        cand = open_line - back
        if cand < 0:
            break
        line = data[offsets[cand] : offsets[cand + 1]]
        if not line.strip():
            break
        if _BRACE_HEADER.match(line):
            sig_line = cand
            break
    close_line = min(last_idx, bisect_left(offsets, close_pos))
    b_left, b_right = offsets[sig_line], offsets[close_line]
    if b_right - b_left <= limit:
        return b_left, b_right
    return _complete_line_window(data, offsets, start, end, b_left, b_right, limit)


def _python_enclosing_scope(data, offsets, scopes, start, end, limit=_CODE_LIMIT):
    """Select the tightest enclosing Python def/async def/class (with decorators if fitting)."""
    if not scopes:
        return _indent_enclosing_scope(data, offsets, start, end, limit)
    # Prefer the smallest enclosing scope (nested method over huge outer class).
    chosen = None
    for body_start, dec_start, end_byte, kind in scopes:
        if dec_start <= start and end <= end_byte:
            chosen = (body_start, dec_start, end_byte, kind)
            break
    if chosen is None:
        # Module-level hit: expand cleanly on complete lines.
        return _complete_line_window(data, offsets, start, end, limit=limit)
    body_start, dec_start, end_byte, _ = chosen
    if end_byte - dec_start <= limit:
        return dec_start, end_byte
    if end_byte - body_start <= limit:
        # Fit as many trailing decorator lines as possible without overflowing.
        left = body_start
        if dec_start < body_start:
            dec_idx = bisect_left(offsets, dec_start)
            body_idx = bisect_left(offsets, body_start)
            while body_idx > dec_idx and end_byte - offsets[body_idx - 1] <= limit:
                body_idx -= 1
            left = offsets[body_idx]
        return left, end_byte
    return _complete_line_window(data, offsets, start, end, body_start, end_byte, limit)


def expand_code_section(label, data, start, end, *, cache=None, limit=_CODE_LIMIT):
    """Expand a hit byte range to its enclosing code/config section within limit bytes."""
    size = len(data)
    if size <= 1024:
        return label, 0, size
    suffix = label.lower().rpartition(".")[2]
    marker = _CONFIG_MARKERS.get(suffix)
    if marker:
        left = 0 if end <= limit else None
        for match in marker.finditer(data, max(0, end - limit), end):
            if match.start() <= start:
                left = match.start()
        if left is not None:
            following = marker.search(data, end, left + limit * 2)
            right = following.start() if following else size
            if right - left <= limit:
                return label, left, right
    if suffix in _CODE_PY:
        entry = cache.get(label) if cache is not None else None
        if entry is None:
            entry = _python_scopes_for(data)
            if cache is not None:
                cache[label] = entry
        offsets, scopes = entry
        bounds = _python_enclosing_scope(data, offsets, scopes, start, end, limit)
    elif suffix in _CODE_BRACE:
        offsets = _line_offsets(data)
        bounds = _brace_enclosing_scope(
            data, offsets, start, end, limit, is_rust=(suffix == "rs")
        )
    else:
        offsets = _line_offsets(data)
        bounds = _indent_enclosing_scope(data, offsets, start, end, limit)
    if bounds is not None:
        left, right = bounds
        if (
            0 <= left < right <= size
            and right - left <= limit
            and (left == 0 or data[left - 1] == 10)
            and (right == size or data[right - 1] == 10)
        ):
            return label, left, right
    offsets = _line_offsets(data)
    fallback = _complete_line_window(data, offsets, start, end, limit=limit)
    if fallback is None:
        return None
    left, right = fallback
    if not (
        0 <= left < right <= size
        and right - left <= limit
        and (left == 0 or data[left - 1] == 10)
        and (right == size or data[right - 1] == 10)
    ):
        return None
    return label, left, right


def select_v5(ranked, files, query, check, expand):
    """Expand code hits to enclosing AST/brace/indent sections and rank unique sections.

    Unlike v4's doc-oriented one-snippet-per-file cap, code debugging often needs
    multiple functions from the same module. Deduplicate identical and subsumed
    sections while preserving noncurrent deprioritization.
    """
    requested = tokens(query)
    ast_cache = {}

    def noncurrent(label, left):
        first_line = files[label][left : left + 256].partition(b"\n")[0].strip()
        header = first_line if first_line.startswith((b"#", b"[", b";")) else b""
        return bool(((tokens(label.encode()) | tokens(header)) & _NONCURRENT) - requested)

    best_score = {}
    for row in ranked:
        check()
        score, label, start, end = row[0], row[-3], row[-2], row[-1]
        window = expand_code_section(label, files[label], start, end, cache=ast_cache)
        if window is None:
            continue
        adjusted = score * (0.25 if noncurrent(label, window[1]) else 1)
        prev = best_score.get(window)
        if prev is None or adjusted < prev:
            best_score[window] = adjusted

    ordered = sorted((score, window) for window, score in best_score.items())
    chosen = []
    for _, window in ordered:
        check()
        label, left, right = window
        if any(c[0] == label and c[1] <= left and right <= c[2] for c in chosen):
            continue
        chosen.append(window)
    return chosen

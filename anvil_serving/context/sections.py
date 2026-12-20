"""Bounded section selection and one-hop references inside a checked grant."""

import ast
import hashlib
import math
import re
import threading
import warnings
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from itertools import islice
from posixpath import dirname, join, normpath

from .fields import tokens
from .index import WORD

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
_SMALL_CLASS_LIMIT = 1536
_OVERLAP_DEDUP_RATIO = 0.60
_HOP_MAX_FILES = 64
_HOP_MAX_TOTAL_BYTES = 1024 * 1024
_HOP_SEED_LIMIT = 4
_HOP_MAX_NEW_PER_SEED = 2
_HOP_MAX_NEW_TOTAL = 6
_HOP_COMMON_NAMES = frozenset(
    {
        "abs", "add", "all", "any", "append", "bool", "bytes", "callable",
        "chr", "clear", "copy", "count", "decode", "dict", "dir", "discard",
        "encode", "endswith", "enumerate", "extend", "filter", "find",
        "float", "format", "frozenset", "get", "getattr", "hasattr", "hash",
        "id", "index", "insert", "int", "isinstance", "issubclass", "items",
        "iter", "join", "keys", "len", "list", "lower", "lstrip", "map",
        "max", "min", "next", "object", "open", "ord", "pop", "pow", "print",
        "range", "remove", "replace", "repr", "reversed", "round", "rsplit",
        "rstrip", "set", "setattr", "slice", "sorted", "split", "splitlines",
        "startswith", "str", "strip", "sum", "super", "tuple", "type",
        "update", "upper", "values", "vars", "zip",
    }
)
_SCOPE_CACHE_MAX = 128
_scope_cache_lock = threading.Lock()
_scope_cache: OrderedDict[tuple[int, bytes], tuple] = OrderedDict()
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


def _is_def_guard(node):
    """Return True when an ast.If only guards function/class definitions."""
    if not isinstance(node, ast.If):
        return False
    saw_def = False
    for branch in (node.body, node.orelse):
        for stmt in branch:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                saw_def = True
            elif isinstance(stmt, ast.Pass):
                continue
            elif isinstance(stmt, ast.If) and _is_def_guard(stmt):
                saw_def = True
            else:
                return False
    return saw_def


def _collect_node_calls(node):
    """Return sorted tuple of non-trivial called/constructed symbol names inside node."""
    names = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            func = child.func
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            else:
                continue
            if (
                len(name) >= 3
                and name not in _HOP_COMMON_NAMES
                and not (name.startswith("__") and name.endswith("__"))
            ):
                names.add(name)
    return tuple(sorted(names))


def _docstring_range(node, offsets, last_idx):
    """Return (start_byte, end_byte) of a node's leading string docstring, or None."""
    body = getattr(node, "body", None)
    if not body:
        return None
    first = body[0]
    if (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    ):
        s_ln = getattr(first, "lineno", None)
        e_ln = getattr(first, "end_lineno", None)
        if s_ln is not None and e_ln is not None:
            start = offsets[max(0, min(last_idx, s_ln - 1))]
            end = offsets[max(0, min(last_idx, e_ln))]
            if start < end:
                return (start, end)
    return None


def _python_ast_info_for(data):
    """Parse Python AST into content-addressed, bounded scope/doc/call metadata."""
    key = (len(data), hashlib.blake2b(data, digest_size=16).digest())
    with _scope_cache_lock:
        cached = _scope_cache.get(key)
        if cached is not None:
            _scope_cache.move_to_end(key)
            return cached
    offsets = tuple(_line_offsets(data))
    last_idx = len(offsets) - 1
    scopes = []
    doc_ranges = []
    def_entries = []
    scope_calls = {}
    if_guard_spans = {}
    is_reexport = False
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(data)
        mod_doc = _docstring_range(tree, offsets, last_idx)
        if mod_doc is not None:
            doc_ranges.append(mod_doc)

        has_import = False
        has_top_func = False
        for stmt in tree.body:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                has_import = True
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                has_top_func = True
            elif isinstance(stmt, ast.If) and _is_def_guard(stmt):
                s_ln = getattr(stmt, "lineno", None)
                e_ln = getattr(stmt, "end_lineno", None)
                if s_ln is not None and e_ln is not None:
                    start_b = offsets[max(0, min(last_idx, s_ln - 1))]
                    end_b = offsets[max(0, min(last_idx, e_ln))]
                    if 0 <= start_b < end_b <= len(data) and end_b - start_b <= _CODE_LIMIT:
                        scopes.append((start_b, start_b, end_b, "if_def"))
                        calls = _collect_node_calls(stmt)
                        if calls:
                            scope_calls[(start_b, end_b)] = calls
                        for branch in (stmt.body, stmt.orelse):
                            for sub in branch:
                                if isinstance(
                                    sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                                ):
                                    has_top_func = has_top_func or isinstance(
                                        sub, (ast.FunctionDef, ast.AsyncFunctionDef)
                                    )
                                    if_guard_spans[id(sub)] = (start_b, end_b)
        is_reexport = has_import and not has_top_func

        top_or_class_ids = set()
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                top_or_class_ids.add(id(stmt))
                if isinstance(stmt, ast.ClassDef):
                    for sub in stmt.body:
                        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            top_or_class_ids.add(id(sub))
            elif id(stmt) in if_guard_spans or (isinstance(stmt, ast.If) and _is_def_guard(stmt)):
                for branch in (stmt.body, stmt.orelse):
                    for sub in branch:
                        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            top_or_class_ids.add(id(sub))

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
                    doc = _docstring_range(node, offsets, last_idx)
                    if doc is not None:
                        doc_ranges.append(doc)
                    calls = _collect_node_calls(node)
                    if calls:
                        scope_calls[(dec_start, end_byte)] = calls
                    if id(node) in top_or_class_ids and not (
                        node.name.startswith("__") and node.name.endswith("__")
                    ):
                        guard = if_guard_spans.get(id(node))
                        def_start, def_end = guard if guard is not None else (dec_start, end_byte)
                        def_entries.append((node.name, def_start, def_end, kind))
    except (SyntaxError, ValueError, UnicodeDecodeError, RecursionError):
        scopes = []
        doc_ranges = []
        def_entries = []
        scope_calls = {}
        is_reexport = False
    scopes.sort(key=lambda s: (s[2] - s[0], s[0]))
    doc_ranges.sort()
    def_entries = list(dict.fromkeys(def_entries))
    entry = (
        offsets,
        tuple(scopes),
        tuple(doc_ranges),
        tuple(def_entries),
        scope_calls,
        is_reexport,
    )
    with _scope_cache_lock:
        _scope_cache[key] = entry
        while len(_scope_cache) > _SCOPE_CACHE_MAX:
            _scope_cache.popitem(last=False)
    return entry


def _python_scopes_for(data):
    """Parse Python AST into content-addressed (offsets, scopes) tuples of ints."""
    offsets, scopes, *_ = _python_ast_info_for(data)
    return offsets, scopes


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
                    close_q = data.find(b"'", j + 2, min(size, j + 14))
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
    """Select the tightest enclosing Python def/async def/class (with decorators if fitting).

    Prefer a fitting conditional definition guard (if/else wrapping only defs/classes)
    and prefer a compact whole class (<= _SMALL_CLASS_LIMIT) over a single tiny method.
    """
    if not scopes:
        return _indent_enclosing_scope(data, offsets, start, end, limit)
    matching = [s for s in scopes if s[1] <= start and end <= s[2]]
    if not matching:
        # Module-level hit: expand cleanly on complete lines.
        return _complete_line_window(data, offsets, start, end, limit=limit)
    chosen = matching[0]
    body_start, dec_start, end_byte, kind = chosen
    # Prefer a small enclosing conditional definition guard when it fits inside limit.
    for guard in matching:
        if guard[3] == "if_def" and guard[2] - guard[1] <= limit:
            chosen = guard
            body_start, dec_start, end_byte, kind = chosen
            break
    else:
        # Prefer a compact enclosing class over a single tiny method.
        if kind == "def":
            small_cap = min(limit, _SMALL_CLASS_LIMIT)
            for outer in matching[1:]:
                if outer[3] == "class" and outer[2] - outer[1] <= small_cap:
                    chosen = outer
                    body_start, dec_start, end_byte, kind = chosen
                    break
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
            entry = _python_ast_info_for(data)
            if cache is not None:
                cache[label] = entry
        offsets, scopes = entry[0], entry[1]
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


_PY_DECL_LINE = re.compile(rb"^[ \t]*(?:async[ \t]+)?(?:def|class)[ \t]+([A-Za-z_]\w*)\b")
_PY_IMPORT_LINE = re.compile(rb"^[ \t]*(?:from[ \t]+[\w.]+[ \t]+import|import[ \t]+[\w.])")
_PY_EXPORT_ITEM = re.compile(rb'^[ \t]*["\'][A-Za-z_]\w*["\'][ \t]*,?[ \t]*(?:#.*)?$')


def _in_ranges(ranges, pos):
    """Return True when pos lies inside any sorted non-overlapping (start, end) range."""
    if not ranges:
        return False
    idx = bisect_right(ranges, (pos, float("inf"))) - 1
    return idx >= 0 and ranges[idx][0] <= pos < ranges[idx][1]


def _overlaps_heavily(chosen, label, left, right, ratio=_OVERLAP_DEDUP_RATIO):
    """Return True when (label, left, right) is subsumed by or heavily overlaps chosen."""
    span = right - left
    if span <= 0:
        return True
    for c_label, c_left, c_right in chosen:
        if c_label != label:
            continue
        if c_left <= left and right <= c_right:
            return True
        ov = min(right, c_right) - max(left, c_left)
        if ov > 0 and ov >= ratio * min(span, c_right - c_left):
            return True
    return False


def _line_weight(data, start, end, doc_ranges, is_reexport, is_init_py):
    """Return (weight, is_code) favoring executable code/defs over docs/comments/imports."""
    if _in_ranges(doc_ranges, start):
        return 0.40, False
    line = data[start:end]
    stripped = line.lstrip(b" \t")
    if not stripped or stripped.startswith(b"#"):
        return 0.45, False
    if _PY_IMPORT_LINE.match(line):
        return (0.30 if is_reexport else 0.40), False
    if is_init_py and (is_reexport or _PY_EXPORT_ITEM.match(line)):
        return 0.35, False
    if _PY_DECL_LINE.match(line):
        return 1.15, True
    return 1.0, True


def _valid_window(data, label, left, right):
    size = len(data)
    if (
        0 <= left < right <= size
        and right - left <= _CODE_LIMIT
        and (left == 0 or data[left - 1] == 10)
        and (right == size or data[right - 1] == 10)
    ):
        return (label, left, right)
    return None


def _resolve_one_hop_ast(scores, best_hit, files, ast_cache, requested, signal_words, noncurrent, check):
    """Apply bounded 1-hop AST callee and reverse caller-wiring boosts within authorized files."""
    if not scores:
        return
    py_labels = [lbl for lbl in sorted(files) if lbl.lower().rpartition(".")[2] in _CODE_PY]
    if not py_labels or len(py_labels) > _HOP_MAX_FILES:
        return
    if sum(len(files[lbl]) for lbl in py_labels) > _HOP_MAX_TOTAL_BYTES:
        return

    global_defs = {}
    for lbl in py_labels:
        check()
        info = ast_cache.get(lbl)
        if info is None:
            info = _python_ast_info_for(files[lbl])
            ast_cache[lbl] = info
        for name, d_left, d_right, kind in info[3]:
            if len(name) < 3 or name in _HOP_COMMON_NAMES:
                continue
            global_defs.setdefault(name, []).append((lbl, d_left, d_right, kind))

    # Build initial top seed order (deduped for overlap).
    seeds = []
    for _, window in sorted((-sc, w) for w, sc in scores.items()):
        check()
        label, left, right = window
        if _overlaps_heavily(seeds, label, left, right):
            continue
        seeds.append(window)
        if len(seeds) >= _HOP_SEED_LIMIT:
            break

    requested_str = {w.decode("utf-8", errors="ignore") for w in requested}
    signal_str = {w.decode("utf-8", errors="ignore") for w in signal_words}
    bonus_add = {}
    total_new = 0

    for rank_idx, seed_win in enumerate(seeds):
        check()
        s_label, s_left, s_right = seed_win
        if s_label.lower().rpartition(".")[2] not in _CODE_PY:
            continue
        if noncurrent(s_label, s_left):
            continue
        seed_score = scores[seed_win]
        info = ast_cache.get(s_label)
        if info is None:
            continue
        _, _, _, def_entries, scope_calls, is_reexport = info
        if is_reexport:
            continue
        decay = 1.0 / (1.0 + 0.25 * rank_idx)
        seed_dir = dirname(s_label)

        # Collect called names from AST scopes matching this seed window (or its best hit).
        hit_pos = best_hit.get(seed_win, (s_left, s_right))[0]
        called = set()
        seed_def_names = set()
        # Match tightest AST scope covering the seed's best hit or overlapping the window start.
        for name, d_left, d_right, _ in def_entries:
            if d_left <= hit_pos < d_right or (d_left >= s_left and d_left < s_right):
                seed_def_names.add(name)
        matching_call_scopes = [
            (c_end - c_start, c_names)
            for (c_start, c_end), c_names in scope_calls.items()
            if (c_start <= hit_pos < c_end and c_end - c_start <= _CODE_LIMIT * 4)
            or (s_left <= c_start < s_right)
        ]
        # Prefer the smallest matching scope(s) to avoid pulling calls from unrelated methods.
        matching_call_scopes.sort(key=lambda item: item[0])
        if matching_call_scopes:
            min_span = matching_call_scopes[0][0]
            for span, c_names in matching_call_scopes:
                if span <= max(min_span, _CODE_LIMIT):
                    called.update(c_names)

        # Forward 1-hop: promote unambiguous callee/constructor definitions.
        candidates = []
        for sym in sorted(called):
            defs = global_defs.get(sym)
            if not defs or len(defs) > 2:
                continue
            is_priv = sym.startswith("_")
            in_query = sym.lower() in requested_str
            for t_label, t_left, t_right, _ in defs:
                same_file = t_label == s_label
                same_dir = dirname(t_label) == seed_dir
                if not (same_file or same_dir or in_query or len(defs) == 1):
                    continue
                priority = (
                    0 if (same_file and is_priv) else
                    1 if (in_query and len(defs) == 1) else
                    2 if (same_dir and is_priv and len(defs) == 1) else
                    3 if same_file else
                    4
                )
                if priority <= 3 or (len(defs) == 1 and same_dir):
                    candidates.append((priority, len(defs), sym, t_label, t_left, t_right))
        candidates.sort()

        new_for_seed = 0
        seen_targets = set()
        for priority, n_defs, sym, t_label, t_left, t_right in candidates:
            check()
            t_data = files[t_label]
            if t_right - t_left <= _CODE_LIMIT:
                t_win = _valid_window(t_data, t_label, t_left, t_right)
            else:
                t_win = expand_code_section(
                    t_label, t_data, t_left, min(t_right, t_left + 1), cache=ast_cache
                )
            if t_win is None or t_win == seed_win or t_win in seen_targets:
                continue
            if noncurrent(t_label, t_win[1]):
                continue
            seen_targets.add(t_win)
            is_new = t_win not in scores
            if is_new and (new_for_seed >= _HOP_MAX_NEW_PER_SEED or total_new >= _HOP_MAX_NEW_TOTAL):
                continue
            if priority == 0:
                factor = 0.62
            elif priority == 1:
                factor = 0.56
            elif priority == 2:
                factor = 0.54
            elif priority == 3:
                factor = 0.50 if n_defs == 1 else 0.35
            else:
                factor = 0.25
            bonus = seed_score * factor * decay
            prev_b = bonus_add.get(t_win, 0.0)
            bonus_add[t_win] = max(prev_b, bonus) + 0.15 * min(prev_b, bonus)
            if is_new:
                new_for_seed += 1
                total_new += 1

        # Reverse 1-hop: reinforce existing candidate sections that wire up top private helpers.
        if rank_idx < _HOP_SEED_LIMIT:
            for def_name in sorted(seed_def_names):
                if len(def_name) < 3 or not def_name.startswith("_"):
                    continue
                defs = global_defs.get(def_name)
                if not defs or len(defs) > 2:
                    continue
                is_sig = def_name.lower() in signal_str or def_name.lower() in requested_str
                if not is_sig and len(defs) != 1:
                    continue
                needle = def_name.encode("utf-8")
                # Require direct call syntax when helper wasn't explicitly named in query.
                word_pat = re.compile(
                    rb"\b" + re.escape(needle) + (rb"\b" if is_sig else rb"[ \t]*\(")
                )
                for cand_win in scores:
                    if cand_win == seed_win:
                        continue
                    c_label, c_left, c_right = cand_win
                    if c_label.lower().rpartition(".")[2] not in _CODE_PY:
                        continue
                    if noncurrent(c_label, c_left):
                        continue
                    c_info = ast_cache.get(c_label)
                    c_doc = c_info[2] if c_info is not None else ()
                    c_reexp = c_info[5] if c_info is not None else False
                    if c_reexp:
                        continue
                    c_data = files[c_label]
                    if needle not in c_data[c_left:c_right]:
                        continue
                    for m in word_pat.finditer(c_data, c_left, c_right):
                        if not _in_ranges(c_doc, m.start()):
                            bonus = seed_score * 0.42 * decay
                            prev_b = bonus_add.get(cand_win, 0.0)
                            bonus_add[cand_win] = max(prev_b, bonus) + 0.25 * min(prev_b, bonus)
                            break

    top_seed_score = scores[seeds[0]] if seeds else 0.0
    for win, bonus in bonus_add.items():
        capped = min(bonus, top_seed_score * 0.85) if top_seed_score > 0 else bonus
        scores[win] = scores.get(win, 0.0) + capped


def select_v5(ranked, files, query, check, expand, *, signals=None):
    """Expand code hits to enclosing AST/brace/indent sections and rank unique sections.

    Combines section-level multi-hit/signal aggregation, code-over-docstring weighting,
    heavy-overlap deduplication, and bounded 1-hop AST callee/caller expansion while
    preserving complete-line UTF-8 bounds and noncurrent deprioritization.
    """
    requested = tokens(query)
    signal_words = {w.lower() for w in (signals or ())}
    ast_cache = {}
    has_non_init_py = any(
        lbl.lower().rpartition(".")[2] in _CODE_PY
        and lbl.rpartition("/")[2] != "__init__.py"
        for lbl in files
    )

    def noncurrent(label, left):
        first_line = files[label][left : left + 256].partition(b"\n")[0].strip()
        header = first_line if first_line.startswith((b"#", b"[", b";")) else b""
        return bool(((tokens(label.encode()) | tokens(header)) & _NONCURRENT) - requested)

    agg = {}
    best_hit = {}
    for row in ranked:
        check()
        score, label, start, end = row[0], row[-3], row[-2], row[-1]
        data = files[label]
        window = expand_code_section(label, data, start, end, cache=ast_cache)
        if window is None:
            continue
        suffix = label.lower().rpartition(".")[2]
        if suffix in _CODE_PY:
            info = ast_cache.get(label)
            doc_ranges = info[2] if info is not None else ()
            is_reexport = info[5] if info is not None else False
            is_init_py = has_non_init_py and label.rpartition("/")[2] == "__init__.py"
            weight, is_code = _line_weight(data, start, end, doc_ranges, is_reexport, is_init_py)
        else:
            weight, is_code = 1.0, True
        mag = max(0.0, -float(score)) * weight
        entry = agg.get(window)
        if entry is None:
            entry = {
                "best": mag,
                "best_line": (start, end),
                "all_lines": set(),
                "code_lines": set(),
                "sig_hits": set(),
            }
            agg[window] = entry
        elif mag > entry["best"]:
            entry["best"] = mag
            entry["best_line"] = (start, end)
        entry["all_lines"].add(start)
        if is_code:
            entry["code_lines"].add(start)
        if signal_words:
            line_words = {w.lower() for w in WORD.findall(data[start:end])}
            entry["sig_hits"].update(line_words & signal_words)

    scores = {}
    for window, entry in agg.items():
        check()
        label = window[0]
        base = entry["best"]
        extra_code = max(0, len(entry["code_lines"]) - 1)
        extra_all = max(0, len(entry["all_lines"]) - 1)
        extra_sigs = max(0, len(entry["sig_hits"]) - 1)
        sec_score = base * (
            1.0
            + 0.22 * math.log1p(extra_code)
            + 0.05 * math.log1p(max(0, extra_all - extra_code))
            + 0.15 * extra_sigs
        )
        if noncurrent(label, window[1]):
            sec_score *= 0.25
        scores[window] = sec_score
        best_hit[window] = entry["best_line"]

    _resolve_one_hop_ast(
        scores, best_hit, files, ast_cache, requested, signal_words, noncurrent, check
    )

    ordered = sorted((-sc, window) for window, sc in scores.items())
    chosen = []
    for _, window in ordered:
        check()
        label, left, right = window
        if _overlaps_heavily(chosen, label, left, right):
            continue
        chosen.append(window)
    return chosen

use std::collections::BTreeSet;
use std::path::Path;

use tree_sitter::{Node, Parser};

pub const CODE_LIMIT: usize = 4096;

#[derive(Debug, Clone)]
pub struct DefScope {
    pub left: usize,
    pub right: usize,
    pub name: String,
}

#[derive(Debug, Clone, Default)]
pub struct FileAstInfo {
    pub scopes: Vec<DefScope>,
    pub doc_ranges: Vec<(usize, usize)>,
    pub scope_calls: Vec<((usize, usize), BTreeSet<String>)>,
    pub is_reexport: bool,
    pub has_ast: bool,
}

pub fn line_offsets(data: &[u8]) -> Vec<usize> {
    let mut offsets = vec![0usize];
    for (i, &b) in data.iter().enumerate() {
        if b == b'\n' {
            offsets.push(i + 1);
        }
    }
    offsets
}

fn line_index_for_byte(offsets: &[usize], pos: usize) -> usize {
    match offsets.binary_search(&pos) {
        Ok(i) => i,
        Err(i) => i.saturating_sub(1),
    }
}

pub fn line_end_byte(offsets: &[usize], data_len: usize, line_idx: usize) -> usize {
    offsets.get(line_idx + 1).copied().unwrap_or(data_len)
}

/// Center a complete-line window around `[start, end)` within `[bound_left, bound_right)`
/// and `limit` bytes. Returns `None` if the matched line itself exceeds `limit`.
pub fn complete_line_window(
    data: &[u8],
    offsets: &[usize],
    start: usize,
    end: usize,
    bound_left: usize,
    bound_right: usize,
    limit: usize,
) -> Option<(usize, usize)> {
    if data.is_empty() || offsets.is_empty() {
        return None;
    }
    let last_line = offsets.len() - 1;
    let clamped_start = start.min(data.len().saturating_sub(1));
    let mut lo = line_index_for_byte(offsets, clamped_start);
    let mut hi = line_index_for_byte(offsets, end.saturating_sub(1).max(clamped_start));

    let min_line = line_index_for_byte(offsets, bound_left.min(data.len().saturating_sub(1)));
    let max_line = line_index_for_byte(
        offsets,
        bound_right
            .saturating_sub(1)
            .max(bound_left)
            .min(data.len().saturating_sub(1)),
    )
    .min(last_line);

    lo = lo.max(min_line);
    hi = hi.min(max_line).max(lo);

    let mut cur_left = offsets[lo];
    let mut cur_right = line_end_byte(offsets, data.len(), hi).min(bound_right);
    if cur_right <= cur_left || cur_right - cur_left > limit {
        // Fallback to just the matched line if multi-line span was too big.
        let single_left = offsets[lo];
        let single_right = line_end_byte(offsets, data.len(), lo);
        if single_right <= single_left || single_right - single_left > limit {
            return None;
        }
        cur_left = single_left;
        cur_right = single_right;
        hi = lo;
    }

    // Expand upward first (to include header/signature lines), then downward.
    while lo > min_line {
        let prev_left = offsets[lo - 1];
        if cur_right - prev_left > limit {
            break;
        }
        lo -= 1;
        cur_left = prev_left;
    }
    while hi < max_line {
        let next_right = line_end_byte(offsets, data.len(), hi + 1).min(bound_right);
        if next_right - cur_left > limit {
            break;
        }
        hi += 1;
        cur_right = next_right;
    }

    // Validate complete-line UTF-8 bounds.
    if cur_right <= cur_left || cur_right > data.len() || cur_right - cur_left > limit {
        return None;
    }
    if (cur_left != 0 && data[cur_left - 1] != b'\n')
        || (cur_right != data.len() && data[cur_right - 1] != b'\n')
    {
        return None;
    }
    std::str::from_utf8(&data[cur_left..cur_right]).ok()?;
    Some((cur_left, cur_right))
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Lang {
    Python,
    Rust,
    JavaScript,
    TypeScript,
    Tsx,
    Go,
}

fn detect_lang(label: &str) -> Option<Lang> {
    let ext = Path::new(label)
        .extension()
        .and_then(|e| e.to_str())?
        .to_ascii_lowercase();
    match ext.as_str() {
        "py" | "pyi" => Some(Lang::Python),
        "rs" => Some(Lang::Rust),
        "js" | "mjs" | "cjs" | "jsx" => Some(Lang::JavaScript),
        "ts" => Some(Lang::TypeScript),
        "tsx" => Some(Lang::Tsx),
        "go" => Some(Lang::Go),
        _ => None,
    }
}

pub fn is_python_label(label: &str) -> bool {
    matches!(detect_lang(label), Some(Lang::Python))
}

pub fn is_ast_supported(label: &str) -> bool {
    detect_lang(label).is_some()
}

pub fn parse_file_ast(label: &str, data: &[u8]) -> FileAstInfo {
    let Some(lang) = detect_lang(label) else {
        return FileAstInfo::default();
    };
    let mut parser = Parser::new();
    let ts_lang = match lang {
        Lang::Python => tree_sitter_python::LANGUAGE.into(),
        Lang::Rust => tree_sitter_rust::LANGUAGE.into(),
        Lang::JavaScript => tree_sitter_javascript::LANGUAGE.into(),
        Lang::TypeScript => tree_sitter_typescript::LANGUAGE_TYPESCRIPT.into(),
        Lang::Tsx => tree_sitter_typescript::LANGUAGE_TSX.into(),
        Lang::Go => tree_sitter_go::LANGUAGE.into(),
    };
    if parser.set_language(&ts_lang).is_err() {
        return FileAstInfo::default();
    }
    let Some(tree) = parser.parse(data, None) else {
        return FileAstInfo::default();
    };

    let offsets = line_offsets(data);
    let mut info = FileAstInfo {
        has_ast: true,
        ..FileAstInfo::default()
    };

    let root = tree.root_node();
    // Module-level leading docstring in Python.
    if lang == Lang::Python {
        if let Some(first) = root.named_child(0) {
            if first.kind() == "expression_statement" {
                if let Some(expr) = first.named_child(0) {
                    if expr.kind() == "string" {
                        info.doc_ranges.push((expr.start_byte(), expr.end_byte()));
                    }
                }
            }
        }
    }

    walk_node(root, lang, data, &offsets, &mut info);

    if info.scopes.is_empty() && lang == Lang::Python {
        info.is_reexport = true;
    }
    info
}

fn node_text<'a>(node: Node<'_>, data: &'a [u8]) -> &'a str {
    std::str::from_utf8(&data[node.start_byte()..node.end_byte()]).unwrap_or("")
}

fn is_scope_node(kind: &str, lang: Lang) -> bool {
    match lang {
        Lang::Python => matches!(kind, "function_definition" | "class_definition"),
        Lang::Rust => matches!(
            kind,
            "function_item" | "struct_item" | "enum_item" | "trait_item" | "impl_item"
        ),
        Lang::JavaScript | Lang::TypeScript | Lang::Tsx => matches!(
            kind,
            "function_declaration"
                | "method_definition"
                | "class_declaration"
                | "interface_declaration"
                | "type_alias_declaration"
        ),
        Lang::Go => matches!(
            kind,
            "function_declaration" | "method_declaration" | "type_declaration"
        ),
    }
}

fn scope_name(node: Node<'_>, lang: Lang, data: &[u8]) -> String {
    if let Some(n) = node.child_by_field_name("name") {
        return node_text(n, data).to_owned();
    }
    if lang == Lang::Rust && node.kind() == "impl_item" {
        if let Some(ty) = node.child_by_field_name("type") {
            return node_text(ty, data).to_owned();
        }
    }
    if lang == Lang::Go && node.kind() == "type_declaration" {
        for i in 0..node.named_child_count() {
            if let Some(ch) = node.named_child(i) {
                if ch.kind() == "type_spec" {
                    if let Some(n) = ch.child_by_field_name("name") {
                        return node_text(n, data).to_owned();
                    }
                }
            }
        }
    }
    String::new()
}

fn expand_with_decorators(
    node: Node<'_>,
    lang: Lang,
    offsets: &[usize],
    data_len: usize,
) -> (usize, usize) {
    let mut start = node.start_byte();
    let end = node.end_byte();

    if lang == Lang::Python {
        if let Some(parent) = node.parent() {
            if parent.kind() == "decorated_definition" {
                start = parent.start_byte();
            }
        }
    } else if lang == Lang::Rust {
        let mut prev = node.prev_sibling();
        while let Some(sib) = prev {
            if sib.kind() == "attribute_item" || sib.kind() == "line_comment" {
                start = sib.start_byte();
                prev = sib.prev_sibling();
            } else {
                break;
            }
        }
    }

    let lo_line = line_index_for_byte(offsets, start.min(data_len.saturating_sub(1)));
    let hi_line = line_index_for_byte(
        offsets,
        end.saturating_sub(1)
            .max(start)
            .min(data_len.saturating_sub(1)),
    );
    (offsets[lo_line], line_end_byte(offsets, data_len, hi_line))
}

fn collect_calls(node: Node<'_>, lang: Lang, data: &[u8], out: &mut BTreeSet<String>) {
    let mut stack = vec![node];
    while let Some(cur) = stack.pop() {
        let kind = cur.kind();
        let is_call = match lang {
            Lang::Python => kind == "call",
            Lang::Rust => kind == "call_expression",
            Lang::JavaScript | Lang::TypeScript | Lang::Tsx => kind == "call_expression",
            Lang::Go => kind == "call_expression",
        };
        if is_call {
            if let Some(func) = cur.child_by_field_name("function") {
                let raw = match func.kind() {
                    "identifier" => node_text(func, data),
                    "attribute" => func
                        .child_by_field_name("attribute")
                        .map(|a| node_text(a, data))
                        .unwrap_or(""),
                    "field_expression" => func
                        .child_by_field_name("field")
                        .map(|a| node_text(a, data))
                        .unwrap_or(""),
                    "member_expression" => func
                        .child_by_field_name("property")
                        .map(|a| node_text(a, data))
                        .unwrap_or(""),
                    "selector_expression" => func
                        .child_by_field_name("field")
                        .map(|a| node_text(a, data))
                        .unwrap_or(""),
                    _ => "",
                };
                if raw.len() >= 3 && raw.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') {
                    out.insert(raw.to_owned());
                }
            }
        }
        for i in 0..cur.named_child_count() {
            if let Some(ch) = cur.named_child(i) {
                stack.push(ch);
            }
        }
    }
}

fn walk_node(node: Node<'_>, lang: Lang, data: &[u8], offsets: &[usize], info: &mut FileAstInfo) {
    let kind = node.kind();
    if is_scope_node(kind, lang) {
        let (left, right) = expand_with_decorators(node, lang, offsets, data.len());
        let name = scope_name(node, lang, data);
        if !name.is_empty() {
            info.scopes.push(DefScope { left, right, name });
        }
        if lang == Lang::Python {
            if let Some(body) = node.child_by_field_name("body") {
                if let Some(first) = body.named_child(0) {
                    if first.kind() == "expression_statement" {
                        if let Some(expr) = first.named_child(0) {
                            if expr.kind() == "string" {
                                info.doc_ranges.push((expr.start_byte(), expr.end_byte()));
                            }
                        }
                    }
                }
            }
        }
        if matches!(
            kind,
            "function_definition"
                | "function_item"
                | "function_declaration"
                | "method_definition"
                | "method_declaration"
        ) {
            let mut calls = BTreeSet::new();
            collect_calls(node, lang, data, &mut calls);
            if !calls.is_empty() {
                info.scope_calls.push(((left, right), calls));
            }
        }
    }
    for i in 0..node.named_child_count() {
        if let Some(ch) = node.named_child(i) {
            walk_node(ch, lang, data, offsets, info);
        }
    }
}

/// Expand a match `[start, end)` to its tightest enclosing AST scope (or section fallback),
/// enforcing exact complete-line UTF-8 bounds and `limit` bytes.
pub fn expand_code_section(
    label: &str,
    data: &[u8],
    start: usize,
    end: usize,
    ast_info: Option<&FileAstInfo>,
    limit: usize,
) -> Option<(String, usize, usize)> {
    if data.is_empty() || start >= data.len() {
        return None;
    }
    let offsets = line_offsets(data);

    // 1. Tightest enclosing AST scope (Python/Rust/JS/TS/TSX/Go).
    if let Some(info) = ast_info.filter(|i| i.has_ast) {
        let best = info
            .scopes
            .iter()
            .filter(|s| s.left <= start && start < s.right)
            .min_by_key(|s| s.right - s.left);
        if let Some(sc) = best {
            let (left, right) = if sc.right - sc.left <= limit {
                (sc.left, sc.right)
            } else {
                complete_line_window(data, &offsets, start, end, sc.left, sc.right, limit)?
            };
            return Some((label.to_owned(), left, right));
        }
    }

    // 2. Fallback: Markdown heading / YAML / TOML / INI or blank-line block.
    let (bound_left, bound_right) = fallback_section_bounds(label, data, &offsets, start);
    let (left, right) =
        complete_line_window(data, &offsets, start, end, bound_left, bound_right, limit)?;
    Some((label.to_owned(), left, right))
}

fn fallback_section_bounds(
    label: &str,
    data: &[u8],
    offsets: &[usize],
    start: usize,
) -> (usize, usize) {
    let ext = Path::new(label)
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase())
        .unwrap_or_default();
    let is_md = ext == "md" || ext == "txt";
    let is_ini = ext == "toml" || ext == "ini" || ext == "cfg";
    let idx = line_index_for_byte(offsets, start.min(data.len().saturating_sub(1)));

    let is_boundary = |line_i: usize| -> bool {
        let l = offsets[line_i];
        let r = line_end_byte(offsets, data.len(), line_i);
        let text = &data[l..r];
        let trimmed = text
            .iter()
            .copied()
            .skip_while(|b| b.is_ascii_whitespace())
            .collect::<Vec<_>>();
        if is_md {
            trimmed.starts_with(b"#")
        } else if is_ini {
            trimmed.starts_with(b"[") && trimmed.contains(&b']')
        } else {
            trimmed.is_empty()
        }
    };

    let mut lo = idx;
    while lo > 0 && !is_boundary(lo) {
        lo -= 1;
    }
    let mut hi = idx + 1;
    while hi < offsets.len() && !is_boundary(hi) {
        hi += 1;
    }
    (
        offsets[lo],
        line_end_byte(offsets, data.len(), hi.saturating_sub(1)),
    )
}

pub fn in_ranges(ranges: &[(usize, usize)], pos: usize) -> bool {
    ranges.iter().any(|&(l, r)| l <= pos && pos < r)
}

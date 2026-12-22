use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::time::{Duration, Instant};

use rayon::prelude::*;
use serde::Serialize;

use crate::ast::{
    expand_code_section, in_ranges, is_ast_supported, is_python_label, parse_file_ast, FileAstInfo,
    CODE_LIMIT,
};
use crate::git::sha256_hex;

const STOP_WORDS: &[&str] = &[
    "a", "the", "of", "in", "to", "for", "is", "and", "how", "does", "what", "this", "on", "with",
    "from", "where", "when", "which", "that", "are", "was", "were", "can", "will",
];
const NONCURRENT_WORDS: &[&str] = &[
    "archive",
    "archived",
    "backup",
    "deprecated",
    "legacy",
    "old",
    "retired",
    "superseded",
];
const HOP_COMMON_NAMES: &[&str] = &[
    "len",
    "str",
    "int",
    "float",
    "bool",
    "dict",
    "list",
    "set",
    "tuple",
    "print",
    "range",
    "enumerate",
    "zip",
    "map",
    "filter",
    "sorted",
    "reversed",
    "min",
    "max",
    "sum",
    "any",
    "all",
    "isinstance",
    "getattr",
    "setattr",
    "hasattr",
    "get",
    "items",
    "keys",
    "values",
    "append",
    "extend",
    "update",
    "pop",
    "add",
    "remove",
    "join",
    "split",
    "strip",
    "lower",
    "upper",
    "replace",
    "format",
    "encode",
    "decode",
    "read",
    "write",
    "close",
    "open",
    "unwrap",
    "clone",
    "from",
    "into",
    "new",
    "default",
    "iter",
    "collect",
    "push",
    "insert",
    "contains",
];
const PROMPT_MARKERS: &[&str] = &[
    "<|im_start|>",
    "<|im_end|>",
    "<|endoftext|>",
    "<|eot_id|>",
    "<|start_header_id|>",
    "<|end_header_id|>",
    "<|system|>",
    "<|user|>",
    "<|assistant|>",
    "[/INST]",
    "[INST]",
];

const HOP_SEED_LIMIT: usize = 4;
const HOP_MAX_NEW_PER_SEED: usize = 3;
const HOP_MAX_NEW_TOTAL: usize = 6;
const HOP_MAX_FILES: usize = 64;
const HOP_MAX_TOTAL_BYTES: usize = 1_048_576;
const OVERLAP_DEDUP_RATIO: f64 = 0.60;
const MAX_WIRE_BYTES: usize = 32_768;
const MAX_RECORDS: usize = 6;
const MAX_CANDIDATES: usize = 256;

#[derive(Debug, Clone, Serialize)]
pub struct ExcerptRecord {
    pub label: String,
    pub start: usize,
    pub end: usize,
    pub text: String,
    pub sha256: String,
    pub manifest: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct QueryResponse {
    pub untrusted_repository_data: bool,
    pub status: &'static str,
    pub records: Vec<ExcerptRecord>,
}

fn is_word_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

fn extract_words(data: &[u8]) -> Vec<&str> {
    let mut out = Vec::new();
    let mut i = 0;
    while i < data.len() {
        let b = data[i];
        if b.is_ascii_alphabetic() || b == b'_' {
            let start = i;
            i += 1;
            while i < data.len() && is_word_char(data[i]) {
                i += 1;
            }
            if i - start <= 64 {
                if let Ok(s) = std::str::from_utf8(&data[start..i]) {
                    out.push(s);
                }
            }
        } else {
            i += 1;
        }
    }
    out
}

fn is_ident_signal(word: &str) -> bool {
    if word.contains('_') {
        return true;
    }
    let bytes = word.as_bytes();
    for w in bytes.windows(2) {
        if w[0].is_ascii_lowercase() && w[1].is_ascii_uppercase() {
            return true;
        }
    }
    bytes.iter().any(|b| b.is_ascii_digit())
}

fn is_all_upper(word: &str) -> bool {
    let mut has_alpha = false;
    for b in word.bytes() {
        if b.is_ascii_alphabetic() {
            has_alpha = true;
            if !b.is_ascii_uppercase() {
                return false;
            }
        }
    }
    has_alpha
}

pub fn v5_query_terms(question: &str) -> (Vec<String>, BTreeSet<String>) {
    let raw = question.as_bytes();
    let mut dotted = BTreeSet::new();
    let mut called = BTreeSet::new();

    // Find dotted identifiers (e.g. pkg.filters.include)
    let mut i = 0;
    while i < raw.len() {
        if raw[i].is_ascii_alphabetic() || raw[i] == b'_' {
            let start = i;
            let mut dots = 0usize;
            while i < raw.len() && (is_word_char(raw[i]) || raw[i] == b'.') {
                if raw[i] == b'.' {
                    dots += 1;
                }
                i += 1;
            }
            if dots > 0 {
                if let Ok(seg) = std::str::from_utf8(&raw[start..i]) {
                    for part in seg.split('.') {
                        let pl = part.to_ascii_lowercase();
                        if part.len() >= 2 && part.len() <= 64 && !STOP_WORDS.contains(&pl.as_str())
                        {
                            dotted.insert(part.to_owned());
                        }
                    }
                }
            }
        } else {
            i += 1;
        }
    }

    // Find function calls: ident(
    i = 0;
    while i < raw.len() {
        if raw[i].is_ascii_alphabetic() || raw[i] == b'_' {
            let start = i;
            i += 1;
            while i < raw.len() && is_word_char(raw[i]) {
                i += 1;
            }
            let end = i;
            let mut j = i;
            while j < raw.len() && raw[j].is_ascii_whitespace() {
                j += 1;
            }
            if j < raw.len() && raw[j] == b'(' && end - start >= 2 && end - start <= 64 {
                if let Ok(name) = std::str::from_utf8(&raw[start..end]) {
                    let nl = name.to_ascii_lowercase();
                    if !STOP_WORDS.contains(&nl.as_str()) {
                        called.insert(name.to_owned());
                    }
                }
            }
        } else {
            i += 1;
        }
    }

    let mut ordered = Vec::new();
    let mut seen = BTreeSet::new();
    for w in extract_words(raw) {
        let wl = w.to_ascii_lowercase();
        if STOP_WORDS.contains(&wl.as_str()) {
            continue;
        }
        if seen.insert(w.to_owned()) {
            ordered.push(w.to_owned());
        }
    }

    // Stable priority sort: dotted/called (0) -> symbol (1) -> word (2).
    ordered.sort_by_key(|w| {
        if dotted.contains(w) || called.contains(w) {
            0u8
        } else if is_all_upper(w) || is_ident_signal(w) {
            1u8
        } else {
            2u8
        }
    });
    ordered.truncate(32);

    let term_set: BTreeSet<String> = ordered.iter().cloned().collect();
    let mut signals = BTreeSet::new();
    for w in &ordered {
        if dotted.contains(w) || called.contains(w) || w.contains('_') || is_ident_signal(w) {
            signals.insert(w.to_ascii_lowercase());
        }
    }
    // Also detect backticked symbols.
    let mut inside = false;
    let mut bstart = 0;
    for (idx, &b) in raw.iter().enumerate() {
        if b == b'`' {
            if inside {
                if let Ok(tok) = std::str::from_utf8(&raw[bstart..idx]) {
                    let tl = tok.to_ascii_lowercase();
                    if term_set.iter().any(|t| t.eq_ignore_ascii_case(tok)) {
                        signals.insert(tl);
                    }
                }
                inside = false;
            } else {
                inside = true;
                bstart = idx + 1;
            }
        }
    }

    (ordered, signals)
}

fn is_declaration_line(line: &str, term: &str) -> bool {
    let trimmed = line.trim_start();
    for prefix in [
        "def ",
        "async def ",
        "class ",
        "fn ",
        "pub fn ",
        "pub(crate) fn ",
        "async fn ",
        "pub async fn ",
        "struct ",
        "pub struct ",
        "enum ",
        "pub enum ",
        "trait ",
        "pub trait ",
        "impl ",
        "function ",
        "export function ",
        "export async function ",
        "class ",
        "export class ",
        "interface ",
        "export interface ",
        "type ",
        "pub type ",
        "func ",
        "const ",
        "pub const ",
    ] {
        if let Some(rest) = trimmed.strip_prefix(prefix) {
            let ident_end = rest
                .find(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
                .unwrap_or(rest.len());
            if &rest[..ident_end] == term {
                return true;
            }
        }
    }
    false
}

struct LineHit {
    score: f64,
    defined: bool,
    label: String,
    start: usize,
    end: usize,
}

fn overlaps_heavily(
    chosen: &[(String, usize, usize)],
    label: &str,
    left: usize,
    right: usize,
) -> bool {
    let span = right.saturating_sub(left);
    if span == 0 {
        return true;
    }
    for (cl, l, r) in chosen {
        if cl != label {
            continue;
        }
        let ov = right.min(*r).saturating_sub(left.max(*l));
        if ov == 0 {
            continue;
        }
        let min_span = span.min(r.saturating_sub(*l));
        if min_span > 0 && (ov as f64) / (min_span as f64) >= OVERLAP_DEDUP_RATIO {
            return true;
        }
    }
    false
}

fn noncurrent(label: &str, data: &[u8], left: usize, requested_lc: &BTreeSet<String>) -> bool {
    let slice_end = data.len().min(left.saturating_add(256));
    let first_line = data[left..slice_end]
        .split(|&b| b == b'\n')
        .next()
        .unwrap_or(&[]);
    let trimmed = first_line
        .iter()
        .copied()
        .skip_while(|b| b.is_ascii_whitespace())
        .collect::<Vec<_>>();
    let header_words = if matches!(trimmed.first(), Some(b'#' | b'[' | b';' | b'/')) {
        extract_words(&trimmed)
    } else {
        Vec::new()
    };
    for w in extract_words(label.as_bytes())
        .into_iter()
        .chain(header_words)
    {
        let wl = w.to_ascii_lowercase();
        if NONCURRENT_WORDS.contains(&wl.as_str()) && !requested_lc.contains(&wl) {
            return true;
        }
    }
    false
}

fn line_weight(
    data: &[u8],
    start: usize,
    end: usize,
    doc_ranges: &[(usize, usize)],
    is_reexport: bool,
    is_init_py: bool,
) -> (f64, bool) {
    let mut weight = 1.0;
    let mut is_code = true;
    if in_ranges(doc_ranges, start) {
        weight *= 0.35;
        is_code = false;
    } else {
        let trimmed = data[start..end]
            .iter()
            .copied()
            .skip_while(|b| b.is_ascii_whitespace())
            .collect::<Vec<_>>();
        if trimmed.starts_with(b"#") || trimmed.starts_with(b"//") {
            weight *= 0.55;
            is_code = false;
        }
    }
    if is_reexport {
        weight *= 0.35;
    }
    if is_init_py {
        weight *= 0.50;
    }
    (weight, is_code)
}

fn wire_size(manifest: &str, records: &[ExcerptRecord]) -> usize {
    #[derive(Serialize)]
    struct Wire<'a> {
        epoch: u64,
        expires: u64,
        manifest: &'a str,
        nonce: &'static str,
        records: &'a [ExcerptRecord],
    }
    serde_json::to_vec(&Wire {
        epoch: 1,
        expires: 0,
        manifest,
        nonce: "00000000000000000000000000000000",
        records,
    })
    .map(|b| b.len())
    .unwrap_or(usize::MAX)
}

pub fn search_v5(
    files: &BTreeMap<String, Vec<u8>>,
    manifest: &str,
    question: &str,
    timeout_ms: u64,
) -> Result<QueryResponse, String> {
    if question.len() > 8192 || question.trim().is_empty() {
        return Err("invalid_query".to_owned());
    }
    let deadline = Instant::now() + Duration::from_millis(timeout_ms.clamp(50, 1500));
    let (terms, signals) = v5_query_terms(question);
    if terms.is_empty() {
        return Ok(QueryResponse {
            untrusted_repository_data: true,
            status: "missing",
            records: Vec::new(),
        });
    }
    let term_lc: BTreeSet<String> = terms.iter().map(|t| t.to_ascii_lowercase()).collect();
    let has_non_init_py = files
        .keys()
        .any(|k| is_python_label(k) && !k.ends_with("/__init__.py") && k != "__init__.py");

    type LineTerms = (usize, usize, Vec<String>);
    type ParsedFileLines = (String, Vec<LineTerms>, BTreeSet<String>);

    // Step 1: Parallel per-file DF counting + line extraction.
    let file_items: Vec<(&String, &Vec<u8>)> = files.iter().collect();
    let parsed_lines: Vec<ParsedFileLines> = file_items
        .par_iter()
        .map(|(label, data)| {
            let path_words: BTreeSet<String> = extract_words(label.as_bytes())
                .into_iter()
                .map(|w| w.to_owned())
                .collect();
            let mut lines = Vec::new();
            let mut start = 0usize;
            while start < data.len() {
                let end = data[start..]
                    .iter()
                    .position(|&b| b == b'\n')
                    .map(|p| start + p + 1)
                    .unwrap_or(data.len());
                if end - start <= CODE_LIMIT {
                    let line_words: Vec<String> = extract_words(&data[start..end])
                        .into_iter()
                        .filter(|w| term_lc.contains(&w.to_ascii_lowercase()))
                        .map(|w| w.to_owned())
                        .collect();
                    if !line_words.is_empty() || start == 0 {
                        let mut uniq = line_words;
                        uniq.sort();
                        uniq.dedup();
                        lines.push((start, end, uniq));
                    }
                }
                start = end;
            }
            ((*label).clone(), lines, path_words)
        })
        .collect();

    if Instant::now() >= deadline {
        return Err("deadline".to_owned());
    }

    let total_lines: usize = parsed_lines.iter().map(|(_, ls, _)| ls.len()).sum();
    let mut df: HashMap<String, usize> = HashMap::new();
    for (_, lines, _) in &parsed_lines {
        for (_, _, ws) in lines {
            for w in ws {
                *df.entry(w.to_ascii_lowercase()).or_insert(0) += 1;
            }
        }
    }

    let mut term_weights: HashMap<String, f64> = HashMap::new();
    for t in &terms {
        let tl = t.to_ascii_lowercase();
        let occ = *df.get(&tl).unwrap_or(&0);
        let mult = if signals.contains(&tl) { 3.0 } else { 1.0 };
        let w = ((total_lines + 1) as f64 / (occ + 1) as f64).ln() * mult;
        term_weights.insert(tl, w);
    }

    // Step 2: Score lines in parallel.
    let mut hits: Vec<LineHit> = parsed_lines
        .par_iter()
        .flat_map_iter(|(label, lines, path_words)| {
            let data = &files[label];
            let path_bonus: f64 = path_words
                .iter()
                .filter_map(|pw| {
                    let pl = pw.to_ascii_lowercase();
                    if term_lc.contains(&pl) {
                        term_weights.get(&pl).copied()
                    } else {
                        None
                    }
                })
                .sum::<f64>()
                * 0.5;
            let mut local = Vec::new();
            for (start, end, ws) in lines {
                if ws.is_empty() && path_bonus <= 0.0 {
                    continue;
                }
                let line_str = std::str::from_utf8(&data[*start..*end]).unwrap_or("");
                let mut sc = path_bonus;
                let mut defined = false;
                let mut seen_lc = BTreeSet::new();
                for w in ws {
                    let wl = w.to_ascii_lowercase();
                    if !seen_lc.insert(wl.clone()) {
                        continue;
                    }
                    let tw = *term_weights.get(&wl).unwrap_or(&0.0);
                    sc += tw;
                    if is_declaration_line(line_str, w) {
                        defined = true;
                        sc += tw;
                    }
                }
                if sc > 0.0 {
                    local.push(LineHit {
                        score: sc,
                        defined,
                        label: label.clone(),
                        start: *start,
                        end: *end,
                    });
                }
            }
            local
        })
        .collect();

    hits.sort_by(|a, b| {
        b.score
            .partial_cmp(&a.score)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| b.defined.cmp(&a.defined))
            .then_with(|| a.label.cmp(&b.label))
            .then_with(|| a.start.cmp(&b.start))
    });
    hits.truncate(MAX_CANDIDATES);

    if Instant::now() >= deadline {
        return Err("deadline".to_owned());
    }

    // Step 3: Parallel tree-sitter AST parsing ONLY for hit files (plus hop candidates if bounded).
    let mut ast_needed: BTreeSet<String> = hits
        .iter()
        .map(|h| h.label.clone())
        .filter(|l| is_ast_supported(l))
        .collect();
    let hop_labels: Vec<String> = files
        .keys()
        .filter(|k| is_ast_supported(k))
        .cloned()
        .collect();
    let hop_total_bytes: usize = hop_labels.iter().map(|k| files[k].len()).sum();
    let do_hop = !hop_labels.is_empty()
        && hop_labels.len() <= HOP_MAX_FILES
        && hop_total_bytes <= HOP_MAX_TOTAL_BYTES;
    if do_hop {
        for lbl in &hop_labels {
            ast_needed.insert(lbl.clone());
        }
    }

    let ast_cache: HashMap<String, FileAstInfo> = ast_needed
        .into_par_iter()
        .map(|lbl| {
            let info = parse_file_ast(&lbl, &files[&lbl]);
            (lbl, info)
        })
        .collect();

    if Instant::now() >= deadline {
        return Err("deadline".to_owned());
    }

    // Step 4: Expand hits to enclosing AST sections and aggregate.
    struct AggEntry {
        best: f64,
        best_line: (usize, usize),
        all_lines: BTreeSet<usize>,
        code_lines: BTreeSet<usize>,
        sig_hits: BTreeSet<String>,
    }
    let mut agg: BTreeMap<(String, usize, usize), AggEntry> = BTreeMap::new();
    for hit in &hits {
        let data = &files[&hit.label];
        let Some(window) = expand_code_section(
            &hit.label,
            data,
            hit.start,
            hit.end,
            ast_cache.get(&hit.label),
            CODE_LIMIT,
        ) else {
            continue;
        };
        let (weight, is_code) = if let Some(info) = ast_cache.get(&hit.label) {
            let is_init = has_non_init_py
                && (hit.label.ends_with("/__init__.py") || hit.label == "__init__.py");
            line_weight(
                data,
                hit.start,
                hit.end,
                &info.doc_ranges,
                info.is_reexport,
                is_init,
            )
        } else {
            (1.0, true)
        };
        let mag = hit.score.max(0.0) * weight;
        let entry = agg.entry(window).or_insert_with(|| AggEntry {
            best: mag,
            best_line: (hit.start, hit.end),
            all_lines: BTreeSet::new(),
            code_lines: BTreeSet::new(),
            sig_hits: BTreeSet::new(),
        });
        if mag > entry.best {
            entry.best = mag;
            entry.best_line = (hit.start, hit.end);
        }
        entry.all_lines.insert(hit.start);
        if is_code {
            entry.code_lines.insert(hit.start);
        }
        if !signals.is_empty() {
            for w in extract_words(&data[hit.start..hit.end]) {
                let wl = w.to_ascii_lowercase();
                if signals.contains(&wl) {
                    entry.sig_hits.insert(wl);
                }
            }
        }
    }

    let mut scores: BTreeMap<(String, usize, usize), f64> = BTreeMap::new();
    let mut best_hit: HashMap<(String, usize, usize), (usize, usize)> = HashMap::new();
    for (win, entry) in agg {
        let extra_code = entry.code_lines.len().saturating_sub(1) as f64;
        let extra_all = entry.all_lines.len().saturating_sub(1) as f64;
        let extra_sigs = entry.sig_hits.len().saturating_sub(1) as f64;
        let mut sc = entry.best
            * (1.0
                + 0.22 * extra_code.ln_1p()
                + 0.05 * (extra_all - extra_code).max(0.0).ln_1p()
                + 0.15 * extra_sigs);
        if noncurrent(&win.0, &files[&win.0], win.1, &term_lc) {
            sc *= 0.25;
        }
        best_hit.insert(win.clone(), entry.best_line);
        scores.insert(win, sc);
    }

    // Step 5: Bounded 1-hop AST callee boost across Python/Rust/JS/TS/Go.
    if do_hop && !scores.is_empty() {
        let mut global_defs: HashMap<String, Vec<(String, usize, usize)>> = HashMap::new();
        for lbl in &hop_labels {
            if let Some(info) = ast_cache.get(lbl) {
                for d in &info.scopes {
                    if d.name.len() < 3 || HOP_COMMON_NAMES.contains(&d.name.as_str()) {
                        continue;
                    }
                    global_defs.entry(d.name.clone()).or_default().push((
                        lbl.clone(),
                        d.left,
                        d.right,
                    ));
                }
            }
        }

        let mut ordered_scores: Vec<((String, usize, usize), f64)> =
            scores.iter().map(|(k, v)| (k.clone(), *v)).collect();
        ordered_scores.sort_by(|a, b| {
            b.1.partial_cmp(&a.1)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.0.cmp(&b.0))
        });

        let mut seeds = Vec::new();
        for (win, _) in &ordered_scores {
            if overlaps_heavily(&seeds, &win.0, win.1, win.2) {
                continue;
            }
            seeds.push(win.clone());
            if seeds.len() >= HOP_SEED_LIMIT {
                break;
            }
        }

        let mut bonus_add: BTreeMap<(String, usize, usize), f64> = BTreeMap::new();
        let mut total_new = 0usize;
        for (rank_idx, seed_win) in seeds.iter().enumerate() {
            let (s_label, s_left, s_right) = seed_win;
            if noncurrent(s_label, &files[s_label], *s_left, &term_lc) {
                continue;
            }
            let Some(info) = ast_cache.get(s_label) else {
                continue;
            };
            if info.is_reexport {
                continue;
            }
            let seed_score = *scores.get(seed_win).unwrap_or(&0.0);
            let decay = 1.0 / (1.0 + 0.25 * rank_idx as f64);
            let seed_dir = s_label.rsplit_once('/').map(|x| x.0).unwrap_or("");
            let hit_pos = best_hit.get(seed_win).map(|x| x.0).unwrap_or(*s_left);

            let mut call_scopes: Vec<(usize, &BTreeSet<String>)> = info
                .scope_calls
                .iter()
                .filter(|((cs, ce), _)| {
                    (*cs <= hit_pos && hit_pos < *ce && ce.saturating_sub(*cs) <= CODE_LIMIT * 4)
                        || (*s_left <= *cs && *cs < *s_right)
                })
                .map(|((cs, ce), names)| (ce.saturating_sub(*cs), names))
                .collect();
            call_scopes.sort_by_key(|x| x.0);
            let mut called = BTreeSet::new();
            if let Some(&(min_span, _)) = call_scopes.first() {
                for (span, names) in call_scopes {
                    if span <= min_span.max(CODE_LIMIT) {
                        for n in names {
                            called.insert(n.clone());
                        }
                    }
                }
            }

            let mut cands = Vec::new();
            for sym in called {
                let Some(defs) = global_defs.get(&sym) else {
                    continue;
                };
                if defs.len() > 2 {
                    continue;
                }
                let is_priv = sym.starts_with('_');
                let in_query = term_lc.contains(&sym.to_ascii_lowercase());
                for (t_label, t_left, t_right) in defs {
                    let same_file = t_label == s_label;
                    let same_dir = t_label.rsplit_once('/').map(|x| x.0).unwrap_or("") == seed_dir;
                    if !(same_file || same_dir || in_query || defs.len() == 1) {
                        continue;
                    }
                    let prio = if same_file && is_priv {
                        0u8
                    } else if in_query && defs.len() == 1 {
                        1
                    } else if same_dir && is_priv && defs.len() == 1 {
                        2
                    } else if same_file {
                        3
                    } else {
                        4
                    };
                    if prio <= 3 || (defs.len() == 1 && same_dir) {
                        cands.push((prio, defs.len(), t_label.clone(), *t_left, *t_right));
                    }
                }
            }
            cands.sort();

            let mut new_for_seed = 0usize;
            let mut seen_targets = BTreeSet::new();
            for (prio, n_defs, t_label, t_left, t_right) in cands {
                let t_data = &files[&t_label];
                let Some(t_win) = expand_code_section(
                    &t_label,
                    t_data,
                    t_left,
                    t_right.min(t_left + 1),
                    ast_cache.get(&t_label),
                    CODE_LIMIT,
                ) else {
                    continue;
                };
                if &t_win == seed_win || !seen_targets.insert(t_win.clone()) {
                    continue;
                }
                if noncurrent(&t_label, t_data, t_win.1, &term_lc) {
                    continue;
                }
                let is_new = !scores.contains_key(&t_win);
                if is_new
                    && (new_for_seed >= HOP_MAX_NEW_PER_SEED || total_new >= HOP_MAX_NEW_TOTAL)
                {
                    continue;
                }
                let factor = match prio {
                    0 => 0.62,
                    1 => 0.56,
                    2 => 0.54,
                    3 => {
                        if n_defs == 1 {
                            0.50
                        } else {
                            0.35
                        }
                    }
                    _ => 0.25,
                };
                let b = seed_score * factor * decay;
                let prev = *bonus_add.get(&t_win).unwrap_or(&0.0);
                bonus_add.insert(t_win, prev.max(b) + 0.15 * prev.min(b));
                if is_new {
                    new_for_seed += 1;
                    total_new += 1;
                }
            }
        }

        let top_seed_score = ordered_scores.first().map(|x| x.1).unwrap_or(0.0);
        for (win, b) in bonus_add {
            let capped = if top_seed_score > 0.0 {
                b.min(top_seed_score * 0.85)
            } else {
                b
            };
            *scores.entry(win).or_insert(0.0) += capped;
        }
    }

    // Step 6: Sort, overlap-deduplicate, enforce prompt-marker & 32 KiB wire cap.
    let mut final_order: Vec<((String, usize, usize), f64)> = scores.into_iter().collect();
    final_order.sort_by(|a, b| {
        b.1.partial_cmp(&a.1)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| a.0.cmp(&b.0))
    });

    let mut chosen_spans: Vec<(String, usize, usize)> = Vec::new();
    let mut records: Vec<ExcerptRecord> = Vec::new();
    for ((label, left, right), _) in final_order {
        if overlaps_heavily(&chosen_spans, &label, left, right) {
            continue;
        }
        let data = &files[&label];
        if left >= right || right > data.len() || right - left > CODE_LIMIT {
            continue;
        }
        let chunk = &data[left..right];
        let Ok(text) = std::str::from_utf8(chunk) else {
            continue;
        };
        if PROMPT_MARKERS
            .iter()
            .any(|m| text.contains(m) || label.contains(m))
        {
            continue;
        }
        let rec = ExcerptRecord {
            label: label.clone(),
            start: left,
            end: right,
            text: text.to_owned(),
            sha256: sha256_hex(chunk),
            manifest: manifest.to_owned(),
        };
        records.push(rec);
        if wire_size(manifest, &records) <= MAX_WIRE_BYTES {
            chosen_spans.push((label, left, right));
            if records.len() >= MAX_RECORDS {
                break;
            }
        } else {
            records.pop();
        }
    }

    let status = if records.is_empty() {
        "missing"
    } else {
        "matched"
    };
    Ok(QueryResponse {
        untrusted_repository_data: true,
        status,
        records,
    })
}

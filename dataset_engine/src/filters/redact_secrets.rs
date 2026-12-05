//! Deterministic pure-Rust secret scanner and redactor (matches Python engine).

use crate::filters::FilterOutcome;
use crate::ir::IrSession;
use serde_json::Value;

const PEM_BEGIN_PREFIX: &str = "-----BEGIN ";
const PEM_KEY_SUFFIX: &str = "PRIVATE KEY-----";
const PEM_KEY_BLOCK_SUFFIX: &str = "PRIVATE KEY BLOCK-----";
const PEM_END_PREFIX: &str = "-----END ";

fn find_pem_marker_end(haystack: &str, start: usize) -> Option<usize> {
    let sub = &haystack[start..];
    let mut best: Option<usize> = None;
    for suffix in [PEM_KEY_SUFFIX, PEM_KEY_BLOCK_SUFFIX] {
        if let Some(rel) = sub.find(suffix) {
            let candidate = start + rel + suffix.len();
            best = Some(best.map_or(candidate, |cur| cur.min(candidate)));
        }
    }
    best
}

fn is_left_boundary(bytes: &[u8], idx: usize) -> bool {
    if idx == 0 {
        return true;
    }
    let prev = bytes[idx - 1];
    !(prev.is_ascii_alphanumeric() || prev == b'_')
}

fn is_openai_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_' || b == b'-'
}

fn is_alnum_underscore(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

fn is_slack_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'-'
}

fn is_bearer_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'~' | b'+' | b'/' | b'=' | b'-')
}

fn redact_pem_blocks(input: &str) -> (String, bool) {
    if !input.contains(PEM_BEGIN_PREFIX) {
        return (input.to_string(), false);
    }
    let mut out = String::with_capacity(input.len());
    let mut changed = false;
    let mut i = 0usize;

    while let Some(rel_begin) = input[i..].find(PEM_BEGIN_PREFIX) {
        let begin_idx = i + rel_begin;
        let after_begin = begin_idx + PEM_BEGIN_PREFIX.len();
        let Some(header_end) = find_pem_marker_end(input, after_begin) else {
            out.push_str(&input[i..]);
            return (out, changed);
        };
        if input[after_begin..header_end].contains('\n') {
            out.push_str(&input[i..after_begin]);
            i = after_begin;
            continue;
        }
        let Some(rel_end_prefix) = input[header_end..].find(PEM_END_PREFIX) else {
            out.push_str(&input[i..]);
            return (out, changed);
        };
        let end_prefix = header_end + rel_end_prefix;
        let after_end = end_prefix + PEM_END_PREFIX.len();
        let Some(footer_end) = find_pem_marker_end(input, after_end) else {
            out.push_str(&input[i..]);
            return (out, changed);
        };
        if input[after_end..footer_end].contains('\n') {
            out.push_str(&input[i..after_begin]);
            i = after_begin;
            continue;
        }
        out.push_str(&input[i..begin_idx]);
        out.push_str("[REDACTED:PRIVATE_KEY]");
        changed = true;
        i = footer_end;
    }

    out.push_str(&input[i..]);
    (out, changed)
}

fn match_token_at(s: &str, i: usize) -> Option<(usize, &'static str)> {
    let bytes = s.as_bytes();
    if !is_left_boundary(bytes, i) {
        return None;
    }
    let rest = &s[i..];

    if rest.starts_with("github_pat_") {
        let mut end = i + "github_pat_".len();
        while end < bytes.len() && is_alnum_underscore(bytes[end]) {
            end += 1;
        }
        if end - (i + "github_pat_".len()) >= 20 {
            return Some((end, "[REDACTED:GITHUB_TOKEN]"));
        }
    }

    for gh_prefix in ["ghp_", "gho_", "ghu_", "ghs_", "ghr_"] {
        if rest.starts_with(gh_prefix) {
            let mut end = i + gh_prefix.len();
            while end < bytes.len() && bytes[end].is_ascii_alphanumeric() {
                end += 1;
            }
            if end - (i + gh_prefix.len()) >= 20 {
                return Some((end, "[REDACTED:GITHUB_TOKEN]"));
            }
        }
    }

    if rest.starts_with("sk-") {
        let mut end = i + "sk-".len();
        while end < bytes.len() && is_openai_char(bytes[end]) {
            end += 1;
        }
        if end - (i + "sk-".len()) >= 20 {
            return Some((end, "[REDACTED:OPENAI_KEY]"));
        }
    }

    if rest.starts_with("hf_") {
        let mut end = i + "hf_".len();
        while end < bytes.len() && bytes[end].is_ascii_alphanumeric() {
            end += 1;
        }
        if end - (i + "hf_".len()) >= 20 {
            return Some((end, "[REDACTED:HF_TOKEN]"));
        }
    }

    if rest.starts_with("AKIA") && i + 20 <= bytes.len() {
        let body_ok = bytes[i + 4..i + 20]
            .iter()
            .all(|b| b.is_ascii_uppercase() || b.is_ascii_digit());
        let right_ok = i + 20 == bytes.len() || !is_alnum_underscore(bytes[i + 20]);
        if body_ok && right_ok {
            return Some((i + 20, "[REDACTED:AWS_KEY]"));
        }
    }

    if rest.starts_with("xox")
        && bytes.len() >= i + 5
        && matches!(bytes[i + 3], b'b' | b'a' | b'p' | b'r' | b's')
        && bytes[i + 4] == b'-'
    {
        let mut end = i + 5;
        while end < bytes.len() && is_slack_char(bytes[end]) {
            end += 1;
        }
        if end - (i + 5) >= 10 {
            return Some((end, "[REDACTED:SLACK_TOKEN]"));
        }
    }

    if bytes.len() >= i + 7 && bytes[i..i + 7].eq_ignore_ascii_case(b"bearer ") {
        let mut tok_start = i + 7;
        while tok_start < bytes.len() && matches!(bytes[tok_start], b' ' | b'\t') {
            tok_start += 1;
        }
        let after = &s[tok_start..];
        if !after.starts_with("[REDACTED:") {
            let mut end = tok_start;
            while end < bytes.len() && is_bearer_char(bytes[end]) {
                end += 1;
            }
            if end - tok_start >= 16 {
                return Some((end, "Bearer [REDACTED:BEARER_TOKEN]"));
            }
        }
    }

    None
}

pub fn redact_text(input: &str) -> (String, bool) {
    let (after_pem, pem_changed) = redact_pem_blocks(input);
    let mut out = String::with_capacity(after_pem.len());
    let mut changed = pem_changed;
    let mut last_copied = 0usize;
    let mut i = 0usize;
    let bytes = after_pem.as_bytes();

    while i < bytes.len() {
        let maybe = match bytes[i] {
            b'g' | b's' | b'h' | b'A' | b'x' | b'B' | b'b' => match_token_at(&after_pem, i),
            _ => None,
        };
        if let Some((end, replacement)) = maybe {
            out.push_str(&after_pem[last_copied..i]);
            out.push_str(replacement);
            changed = true;
            last_copied = end;
            i = end;
        } else {
            let ch_len = after_pem[i..]
                .chars()
                .next()
                .map(|c| c.len_utf8())
                .unwrap_or(1);
            i += ch_len;
        }
    }

    if !changed {
        return (input.to_string(), false);
    }
    out.push_str(&after_pem[last_copied..]);
    (out, true)
}

fn redact_value(val: &mut Value) -> bool {
    match val {
        Value::String(s) => {
            let (redacted, changed) = redact_text(s);
            if changed {
                *s = redacted;
            }
            changed
        }
        Value::Array(items) => {
            let mut changed = false;
            for item in items {
                if redact_value(item) {
                    changed = true;
                }
            }
            changed
        }
        Value::Object(map) => {
            let mut changed = false;
            for v in map.values_mut() {
                if redact_value(v) {
                    changed = true;
                }
            }
            changed
        }
        _ => false,
    }
}

pub fn apply(_config: &Value, mut session: IrSession) -> FilterOutcome {
    let mut any_redacted = false;

    for msg in &mut session.messages {
        let (new_content, changed_c) = redact_text(&msg.content);
        if changed_c {
            msg.content = new_content;
            any_redacted = true;
        }
        if let Some(rc) = &mut msg.reasoning_content {
            let (new_rc, changed_r) = redact_text(rc);
            if changed_r {
                *rc = new_rc;
                any_redacted = true;
            }
        }
        for tc in &mut msg.tool_calls {
            if redact_value(&mut tc.function.arguments) {
                any_redacted = true;
            }
        }
    }

    if let Some(rejected) = &mut session.metadata.rejected_response {
        let (new_rej, changed_rej) = redact_text(rejected);
        if changed_rej {
            *rejected = new_rej;
            any_redacted = true;
        }
    }

    if any_redacted && !session.metadata.filter_tags.iter().any(|t| t == "redacted:secrets") {
        session.metadata.filter_tags.push("redacted:secrets".to_string());
    }

    FilterOutcome::Keep {
        session,
        turns_dropped: 0,
    }
}

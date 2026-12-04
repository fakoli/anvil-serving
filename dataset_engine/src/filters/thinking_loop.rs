//! GLM-5.3 thinking-loop detector filter (`thinking_loop` v1.0.0).

use crate::filters::FilterOutcome;
use crate::ir::IrSession;
use flate2::write::ZlibEncoder;
use flate2::Compression;
use serde_json::Value;
use std::collections::HashSet;
use std::io::Write;

fn cfg_usize(cfg: &Value, key: &str, default: usize) -> usize {
    cfg.get(key)
        .and_then(|v| v.as_u64())
        .map(|n| n as usize)
        .unwrap_or(default)
}

fn cfg_f64(cfg: &Value, key: &str, default: f64) -> f64 {
    cfg.get(key).and_then(|v| v.as_f64()).unwrap_or(default)
}

fn zlib_compression_ratio(text: &str) -> f64 {
    let raw = text.as_bytes();
    if raw.is_empty() {
        return 1.0;
    }
    let mut enc = ZlibEncoder::new(Vec::new(), Compression::fast());
    if enc.write_all(raw).is_err() {
        return 1.0;
    }
    match enc.finish() {
        Ok(comp) => (comp.len() as f64) / (raw.len() as f64),
        Err(_) => 1.0,
    }
}

#[allow(clippy::too_many_arguments)]
fn detect_thinking_loop(
    thinking: &str,
    content: &str,
    finish_reason: Option<&str>,
    min_chars: usize,
    max_truncated_thinking_chars: usize,
    chunk_dup_threshold: f64,
    ngram_dup_threshold: f64,
    min_compression_ratio: f64,
) -> Option<&'static str> {
    if thinking.is_empty() {
        return None;
    }

    // Fast path for length/aborted with empty content without allocating chars vector.
    let is_truncated = matches!(finish_reason, Some("length") | Some("aborted"));
    if is_truncated && content.trim().is_empty() {
        return Some("length_exhausted_thinking");
    }

    let chars: Vec<char> = thinking.chars().collect();
    let tlen = chars.len();

    if is_truncated && tlen >= max_truncated_thinking_chars {
        return Some("length_exhausted_thinking");
    }

    if tlen < min_chars {
        return None;
    }

    // 1. 64-char sliding chunk repetition stepped by 32 chars (hash &[char] slices directly).
    if tlen > 64 {
        let mut total = 0usize;
        let mut uniq: HashSet<&[char]> = HashSet::new();
        let mut i = 0usize;
        while i + 64 < tlen {
            uniq.insert(&chars[i..i + 64]);
            total += 1;
            i += 32;
        }
        if total > 0 {
            let dup = 1.0 - (uniq.len() as f64) / (total as f64);
            if dup >= chunk_dup_threshold {
                return Some("chunk_repetition_loop");
            }
        }
    }

    // 2. Trailing 6-gram repetition on the last 3,000 chars.
    let tail_start = tlen.saturating_sub(3000);
    let tail: String = chars[tail_start..].iter().collect();
    let words: Vec<&str> = tail.split_whitespace().collect();
    if words.len() >= 6 {
        let total = words.len() - 5;
        let mut uniq: HashSet<[&str; 6]> = HashSet::with_capacity(total);
        for i in 0..total {
            uniq.insert([
                words[i],
                words[i + 1],
                words[i + 2],
                words[i + 3],
                words[i + 4],
                words[i + 5],
            ]);
        }
        let dup = 1.0 - (uniq.len() as f64) / (total as f64);
        if dup >= ngram_dup_threshold {
            return Some("tail_ngram_loop");
        }
    }

    // 3. Low-entropy zlib ratio.
    let comp = zlib_compression_ratio(thinking);
    if comp < min_compression_ratio {
        return Some("low_entropy_compression");
    }

    None
}

pub fn apply(config: &Value, mut session: IrSession) -> FilterOutcome {
    let min_chars = cfg_usize(config, "min_chars", 1500);
    let max_truncated = cfg_usize(config, "max_truncated_thinking_chars", 4000);
    let chunk_thresh = cfg_f64(config, "chunk_dup_threshold", 0.20);
    let ngram_thresh = cfg_f64(config, "ngram_dup_threshold", 0.30);
    let min_comp = cfg_f64(config, "min_compression_ratio", 0.22);
    let mode = config
        .get("mode")
        .and_then(|v| v.as_str())
        .unwrap_or("drop_session");

    let mut bad_indices: HashSet<usize> = HashSet::new();
    let mut dropped_call_ids: HashSet<String> = HashSet::new();
    let mut first_reason: Option<&'static str> = None;

    for (idx, msg) in session.messages.iter().enumerate() {
        if msg.role != "assistant" {
            continue;
        }
        let Some(ref think) = msg.reasoning_content else {
            continue;
        };
        if think.is_empty() {
            continue;
        }
        if let Some(reason) = detect_thinking_loop(
            think,
            &msg.content,
            msg.finish_reason.as_deref(),
            min_chars,
            max_truncated,
            chunk_thresh,
            ngram_thresh,
            min_comp,
        ) {
            if first_reason.is_none() {
                first_reason = Some(reason);
            }
            if mode != "drop_turn" {
                return FilterOutcome::Drop {
                    reason: reason.to_string(),
                };
            }
            bad_indices.insert(idx);
            for tc in &msg.tool_calls {
                if !tc.id.is_empty() {
                    dropped_call_ids.insert(tc.id.clone());
                }
            }
        }
    }

    if bad_indices.is_empty() {
        session
            .metadata
            .filter_tags
            .push("thinking_loop:pass".to_string());
        return FilterOutcome::Keep {
            session,
            turns_dropped: 0,
        };
    }

    // Also drop any tool responses whose assistant call was removed in drop_turn mode.
    if !dropped_call_ids.is_empty() {
        for (idx, msg) in session.messages.iter().enumerate() {
            if msg.role == "tool"
                && msg
                    .tool_call_id
                    .as_ref()
                    .is_some_and(|cid| dropped_call_ids.contains(cid))
            {
                bad_indices.insert(idx);
            }
        }
    }

    let dropped = bad_indices.len();
    let mut kept = Vec::with_capacity(session.messages.len().saturating_sub(dropped));
    for (idx, msg) in session.messages.into_iter().enumerate() {
        if !bad_indices.contains(&idx) {
            kept.push(msg);
        }
    }
    session.messages = kept;
    if let Some(r) = first_reason {
        session
            .metadata
            .filter_tags
            .push(format!("thinking_loop:trimmed:{r}"));
    }
    FilterOutcome::Keep {
        session,
        turns_dropped: dropped,
    }
}

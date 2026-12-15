//! Turn-aware session chunker with atomic tool-call grouping and base ID helpers.

use crate::filters::turn_hygiene::message_char_len;
use crate::ir::{IrMessage, IrSession};
use serde_json::Value;

/// Split `<base>#c<digits>` into `(base, Some(normalized_digits))` when present.
pub fn split_chunk_session_id(session_id: &str) -> (&str, Option<String>) {
    if let Some((base, suffix)) = session_id.rsplit_once("#c") {
        if !suffix.is_empty() && suffix.bytes().all(|b| b.is_ascii_digit()) {
            let trimmed = suffix.trim_start_matches('0');
            let normalized = if trimmed.is_empty() { "0" } else { trimmed };
            return (base, Some(normalized.to_string()));
        }
    }
    (session_id, None)
}

/// Strip `#c<digits>` suffix so chunks hash into the exact same train/val split.
pub fn base_session_id(session_id: &str) -> &str {
    split_chunk_session_id(session_id).0
}

fn group_atomic_units(messages: &[IrMessage]) -> Vec<(Vec<usize>, usize)> {
    let mut units: Vec<(Vec<usize>, usize)> = Vec::new();
    let mut i = 0usize;
    while i < messages.len() {
        if messages[i].role == "assistant" && !messages[i].tool_calls.is_empty() {
            let mut indices = vec![i];
            let mut chars = message_char_len(&messages[i]);
            let mut j = i + 1;
            while j < messages.len() && messages[j].role == "tool" {
                indices.push(j);
                chars += message_char_len(&messages[j]);
                j += 1;
            }
            units.push((indices, chars));
            i = j;
        } else {
            units.push((vec![i], message_char_len(&messages[i])));
            i += 1;
        }
    }
    units
}

pub fn apply_batch(
    config: &Value,
    sessions: Vec<IrSession>,
) -> (Vec<IrSession>, Vec<(IrSession, String)>) {
    let max_chunk_chars = config
        .get("max_chunk_chars")
        .and_then(|v| v.as_u64())
        .unwrap_or(16_000) as usize;
    let overlap_turns = config
        .get("overlap_turns")
        .and_then(|v| v.as_u64())
        .unwrap_or(2) as usize;
    let min_chunk_assistant_turns = config
        .get("min_chunk_assistant_turns")
        .and_then(|v| v.as_u64())
        .unwrap_or(1) as usize;

    let mut kept: Vec<IrSession> = Vec::with_capacity(sessions.len());
    let mut dropped: Vec<(IrSession, String)> = Vec::new();

    for sess in sessions {
        let total_chars: usize = sess.messages.iter().map(message_char_len).sum();
        if total_chars <= max_chunk_chars {
            kept.push(sess);
            continue;
        }

        let sys_end = sess
            .messages
            .iter()
            .position(|m| m.role != "system" && m.role != "developer")
            .unwrap_or(sess.messages.len());
        let sys_prefix = &sess.messages[..sys_end];
        let rest = &sess.messages[sys_end..];
        let sys_chars: usize = sys_prefix.iter().map(message_char_len).sum();

        let units = group_atomic_units(rest);
        if units.is_empty() {
            dropped.push((sess, "chunk_too_few_assistant_turns".to_string()));
            continue;
        }

        let mut chunks_msgs: Vec<Vec<IrMessage>> = Vec::new();
        let mut pos = 0usize;
        let mut last_emitted_end = 0usize;

        while pos < units.len() {
            let mut end = pos;
            let mut used = sys_chars;
            while end < units.len() {
                let u_chars = units[end].1;
                if end > pos && used + u_chars > max_chunk_chars {
                    break;
                }
                used += u_chars;
                end += 1;
            }

            if end > last_emitted_end {
                let mut msgs: Vec<IrMessage> = sys_prefix.to_vec();
                for u_idx in pos..end {
                    for &msg_idx in &units[u_idx].0 {
                        msgs.push(rest[msg_idx].clone());
                    }
                }
                let assistant_cnt = msgs.iter().filter(|m| m.role == "assistant").count();
                if assistant_cnt >= min_chunk_assistant_turns {
                    chunks_msgs.push(msgs);
                }
                last_emitted_end = end;
            }

            if end >= units.len() {
                break;
            }
            let packed = end - pos;
            let step = packed.saturating_sub(overlap_turns).max(1);
            pos += step;
        }

        if chunks_msgs.is_empty() {
            dropped.push((sess, "chunk_too_few_assistant_turns".to_string()));
            continue;
        }

        for (c_idx, chunk_messages) in chunks_msgs.into_iter().enumerate() {
            let mut chunk_sess = sess.clone();
            chunk_sess.session_id = format!("{}#c{c_idx}", sess.session_id);
            chunk_sess.messages = chunk_messages;
            if !chunk_sess.metadata.filter_tags.iter().any(|t| t == "chunked") {
                chunk_sess.metadata.filter_tags.push("chunked".to_string());
            }
            kept.push(chunk_sess);
        }
    }

    (kept, dropped)
}

//! Deterministic per-harness sampling/capping plugin.

use crate::filters::turn_chunker::split_chunk_session_id;
use crate::ir::{sha256_hex, IrSession};
use serde_json::Value;
use std::collections::BTreeMap;

pub fn apply_batch(
    config: &Value,
    mut sessions: Vec<IrSession>,
) -> (Vec<IrSession>, Vec<(IrSession, String)>) {
    let mut caps: BTreeMap<String, usize> = BTreeMap::new();
    if let Some(obj) = config.get("max_per_harness").and_then(|v| v.as_object()) {
        for (k, v) in obj {
            if let Some(cap) = v.as_u64() {
                caps.insert(k.clone(), cap as usize);
            }
        }
    }

    if caps.is_empty() {
        return (sessions, Vec::new());
    }

    sessions.sort_by_cached_key(|s| {
        let (base, c_norm) = split_chunk_session_id(&s.session_id);
        let digest = sha256_hex(base.as_bytes());
        let (has_chunk, digit_len, digits) = match c_norm {
            Some(d) => (1u8, d.len(), d),
            None => (0u8, 0usize, String::new()),
        };
        (digest, has_chunk, digit_len, digits, s.session_id.clone())
    });

    let mut counts: BTreeMap<String, usize> = BTreeMap::new();
    let mut kept: Vec<IrSession> = Vec::with_capacity(sessions.len());
    let mut dropped: Vec<(IrSession, String)> = Vec::new();

    for sess in sessions {
        if let Some(&cap) = caps.get(&sess.harness) {
            let cur = counts.get(&sess.harness).copied().unwrap_or(0);
            if cur >= cap {
                dropped.push((sess, "harness_cap_exceeded".to_string()));
                continue;
            }
            counts.insert(sess.harness.clone(), cur + 1);
        }
        kept.push(sess);
    }

    (kept, dropped)
}

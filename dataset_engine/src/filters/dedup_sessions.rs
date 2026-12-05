//! Deterministic batch session deduplication plugin.

use crate::ir::{sha256_hex, IrSession};
use serde_json::{json, Value};
use std::collections::HashSet;

fn session_digest(session: &IrSession, include_system: bool) -> String {
    let turns: Vec<Value> = session
        .messages
        .iter()
        .filter(|m| {
            m.role == "user"
                || m.role == "assistant"
                || (include_system && (m.role == "system" || m.role == "developer"))
        })
        .map(|m| json!([m.role, m.content.trim()]))
        .collect();
    let serialized = serde_json::to_string(&turns).unwrap_or_else(|_| "[]".to_string());
    sha256_hex(serialized.as_bytes())
}

pub fn apply_batch(
    config: &Value,
    mut sessions: Vec<IrSession>,
) -> (Vec<IrSession>, Vec<(IrSession, String)>) {
    let include_system = config
        .get("include_system")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    sessions.sort_by(|a, b| a.session_id.cmp(&b.session_id));

    let mut seen: HashSet<String> = HashSet::new();
    let mut kept: Vec<IrSession> = Vec::with_capacity(sessions.len());
    let mut dropped: Vec<(IrSession, String)> = Vec::new();

    for sess in sessions {
        let digest = session_digest(&sess, include_system);
        if seen.insert(digest) {
            kept.push(sess);
        } else {
            dropped.push((sess, "duplicate_session".to_string()));
        }
    }

    (kept, dropped)
}

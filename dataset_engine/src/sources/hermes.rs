//! Read-only Hermes SQLite session extractor (`state.db`).

use crate::ir::{
    normalize_arguments_object, IrMessage, IrMetadata, IrSession, ToolCall, ToolFunctionCall,
    IR_SCHEMA_VERSION,
};
use crate::sources::IngestResult;
use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags, Row};
use serde_json::{Map, Value};
use std::collections::{BTreeSet, HashMap};
use std::path::Path;
use std::time::Duration;

struct RawSessionRow {
    id: String,
    model: String,
    provider: String,
    started_at: String,
    system_prompt: String,
}

fn col_to_string(row: &Row<'_>, idx: usize) -> rusqlite::Result<Option<String>> {
    match row.get_ref(idx)? {
        ValueRef::Null => Ok(None),
        ValueRef::Text(b) => Ok(Some(String::from_utf8_lossy(b).into_owned())),
        ValueRef::Integer(i) => Ok(Some(i.to_string())),
        ValueRef::Real(f) => Ok(Some(f.to_string())),
        ValueRef::Blob(b) => Ok(Some(String::from_utf8_lossy(b).into_owned())),
    }
}

fn non_empty_val_str(val: Option<&Value>) -> Option<String> {
    match val {
        Some(Value::String(s)) if !s.is_empty() => Some(s.clone()),
        Some(Value::Number(n)) => Some(n.to_string()),
        _ => None,
    }
}

fn parse_hermes_tool_calls(raw: Option<&str>) -> Vec<ToolCall> {
    let Some(s) = raw else {
        return Vec::new();
    };
    let trimmed = s.trim();
    if trimmed.is_empty() {
        return Vec::new();
    }
    let Ok(Value::Array(items)) = serde_json::from_str::<Value>(trimmed) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for item in items {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let id = non_empty_val_str(obj.get("id"))
            .or_else(|| non_empty_val_str(obj.get("call_id")))
            .unwrap_or_default();
        let fn_obj = obj.get("function").and_then(|v| v.as_object());
        let name = non_empty_val_str(fn_obj.and_then(|f| f.get("name")))
            .or_else(|| non_empty_val_str(obj.get("name")))
            .unwrap_or_default();
        if name.is_empty() {
            continue;
        }
        let raw_args = fn_obj
            .and_then(|f| f.get("arguments"))
            .or_else(|| obj.get("arguments"));
        out.push(ToolCall {
            id,
            kind: "function".to_string(),
            function: ToolFunctionCall {
                name,
                arguments: normalize_arguments_object(raw_args),
                extra: Map::new(),
            },
            extra: Map::new(),
        });
    }
    out
}

pub fn load_hermes_sessions(db_path: &str, limit: Option<usize>) -> Result<IngestResult, String> {
    let p = Path::new(db_path);
    if !p.is_file() {
        return Err(format!("hermes database does not exist: {db_path}"));
    }
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(p, flags)
        .map_err(|e| format!("failed to open hermes db read-only {db_path}: {e}"))?;
    let _ = conn.busy_timeout(Duration::from_millis(5000));

    let mut sql = String::from(
        "SELECT s.id, COALESCE(s.model, ''), COALESCE(s.billing_provider, ''), \
         COALESCE(CAST(s.started_at AS TEXT), ''), \
         COALESCE(sp.prompt, s.system_prompt, '') \
         FROM sessions s \
         LEFT JOIN system_prompts sp ON sp.hash = s.system_prompt_hash \
         ORDER BY COALESCE(s.started_at, 0) ASC, s.id ASC",
    );
    if let Some(lim) = limit {
        sql.push_str(&format!(" LIMIT {lim}"));
    }

    let mut stmt = conn
        .prepare(&sql)
        .map_err(|e| format!("failed to query hermes sessions: {e}"))?;
    let rows = stmt
        .query_map([], |row| {
            Ok(RawSessionRow {
                id: col_to_string(row, 0)?.unwrap_or_default(),
                model: col_to_string(row, 1)?.unwrap_or_default(),
                provider: col_to_string(row, 2)?.unwrap_or_default(),
                started_at: col_to_string(row, 3)?.unwrap_or_default(),
                system_prompt: col_to_string(row, 4)?.unwrap_or_default(),
            })
        })
        .map_err(|e| format!("failed to iterate hermes sessions: {e}"))?;

    let mut sessions_raw = Vec::new();
    for r in rows {
        sessions_raw.push(r.map_err(|e| format!("failed reading hermes session row: {e}"))?);
    }

    let mut usage_models: HashMap<String, BTreeSet<String>> = HashMap::new();
    if let Ok(mut ustmt) = conn.prepare(
        "SELECT session_id, COALESCE(model, '') FROM session_model_usage WHERE model IS NOT NULL",
    ) {
        if let Ok(urows) = ustmt.query_map([], |row| {
            Ok((
                col_to_string(row, 0)?.unwrap_or_default(),
                col_to_string(row, 1)?.unwrap_or_default(),
            ))
        }) {
            for ur in urows.flatten() {
                if !ur.0.is_empty() && !ur.1.is_empty() {
                    usage_models.entry(ur.0).or_default().insert(ur.1);
                }
            }
        }
    }

    let mut msg_stmt = conn
        .prepare(
            "SELECT role, COALESCE(content, ''), \
             COALESCE(NULLIF(reasoning_content, ''), NULLIF(reasoning, '')), \
             tool_calls, tool_call_id, tool_name, finish_reason \
             FROM messages \
             WHERE session_id = ?1 \
               AND COALESCE(active, 1) = 1 \
               AND COALESCE(compacted, 0) = 0 \
               AND COALESCE(_compressed_summary, 0) = 0 \
               AND role IN ('system', 'user', 'assistant', 'tool') \
             ORDER BY id ASC",
        )
        .map_err(|e| format!("failed preparing hermes message query: {e}"))?;

    let mut out = IngestResult {
        sources_scanned: sessions_raw.len(),
        ..Default::default()
    };

    for srow in sessions_raw {
        let mrows = msg_stmt
            .query_map([&srow.id], |row| {
                let role = col_to_string(row, 0)?.unwrap_or_default();
                let content = col_to_string(row, 1)?.unwrap_or_default();
                let reasoning = col_to_string(row, 2)?;
                let tool_calls_raw = col_to_string(row, 3)?;
                let tool_call_id = col_to_string(row, 4)?;
                let tool_name = col_to_string(row, 5)?;
                let finish_reason = col_to_string(row, 6)?;
                Ok((
                    role,
                    content,
                    reasoning,
                    tool_calls_raw,
                    tool_call_id,
                    tool_name,
                    finish_reason,
                ))
            })
            .map_err(|e| format!("failed querying hermes messages for {}: {e}", srow.id))?;

        let mut messages = Vec::new();
        for mr in mrows {
            let (role, content, reasoning, tool_calls_raw, tool_call_id, tool_name, finish_reason) =
                mr.map_err(|e| format!("failed reading hermes message row: {e}"))?;
            let tool_calls = if role == "assistant" {
                parse_hermes_tool_calls(tool_calls_raw.as_deref())
            } else {
                Vec::new()
            };
            messages.push(IrMessage {
                role,
                content,
                reasoning_content: reasoning.filter(|r| !r.is_empty()),
                tool_calls,
                multimodal_parts: Vec::new(),
                tool_call_id: tool_call_id.filter(|v| !v.is_empty()),
                tool_name: tool_name.filter(|v| !v.is_empty()),
                finish_reason: finish_reason.filter(|v| !v.is_empty()),
                extra: Map::new(),
            });
        }

        if messages.is_empty() {
            continue;
        }
        if !srow.system_prompt.trim().is_empty()
            && messages.first().map(|m| m.role.as_str()) != Some("system")
        {
            messages.insert(
                0,
                IrMessage {
                    role: "system".to_string(),
                    content: srow.system_prompt.clone(),
                    reasoning_content: None,
                    tool_calls: Vec::new(),
                    multimodal_parts: Vec::new(),
                    tool_call_id: None,
                    tool_name: None,
                    finish_reason: None,
                    extra: Map::new(),
                },
            );
        }

        let mut models = usage_models.remove(&srow.id).unwrap_or_default();
        if !srow.model.is_empty() {
            models.insert(srow.model.clone());
        }

        out.sessions.push(IrSession {
            schema_version: IR_SCHEMA_VERSION.to_string(),
            session_id: format!("hermes:{}", srow.id),
            harness: "hermes".to_string(),
            source_model: srow.model,
            source_provider: srow.provider,
            timestamp: srow.started_at,
            tools: Vec::new(),
            messages,
            metadata: IrMetadata {
                source_file: Some(db_path.to_string()),
                split_group: None,
                rejected_response: None,
                source_models: models.into_iter().collect(),
                filter_tags: Vec::new(),
                extra: Map::new(),
            },
            extra: Map::new(),
        });
    }

    Ok(out)
}

//! Read-only Codex CLI JSONL session extractor (always strips encrypted reasoning).

use crate::ir::{
    normalize_arguments_object, IrMessage, IrMetadata, IrSession, ToolCall, ToolFunctionCall,
    IR_SCHEMA_VERSION,
};
use crate::sources::{
    collect_files_by_extension, non_empty_str, sort_json_value, value_as_id_str, IngestResult,
};
use rayon::prelude::*;
use serde_json::{Map, Value};
use std::collections::BTreeSet;
use std::fs;
use std::path::Path;

fn extract_codex_message_text(content: Option<&Value>) -> String {
    match content {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Array(items)) => {
            let mut parts = Vec::new();
            for item in items {
                if let Some(s) = item.as_str() {
                    if !s.is_empty() {
                        parts.push(s.to_string());
                    }
                } else if let Some(obj) = item.as_object() {
                    let t = obj.get("type").and_then(|v| v.as_str()).unwrap_or("");
                    if matches!(t, "" | "text" | "input_text" | "output_text") {
                        if let Some(txt) = obj.get("text").and_then(|v| v.as_str()) {
                            if !txt.is_empty() {
                                parts.push(txt.to_string());
                            }
                        }
                    }
                }
            }
            parts.join("\n")
        }
        _ => String::new(),
    }
}

fn push_assistant_tool_call(messages: &mut Vec<IrMessage>, tc: ToolCall) {
    if let Some(last) = messages.last_mut() {
        if last.role == "assistant" {
            last.tool_calls.push(tc);
            return;
        }
    }
    messages.push(IrMessage {
        role: "assistant".to_string(),
        content: String::new(),
        reasoning_content: None,
        tool_calls: vec![tc],
        tool_call_id: None,
        tool_name: None,
        finish_reason: None,
        extra: Map::new(),
    });
}

fn parse_codex_file(rel: &str, path: &Path) -> Result<Option<IrSession>, String> {
    let raw_bytes = fs::read(path)
        .map_err(|e| format!("failed to read codex session {}: {e}", path.display()))?;
    let raw = String::from_utf8_lossy(&raw_bytes);

    let mut session_id: Option<String> = None;
    let mut source_provider = "codex".to_string();
    let mut timestamp = String::new();
    let mut base_instructions = String::new();
    let mut current_model = String::new();
    let mut seen_models: BTreeSet<String> = BTreeSet::new();
    let mut messages: Vec<IrMessage> = Vec::new();

    for line in raw.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let val: Value = serde_json::from_str(trimmed)
            .map_err(|e| format!("invalid JSON in {}: {e}", path.display()))?;
        let Some(obj) = val.as_object() else {
            return Err(format!("expected JSON object in {}", path.display()));
        };

        let etype = obj.get("type").and_then(|v| v.as_str()).unwrap_or("");
        match etype {
            "session_meta" => {
                if let Some(pl) = obj.get("payload").and_then(|v| v.as_object()) {
                    if session_id.is_none() {
                        if let Some(sid) = non_empty_str(pl.get("session_id"))
                            .or_else(|| non_empty_str(pl.get("id")))
                        {
                            session_id = Some(sid.to_string());
                        }
                    }
                    if let Some(prov) = non_empty_str(pl.get("model_provider")) {
                        source_provider = prov.to_string();
                    }
                    if timestamp.is_empty() {
                        if let Some(ts) = non_empty_str(pl.get("timestamp"))
                            .or_else(|| non_empty_str(obj.get("timestamp")))
                        {
                            timestamp = ts.to_string();
                        }
                    }
                    if base_instructions.is_empty() {
                        match pl.get("base_instructions") {
                            Some(Value::String(s)) if !s.trim().is_empty() => {
                                base_instructions = s.clone();
                            }
                            Some(Value::Object(bm)) => {
                                if let Some(s) = bm.get("text").and_then(|v| v.as_str()) {
                                    if !s.trim().is_empty() {
                                        base_instructions = s.to_string();
                                    }
                                }
                            }
                            _ => {}
                        }
                    }
                }
            }
            "turn_context" => {
                if let Some(pl) = obj.get("payload").and_then(|v| v.as_object()) {
                    if let Some(m) = pl
                        .get("model")
                        .and_then(|v| v.as_str())
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                    {
                        current_model = m.to_string();
                        seen_models.insert(current_model.clone());
                    }
                }
            }
            "response_item" => {
                let Some(pl) = obj.get("payload").and_then(|v| v.as_object()) else {
                    continue;
                };
                let ptype = pl.get("type").and_then(|v| v.as_str()).unwrap_or("");
                match ptype {
                    "reasoning" => {
                        // Encrypted/proprietary cloud reasoning is always stripped.
                        continue;
                    }
                    "message" => {
                        let raw_role = pl.get("role").and_then(|v| v.as_str()).unwrap_or("");
                        let role = match raw_role {
                            "developer" | "system" => "system",
                            "user" => "user",
                            "assistant" => "assistant",
                            _ => continue,
                        };
                        let text = extract_codex_message_text(pl.get("content"));
                        if !text.is_empty() {
                            messages.push(IrMessage {
                                role: role.to_string(),
                                content: text,
                                reasoning_content: None,
                                tool_calls: Vec::new(),
                                tool_call_id: None,
                                tool_name: None,
                                finish_reason: None,
                                extra: Map::new(),
                            });
                        }
                    }
                    "function_call" | "custom_tool_call" => {
                        let name = pl.get("name").and_then(|v| v.as_str()).unwrap_or("");
                        if name.is_empty() {
                            continue;
                        }
                        let mut cid = value_as_id_str(pl.get("call_id"));
                        if cid.is_empty() {
                            cid = value_as_id_str(pl.get("id"));
                        }
                        let raw_args = if ptype == "function_call" {
                            pl.get("arguments")
                        } else {
                            pl.get("input")
                        };
                        let tc = ToolCall {
                            id: cid,
                            kind: "function".to_string(),
                            function: ToolFunctionCall {
                                name: name.to_string(),
                                arguments: normalize_arguments_object(raw_args),
                                extra: Map::new(),
                            },
                            extra: Map::new(),
                        };
                        push_assistant_tool_call(&mut messages, tc);
                    }
                    "function_call_output" | "custom_tool_call_output" => {
                        let cid = value_as_id_str(pl.get("call_id"));
                        let call_id = if cid.is_empty() { None } else { Some(cid) };
                        let output = match pl.get("output") {
                            Some(Value::String(s)) => s.clone(),
                            Some(Value::Null) | None => String::new(),
                            Some(other) => {
                                serde_json::to_string(&sort_json_value(other)).unwrap_or_default()
                            }
                        };
                        messages.push(IrMessage {
                            role: "tool".to_string(),
                            content: output,
                            reasoning_content: None,
                            tool_calls: Vec::new(),
                            tool_call_id: call_id,
                            tool_name: None,
                            finish_reason: None,
                            extra: Map::new(),
                        });
                    }
                    _ => {}
                }
            }
            _ => {}
        }
    }

    if messages.is_empty() {
        return Ok(None);
    }

    if !base_instructions.trim().is_empty()
        && messages.first().map(|m| m.role.as_str()) != Some("system")
    {
        messages.insert(
            0,
            IrMessage {
                role: "system".to_string(),
                content: base_instructions,
                reasoning_content: None,
                tool_calls: Vec::new(),
                tool_call_id: None,
                tool_name: None,
                finish_reason: None,
                extra: Map::new(),
            },
        );
    }

    let sid = session_id.unwrap_or_else(|| {
        Path::new(rel)
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("unknown")
            .to_string()
    });

    Ok(Some(IrSession {
        schema_version: IR_SCHEMA_VERSION.to_string(),
        session_id: format!("codex:{sid}"),
        harness: "codex".to_string(),
        source_model: current_model,
        source_provider,
        timestamp,
        tools: Vec::new(),
        messages,
        metadata: IrMetadata {
            source_file: Some(rel.to_string()),
            split_group: None,
            source_models: seen_models.into_iter().collect(),
            filter_tags: Vec::new(),
            extra: Map::new(),
        },
        extra: Map::new(),
    }))
}

pub fn load_codex_sessions(
    raw_path: &str,
    limit: Option<usize>,
    _config: &Value,
) -> Result<IngestResult, String> {
    let mut files = collect_files_by_extension(raw_path, "codex", "jsonl", &[])?;
    if let Some(lim) = limit {
        files.truncate(lim);
    }

    let results: Vec<Result<Option<IrSession>, String>> = files
        .par_iter()
        .map(|(rel, path)| parse_codex_file(rel, path))
        .collect();

    let mut out = IngestResult {
        sources_scanned: files.len(),
        ..Default::default()
    };
    for res in results {
        match res {
            Ok(Some(sess)) => out.sessions.push(sess),
            Ok(None) => {}
            Err(_) => out.parse_errors += 1,
        }
    }
    Ok(out)
}

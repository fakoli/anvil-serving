//! Read-only Claude Code JSONL session extractor with default ToS thinking suppression.

use crate::ir::{
    normalize_arguments_object, IrMessage, IrMetadata, IrSession, ToolCall, ToolFunctionCall,
    IR_SCHEMA_VERSION,
};
use crate::sources::{
    collect_files_by_extension, extract_multimodal_descriptor, is_local_model_alias,
    sort_json_value, value_as_id_str, IngestResult,
};
use rayon::prelude::*;
use serde_json::{Map, Value};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::fs;
use std::path::Path;

fn extract_text_value(val: Option<&Value>) -> String {
    match val {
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
                    if (t.is_empty() || t == "text")
                        && obj.get("text").and_then(|v| v.as_str()).is_some()
                    {
                        let txt = obj.get("text").and_then(|v| v.as_str()).unwrap_or("");
                        if !txt.is_empty() {
                            parts.push(txt.to_string());
                        }
                    }
                }
            }
            parts.join("\n")
        }
        Some(Value::Null) | None => String::new(),
        Some(other) => serde_json::to_string(&sort_json_value(other)).unwrap_or_default(),
    }
}

fn parse_claude_file(
    rel: &str,
    path: &Path,
    strip_cloud_thinking: bool,
    include_sidechains: bool,
) -> Result<Option<IrSession>, String> {
    let raw_bytes = fs::read(path)
        .map_err(|e| format!("failed to read claude session {}: {e}", path.display()))?;
    let raw = String::from_utf8_lossy(&raw_bytes);

    let mut parent_by_uuid: HashMap<String, Option<String>> = HashMap::new();
    let mut kept_entries: Vec<Value> = Vec::new();
    let mut uuid_to_kept_idx: HashMap<String, usize> = HashMap::new();
    let mut session_id: Option<String> = None;
    let mut session_ts = String::new();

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

        if session_id.is_none() {
            if let Some(sid) = obj
                .get("sessionId")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
            {
                session_id = Some(sid.to_string());
            }
        }
        if session_ts.is_empty() {
            if let Some(ts) = obj
                .get("timestamp")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
            {
                session_ts = ts.to_string();
            }
        }

        if let Some(uuid) = obj
            .get("uuid")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
        {
            let parent = obj
                .get("parentUuid")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string());
            parent_by_uuid.insert(uuid.to_string(), parent);
        }

        let etype = obj.get("type").and_then(|v| v.as_str()).unwrap_or("");
        if !matches!(etype, "user" | "assistant") {
            continue;
        }
        if obj
            .get("isApiErrorMessage")
            .and_then(|v| v.as_bool())
            .unwrap_or(false)
        {
            continue;
        }
        if !include_sidechains
            && obj
                .get("isSidechain")
                .and_then(|v| v.as_bool())
                .unwrap_or(false)
        {
            continue;
        }
        if !obj.get("message").is_some_and(|v| v.is_object()) {
            continue;
        }

        let idx = kept_entries.len();
        if let Some(uuid) = obj
            .get("uuid")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
        {
            uuid_to_kept_idx.insert(uuid.to_string(), idx);
        }
        kept_entries.push(val);
    }

    if kept_entries.is_empty() {
        return Ok(None);
    }

    let last_idx = kept_entries.len() - 1;
    let leaf_has_uuid = kept_entries[last_idx]
        .get("uuid")
        .and_then(|v| v.as_str())
        .is_some_and(|s| !s.is_empty());

    let branch_indices: Vec<usize> = if leaf_has_uuid {
        let mut rev = Vec::new();
        let mut seen_kept: HashSet<usize> = HashSet::new();
        let mut cur_kept: Option<usize> = Some(last_idx);
        while let Some(kidx) = cur_kept {
            if !seen_kept.insert(kidx) {
                break;
            }
            rev.push(kidx);
            let mut next_uuid = kept_entries[kidx]
                .get("parentUuid")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string());
            let mut walked_uuids: HashSet<String> = HashSet::new();
            let mut found_kept = None;
            while let Some(u) = next_uuid {
                if !walked_uuids.insert(u.clone()) {
                    break;
                }
                if let Some(&pidx) = uuid_to_kept_idx.get(&u) {
                    found_kept = Some(pidx);
                    break;
                }
                next_uuid = parent_by_uuid.get(&u).cloned().flatten();
            }
            cur_kept = found_kept;
        }
        rev.reverse();
        rev
    } else {
        (0..kept_entries.len()).collect()
    };

    let mut current_model = String::new();
    let mut seen_models: BTreeSet<String> = BTreeSet::new();
    let mut messages: Vec<IrMessage> = Vec::new();

    for idx in branch_indices {
        let entry = &kept_entries[idx];
        let etype = entry.get("type").and_then(|v| v.as_str()).unwrap_or("");
        let Some(msg) = entry.get("message").and_then(|v| v.as_object()) else {
            continue;
        };

        if let Some(m) = msg
            .get("model")
            .and_then(|v| v.as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty() && *s != "<synthetic>")
        {
            current_model = m.to_string();
            seen_models.insert(current_model.clone());
        }

        let role = msg
            .get("role")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or(etype);

        if role == "user" {
            match msg.get("content") {
                Some(Value::String(s)) => {
                    if !s.is_empty() {
                        messages.push(IrMessage {
                            role: "user".to_string(),
                            content: s.clone(),
                            reasoning_content: None,
                            tool_calls: Vec::new(),
                            multimodal_parts: Vec::new(),
                            tool_call_id: None,
                            tool_name: None,
                            finish_reason: None,
                            extra: Map::new(),
                        });
                    }
                }
                Some(Value::Array(items)) => {
                    let mut text_parts = Vec::new();
                    let mut mm_parts = Vec::new();
                    for item in items {
                        if let Some(s) = item.as_str() {
                            if !s.is_empty() {
                                text_parts.push(s.to_string());
                            }
                            continue;
                        }
                        if let Some(desc) = extract_multimodal_descriptor(item) {
                            mm_parts.push(desc);
                            continue;
                        }
                        let Some(obj) = item.as_object() else {
                            continue;
                        };
                        let btype = obj.get("type").and_then(|v| v.as_str()).unwrap_or("");
                        if btype == "tool_result" {
                            let call_id = obj
                                .get("tool_use_id")
                                .and_then(|v| v.as_str())
                                .filter(|s| !s.is_empty())
                                .map(|s| s.to_string());
                            messages.push(IrMessage {
                                role: "tool".to_string(),
                                content: extract_text_value(obj.get("content")),
                                reasoning_content: None,
                                tool_calls: Vec::new(),
                                multimodal_parts: Vec::new(),
                                tool_call_id: call_id,
                                tool_name: None,
                                finish_reason: None,
                                extra: Map::new(),
                            });
                        } else if btype.is_empty() || btype == "text" {
                            if let Some(txt) = obj.get("text").and_then(|v| v.as_str()) {
                                if !txt.is_empty() {
                                    text_parts.push(txt.to_string());
                                }
                            }
                        }
                    }
                    if !text_parts.is_empty() || !mm_parts.is_empty() {
                        messages.push(IrMessage {
                            role: "user".to_string(),
                            content: text_parts.join("\n"),
                            reasoning_content: None,
                            tool_calls: Vec::new(),
                            multimodal_parts: mm_parts,
                            tool_call_id: None,
                            tool_name: None,
                            finish_reason: None,
                            extra: Map::new(),
                        });
                    }
                }
                _ => {}
            }
        } else if role == "assistant" {
            let turn_model = msg
                .get("model")
                .and_then(|v| v.as_str())
                .map(str::trim)
                .filter(|s| !s.is_empty() && *s != "<synthetic>")
                .unwrap_or(current_model.as_str());
            let allow_thinking = !strip_cloud_thinking || is_local_model_alias(turn_model);

            let mut text_parts: Vec<String> = Vec::new();
            let mut think_parts: Vec<String> = Vec::new();
            let mut tool_calls: Vec<ToolCall> = Vec::new();
            let mut mm_parts: Vec<Value> = Vec::new();

            match msg.get("content") {
                Some(Value::String(s)) => {
                    if !s.is_empty() {
                        text_parts.push(s.clone());
                    }
                }
                Some(Value::Array(blocks)) => {
                    for block in blocks {
                        if let Some(desc) = extract_multimodal_descriptor(block) {
                            mm_parts.push(desc);
                            continue;
                        }
                        let Some(obj) = block.as_object() else {
                            continue;
                        };
                        let btype = obj.get("type").and_then(|v| v.as_str()).unwrap_or("");
                        match btype {
                            "text" => {
                                if let Some(txt) = obj.get("text").and_then(|v| v.as_str()) {
                                    if !txt.is_empty() {
                                        text_parts.push(txt.to_string());
                                    }
                                }
                            }
                            "thinking" => {
                                if allow_thinking {
                                    if let Some(th) = obj.get("thinking").and_then(|v| v.as_str()) {
                                        if !th.is_empty() {
                                            think_parts.push(th.to_string());
                                        }
                                    }
                                }
                            }
                            "tool_use" => {
                                let name = obj.get("name").and_then(|v| v.as_str()).unwrap_or("");
                                if !name.is_empty() {
                                    tool_calls.push(ToolCall {
                                        id: value_as_id_str(obj.get("id")),
                                        kind: "function".to_string(),
                                        function: ToolFunctionCall {
                                            name: name.to_string(),
                                            arguments: normalize_arguments_object(obj.get("input")),
                                            extra: Map::new(),
                                        },
                                        extra: Map::new(),
                                    });
                                }
                            }
                            _ => {}
                        }
                    }
                }
                _ => {}
            }

            if text_parts.is_empty()
                && think_parts.is_empty()
                && tool_calls.is_empty()
                && mm_parts.is_empty()
            {
                continue;
            }
            let finish_reason = msg
                .get("stop_reason")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string());
            let reasoning_content = if think_parts.is_empty() {
                None
            } else {
                Some(think_parts.join("\n"))
            };
            messages.push(IrMessage {
                role: "assistant".to_string(),
                content: text_parts.join("\n"),
                reasoning_content,
                tool_calls,
                multimodal_parts: mm_parts,
                tool_call_id: None,
                tool_name: None,
                finish_reason,
                extra: Map::new(),
            });
        }
    }

    if messages.is_empty() {
        return Ok(None);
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
        session_id: format!("claude:{sid}"),
        harness: "claude".to_string(),
        source_model: current_model,
        source_provider: "claude".to_string(),
        timestamp: session_ts,
        tools: Vec::new(),
        messages,
        metadata: IrMetadata {
            source_file: Some(rel.to_string()),
            split_group: None,
            rejected_response: None,
            source_models: seen_models.into_iter().collect(),
            filter_tags: Vec::new(),
            extra: Map::new(),
        },
        extra: Map::new(),
    }))
}

pub fn load_claude_sessions(
    raw_path: &str,
    limit: Option<usize>,
    config: &Value,
) -> Result<IngestResult, String> {
    let strip_cloud_thinking = config
        .get("strip_cloud_thinking")
        .and_then(|v| v.as_bool())
        .unwrap_or(true);
    let include_sidechains = config
        .get("include_sidechains")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    let mut files = collect_files_by_extension(raw_path, "claude", "jsonl", &[])?;
    if let Some(lim) = limit {
        files.truncate(lim);
    }

    let results: Vec<Result<Option<IrSession>, String>> = files
        .par_iter()
        .map(|(rel, path)| {
            parse_claude_file(rel, path, strip_cloud_thinking, include_sidechains)
        })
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

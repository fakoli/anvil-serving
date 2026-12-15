//! Read-only Pi branching JSONL session extractor.

use crate::ir::{
    normalize_arguments_object, IrMessage, IrMetadata, IrSession, ToolCall, ToolFunctionCall,
    IR_SCHEMA_VERSION,
};
use crate::sources::{extract_multimodal_descriptor, extract_text_and_multimodal, IngestResult};
use rayon::prelude::*;
use serde_json::{Map, Value};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};

fn collect_jsonl_files(
    root: &Path,
    dir: &Path,
    visited_dirs: &mut HashSet<PathBuf>,
    out: &mut Vec<(String, PathBuf)>,
) -> Result<(), String> {
    if let Ok(canon) = fs::canonicalize(dir) {
        if !visited_dirs.insert(canon) {
            return Ok(());
        }
    }
    let entries = fs::read_dir(dir)
        .map_err(|e| format!("failed to read pi directory {}: {e}", dir.display()))?;
    for entry in entries {
        let entry = entry.map_err(|e| format!("failed to read dir entry: {e}"))?;
        let path = entry.path();
        if path.is_dir() {
            collect_jsonl_files(root, &path, visited_dirs, out)?;
        } else if path.extension().and_then(|s| s.to_str()) == Some("jsonl") {
            let rel = path
                .strip_prefix(root)
                .unwrap_or(&path)
                .to_string_lossy()
                .replace('\\', "/");
            out.push((rel, path));
        }
    }
    Ok(())
}

fn value_as_id_str(val: Option<&Value>) -> String {
    match val {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Number(n)) => n.to_string(),
        _ => String::new(),
    }
}

fn extract_text_blocks(content: Option<&Value>) -> String {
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
                    if t == "text" || t.is_empty() {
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

fn parse_pi_file(rel: &str, path: &Path) -> Result<Option<IrSession>, String> {
    let raw_bytes = fs::read(path)
        .map_err(|e| format!("failed to read pi session {}: {e}", path.display()))?;
    let raw = String::from_utf8_lossy(&raw_bytes);

    let mut entries: Vec<Value> = Vec::new();
    let mut id_to_idx: HashMap<String, usize> = HashMap::new();
    let mut session_id: Option<String> = None;
    let mut session_ts = String::new();
    let mut last_msg_idx: Option<usize> = None;

    for line in raw.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let val: Value = serde_json::from_str(trimmed)
            .map_err(|e| format!("invalid JSON in {}: {e}", path.display()))?;
        if !val.is_object() {
            return Err(format!("expected JSON object in {}", path.display()));
        }
        let etype = val.get("type").and_then(|v| v.as_str()).unwrap_or("");
        if etype == "session" {
            if let Some(id) = val.get("id").and_then(|v| v.as_str()) {
                session_id = Some(id.to_string());
            }
            if let Some(ts) = val.get("timestamp").and_then(|v| v.as_str()) {
                session_ts = ts.to_string();
            }
        }
        let idx = entries.len();
        if let Some(id) = val.get("id").and_then(|v| v.as_str()) {
            id_to_idx.insert(id.to_string(), idx);
        }
        if etype == "message" {
            last_msg_idx = Some(idx);
        }
        entries.push(val);
    }

    let Some(mut cur_idx) = last_msg_idx else {
        return Ok(None);
    };

    let mut branch_indices = Vec::new();
    let mut visited = HashSet::new();
    loop {
        if !visited.insert(cur_idx) {
            break;
        }
        branch_indices.push(cur_idx);
        let parent_id = entries[cur_idx]
            .get("parentId")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string());
        match parent_id {
            Some(pid) => {
                if let Some(&pidx) = id_to_idx.get(&pid) {
                    cur_idx = pidx;
                } else {
                    break;
                }
            }
            None => break,
        }
    }
    branch_indices.reverse();

    let mut current_model = String::new();
    let mut current_provider = String::new();
    let mut seen_models: BTreeSet<String> = BTreeSet::new();
    let mut messages: Vec<IrMessage> = Vec::new();

    for idx in branch_indices {
        let entry = &entries[idx];
        let etype = entry.get("type").and_then(|v| v.as_str()).unwrap_or("");
        if etype == "model_change" {
            if let Some(m) = entry.get("modelId").and_then(|v| v.as_str()) {
                if !m.is_empty() {
                    current_model = m.to_string();
                    seen_models.insert(current_model.clone());
                }
            }
            if let Some(p) = entry.get("provider").and_then(|v| v.as_str()) {
                if !p.is_empty() {
                    current_provider = p.to_string();
                }
            }
            continue;
        }
        if etype != "message" {
            continue;
        }
        let Some(msg) = entry.get("message").and_then(|v| v.as_object()) else {
            continue;
        };
        if let Some(m) = msg.get("model").and_then(|v| v.as_str()) {
            if !m.is_empty() {
                current_model = m.to_string();
                seen_models.insert(current_model.clone());
            }
        }
        if let Some(p) = msg.get("provider").and_then(|v| v.as_str()) {
            if !p.is_empty() {
                current_provider = p.to_string();
            }
        }

        let role = msg.get("role").and_then(|v| v.as_str()).unwrap_or("");
        match role {
            "system" | "user" => {
                let (text, multimodal_parts) =
                    extract_text_and_multimodal(msg.get("content"), &["", "text"]);
                messages.push(IrMessage {
                    role: role.to_string(),
                    content: text,
                    reasoning_content: None,
                    tool_calls: Vec::new(),
                    multimodal_parts,
                    tool_call_id: None,
                    tool_name: None,
                    finish_reason: None,
                    extra: Map::new(),
                });
            }
            "assistant" => {
                let mut text_parts: Vec<String> = Vec::new();
                let mut think_parts: Vec<String> = Vec::new();
                let mut tool_calls: Vec<ToolCall> = Vec::new();
                let mut multimodal_parts: Vec<Value> = Vec::new();

                match msg.get("content") {
                    Some(Value::String(s)) => {
                        if !s.is_empty() {
                            text_parts.push(s.clone());
                        }
                    }
                    Some(Value::Array(blocks)) => {
                        for block in blocks {
                            if let Some(desc) = extract_multimodal_descriptor(block) {
                                multimodal_parts.push(desc);
                                continue;
                            }
                            let Some(obj) = block.as_object() else {
                                continue;
                            };
                            let btype = obj.get("type").and_then(|v| v.as_str()).unwrap_or("");
                            match btype {
                                "text" => {
                                    if let Some(t) = obj.get("text").and_then(|v| v.as_str()) {
                                        if !t.is_empty() {
                                            text_parts.push(t.to_string());
                                        }
                                    }
                                }
                                "thinking" => {
                                    if let Some(t) = obj.get("thinking").and_then(|v| v.as_str()) {
                                        if !t.is_empty() {
                                            think_parts.push(t.to_string());
                                        }
                                    }
                                }
                                "toolCall" => {
                                    let id = value_as_id_str(obj.get("id"));
                                    let name = obj
                                        .get("name")
                                        .and_then(|v| v.as_str())
                                        .unwrap_or("")
                                        .to_string();
                                    let args = normalize_arguments_object(obj.get("arguments"));
                                    if !name.is_empty() {
                                        tool_calls.push(ToolCall {
                                            id,
                                            kind: "function".to_string(),
                                            function: ToolFunctionCall {
                                                name,
                                                arguments: args,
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

                let finish_reason = msg
                    .get("stopReason")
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
                    multimodal_parts,
                    tool_call_id: None,
                    tool_name: None,
                    finish_reason,
                    extra: Map::new(),
                });
            }
            "toolResult" => {
                let text = extract_text_blocks(msg.get("content"));
                let tool_call_id = msg
                    .get("toolCallId")
                    .and_then(|v| v.as_str())
                    .filter(|s| !s.is_empty())
                    .map(|s| s.to_string());
                let tool_name = msg
                    .get("toolName")
                    .and_then(|v| v.as_str())
                    .filter(|s| !s.is_empty())
                    .map(|s| s.to_string());
                messages.push(IrMessage {
                    role: "tool".to_string(),
                    content: text,
                    reasoning_content: None,
                    tool_calls: Vec::new(),
                    multimodal_parts: Vec::new(),
                    tool_call_id,
                    tool_name,
                    finish_reason: None,
                    extra: Map::new(),
                });
            }
            _ => {}
        }
    }

    if messages.is_empty() {
        return Ok(None);
    }

    let sid = session_id.unwrap_or_else(|| {
        path.file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("unknown")
            .to_string()
    });

    Ok(Some(IrSession {
        schema_version: IR_SCHEMA_VERSION.to_string(),
        session_id: format!("pi:{sid}"),
        harness: "pi".to_string(),
        source_model: current_model,
        source_provider: current_provider,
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

pub fn load_pi_sessions(pi_dir: &str, limit: Option<usize>) -> Result<IngestResult, String> {
    let root = Path::new(pi_dir);
    if !root.exists() {
        return Err(format!("pi sessions directory does not exist: {pi_dir}"));
    }
    let mut files: Vec<(String, PathBuf)> = Vec::new();
    let mut visited_dirs: HashSet<PathBuf> = HashSet::new();
    collect_jsonl_files(root, root, &mut visited_dirs, &mut files)?;
    files.sort_by(|a, b| a.0.cmp(&b.0));
    if let Some(lim) = limit {
        files.truncate(lim);
    }

    let results: Vec<Result<Option<IrSession>, String>> = files
        .par_iter()
        .map(|(rel, path)| parse_pi_file(rel, path))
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

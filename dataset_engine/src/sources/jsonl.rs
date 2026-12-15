//! Generic OpenAI-chat and ShareGPT JSONL session extractor.

use crate::ir::{
    normalize_arguments_object, IrMessage, IrMetadata, IrSession, ToolCall, ToolFunctionCall,
    IR_SCHEMA_VERSION,
};
use crate::sources::{
    collect_files_by_extension, extract_text_and_multimodal, non_empty_str, non_empty_val_string,
    value_as_id_str, IngestResult,
};
use serde_json::{Map, Value};
use std::collections::BTreeSet;
use std::fs;

fn parse_openai_messages(items: &[Value]) -> Vec<IrMessage> {
    let mut out = Vec::new();
    for item in items {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let role = obj
            .get("role")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim()
            .to_ascii_lowercase();
        let role = match role.as_str() {
            "developer" => "system".to_string(),
            "system" | "user" | "assistant" | "tool" => role,
            _ => continue,
        };
        let (content, multimodal_parts) = extract_text_and_multimodal(
            obj.get("content"),
            &["", "text", "input_text", "output_text"],
        );
        let reasoning_content = obj
            .get("reasoning_content")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string());
        let tool_call_id = obj
            .get("tool_call_id")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string());
        let tool_name = obj
            .get("tool_name")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string());
        let finish_reason = obj
            .get("finish_reason")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string());

        let mut tool_calls = Vec::new();
        if role == "assistant" {
            if let Some(tcs) = obj.get("tool_calls").and_then(|v| v.as_array()) {
                for tc in tcs {
                    let Some(tco) = tc.as_object() else {
                        continue;
                    };
                    let fn_obj = tco.get("function").and_then(|v| v.as_object());
                    let name = non_empty_str(fn_obj.and_then(|f| f.get("name")))
                        .or_else(|| non_empty_str(tco.get("name")))
                        .unwrap_or("");
                    if name.is_empty() {
                        continue;
                    }
                    let cid = value_as_id_str(tco.get("id"));
                    let raw_args = fn_obj
                        .and_then(|f| f.get("arguments"))
                        .or_else(|| tco.get("arguments"));
                    tool_calls.push(ToolCall {
                        id: cid,
                        kind: "function".to_string(),
                        function: ToolFunctionCall {
                            name: name.to_string(),
                            arguments: normalize_arguments_object(raw_args),
                            extra: Map::new(),
                        },
                        extra: Map::new(),
                    });
                }
            }
        }
        out.push(IrMessage {
            role,
            content,
            reasoning_content,
            tool_calls,
            multimodal_parts,
            tool_call_id,
            tool_name,
            finish_reason,
            extra: Map::new(),
        });
    }
    out
}

fn parse_sharegpt_conversations(items: &[Value]) -> Vec<IrMessage> {
    let mut out = Vec::new();
    for item in items {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let from_raw = non_empty_str(obj.get("from"))
            .or_else(|| non_empty_str(obj.get("role")))
            .unwrap_or("")
            .to_ascii_lowercase();
        let role = match from_raw.as_str() {
            "human" | "user" => "user",
            "gpt" | "assistant" | "model" => "assistant",
            "system" => "system",
            "tool" | "observation" => "tool",
            _ => continue,
        };
        let content = obj
            .get("value")
            .or_else(|| obj.get("content"))
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        out.push(IrMessage {
            role: role.to_string(),
            content,
            reasoning_content: None,
            tool_calls: Vec::new(),
            multimodal_parts: Vec::new(),
            tool_call_id: None,
            tool_name: None,
            finish_reason: None,
            extra: Map::new(),
        });
    }
    out
}

fn extract_choice_text(val: Option<&Value>) -> Option<String> {
    match val {
        Some(Value::String(s)) if !s.trim().is_empty() => Some(s.clone()),
        Some(Value::Object(m)) => m
            .get("content")
            .and_then(|v| v.as_str())
            .filter(|s| !s.trim().is_empty())
            .map(|s| s.to_string()),
        _ => None,
    }
}

pub fn load_jsonl_sessions(
    raw_path: &str,
    limit: Option<usize>,
    config: &Value,
) -> Result<IngestResult, String> {
    let default_model = config
        .get("default_model")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("anvil.first_party")
        .to_string();

    let files = collect_files_by_extension(raw_path, "jsonl", "jsonl", &[])?;
    let mut out = IngestResult {
        sources_scanned: files.len(),
        ..Default::default()
    };

    'outer: for (rel, path) in files {
        let Ok(bytes) = fs::read(&path) else {
            out.parse_errors += 1;
            continue;
        };
        let raw = String::from_utf8_lossy(&bytes);
        for (line_idx, line) in raw.lines().enumerate() {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            let Ok(val) = serde_json::from_str::<Value>(trimmed) else {
                out.parse_errors += 1;
                continue;
            };
            let Some(obj) = val.as_object() else {
                out.parse_errors += 1;
                continue;
            };

            let rejected_response = extract_choice_text(obj.get("rejected_response"))
                .or_else(|| extract_choice_text(obj.get("rejected")));

            let messages = if let Some(arr) = obj.get("messages").and_then(|v| v.as_array()) {
                parse_openai_messages(arr)
            } else if let Some(arr) = obj.get("conversations").and_then(|v| v.as_array()) {
                parse_sharegpt_conversations(arr)
            } else if let Some(chosen_text) = extract_choice_text(obj.get("chosen")) {
                let mut dpo_msgs = match obj.get("prompt") {
                    Some(Value::Array(arr)) => parse_openai_messages(arr),
                    Some(Value::String(s)) if !s.trim().is_empty() => vec![IrMessage {
                        role: "user".to_string(),
                        content: s.clone(),
                        reasoning_content: None,
                        tool_calls: Vec::new(),
                        multimodal_parts: Vec::new(),
                        tool_call_id: None,
                        tool_name: None,
                        finish_reason: None,
                        extra: Map::new(),
                    }],
                    _ => Vec::new(),
                };
                if dpo_msgs.is_empty() {
                    continue;
                }
                dpo_msgs.push(IrMessage {
                    role: "assistant".to_string(),
                    content: chosen_text,
                    reasoning_content: None,
                    tool_calls: Vec::new(),
                    multimodal_parts: Vec::new(),
                    tool_call_id: None,
                    tool_name: None,
                    finish_reason: Some("stop".to_string()),
                    extra: Map::new(),
                });
                dpo_msgs
            } else {
                continue;
            };
            if messages.is_empty() {
                continue;
            }

            let raw_id = non_empty_val_string(obj.get("session_id"))
                .or_else(|| non_empty_val_string(obj.get("id")))
                .unwrap_or_else(|| format!("{rel}#{}", line_idx + 1));
            let session_id = if raw_id.starts_with("jsonl:") {
                raw_id
            } else {
                format!("jsonl:{raw_id}")
            };

            let harness = non_empty_val_string(obj.get("harness"))
                .unwrap_or_else(|| "jsonl".to_string());

            let source_model = non_empty_val_string(obj.get("source_model"))
                .or_else(|| non_empty_val_string(obj.get("model")))
                .unwrap_or_else(|| default_model.clone());

            let source_provider = non_empty_val_string(obj.get("source_provider"))
                .unwrap_or_else(|| "jsonl".to_string());

            let timestamp = obj
                .get("timestamp")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();

            let mut seen_models: BTreeSet<String> = BTreeSet::new();
            seen_models.insert(source_model.clone());

            out.sessions.push(IrSession {
                schema_version: IR_SCHEMA_VERSION.to_string(),
                session_id,
                harness,
                source_model,
                source_provider,
                timestamp,
                tools: Vec::new(),
                messages,
                metadata: IrMetadata {
                    source_file: Some(rel.clone()),
                    split_group: None,
                    rejected_response,
                    source_models: seen_models.into_iter().collect(),
                    filter_tags: Vec::new(),
                    extra: Map::new(),
                },
                extra: Map::new(),
            });

            if let Some(lim) = limit {
                if out.sessions.len() >= lim {
                    break 'outer;
                }
            }
        }
    }

    Ok(out)
}

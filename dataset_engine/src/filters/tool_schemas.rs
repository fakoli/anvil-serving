//! Canonical per-harness tool schema injection plugin (`tool_schemas` v1.0.0).

use crate::filters::FilterOutcome;
use crate::ir::IrSession;
use crate::sources::sort_json_value;
use serde_json::{json, Value};

fn fn_tool(name: &str, description: &str, properties: Value, required: &[&str]) -> Value {
    sort_json_value(&json!({
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            }
        }
    }))
}

fn builtin_preset(harness: &str) -> Option<Vec<Value>> {
    match harness {
        "pi" => Some(vec![
            fn_tool("bash", "Execute a shell command.", json!({"command": {"type": "string"}}), &["command"]),
            fn_tool("edit", "Replace an exact string in a file.", json!({"path": {"type": "string"}, "oldText": {"type": "string"}, "newText": {"type": "string"}}), &["path", "oldText", "newText"]),
            fn_tool("read", "Read lines from a file.", json!({"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}}), &["path"]),
            fn_tool("write", "Write contents to a file.", json!({"path": {"type": "string"}, "content": {"type": "string"}}), &["path", "content"]),
        ]),
        "hermes" => Some(vec![
            fn_tool("read_file", "Read contents of a file.", json!({"path": {"type": "string"}}), &["path"]),
            fn_tool("search_files", "Search files for a pattern.", json!({"pattern": {"type": "string"}, "path": {"type": "string"}}), &["pattern"]),
            fn_tool("terminal", "Run a command in a terminal.", json!({"command": {"type": "string"}}), &["command"]),
            fn_tool("write_file", "Write contents to a file.", json!({"path": {"type": "string"}, "content": {"type": "string"}}), &["path", "content"]),
        ]),
        "claude" => Some(vec![
            fn_tool("Bash", "Run a shell command.", json!({"command": {"type": "string"}}), &["command"]),
            fn_tool("Edit", "Edit an existing file.", json!({"file_path": {"type": "string"}, "old_string": {"type": "string"}, "new_string": {"type": "string"}}), &["file_path", "old_string", "new_string"]),
            fn_tool("Read", "Read a file from disk.", json!({"file_path": {"type": "string"}}), &["file_path"]),
            fn_tool("Write", "Write a file to disk.", json!({"file_path": {"type": "string"}, "content": {"type": "string"}}), &["file_path", "content"]),
        ]),
        "codex" => Some(vec![
            fn_tool("apply_patch", "Apply a unified file patch.", json!({"patch": {"type": "string"}}), &["patch"]),
            fn_tool("exec_command", "Execute a shell command.", json!({"cmd": {"type": "string"}}), &["cmd"]),
            fn_tool("read_file", "Read a file from disk.", json!({"path": {"type": "string"}}), &["path"]),
        ]),
        _ => None,
    }
}

pub fn apply(config: &Value, mut session: IrSession) -> FilterOutcome {
    let use_builtin_presets = config
        .get("use_builtin_presets")
        .and_then(|v| v.as_bool())
        .unwrap_or(true);
    let overwrite_existing = config
        .get("overwrite_existing")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let only_if_tool_calls_present = config
        .get("only_if_tool_calls_present")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    if only_if_tool_calls_present && !session.messages.iter().any(|m| !m.tool_calls.is_empty()) {
        return FilterOutcome::Keep {
            session,
            turns_dropped: 0,
        };
    }
    if !overwrite_existing && !session.tools.is_empty() {
        return FilterOutcome::Keep {
            session,
            turns_dropped: 0,
        };
    }

    let custom_tools = config
        .get("attach_by_harness")
        .and_then(|v| v.as_object())
        .and_then(|m| m.get(&session.harness))
        .and_then(|v| v.as_array())
        .map(|arr| arr.iter().map(sort_json_value).collect::<Vec<Value>>());

    let selected = custom_tools.or_else(|| {
        if use_builtin_presets {
            builtin_preset(&session.harness)
        } else {
            None
        }
    });

    if let Some(tools) = selected {
        if !tools.is_empty() {
            session.tools = tools;
            session
                .metadata
                .filter_tags
                .push("tool_schemas:attached".to_string());
        }
    }

    FilterOutcome::Keep {
        session,
        turns_dropped: 0,
    }
}

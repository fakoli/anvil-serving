//! Quality, tool-error, final-turn, and keyword filtering plugin.

use crate::filters::FilterOutcome;
use crate::ir::IrSession;
use serde_json::Value;

fn parse_keywords(config: &Value, key: &str) -> Vec<String> {
    config
        .get(key)
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|item| item.as_str())
                .map(|s| s.trim().to_lowercase())
                .filter(|s| !s.is_empty())
                .collect()
        })
        .unwrap_or_default()
}

fn is_tool_error(content: &str) -> bool {
    let trimmed = content.trim();
    if trimmed.starts_with("Error") || trimmed.starts_with("Traceback") {
        return true;
    }
    if let Some(rest) = trimmed.strip_prefix("Command exited with code ") {
        let code_tok = rest.split_whitespace().next().unwrap_or("");
        if let Ok(code) = code_tok.parse::<i64>() {
            if code != 0 {
                return true;
            }
        }
    }
    if trimmed.contains("\"isError\": true")
        || trimmed.contains("\"isError\":true")
        || trimmed.contains("\"is_error\": true")
        || trimmed.contains("\"is_error\":true")
    {
        return true;
    }
    false
}

fn build_search_corpus(session: &IrSession) -> String {
    let mut parts: Vec<String> = Vec::new();
    for msg in &session.messages {
        if !msg.content.is_empty() {
            parts.push(msg.content.to_lowercase());
        }
        if let Some(rc) = &msg.reasoning_content {
            if !rc.is_empty() {
                parts.push(rc.to_lowercase());
            }
        }
        for tc in &msg.tool_calls {
            if !tc.function.name.is_empty() {
                parts.push(tc.function.name.to_lowercase());
            }
            if let Ok(serialized) = serde_json::to_string(&tc.function.arguments) {
                parts.push(serialized.to_lowercase());
            }
        }
    }
    parts.join("\n")
}

pub fn apply(config: &Value, mut session: IrSession) -> FilterOutcome {
    let min_assistant_turns = config
        .get("min_assistant_turns")
        .and_then(|v| v.as_u64())
        .unwrap_or(1) as usize;
    let max_tool_error_ratio = config
        .get("max_tool_error_ratio")
        .and_then(|v| v.as_f64())
        .unwrap_or(0.75);
    let require_final_assistant_text = config
        .get("require_final_assistant_text")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let require_any_keywords = parse_keywords(config, "require_any_keywords");
    let exclude_any_keywords = parse_keywords(config, "exclude_any_keywords");

    let assistant_count = session
        .messages
        .iter()
        .filter(|m| m.role == "assistant")
        .count();
    if assistant_count < min_assistant_turns {
        return FilterOutcome::Drop {
            reason: "too_few_assistant_turns".to_string(),
        };
    }

    let mut tool_total = 0usize;
    let mut tool_errors = 0usize;
    for msg in &session.messages {
        if msg.role == "tool" {
            tool_total += 1;
            if is_tool_error(&msg.content) {
                tool_errors += 1;
            }
        }
    }
    if tool_total > 0 && ((tool_errors as f64) / (tool_total as f64)) > max_tool_error_ratio {
        return FilterOutcome::Drop {
            reason: "high_tool_error_ratio".to_string(),
        };
    }

    if require_final_assistant_text {
        let last_non_sys = session
            .messages
            .iter()
            .rev()
            .find(|m| m.role != "system" && m.role != "developer");
        let valid_final = match last_non_sys {
            Some(m) => {
                m.role == "assistant" && !m.content.trim().is_empty() && m.tool_calls.is_empty()
            }
            None => false,
        };
        if !valid_final {
            return FilterOutcome::Drop {
                reason: "missing_final_assistant_text".to_string(),
            };
        }
    }

    if !require_any_keywords.is_empty() || !exclude_any_keywords.is_empty() {
        let corpus = build_search_corpus(&session);
        if !require_any_keywords.is_empty()
            && !require_any_keywords.iter().any(|kw| corpus.contains(kw))
        {
            return FilterOutcome::Drop {
                reason: "missing_required_keyword".to_string(),
            };
        }
        if exclude_any_keywords.iter().any(|kw| corpus.contains(kw)) {
            return FilterOutcome::Drop {
                reason: "excluded_keyword".to_string(),
            };
        }
    }

    session
        .metadata
        .filter_tags
        .push("quality_filter:pass".to_string());
    FilterOutcome::Keep {
        session,
        turns_dropped: 0,
    }
}

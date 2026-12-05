//! Turn and tool-call hygiene filter (`turn_hygiene` v1.0.0).

use crate::filters::FilterOutcome;
use crate::ir::{normalize_arguments_object, IrMessage, IrSession};
use serde_json::Value;
use std::collections::{HashSet, VecDeque};

pub(crate) fn message_char_len(msg: &IrMessage) -> usize {
    let tc_len: usize = msg
        .tool_calls
        .iter()
        .map(|tc| {
            let args_chars = serde_json::to_string(&tc.function.arguments)
                .map(|s| s.chars().count())
                .unwrap_or(2);
            tc.function.name.chars().count() + args_chars
        })
        .sum();
    let mm_len: usize = msg
        .multimodal_parts
        .iter()
        .map(|p| serde_json::to_string(p).map(|s| s.chars().count()).unwrap_or(2))
        .sum();
    msg.content.chars().count()
        + msg
            .reasoning_content
            .as_ref()
            .map(|r| r.chars().count())
            .unwrap_or(0)
        + tc_len
        + mm_len
}

pub fn apply(config: &Value, mut session: IrSession) -> FilterOutcome {
    let max_total_chars = config
        .get("max_total_chars")
        .and_then(|v| v.as_u64())
        .map(|n| n as usize)
        .unwrap_or(65_536);

    let mut seen_call_ids: HashSet<String> = HashSet::new();
    let mut cleaned: Vec<IrMessage> = Vec::with_capacity(session.messages.len());
    let mut turns_dropped = 0usize;

    for mut msg in session.messages {
        match msg.role.as_str() {
            "system" | "developer" | "user" => {
                if !msg.content.trim().is_empty() || !msg.multimodal_parts.is_empty() {
                    cleaned.push(msg);
                } else {
                    turns_dropped += 1;
                }
            }
            "assistant" => {
                for tc in &mut msg.tool_calls {
                    tc.function.arguments = normalize_arguments_object(Some(&tc.function.arguments));
                    if !tc.id.is_empty() {
                        seen_call_ids.insert(tc.id.clone());
                    }
                }
                let has_body = !msg.content.trim().is_empty()
                    || msg
                        .reasoning_content
                        .as_ref()
                        .map(|r| !r.trim().is_empty())
                        .unwrap_or(false)
                    || !msg.tool_calls.is_empty()
                    || !msg.multimodal_parts.is_empty();
                if has_body {
                    cleaned.push(msg);
                } else {
                    turns_dropped += 1;
                }
            }
            "tool" => {
                let valid = msg
                    .tool_call_id
                    .as_ref()
                    .map(|cid| !cid.is_empty() && seen_call_ids.contains(cid))
                    .unwrap_or(false);
                if valid {
                    cleaned.push(msg);
                } else {
                    turns_dropped += 1;
                }
            }
            _ => {
                turns_dropped += 1;
            }
        }
    }

    // Window cleanly from the tail at turn boundaries if over max_total_chars, preserving any leading system prompt.
    if max_total_chars > 0 {
        let total: usize = cleaned.iter().map(message_char_len).sum();
        if total > max_total_chars {
            let sys_prefix: Option<IrMessage> =
                if matches!(cleaned.first().map(|m| m.role.as_str()), Some("system") | Some("developer")) {
                    Some(cleaned.remove(0))
                } else {
                    None
                };
            let sys_cost = sys_prefix.as_ref().map(message_char_len).unwrap_or(0);
            let budget = max_total_chars.saturating_sub(sys_cost);

            let mut kept_tail: VecDeque<IrMessage> = VecDeque::new();
            let mut acc = 0usize;
            for msg in cleaned.iter().rev() {
                let c = message_char_len(msg);
                if !kept_tail.is_empty() && acc + c > budget {
                    break;
                }
                if kept_tail.is_empty() && c > budget {
                    break;
                }
                acc += c;
                kept_tail.push_front(msg.clone());
            }

            // Align window start to a user turn so we don't start mid-tool-call.
            while let Some(first) = kept_tail.front() {
                if first.role == "user" {
                    break;
                }
                kept_tail.pop_front();
            }
            // Count every message dropped from `cleaned` exactly once.
            turns_dropped += cleaned.len().saturating_sub(kept_tail.len());

            let mut valid_ids = HashSet::new();
            let mut final_msgs = Vec::with_capacity(kept_tail.len() + 1);
            if let Some(sys) = sys_prefix {
                final_msgs.push(sys);
            }
            for m in kept_tail {
                if m.role == "assistant" {
                    for tc in &m.tool_calls {
                        if !tc.id.is_empty() {
                            valid_ids.insert(tc.id.clone());
                        }
                    }
                    final_msgs.push(m);
                } else if m.role == "tool" {
                    if m.tool_call_id
                        .as_ref()
                        .map(|id| valid_ids.contains(id))
                        .unwrap_or(false)
                    {
                        final_msgs.push(m);
                    } else {
                        turns_dropped += 1;
                    }
                } else {
                    final_msgs.push(m);
                }
            }
            cleaned = final_msgs;
        }
    }

    let has_user = cleaned.iter().any(|m| m.role == "user");
    let has_assistant = cleaned.iter().any(|m| m.role == "assistant");
    if !has_user || !has_assistant {
        return FilterOutcome::Drop {
            reason: "empty_or_no_valid_turns".to_string(),
        };
    }

    session.messages = cleaned;
    session
        .metadata
        .filter_tags
        .push("turn_hygiene:pass".to_string());
    FilterOutcome::Keep {
        session,
        turns_dropped,
    }
}

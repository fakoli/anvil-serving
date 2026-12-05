//! Explicit multimodal content handling policy plugin (`multimodal_policy` v1.0.0).

use crate::filters::FilterOutcome;
use crate::ir::IrSession;
use serde_json::Value;

fn format_placeholder(part: &Value) -> String {
    let kind = part
        .get("kind")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("binary");
    let media_type = part
        .get("media_type")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty());
    match media_type {
        Some(mt) => format!("[multimodal:{kind}:{mt}]"),
        None => format!("[multimodal:{kind}]"),
    }
}

pub fn apply(config: &Value, mut session: IrSession) -> FilterOutcome {
    let policy = config
        .get("policy")
        .and_then(|v| v.as_str())
        .unwrap_or("strip_with_placeholder");

    let has_multimodal = session
        .messages
        .iter()
        .any(|m| !m.multimodal_parts.is_empty());
    if !has_multimodal {
        return FilterOutcome::Keep {
            session,
            turns_dropped: 0,
        };
    }

    match policy {
        "drop_session" => FilterOutcome::Drop {
            reason: "multimodal_content_dropped".to_string(),
        },
        "preserve_metadata" => {
            session
                .metadata
                .filter_tags
                .push("multimodal:preserved".to_string());
            FilterOutcome::Keep {
                session,
                turns_dropped: 0,
            }
        }
        _ => {
            for msg in &mut session.messages {
                if msg.multimodal_parts.is_empty() {
                    continue;
                }
                let placeholders: Vec<String> =
                    msg.multimodal_parts.iter().map(format_placeholder).collect();
                let suffix = placeholders.join("\n");
                if msg.content.is_empty() {
                    msg.content = suffix;
                } else {
                    msg.content = format!("{}\n{suffix}", msg.content);
                }
                msg.multimodal_parts.clear();
            }
            session
                .metadata
                .filter_tags
                .push("multimodal:placeholder".to_string());
            FilterOutcome::Keep {
                session,
                turns_dropped: 0,
            }
        }
    }
}

//! Built-in deterministic dataset filter and hygiene plugins.

pub mod dedup_sessions;
pub mod harness_balance;
pub mod model_allowlist;
pub mod multimodal_policy;
pub mod quality_filter;
pub mod redact_secrets;
pub mod thinking_loop;
pub mod tool_schemas;
pub mod turn_chunker;
pub mod turn_hygiene;

use crate::ir::IrSession;
use serde_json::Value;

#[derive(Debug, Clone)]
pub enum FilterOutcome {
    Keep { session: IrSession, turns_dropped: usize },
    Drop { reason: String },
}

pub fn apply_builtin_filter(
    plugin_id: &str,
    config: &Value,
    session: IrSession,
) -> Result<FilterOutcome, String> {
    match plugin_id {
        "model_allowlist" => Ok(model_allowlist::apply(config, session)),
        "thinking_loop" => Ok(thinking_loop::apply(config, session)),
        "turn_hygiene" => Ok(turn_hygiene::apply(config, session)),
        "redact_secrets" => Ok(redact_secrets::apply(config, session)),
        "quality_filter" => Ok(quality_filter::apply(config, session)),
        "tool_schemas" => Ok(tool_schemas::apply(config, session)),
        "multimodal_policy" => Ok(multimodal_policy::apply(config, session)),
        other => Err(format!("unknown builtin plugin: {other}")),
    }
}

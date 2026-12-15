//! ToS-clean local-model allowlist filter (`model_allowlist` v1.0.0).

use crate::filters::FilterOutcome;
use crate::ir::IrSession;
use serde_json::Value;

const DEFAULT_ALLOW_EXACT: &[&str] =
    &["llm.primary", "llm.secondary", "llm.thinking", "anvil.first_party"];
const DEFAULT_DENY_PATTERNS: &[&str] = &[
    "gpt-",
    "claude-",
    "codex",
    "openai",
    "anthropic",
    "gemini",
    "o1",
    "o3",
    "o4",
    "stealth/",
];

fn str_list(cfg: &Value, key: &str, defaults: &[&str]) -> Vec<String> {
    match cfg.get(key).and_then(|v| v.as_array()) {
        Some(arr) => arr
            .iter()
            .filter_map(|v| v.as_str().map(|s| s.trim().to_ascii_lowercase()))
            .filter(|s| !s.is_empty())
            .collect(),
        None => defaults.iter().map(|s| (*s).to_string()).collect(),
    }
}

fn matches_deny_pattern(norm: &str, deny: &str) -> bool {
    if matches!(deny, "o1" | "o3" | "o4") {
        let model_tail = norm.rsplit('/').next().unwrap_or(norm);
        return model_tail == deny
            || model_tail.starts_with(&format!("{deny}-"))
            || norm == deny
            || norm.starts_with(&format!("{deny}-"));
    }
    norm.starts_with(deny) || norm.contains(deny)
}

fn is_allowed(
    model: &str,
    allow_exact: &[String],
    allow_prefixes: &[String],
    deny_patterns: &[String],
) -> bool {
    let norm = model.trim().to_ascii_lowercase();
    if norm.is_empty() {
        return false;
    }
    for deny in deny_patterns {
        if matches_deny_pattern(&norm, deny) {
            return false;
        }
    }
    if allow_exact.iter().any(|a| a == &norm) {
        return true;
    }
    allow_prefixes.iter().any(|p| norm.starts_with(p))
}

pub fn apply(config: &Value, mut session: IrSession) -> FilterOutcome {
    let allow_exact = str_list(config, "allow_exact", DEFAULT_ALLOW_EXACT);
    let allow_prefixes = str_list(config, "allow_prefixes", &[]);
    let deny_patterns = str_list(config, "deny_patterns", DEFAULT_DENY_PATTERNS);

    let mut models_to_check: Vec<String> = Vec::new();
    if !session.source_model.trim().is_empty() {
        models_to_check.push(session.source_model.clone());
    }
    for m in &session.metadata.source_models {
        if !m.trim().is_empty() && !models_to_check.contains(m) {
            models_to_check.push(m.clone());
        }
    }

    if models_to_check.is_empty() {
        return FilterOutcome::Drop {
            reason: "disallowed_source_model".to_string(),
        };
    }

    for m in &models_to_check {
        if !is_allowed(m, &allow_exact, &allow_prefixes, &deny_patterns) {
            return FilterOutcome::Drop {
                reason: "disallowed_source_model".to_string(),
            };
        }
    }

    session
        .metadata
        .filter_tags
        .push("model_allowlist:pass".to_string());
    FilterOutcome::Keep {
        session,
        turns_dropped: 0,
    }
}

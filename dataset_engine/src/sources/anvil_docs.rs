//! Deterministic Markdown documentation Q&A generator (`anvil_docs`).

use crate::ir::{IrMessage, IrMetadata, IrSession, IR_SCHEMA_VERSION};
use crate::sources::{collect_files_by_extension, IngestResult};
use serde_json::{Map, Value};
use std::fs;
use std::path::Path;

const ANVIL_DOCS_SYSTEM: &str =
    "You are an expert assistant for Anvil Serving and Anvil State workflows.";
const SKIP_DIRS: &[&str] = &[".git", "node_modules", "target", ".venv", "__pycache__"];

fn strip_yaml_frontmatter(lines: &[&str]) -> usize {
    if lines.first().map(|l| l.trim()) != Some("---") {
        return 0;
    }
    for (idx, line) in lines.iter().enumerate().skip(1) {
        if line.trim() == "---" {
            return idx + 1;
        }
    }
    0
}

fn is_fence_toggle(trimmed: &str) -> bool {
    trimmed.starts_with("```") || trimmed.starts_with("~~~")
}

fn extract_sections(rel: &str, path: &Path, min_section_chars: usize) -> Result<Vec<IrSession>, String> {
    let raw_bytes = fs::read(path)
        .map_err(|e| format!("failed to read doc {}: {e}", path.display()))?;
    let raw = String::from_utf8_lossy(&raw_bytes);
    let normalized = raw.replace("\r\n", "\n");
    let lines: Vec<&str> = normalized.split('\n').collect();
    let start_idx = strip_yaml_frontmatter(&lines);

    let fallback_title = path
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("documentation")
        .to_string();

    let mut doc_title: Option<String> = None;
    let mut in_fence = false;
    let mut sections: Vec<(String, Vec<&str>)> = Vec::new();
    let mut current_heading: Option<String> = None;
    let mut current_lines: Vec<&str> = Vec::new();
    let mut intro_lines: Vec<&str> = Vec::new();

    for &line in &lines[start_idx..] {
        let trimmed = line.trim();
        if is_fence_toggle(trimmed) {
            in_fence = !in_fence;
        }
        if !in_fence {
            if let Some(rest) = trimmed.strip_prefix("# ") {
                if doc_title.is_none() && !rest.trim().is_empty() {
                    doc_title = Some(rest.trim().to_string());
                }
                continue;
            }
            if let Some(rest) = trimmed
                .strip_prefix("### ")
                .or_else(|| trimmed.strip_prefix("## "))
            {
                let heading = rest.trim().to_string();
                if !heading.is_empty() {
                    if let Some(prev) = current_heading.take() {
                        sections.push((prev, std::mem::take(&mut current_lines)));
                    }
                    current_heading = Some(heading);
                    continue;
                }
            }
        }
        if current_heading.is_some() {
            current_lines.push(line);
        } else {
            intro_lines.push(line);
        }
    }
    if let Some(prev) = current_heading.take() {
        sections.push((prev, current_lines));
    }

    let title = doc_title.unwrap_or(fallback_title);
    if sections.is_empty() {
        sections.push((title.clone(), intro_lines));
    }

    let split_group = format!("anvil_docs:{rel}");
    let mut out = Vec::new();
    for (heading, body_lines) in sections {
        let body = body_lines.join("\n").trim().to_string();
        if body.chars().count() < min_section_chars {
            continue;
        }
        let sec_idx = out.len();
        out.push(IrSession {
            schema_version: IR_SCHEMA_VERSION.to_string(),
            session_id: format!("anvil_docs:{rel}#{sec_idx}"),
            harness: "anvil_docs".to_string(),
            source_model: "anvil.first_party".to_string(),
            source_provider: "anvil_docs".to_string(),
            timestamp: String::new(),
            tools: Vec::new(),
            messages: vec![
                IrMessage {
                    role: "system".to_string(),
                    content: ANVIL_DOCS_SYSTEM.to_string(),
                    reasoning_content: None,
                    tool_calls: Vec::new(),
                    multimodal_parts: Vec::new(),
                    tool_call_id: None,
                    tool_name: None,
                    finish_reason: None,
                    extra: Map::new(),
                },
                IrMessage {
                    role: "user".to_string(),
                    content: format!("Explain {heading} in Anvil documentation ({title}, `{rel}`)."),
                    reasoning_content: None,
                    tool_calls: Vec::new(),
                    multimodal_parts: Vec::new(),
                    tool_call_id: None,
                    tool_name: None,
                    finish_reason: None,
                    extra: Map::new(),
                },
                IrMessage {
                    role: "assistant".to_string(),
                    content: body,
                    reasoning_content: None,
                    tool_calls: Vec::new(),
                    multimodal_parts: Vec::new(),
                    tool_call_id: None,
                    tool_name: None,
                    finish_reason: Some("stop".to_string()),
                    extra: Map::new(),
                },
            ],
            metadata: IrMetadata {
                source_file: Some(rel.to_string()),
                split_group: Some(split_group.clone()),
                rejected_response: None,
                source_models: vec!["anvil.first_party".to_string()],
                filter_tags: Vec::new(),
                extra: Map::new(),
            },
            extra: Map::new(),
        });
    }
    Ok(out)
}

pub fn load_anvil_docs_sessions(
    raw_path: &str,
    limit: Option<usize>,
    config: &Value,
) -> Result<IngestResult, String> {
    let min_section_chars = config
        .get("min_section_chars")
        .and_then(|v| v.as_u64())
        .map(|n| n as usize)
        .unwrap_or(80);

    let files = collect_files_by_extension(raw_path, "anvil_docs", "md", SKIP_DIRS)?;
    let mut out = IngestResult {
        sources_scanned: files.len(),
        ..Default::default()
    };

    for (rel, path) in files {
        match extract_sections(&rel, &path, min_section_chars) {
            Ok(items) => out.sessions.extend(items),
            Err(_) => out.parse_errors += 1,
        }
    }

    out.sessions.sort_by(|a, b| a.session_id.cmp(&b.session_id));
    if let Some(lim) = limit {
        out.sessions.truncate(lim);
    }
    Ok(out)
}

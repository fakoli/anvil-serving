//! Session source extractors (Pi, Hermes, Claude, Codex, generic JSONL, Anvil docs, and Anvil State).

pub mod anvil_docs;
pub mod anvil_state;
pub mod claude;
pub mod codex;
pub mod hermes;
pub mod jsonl;
pub mod pi;

use crate::ir::{IrSession, SourceSpec};
use serde_json::{Map, Value};
use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Debug, Default)]
pub struct IngestResult {
    pub sessions: Vec<IrSession>,
    pub sources_scanned: usize,
    pub parse_errors: usize,
}

pub fn is_local_model_alias(model: &str) -> bool {
    matches!(
        model.trim().to_ascii_lowercase().as_str(),
        "llm.primary" | "llm.secondary" | "llm.thinking"
    )
}

pub fn non_empty_str(val: Option<&Value>) -> Option<&str> {
    val.and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
}

pub fn non_empty_val_string(val: Option<&Value>) -> Option<String> {
    match val {
        Some(Value::String(s)) => {
            let trimmed = s.trim();
            if trimmed.is_empty() {
                None
            } else {
                Some(trimmed.to_string())
            }
        }
        Some(Value::Number(n)) => Some(n.to_string()),
        _ => None,
    }
}

pub fn value_as_id_str(val: Option<&Value>) -> String {
    match val {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Number(n)) => n.to_string(),
        _ => String::new(),
    }
}

pub fn sort_json_value(val: &Value) -> Value {
    match val {
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            let mut out = Map::new();
            for k in keys {
                out.insert(k.clone(), sort_json_value(&map[k]));
            }
            Value::Object(out)
        }
        Value::Array(arr) => Value::Array(arr.iter().map(sort_json_value).collect()),
        other => other.clone(),
    }
}

/// Extract safe, metadata-only multimodal descriptor without copying raw base64/URL bytes.
pub fn extract_multimodal_descriptor(block: &Value) -> Option<Value> {
    let obj = block.as_object()?;
    let btype = obj
        .get("type")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let kind = match btype.as_str() {
        "image" | "image_url" | "input_image" => "image",
        "audio" | "input_audio" => "audio",
        "document" | "file" => "document",
        "video" => "video",
        _ => return None,
    };
    let source_obj = obj.get("source").and_then(|v| v.as_object());
    let media_type = non_empty_str(obj.get("media_type"))
        .or_else(|| non_empty_str(obj.get("mime_type")))
        .or_else(|| non_empty_str(source_obj.and_then(|s| s.get("media_type"))))
        .map(str::to_string)
        .or_else(|| {
            if btype == "input_audio" {
                non_empty_str(
                    obj.get("input_audio")
                        .and_then(|v| v.as_object())
                        .and_then(|m| m.get("format")),
                )
                .map(|fmt| format!("audio/{fmt}"))
            } else {
                None
            }
        });
    let source_type = non_empty_str(source_obj.and_then(|s| s.get("type")))
        .map(str::to_string)
        .unwrap_or_else(|| {
            if btype == "image_url" || obj.get("image_url").is_some() {
                "url".to_string()
            } else {
                btype.clone()
            }
        });

    let mut out = Map::new();
    out.insert("kind".to_string(), Value::String(kind.to_string()));
    if let Some(mt) = media_type {
        out.insert("media_type".to_string(), Value::String(mt));
    }
    out.insert("source_type".to_string(), Value::String(source_type));
    Some(Value::Object(out))
}

pub fn extract_text_and_multimodal(
    content: Option<&Value>,
    allowed_text_types: &[&str],
) -> (String, Vec<Value>) {
    match content {
        Some(Value::String(s)) => (s.clone(), Vec::new()),
        Some(Value::Array(items)) => {
            let mut texts = Vec::new();
            let mut mm = Vec::new();
            for item in items {
                if let Some(s) = item.as_str() {
                    if !s.is_empty() {
                        texts.push(s.to_string());
                    }
                    continue;
                }
                if let Some(desc) = extract_multimodal_descriptor(item) {
                    mm.push(desc);
                    continue;
                }
                if let Some(obj) = item.as_object() {
                    let t = obj.get("type").and_then(|v| v.as_str()).unwrap_or("");
                    if allowed_text_types.contains(&t) {
                        if let Some(txt) = obj.get("text").and_then(|v| v.as_str()) {
                            if !txt.is_empty() {
                                texts.push(txt.to_string());
                            }
                        }
                    }
                }
            }
            (texts.join("\n"), mm)
        }
        _ => (String::new(), Vec::new()),
    }
}

fn collect_recursive_by_ext(
    root: &Path,
    dir: &Path,
    ext: &str,
    skip_dirs: &[&str],
    visited_dirs: &mut HashSet<PathBuf>,
    out: &mut Vec<(String, PathBuf)>,
) -> Result<(), String> {
    if let Ok(canon) = fs::canonicalize(dir) {
        if !visited_dirs.insert(canon) {
            return Ok(());
        }
    }
    let entries = fs::read_dir(dir)
        .map_err(|e| format!("failed to read directory {}: {e}", dir.display()))?;
    for entry in entries {
        let entry = entry.map_err(|e| format!("failed to read dir entry: {e}"))?;
        let path = entry.path();
        if path.is_dir() {
            let name = path.file_name().and_then(|s| s.to_str()).unwrap_or("");
            if skip_dirs.contains(&name) {
                continue;
            }
            collect_recursive_by_ext(root, &path, ext, skip_dirs, visited_dirs, out)?;
        } else if path.is_file() && path.extension().and_then(|s| s.to_str()) == Some(ext) {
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

/// Discover single file or recursively collect files with extension `ext` sorted by POSIX path.
pub fn collect_files_by_extension(
    raw_path: &str,
    label: &str,
    ext: &str,
    skip_dirs: &[&str],
) -> Result<Vec<(String, PathBuf)>, String> {
    let root = Path::new(raw_path);
    if !root.exists() {
        return Err(format!("{label} path does not exist: {raw_path}"));
    }
    if root.is_file() {
        let rel = root
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("input")
            .to_string();
        return Ok(vec![(rel, root.to_path_buf())]);
    }
    let mut files = Vec::new();
    let mut visited = HashSet::new();
    collect_recursive_by_ext(root, root, ext, skip_dirs, &mut visited, &mut files)?;
    files.sort_by(|a, b| a.0.cmp(&b.0));
    Ok(files)
}

pub fn ingest_all(sources: &[SourceSpec]) -> Result<IngestResult, String> {
    let mut out = IngestResult::default();
    for src in sources {
        let res = match src.kind.as_str() {
            "pi" => pi::load_pi_sessions(&src.path, src.limit)?,
            "hermes" => hermes::load_hermes_sessions(&src.path, src.limit)?,
            "claude" => claude::load_claude_sessions(&src.path, src.limit, &src.config)?,
            "codex" => codex::load_codex_sessions(&src.path, src.limit, &src.config)?,
            "jsonl" => jsonl::load_jsonl_sessions(&src.path, src.limit, &src.config)?,
            "anvil_docs" => {
                anvil_docs::load_anvil_docs_sessions(&src.path, src.limit, &src.config)?
            }
            "anvil_state" => {
                anvil_state::load_anvil_state_sessions(&src.path, src.limit, &src.config)?
            }
            other => return Err(format!("unsupported source kind: {other}")),
        };
        out.sources_scanned += res.sources_scanned;
        out.parse_errors += res.parse_errors;
        out.sessions.extend(res.sessions);
    }
    Ok(out)
}

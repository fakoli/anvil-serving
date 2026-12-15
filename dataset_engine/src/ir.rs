//! Canonical Intermediate Representation (IR) and run specification contracts.

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

pub const IR_SCHEMA_VERSION: &str = "anvil.dataset.ir/v1";
pub const MANIFEST_SCHEMA_VERSION: &str = "anvil.dataset.manifest/v1";
pub const PLUGIN_PROTOCOL_VERSION: &str = "anvil.dataset.plugin/v1";
pub const ENGINE_VERSION: &str = env!("CARGO_PKG_VERSION");

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ToolFunctionCall {
    pub name: String,
    #[serde(default = "default_empty_object")]
    pub arguments: Value, // Normalized to JSON Object
    #[serde(flatten, default, skip_serializing_if = "Map::is_empty")]
    pub extra: Map<String, Value>,
}

fn default_empty_object() -> Value {
    Value::Object(Map::new())
}

fn default_function_kind() -> String {
    "function".to_string()
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ToolCall {
    #[serde(default)]
    pub id: String,
    #[serde(rename = "type", default = "default_function_kind")]
    pub kind: String,
    pub function: ToolFunctionCall,
    #[serde(flatten, default, skip_serializing_if = "Map::is_empty")]
    pub extra: Map<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct IrMessage {
    pub role: String,
    #[serde(default)]
    pub content: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reasoning_content: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub tool_calls: Vec<ToolCall>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub multimodal_parts: Vec<Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_call_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub finish_reason: Option<String>,
    #[serde(flatten, default, skip_serializing_if = "Map::is_empty")]
    pub extra: Map<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
pub struct IrMetadata {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source_file: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub split_group: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub rejected_response: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub source_models: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub filter_tags: Vec<String>,
    #[serde(flatten, default, skip_serializing_if = "Map::is_empty")]
    pub extra: Map<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct IrSession {
    pub schema_version: String,
    pub session_id: String,
    pub harness: String,
    #[serde(default)]
    pub source_model: String,
    #[serde(default)]
    pub source_provider: String,
    #[serde(default)]
    pub timestamp: String,
    #[serde(default)]
    pub tools: Vec<Value>,
    pub messages: Vec<IrMessage>,
    #[serde(default)]
    pub metadata: IrMetadata,
    #[serde(flatten, default, skip_serializing_if = "Map::is_empty")]
    pub extra: Map<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SourceSpec {
    pub kind: String, // "pi" | "hermes" | "claude" | "codex" | "jsonl" | "anvil_docs" | "anvil_state"
    pub path: String,
    #[serde(default)]
    pub limit: Option<usize>,
    #[serde(default)]
    pub config: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PluginSpec {
    pub id: String,
    pub stage: String, // "filter" | "transform"
    pub kind: String,  // "builtin" | "exec"
    #[serde(default = "default_plugin_version")]
    pub version: String,
    #[serde(default)]
    pub command: Vec<String>,
    #[serde(default)]
    pub config: Value,
    #[serde(default = "default_timeout_ms")]
    pub timeout_ms: u64,
}

fn default_plugin_version() -> String {
    "1.0.0".to_string()
}

fn default_timeout_ms() -> u64 {
    30_000
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TargetSpec {
    pub engine: String,
    pub model_family: String,
    pub exporter: String,
    #[serde(default = "default_val_percent")]
    pub val_percent: u8,
}

fn default_val_percent() -> u8 {
    10
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RunSpec {
    pub sources: Vec<SourceSpec>,
    pub plugins: Vec<PluginSpec>,
    pub target: TargetSpec,
    pub out_dir: String,
    #[serde(default)]
    pub config_sha256: String,
    #[serde(default)]
    pub dry_run: bool,
    #[serde(default)]
    pub created_at_utc: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DropRecord {
    pub session_id: String,
    pub harness: String,
    pub source_model: String,
    pub plugin: String,
    pub reason: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AppliedPluginInfo {
    pub id: String,
    pub stage: String,
    pub kind: String,
    pub version: String,
    pub config: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ManifestCounts {
    pub sources_scanned: usize,
    pub sessions_ingested: usize,
    pub sessions_kept: usize,
    pub sessions_dropped: usize,
    pub train_records: usize,
    pub val_records: usize,
    pub turns_dropped: usize,
    pub parse_errors: usize,
    pub dropped_by_plugin: BTreeMap<String, BTreeMap<String, usize>>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ManifestArtifacts {
    pub train_jsonl: String,
    pub val_jsonl: String,
    pub train_sha256: String,
    pub val_sha256: String,
    pub dropped_report_jsonl: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ManifestTarget {
    pub engine: String,
    pub model_family: String,
    pub exporter: String,
    pub val_percent: u8,
    pub chat_template_contract: String,
    pub loss_mask_policy: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DatasetManifest {
    pub schema_version: String,
    pub created_at_utc: String,
    pub engine: String,
    pub engine_version: String,
    pub sources: Vec<String>,
    pub target: ManifestTarget,
    pub config_sha256: String,
    pub plugins_applied: Vec<AppliedPluginInfo>,
    pub counts: ManifestCounts,
    pub artifacts: ManifestArtifacts,
    pub elapsed_ms: u128,
}

pub fn sha256_hex(bytes: &[u8]) -> String {
    let mut hasher = Sha256::new();
    hasher.update(bytes);
    let digest = hasher.finalize();
    let mut s = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write;
        let _ = write!(&mut s, "{:02x}", b);
    }
    s
}

/// Normalize tool arguments into a JSON Object, matching Python reference parity.
pub fn normalize_arguments_object(raw: Option<&Value>) -> Value {
    match raw {
        None | Some(Value::Null) => Value::Object(Map::new()),
        Some(Value::Object(m)) => Value::Object(m.clone()),
        Some(Value::String(s)) => {
            let trimmed = s.trim();
            if trimmed.is_empty() {
                return Value::Object(Map::new());
            }
            match serde_json::from_str::<Value>(trimmed) {
                Ok(Value::Object(m)) => Value::Object(m),
                Ok(other_json) => {
                    let mut m = Map::new();
                    m.insert("value".to_string(), other_json);
                    Value::Object(m)
                }
                Err(_) => {
                    let mut m = Map::new();
                    m.insert("raw".to_string(), Value::String(s.clone()));
                    Value::Object(m)
                }
            }
        }
        Some(other) => {
            let mut m = Map::new();
            m.insert("value".to_string(), other.clone());
            Value::Object(m)
        }
    }
}

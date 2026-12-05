//! FLARE Qwen4 SFT exporter (`flare_qwen4_sft` v1.0.0).
//!
//! Streams records atomically and aligns outputs with Qwen4 FLARE's
//! `frontend.chat-template` contract:
//! - `reasoning_effort` strictly in `{"xhigh", "high", "low", "off"}`
//! - `preserve_thinking`: `true`
//! - `tool_calls[].function.arguments` strictly a JSON Object
//! - `loss_mask_policy`: `"assistant_only"`

use crate::ir::{
    normalize_arguments_object, sha256_hex, DropRecord, IrSession, ManifestArtifacts,
    ManifestTarget, TargetSpec,
};
use serde::Serialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::{BufWriter, Write};
use std::path::Path;

#[derive(Serialize)]
struct FlareToolFunction<'a> {
    name: &'a str,
    arguments: &'a Value,
}

#[derive(Serialize)]
struct FlareToolCall<'a> {
    id: &'a str,
    #[serde(rename = "type")]
    kind: &'a str,
    function: FlareToolFunction<'a>,
}

#[derive(Serialize)]
struct FlareMessage<'a> {
    role: &'a str,
    content: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    reasoning_content: Option<&'a str>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    tool_calls: Vec<FlareToolCall<'a>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    tool_call_id: Option<&'a str>,
}

#[derive(Serialize)]
struct FlareTargetMeta<'a> {
    engine: &'a str,
    model_family: &'a str,
    chat_template_contract: &'a str,
}

#[derive(Serialize)]
struct FlareSftRecord<'a> {
    id: &'a str,
    harness: &'a str,
    source_model: &'a str,
    split: &'a str,
    reasoning_effort: &'a str,
    preserve_thinking: bool,
    loss_mask_policy: &'a str,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    tools: &'a Vec<Value>,
    messages: Vec<FlareMessage<'a>>,
    flare_target: FlareTargetMeta<'a>,
}

pub struct ExportSummary {
    pub train_records: usize,
    pub val_records: usize,
    pub artifacts: ManifestArtifacts,
    pub target_meta: ManifestTarget,
}

struct HashingWriter {
    writer: BufWriter<File>,
    hasher: Sha256,
}

impl HashingWriter {
    fn create(path: &Path) -> Result<Self, String> {
        let f = File::create(path)
            .map_err(|e| format!("failed creating {}: {e}", path.display()))?;
        Ok(Self {
            writer: BufWriter::new(f),
            hasher: Sha256::new(),
        })
    }

    fn write_line(&mut self, line: &str) -> Result<(), String> {
        self.hasher.update(line.as_bytes());
        self.hasher.update(b"\n");
        self.writer
            .write_all(line.as_bytes())
            .and_then(|_| self.writer.write_all(b"\n"))
            .map_err(|e| format!("failed writing jsonl line: {e}"))
    }

    fn finish(mut self) -> Result<String, String> {
        self.writer
            .flush()
            .map_err(|e| format!("failed flushing output file: {e}"))?;
        let digest = self.hasher.finalize();
        let mut s = String::with_capacity(64);
        for b in digest {
            use std::fmt::Write;
            let _ = write!(&mut s, "{:02x}", b);
        }
        Ok(s)
    }
}

fn deterministic_split(session: &IrSession, val_percent: u8) -> &'static str {
    if val_percent == 0 {
        return "train";
    }
    if val_percent >= 100 {
        return "val";
    }
    let custom_group = session
        .metadata
        .split_group
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let base_id = custom_group.unwrap_or_else(|| crate::filters::turn_chunker::base_session_id(&session.session_id));
    let hex = sha256_hex(base_id.as_bytes());
    let bucket = u8::from_str_radix(&hex[..2], 16).unwrap_or(0) % 100;
    if bucket < val_percent {
        "val"
    } else {
        "train"
    }
}

pub fn export_flare_qwen4_sft(
    out_dir: &str,
    sessions: &[IrSession],
    drops: &[DropRecord],
    target: &TargetSpec,
) -> Result<ExportSummary, String> {
    let out_path = Path::new(out_dir);
    fs::create_dir_all(out_path)
        .map_err(|e| format!("failed creating output directory {}: {e}", out_path.display()))?;

    let train_path = out_path.join("train.jsonl");
    let val_path = out_path.join("val.jsonl");
    let dropped_path = out_path.join("dropped.jsonl");

    let train_tmp = out_path.join(".train.jsonl.tmp");
    let val_tmp = out_path.join(".val.jsonl.tmp");
    let dropped_tmp = out_path.join(".dropped.jsonl.tmp");

    let mut train_w = HashingWriter::create(&train_tmp)?;
    let mut val_w = HashingWriter::create(&val_tmp)?;
    let mut train_count = 0usize;
    let mut val_count = 0usize;

    let mut sorted_sessions: Vec<&IrSession> = sessions.iter().collect();
    sorted_sessions.sort_by(|a, b| a.session_id.cmp(&b.session_id));

    for sess in sorted_sessions {
        let has_thinking = sess
            .messages
            .iter()
            .any(|m| m.role == "assistant" && m.reasoning_content.as_ref().is_some_and(|r| !r.is_empty()));
        let effort = if has_thinking { "high" } else { "off" };
        let split = deterministic_split(sess, target.val_percent);

        let mut owned_args: Vec<Value> = Vec::new();
        for m in &sess.messages {
            for tc in &m.tool_calls {
                owned_args.push(normalize_arguments_object(Some(&tc.function.arguments)));
            }
        }
        let mut normalized_msgs = Vec::with_capacity(sess.messages.len());
        let mut arg_idx = 0usize;
        for m in &sess.messages {
            let mut tcs = Vec::with_capacity(m.tool_calls.len());
            for tc in &m.tool_calls {
                tcs.push(FlareToolCall {
                    id: &tc.id,
                    kind: &tc.kind,
                    function: FlareToolFunction {
                        name: &tc.function.name,
                        arguments: &owned_args[arg_idx],
                    },
                });
                arg_idx += 1;
            }
            normalized_msgs.push(FlareMessage {
                role: &m.role,
                content: &m.content,
                reasoning_content: m.reasoning_content.as_deref().filter(|r| !r.is_empty()),
                tool_calls: tcs,
                tool_call_id: m.tool_call_id.as_deref().filter(|id| !id.is_empty()),
            });
        }

        let rec = FlareSftRecord {
            id: &sess.session_id,
            harness: &sess.harness,
            source_model: &sess.source_model,
            split,
            reasoning_effort: effort,
            preserve_thinking: true,
            loss_mask_policy: "assistant_only",
            tools: &sess.tools,
            messages: normalized_msgs,
            flare_target: FlareTargetMeta {
                engine: &target.engine,
                model_family: &target.model_family,
                chat_template_contract: "qwen4-flare-v1",
            },
        };
        let line = serde_json::to_string(&rec)
            .map_err(|e| format!("failed serializing SFT record {}: {e}", sess.session_id))?;
        if split == "val" {
            val_w.write_line(&line)?;
            val_count += 1;
        } else {
            train_w.write_line(&line)?;
            train_count += 1;
        }
    }

    let train_sha256 = train_w.finish()?;
    let val_sha256 = val_w.finish()?;
    fs::rename(&train_tmp, &train_path)
        .map_err(|e| format!("failed renaming {}: {e}", train_path.display()))?;
    fs::rename(&val_tmp, &val_path)
        .map_err(|e| format!("failed renaming {}: {e}", val_path.display()))?;

    {
        let drop_file = File::create(&dropped_tmp)
            .map_err(|e| format!("failed creating {}: {e}", dropped_tmp.display()))?;
        let mut writer = BufWriter::new(drop_file);
        for d in drops {
            let line = serde_json::to_string(d)
                .map_err(|e| format!("failed serializing drop record: {e}"))?;
            writer
                .write_all(line.as_bytes())
                .and_then(|_| writer.write_all(b"\n"))
                .map_err(|e| format!("failed writing drop ledger: {e}"))?;
        }
        writer
            .flush()
            .map_err(|e| format!("failed flushing drop ledger: {e}"))?;
    }
    fs::rename(&dropped_tmp, &dropped_path)
        .map_err(|e| format!("failed renaming {}: {e}", dropped_path.display()))?;

    Ok(ExportSummary {
        train_records: train_count,
        val_records: val_count,
        artifacts: ManifestArtifacts {
            train_jsonl: train_path.to_string_lossy().to_string(),
            val_jsonl: val_path.to_string_lossy().to_string(),
            train_sha256,
            val_sha256,
            dropped_report_jsonl: dropped_path.to_string_lossy().to_string(),
        },
        target_meta: ManifestTarget {
            engine: target.engine.clone(),
            model_family: target.model_family.clone(),
            exporter: target.exporter.clone(),
            val_percent: target.val_percent,
            chat_template_contract: "qwen4-flare-v1".to_string(),
            loss_mask_policy: "assistant_only".to_string(),
        },
    })
}

//! OpenAI chat-completions SFT JSONL exporter (`openai_sft` v1.0.0).

use crate::exporters::{
    deterministic_split, write_dropped_ledger, ExportSummary, HashingWriter,
};
use crate::ir::{
    normalize_arguments_object, DropRecord, IrSession, ManifestArtifacts, ManifestTarget,
    TargetSpec,
};
use serde::Serialize;
use serde_json::Value;
use std::fs;
use std::path::Path;

#[derive(Serialize)]
struct OpenAiToolFunction<'a> {
    name: &'a str,
    arguments: &'a str,
}

#[derive(Serialize)]
struct OpenAiToolCall<'a> {
    id: &'a str,
    #[serde(rename = "type")]
    kind: &'a str,
    function: OpenAiToolFunction<'a>,
}

#[derive(Serialize)]
struct OpenAiMessage<'a> {
    role: &'a str,
    content: &'a str,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    tool_calls: Vec<OpenAiToolCall<'a>>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    multimodal_parts: &'a Vec<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    tool_call_id: Option<&'a str>,
}

#[derive(Serialize)]
struct OpenAiRecordMeta<'a> {
    harness: &'a str,
    source_model: &'a str,
    split: &'a str,
}

#[derive(Serialize)]
struct OpenAiSftRecord<'a> {
    id: &'a str,
    messages: Vec<OpenAiMessage<'a>>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    tools: &'a Vec<Value>,
    metadata: OpenAiRecordMeta<'a>,
}

pub fn export_openai_sft(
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
        let split = deterministic_split(sess, target.val_percent);

        let mut owned_arg_strings: Vec<String> = Vec::new();
        for m in &sess.messages {
            for tc in &m.tool_calls {
                let norm = normalize_arguments_object(Some(&tc.function.arguments));
                let s = serde_json::to_string(&norm).unwrap_or_else(|_| "{}".to_string());
                owned_arg_strings.push(s);
            }
        }

        let mut msgs_out = Vec::with_capacity(sess.messages.len());
        let mut arg_idx = 0usize;
        for m in &sess.messages {
            let mut tcs = Vec::with_capacity(m.tool_calls.len());
            for tc in &m.tool_calls {
                tcs.push(OpenAiToolCall {
                    id: &tc.id,
                    kind: &tc.kind,
                    function: OpenAiToolFunction {
                        name: &tc.function.name,
                        arguments: &owned_arg_strings[arg_idx],
                    },
                });
                arg_idx += 1;
            }
            msgs_out.push(OpenAiMessage {
                role: &m.role,
                content: &m.content,
                tool_calls: tcs,
                multimodal_parts: &m.multimodal_parts,
                tool_call_id: m.tool_call_id.as_deref().filter(|id| !id.is_empty()),
            });
        }

        let rec = OpenAiSftRecord {
            id: &sess.session_id,
            messages: msgs_out,
            tools: &sess.tools,
            metadata: OpenAiRecordMeta {
                harness: &sess.harness,
                source_model: &sess.source_model,
                split,
            },
        };
        let line = serde_json::to_string(&rec)
            .map_err(|e| format!("failed serializing openai_sft record {}: {e}", sess.session_id))?;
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
    write_dropped_ledger(&dropped_tmp, &dropped_path, drops)?;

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
            chat_template_contract: "openai-chat-v1".to_string(),
            loss_mask_policy: "assistant_only".to_string(),
        },
    })
}

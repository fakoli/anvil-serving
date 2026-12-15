//! Fast deterministic batch dataset engine for Anvil Serving.

mod exporters;
mod filters;
mod ir;
mod plugins;
mod sources;

use crate::exporters::flare_qwen4_sft::export_flare_qwen4_sft;
use crate::exporters::openai_sft::export_openai_sft;
use crate::exporters::preference_jsonl::{build_preference_pairs, export_preference_jsonl};
use crate::filters::{
    apply_builtin_filter, dedup_sessions, harness_balance, turn_chunker, FilterOutcome,
};
use crate::ir::{
    AppliedPluginInfo, DatasetManifest, DropRecord, ManifestArtifacts, ManifestCounts,
    ManifestTarget, RunSpec, ENGINE_VERSION, MANIFEST_SCHEMA_VERSION,
};
use crate::plugins::exec_plugin::run_exec_plugin_batch;
use crate::sources::ingest_all;
use rayon::prelude::*;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::env;
use std::fs;
use std::path::Path;
use std::process;
use std::time::Instant;

fn builtin_plugins_catalog() -> Value {
    json!({
        "engine": "rust",
        "engine_version": ENGINE_VERSION,
        "plugins": [
            {
                "id": "model_allowlist",
                "stage": "filter",
                "kind": "builtin",
                "version": "1.0.0",
                "summary": "Enforce ToS-clean local model allowlist (drops proprietary/cloud traces)."
            },
            {
                "id": "thinking_loop",
                "stage": "filter",
                "kind": "builtin",
                "version": "1.0.0",
                "summary": "Detect and drop repetitive or length-exhausted thinking loops (e.g. GLM-5.3 loops)."
            },
            {
                "id": "turn_hygiene",
                "stage": "transform",
                "kind": "builtin",
                "version": "1.0.0",
                "summary": "Drop empty/orphan turns, normalize tool_call arguments to JSON objects, and window cleanly."
            },
            {
                "id": "redact_secrets",
                "stage": "transform",
                "kind": "builtin",
                "version": "1.0.0",
                "summary": "Redact secret tokens (API keys, Bearer tokens, PEM blocks) across messages, thinking, and tool args."
            },
            {
                "id": "quality_filter",
                "stage": "filter",
                "kind": "builtin",
                "version": "1.0.0",
                "summary": "Filter by assistant turn count, tool error ratio, final assistant response, and keyword rules."
            },
            {
                "id": "dedup_sessions",
                "stage": "filter",
                "kind": "builtin",
                "version": "1.0.0",
                "summary": "Deterministically deduplicate identical normalized conversation trajectories."
            },
            {
                "id": "turn_chunker",
                "stage": "transform",
                "kind": "builtin",
                "version": "1.0.0",
                "summary": "Chunk oversized sessions with overlap while preserving atomic tool call/result groups and train/val split affinity."
            },
            {
                "id": "harness_balance",
                "stage": "filter",
                "kind": "builtin",
                "version": "1.0.0",
                "summary": "Deterministically cap surviving sessions per harness."
            },
            {
                "id": "tool_schemas",
                "stage": "transform",
                "kind": "builtin",
                "version": "1.0.0",
                "summary": "Attach canonical OpenAI-style tool schema definitions per harness."
            },
            {
                "id": "multimodal_policy",
                "stage": "transform",
                "kind": "builtin",
                "version": "1.0.0",
                "summary": "Enforce explicit handling of multimodal content parts (strip_with_placeholder, drop_session, preserve_metadata)."
            }
        ],
        "exporters": [
            {
                "id": "flare_qwen4_sft",
                "version": "1.0.0",
                "summary": "Emit Qwen4 FLARE SFT JSONL aligned to frontend.chat-template with assistant-only loss mask metadata."
            },
            {
                "id": "openai_sft",
                "version": "1.0.0",
                "summary": "Emit standard OpenAI chat-completions SFT JSONL with stringified tool_calls arguments."
            },
            {
                "id": "preference_jsonl",
                "version": "1.0.0",
                "summary": "Emit DPO/ORPO preference pairs from explicit rejected turns or paired anvil_state rejection verdicts."
            }
        ]
    })
}

fn record_drop(
    counts: &mut BTreeMap<String, BTreeMap<String, usize>>,
    drops: &mut Vec<DropRecord>,
    session_id: String,
    harness: String,
    source_model: String,
    plugin_id: &str,
    reason: String,
) {
    *counts
        .entry(plugin_id.to_string())
        .or_default()
        .entry(reason.clone())
        .or_insert(0) += 1;
    drops.push(DropRecord {
        session_id,
        harness,
        source_model,
        plugin: plugin_id.to_string(),
        reason,
    });
}

fn run_pipeline(spec: RunSpec) -> Result<Value, String> {
    let started = Instant::now();
    let source_kinds: Vec<String> = spec.sources.iter().map(|s| s.kind.clone()).collect();
    let ingest = ingest_all(&spec.sources)?;
    let sessions_ingested = ingest.sessions.len();
    let mut active = ingest.sessions;
    active.sort_by(|a, b| a.session_id.cmp(&b.session_id));

    let mut dropped_by_plugin: BTreeMap<String, BTreeMap<String, usize>> = BTreeMap::new();
    let mut drops: Vec<DropRecord> = Vec::new();
    let mut turns_dropped = 0usize;
    let mut applied_plugins: Vec<AppliedPluginInfo> = Vec::new();

    for plugin in &spec.plugins {
        applied_plugins.push(AppliedPluginInfo {
            id: plugin.id.clone(),
            stage: plugin.stage.clone(),
            kind: plugin.kind.clone(),
            version: plugin.version.clone(),
            config: plugin.config.clone(),
        });

        match plugin.kind.as_str() {
            "builtin" => match plugin.id.as_str() {
                "dedup_sessions" | "turn_chunker" | "harness_balance" => {
                    let (kept, batch_drops) = match plugin.id.as_str() {
                        "dedup_sessions" => dedup_sessions::apply_batch(&plugin.config, active),
                        "turn_chunker" => turn_chunker::apply_batch(&plugin.config, active),
                        "harness_balance" => harness_balance::apply_batch(&plugin.config, active),
                        _ => unreachable!(),
                    };
                    for (sess, reason) in batch_drops {
                        record_drop(
                            &mut dropped_by_plugin,
                            &mut drops,
                            sess.session_id,
                            sess.harness,
                            sess.source_model,
                            &plugin.id,
                            reason,
                        );
                    }
                    active = kept;
                }
                _ => {
                    // Only clone the three metadata strings needed for DropRecord, not the entire message body.
                    let outcomes: Vec<((String, String, String), Result<FilterOutcome, String>)> =
                        active
                            .into_par_iter()
                            .map(|sess| {
                                let drop_meta = (
                                    sess.session_id.clone(),
                                    sess.harness.clone(),
                                    sess.source_model.clone(),
                                );
                                let res = apply_builtin_filter(&plugin.id, &plugin.config, sess);
                                (drop_meta, res)
                            })
                            .collect();

                    let mut next_active = Vec::with_capacity(outcomes.len());
                    for ((sid, harness, smodel), outcome_res) in outcomes {
                        match outcome_res? {
                            FilterOutcome::Keep {
                                session,
                                turns_dropped: td,
                            } => {
                                turns_dropped += td;
                                next_active.push(session);
                            }
                            FilterOutcome::Drop { reason } => {
                                record_drop(
                                    &mut dropped_by_plugin,
                                    &mut drops,
                                    sid,
                                    harness,
                                    smodel,
                                    &plugin.id,
                                    reason,
                                );
                            }
                        }
                    }
                    active = next_active;
                }
            },
            "exec" => {
                let (kept, exec_drops) = run_exec_plugin_batch(plugin, active)?;
                for (orig, reason) in exec_drops {
                    record_drop(
                        &mut dropped_by_plugin,
                        &mut drops,
                        orig.session_id,
                        orig.harness,
                        orig.source_model,
                        &plugin.id,
                        reason,
                    );
                }
                active = kept;
            }
            other => {
                return Err(format!("unsupported plugin kind: {other}"));
            }
        }
    }

    let exporter_id = spec.target.exporter.as_str();
    if !matches!(
        exporter_id,
        "flare_qwen4_sft" | "openai_sft" | "preference_jsonl"
    ) {
        return Err(format!("unsupported exporter: {}", spec.target.exporter));
    }

    let (sessions_kept, sessions_dropped, train_records, val_records, artifacts, target_meta, manifest_path) =
        if exporter_id == "preference_jsonl" {
            let (pairs, unpaired) = build_preference_pairs(&active);
            for (sess, reason) in unpaired {
                record_drop(
                    &mut dropped_by_plugin,
                    &mut drops,
                    sess.session_id.clone(),
                    sess.harness.clone(),
                    sess.source_model.clone(),
                    "preference_jsonl",
                    reason.to_string(),
                );
            }
            let kept_count = pairs.len();
            let dropped_count = drops.len();
            if spec.dry_run {
                (
                    kept_count,
                    dropped_count,
                    0,
                    0,
                    ManifestArtifacts {
                        train_jsonl: String::new(),
                        val_jsonl: String::new(),
                        train_sha256: String::new(),
                        val_sha256: String::new(),
                        dropped_report_jsonl: String::new(),
                    },
                    ManifestTarget {
                        engine: spec.target.engine.clone(),
                        model_family: spec.target.model_family.clone(),
                        exporter: spec.target.exporter.clone(),
                        val_percent: spec.target.val_percent,
                        chat_template_contract: "preference-dpo-v1".to_string(),
                        loss_mask_policy: "preference_pair".to_string(),
                    },
                    Value::Null,
                )
            } else {
                let summary =
                    export_preference_jsonl(&spec.out_dir, &pairs, &drops, &spec.target)?;
                let mpath = Path::new(&spec.out_dir).join("manifest.json");
                (
                    kept_count,
                    dropped_count,
                    summary.train_records,
                    summary.val_records,
                    summary.artifacts,
                    summary.target_meta,
                    Value::String(mpath.to_string_lossy().to_string()),
                )
            }
        } else {
            let kept_count = active.len();
            let dropped_count = drops.len();
            if spec.dry_run {
                let contract = if exporter_id == "openai_sft" {
                    "openai-chat-v1"
                } else {
                    "qwen4-flare-v1"
                };
                (
                    kept_count,
                    dropped_count,
                    0,
                    0,
                    ManifestArtifacts {
                        train_jsonl: String::new(),
                        val_jsonl: String::new(),
                        train_sha256: String::new(),
                        val_sha256: String::new(),
                        dropped_report_jsonl: String::new(),
                    },
                    ManifestTarget {
                        engine: spec.target.engine.clone(),
                        model_family: spec.target.model_family.clone(),
                        exporter: spec.target.exporter.clone(),
                        val_percent: spec.target.val_percent,
                        chat_template_contract: contract.to_string(),
                        loss_mask_policy: "assistant_only".to_string(),
                    },
                    Value::Null,
                )
            } else {
                let summary = if exporter_id == "openai_sft" {
                    export_openai_sft(&spec.out_dir, &active, &drops, &spec.target)?
                } else {
                    export_flare_qwen4_sft(&spec.out_dir, &active, &drops, &spec.target)?
                };
                let mpath = Path::new(&spec.out_dir).join("manifest.json");
                (
                    kept_count,
                    dropped_count,
                    summary.train_records,
                    summary.val_records,
                    summary.artifacts,
                    summary.target_meta,
                    Value::String(mpath.to_string_lossy().to_string()),
                )
            }
        };

    let elapsed_ms = started.elapsed().as_millis();
    let manifest = DatasetManifest {
        schema_version: MANIFEST_SCHEMA_VERSION.to_string(),
        created_at_utc: spec.created_at_utc,
        engine: "rust".to_string(),
        engine_version: ENGINE_VERSION.to_string(),
        sources: source_kinds,
        target: target_meta,
        config_sha256: spec.config_sha256,
        plugins_applied: applied_plugins,
        counts: ManifestCounts {
            sources_scanned: ingest.sources_scanned,
            sessions_ingested,
            sessions_kept,
            sessions_dropped,
            train_records,
            val_records,
            turns_dropped,
            parse_errors: ingest.parse_errors,
            dropped_by_plugin,
        },
        artifacts,
        elapsed_ms,
    };

    if !spec.dry_run {
        let mpath = Path::new(&spec.out_dir).join("manifest.json");
        let tmp_path = Path::new(&spec.out_dir).join(".manifest.json.tmp");
        let body = serde_json::to_string_pretty(&manifest)
            .map_err(|e| format!("failed serializing manifest: {e}"))?;
        fs::write(&tmp_path, format!("{body}\n"))
            .map_err(|e| format!("failed writing temp manifest {}: {e}", tmp_path.display()))?;
        fs::rename(&tmp_path, &mpath)
            .map_err(|e| format!("failed renaming manifest {}: {e}", mpath.display()))?;
    }

    Ok(json!({
        "ok": true,
        "dry_run": spec.dry_run,
        "manifest_path": manifest_path,
        "manifest": manifest,
    }))
}

fn main() {
    let args: Vec<String> = env::args().collect();
    if args.len() < 2 {
        eprintln!("usage: anvil-dataset-engine <plugins|run --spec PATH>");
        process::exit(2);
    }

    match args[1].as_str() {
        "plugins" => {
            println!(
                "{}",
                serde_json::to_string_pretty(&builtin_plugins_catalog()).unwrap()
            );
        }
        "run" => {
            let mut spec_path: Option<String> = None;
            let mut i = 2usize;
            while i < args.len() {
                if args[i] == "--spec" && i + 1 < args.len() {
                    spec_path = Some(args[i + 1].clone());
                    i += 2;
                } else {
                    eprintln!("unknown or incomplete argument: {}", args[i]);
                    process::exit(2);
                }
            }
            let Some(path) = spec_path else {
                eprintln!("--spec PATH is required");
                process::exit(2);
            };
            let raw = match fs::read_to_string(&path) {
                Ok(r) => r,
                Err(e) => {
                    eprintln!("failed reading spec {path}: {e}");
                    process::exit(1);
                }
            };
            let spec: RunSpec = match serde_json::from_str(&raw) {
                Ok(s) => s,
                Err(e) => {
                    eprintln!("invalid spec JSON {path}: {e}");
                    process::exit(1);
                }
            };
            match run_pipeline(spec) {
                Ok(out) => println!("{}", serde_json::to_string(&out).unwrap()),
                Err(e) => {
                    eprintln!("dataset engine error: {e}");
                    process::exit(1);
                }
            }
        }
        other => {
            eprintln!("unknown subcommand: {other}");
            process::exit(2);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ir::{IrMessage, IrMetadata, IrSession, IR_SCHEMA_VERSION};
    use serde_json::Map;

    fn make_session(id: &str, model: &str, think: Option<&str>, content: &str, finish: Option<&str>) -> IrSession {
        IrSession {
            schema_version: IR_SCHEMA_VERSION.to_string(),
            session_id: id.to_string(),
            harness: "pi".to_string(),
            source_model: model.to_string(),
            source_provider: "anvil".to_string(),
            timestamp: "2026-12-04T00:00:00Z".to_string(),
            tools: Vec::new(),
            messages: vec![
                IrMessage {
                    role: "user".to_string(),
                    content: "Please inspect the build.".to_string(),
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
                    content: content.to_string(),
                    reasoning_content: think.map(|s| s.to_string()),
                    tool_calls: Vec::new(),
                    multimodal_parts: Vec::new(),
                    tool_call_id: None,
                    tool_name: None,
                    finish_reason: finish.map(|s| s.to_string()),
                    extra: Map::new(),
                },
            ],
            metadata: IrMetadata {
                source_file: None,
                split_group: None,
                rejected_response: None,
                source_models: vec![model.to_string()],
                filter_tags: Vec::new(),
                extra: Map::new(),
            },
            extra: Map::new(),
        }
    }

    #[test]
    fn test_model_allowlist_drops_proprietary_and_keeps_zero1() {
        let s_ok = make_session("pi:1", "llm.primary", None, "done", Some("stop"));
        let s_bad = make_session("pi:2", "gpt-5.6-sol", None, "done", Some("stop"));
        let s_o1 = make_session("pi:3", "o1-preview", None, "done", Some("stop"));
        let s_local_zero1 = make_session("pi:4", "zero1", None, "done", Some("stop"));
        assert!(matches!(
            apply_builtin_filter("model_allowlist", &json!({}), s_ok).unwrap(),
            FilterOutcome::Keep { .. }
        ));
        assert!(matches!(
            apply_builtin_filter("model_allowlist", &json!({}), s_bad).unwrap(),
            FilterOutcome::Drop { reason } if reason == "disallowed_source_model"
        ));
        assert!(matches!(
            apply_builtin_filter("model_allowlist", &json!({}), s_o1).unwrap(),
            FilterOutcome::Drop { reason } if reason == "disallowed_source_model"
        ));
        assert!(matches!(
            apply_builtin_filter(
                "model_allowlist",
                &json!({"allow_exact": ["zero1"]}),
                s_local_zero1
            )
            .unwrap(),
            FilterOutcome::Keep { .. }
        ));
    }

    #[test]
    fn test_thinking_loop_catches_repetition_and_keeps_healthy() {
        let loop_text = "Wait, let me re-check line 42 carefully to verify the syntax. ".repeat(60);
        let s_loop = make_session("pi:loop", "llm.primary", Some(&loop_text), "done", Some("stop"));
        assert!(matches!(
            apply_builtin_filter("thinking_loop", &json!({}), s_loop).unwrap(),
            FilterOutcome::Drop { .. }
        ));

        let varied_paragraphs = [
            "First, inspect the router configuration in TOML and confirm that every model alias points to an explicit local tier without hidden fallbacks.",
            "Second, compare the upstream health endpoint response against the declared context window and maximum output token ceiling in the contract.",
            "Third, check whether the systemd unit or container mount binds the read-only secret file using absolute paths owned by the service account.",
            "Fourth, review the failing unit test traceback carefully: the parser raised a ValueError because an empty string was passed instead of a JSON object.",
            "Fifth, update the normalization helper so null, empty, or stringified JSON payloads always materialize as dictionaries before template rendering.",
            "Sixth, verify that streaming server-sent events preserve tool call argument deltas and emit a clean final usage summary before closing.",
            "Seventh, inspect the Prometheus metrics counter for pool window refusals and verify that buddy allocator sizing matches the largest request.",
            "Eighth, check that the SQLite connection opens in strict read-only mode with a five-second busy timeout so active writers are never blocked.",
            "Ninth, validate the output manifest checksums across repeated runs on the exact same input directory to confirm byte-for-byte determinism.",
            "Tenth, run the differential parity test suite comparing the Rust batch binary against the stdlib Python fallback on all edge cases.",
            "Eleventh, confirm that no private hostnames, personal paths, or literal bearer tokens appear anywhere in the public test fixtures or docs.",
            "Twelfth, summarize the remaining verification gates clearly, distinguishing measured runtime outputs from static configuration declarations.",
        ];
        let healthy = varied_paragraphs.join(" ");
        assert!(healthy.len() >= 1500);
        let s_ok = make_session("pi:ok", "llm.primary", Some(&healthy), "All verified.", Some("stop"));
        assert!(matches!(
            apply_builtin_filter("thinking_loop", &json!({}), s_ok).unwrap(),
            FilterOutcome::Keep { .. }
        ));
    }

    #[test]
    fn test_redact_secrets_and_chunk_base_split() {
        let dyn_oai = format!("{}{}", "sk-", "testtoken1234567890abcdef");
        let dyn_ghp = format!("{}{}", "ghp_", "testtoken1234567890abcdef");
        let dyn_pem = format!(
            "{}{}\nMOCKKEYDATA\n{}{}",
            "-----BEGIN ", "EC PRIVATE KEY-----", "-----END ", "EC PRIVATE KEY-----"
        );
        let text = format!("key={dyn_oai} gh={dyn_ghp} pem={dyn_pem}");
        let sess = make_session("pi:sec", "llm.primary", Some(&dyn_oai), &text, Some("stop"));
        let FilterOutcome::Keep { session, .. } =
            apply_builtin_filter("redact_secrets", &json!({}), sess).unwrap()
        else {
            panic!("expected keep");
        };
        assert!(!session.messages[1].content.contains(&dyn_oai));
        assert!(!session.messages[1].content.contains(&dyn_ghp));
        assert!(session.messages[1].content.contains("[REDACTED:OPENAI_KEY]"));
        assert!(session.messages[1].content.contains("[REDACTED:GITHUB_TOKEN]"));
        assert!(session.messages[1].content.contains("[REDACTED:PRIVATE_KEY]"));
        assert!(session
            .metadata
            .filter_tags
            .iter()
            .any(|t| t == "redacted:secrets"));

        assert_eq!(turn_chunker::base_session_id("pi:abc#c0"), "pi:abc");
        assert_eq!(turn_chunker::base_session_id("pi:abc#c12"), "pi:abc");
        assert_eq!(turn_chunker::base_session_id("pi:abc#notes"), "pi:abc#notes");
    }

    #[test]
    fn test_first_party_allowlist_and_docs_source() {
        let s_fp = make_session("anvil_state:ws:prd:1", "anvil.first_party", None, "ok", Some("stop"));
        assert!(matches!(
            apply_builtin_filter("model_allowlist", &json!({}), s_fp).unwrap(),
            FilterOutcome::Keep { .. }
        ));

        let tmp = std::env::temp_dir().join(format!("anvil_docs_ut_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();
        let md_path = tmp.join("guide.md");
        fs::write(
            &md_path,
            "# Anvil Guide\n\n## Lifecycle\n\n```bash\n# comment inside fence\nanvil init\n```\nRun `anvil status --json` and inspect the state directory carefully before claiming work.\n",
        )
        .unwrap();

        let res = crate::sources::anvil_docs::load_anvil_docs_sessions(
            tmp.to_str().unwrap(),
            None,
            &json!({"min_section_chars": 20}),
        )
        .unwrap();
        let _ = fs::remove_dir_all(&tmp);
        assert_eq!(res.sessions.len(), 1);
        assert_eq!(res.sessions[0].source_model, "anvil.first_party");
        assert_eq!(
            res.sessions[0].metadata.split_group.as_deref(),
            Some("anvil_docs:guide.md")
        );
    }

    #[test]
    fn test_tool_schemas_and_multimodal_policy() {
        let mut s = make_session("pi:mm", "llm.primary", None, "Done", Some("stop"));
        s.messages[0].multimodal_parts = vec![json!({"kind": "image", "media_type": "image/png", "source_type": "base64"})];

        let FilterOutcome::Keep { session: s_tools, .. } =
            apply_builtin_filter("tool_schemas", &json!({}), s.clone()).unwrap()
        else {
            panic!("expected keep");
        };
        assert_eq!(s_tools.tools.len(), 4);
        assert!(s_tools
            .metadata
            .filter_tags
            .iter()
            .any(|t| t == "tool_schemas:attached"));

        let FilterOutcome::Keep { session: s_ph, .. } = apply_builtin_filter(
            "multimodal_policy",
            &json!({"policy": "strip_with_placeholder"}),
            s.clone(),
        )
        .unwrap()
        else {
            panic!("expected keep");
        };
        assert!(s_ph.messages[0].multimodal_parts.is_empty());
        assert!(s_ph.messages[0].content.contains("[multimodal:image:image/png]"));

        assert!(matches!(
            apply_builtin_filter(
                "multimodal_policy",
                &json!({"policy": "drop_session"}),
                s,
            )
            .unwrap(),
            FilterOutcome::Drop { reason } if reason == "multimodal_content_dropped"
        ));
    }
}

//! Preference DPO/ORPO pair JSONL exporter (`preference_jsonl` v1.0.0).

use crate::exporters::{
    deterministic_split_key, write_dropped_ledger, ExportSummary, HashingWriter,
};
use crate::ir::{
    DropRecord, IrSession, ManifestArtifacts, ManifestTarget, TargetSpec,
};
use serde::Serialize;
use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::path::Path;

#[derive(Serialize)]
struct PrefPromptMessage<'a> {
    role: &'a str,
    content: &'a str,
}

#[derive(Serialize)]
struct PrefChoice<'a> {
    role: &'a str,
    content: &'a str,
}

#[derive(Serialize)]
struct PrefMeta<'a> {
    harness: &'a str,
    source_model: &'a str,
    pair_source: &'a str,
}

#[derive(Serialize)]
struct PrefRecord<'a> {
    id: &'a str,
    split: &'a str,
    prompt: Vec<PrefPromptMessage<'a>>,
    chosen: PrefChoice<'a>,
    rejected: PrefChoice<'a>,
    metadata: PrefMeta<'a>,
}

pub struct PreferencePair {
    pub id: String,
    pub split_group: Option<String>,
    pub harness: String,
    pub source_model: String,
    pub pair_source: &'static str,
    pub prompt: Vec<(String, String)>,
    pub chosen: String,
    pub rejected: String,
}

fn parse_anvil_state_task_key(session_id: &str) -> Option<(String, String, bool)> {
    // Format: "anvil_state:<ws>:<task_id>:task_to_evidence"
    //      or "anvil_state:<ws>:<task_id>:review:<rev_id>"
    let rest = session_id.strip_prefix("anvil_state:")?;
    let (ws, after_ws) = rest.split_once(':')?;
    if let Some(task_id) = after_ws.strip_suffix(":task_to_evidence") {
        if !ws.is_empty() && !task_id.is_empty() {
            return Some((ws.to_string(), task_id.to_string(), true));
        }
    } else if let Some((task_id, _rev)) = after_ws.rsplit_once(":review:") {
        if !ws.is_empty() && !task_id.is_empty() {
            return Some((ws.to_string(), task_id.to_string(), false));
        }
    }
    None
}

pub fn build_preference_pairs(
    sessions: &[IrSession],
) -> (Vec<PreferencePair>, Vec<(&IrSession, &'static str)>) {
    let mut sorted_sessions: Vec<&IrSession> = sessions.iter().collect();
    sorted_sessions.sort_by(|a, b| a.session_id.cmp(&b.session_id));

    let mut pairs: Vec<PreferencePair> = Vec::new();
    let mut explicit_ids: HashSet<String> = HashSet::new();

    // First pass: explicit preference pairs and grouping of anvil_state contrast candidates.
    struct ContrastGroup<'a> {
        evidence_sess: Option<&'a IrSession>,
        rejected_content: Option<String>,
    }
    let mut contrast_groups: BTreeMap<(String, String), ContrastGroup<'_>> = BTreeMap::new();

    for sess in &sorted_sessions {
        if let Some(rej) = sess
            .metadata
            .rejected_response
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            if sess.messages.len() >= 2 {
                if let Some(last) = sess.messages.last() {
                    if last.role == "assistant" && !last.content.trim().is_empty() {
                        let prompt = sess.messages[..sess.messages.len() - 1]
                            .iter()
                            .map(|m| (m.role.clone(), m.content.clone()))
                            .collect();
                        pairs.push(PreferencePair {
                            id: sess.session_id.clone(),
                            split_group: sess.metadata.split_group.clone(),
                            harness: sess.harness.clone(),
                            source_model: sess.source_model.clone(),
                            pair_source: "explicit",
                            prompt,
                            chosen: last.content.clone(),
                            rejected: rej.to_string(),
                        });
                        explicit_ids.insert(sess.session_id.clone());
                        continue;
                    }
                }
            }
        }

        if sess.harness == "anvil_state" {
            if let Some((ws, task_id, is_evidence)) = parse_anvil_state_task_key(&sess.session_id) {
                let entry = contrast_groups.entry((ws, task_id)).or_insert(ContrastGroup {
                    evidence_sess: None,
                    rejected_content: None,
                });
                if is_evidence {
                    if entry.evidence_sess.is_none()
                        && sess.messages.len() >= 2
                        && sess
                            .messages
                            .last()
                            .is_some_and(|m| m.role == "assistant" && !m.content.trim().is_empty())
                    {
                        entry.evidence_sess = Some(sess);
                    }
                } else if entry.rejected_content.is_none() {
                    if let Some(last) = sess.messages.last() {
                        if last.role == "assistant" && last.content.starts_with("Decision: rejected") {
                            entry.rejected_content = Some(last.content.clone());
                        }
                    }
                }
            }
        }
    }

    let mut paired_task_keys: HashSet<(String, String)> = HashSet::new();
    for ((ws, task_id), grp) in contrast_groups {
        if let (Some(ev_sess), Some(rej)) = (grp.evidence_sess, grp.rejected_content) {
            let last = ev_sess.messages.last().unwrap();
            let prompt = ev_sess.messages[..ev_sess.messages.len() - 1]
                .iter()
                .map(|m| (m.role.clone(), m.content.clone()))
                .collect();
            pairs.push(PreferencePair {
                id: format!("anvil_state:{ws}:{task_id}:preference"),
                split_group: ev_sess.metadata.split_group.clone(),
                harness: ev_sess.harness.clone(),
                source_model: ev_sess.source_model.clone(),
                pair_source: "anvil_state_review_contrast",
                prompt,
                chosen: last.content.clone(),
                rejected: rej,
            });
            paired_task_keys.insert((ws, task_id));
        }
    }

    pairs.sort_by(|a, b| a.id.cmp(&b.id));

    let mut unpaired: Vec<(&IrSession, &'static str)> = Vec::new();
    for sess in sorted_sessions {
        if explicit_ids.contains(&sess.session_id) {
            continue;
        }
        if sess.harness == "anvil_state" {
            if let Some((ws, task_id, _)) = parse_anvil_state_task_key(&sess.session_id) {
                if paired_task_keys.contains(&(ws, task_id)) {
                    continue;
                }
            }
        }
        unpaired.push((sess, "no_preference_pair"));
    }

    (pairs, unpaired)
}

pub fn export_preference_jsonl(
    out_dir: &str,
    pairs: &[PreferencePair],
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

    for pair in pairs {
        let split = deterministic_split_key(
            &pair.id,
            pair.split_group.as_deref(),
            target.val_percent,
        );
        let prompt = pair
            .prompt
            .iter()
            .map(|(role, content)| PrefPromptMessage { role, content })
            .collect();
        let rec = PrefRecord {
            id: &pair.id,
            split,
            prompt,
            chosen: PrefChoice {
                role: "assistant",
                content: &pair.chosen,
            },
            rejected: PrefChoice {
                role: "assistant",
                content: &pair.rejected,
            },
            metadata: PrefMeta {
                harness: &pair.harness,
                source_model: &pair.source_model,
                pair_source: pair.pair_source,
            },
        };
        let line = serde_json::to_string(&rec)
            .map_err(|e| format!("failed serializing preference record {}: {e}", pair.id))?;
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
            chat_template_contract: "preference-dpo-v1".to_string(),
            loss_mask_policy: "preference_pair".to_string(),
        },
    })
}

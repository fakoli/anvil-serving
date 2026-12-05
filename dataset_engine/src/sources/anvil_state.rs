//! Read-only Anvil State SQLite extractor (`prd_to_tasks`, `task_to_evidence`, `review_verdict`).

use crate::ir::{IrMessage, IrMetadata, IrSession, IR_SCHEMA_VERSION};
use crate::sources::IngestResult;
use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags, Row};
use serde_json::{Map, Value};
use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

const ANVIL_STATE_SYSTEM: &str =
    "You are an expert assistant for Anvil State project coordination, planning, verification, and adversarial review.";
const DEFAULT_EXCLUDE_PREFIXES: &[&str] = &[
    "fixture-",
    "anvil-smoke",
    "actual-native-",
    "json-audit-",
    "ledger-summary-",
];
const DEFAULT_KINDS: &[&str] = &["prd_to_tasks", "task_to_evidence", "review_verdict"];

fn col_to_string(row: &Row<'_>, idx: usize) -> rusqlite::Result<String> {
    Ok(match row.get_ref(idx)? {
        ValueRef::Null => String::new(),
        ValueRef::Text(b) => String::from_utf8_lossy(b).into_owned(),
        ValueRef::Integer(i) => i.to_string(),
        ValueRef::Real(f) => f.to_string(),
        ValueRef::Blob(b) => String::from_utf8_lossy(b).into_owned(),
    })
}

fn truncate_chars(text: &str, max_chars: usize) -> String {
    let mut count = 0usize;
    let mut cut_byte = None;
    for (idx, _) in text.char_indices() {
        if count == max_chars {
            cut_byte = Some(idx);
            break;
        }
        count += 1;
    }
    match cut_byte {
        Some(byte_idx) => format!("{}\n...[truncated]", &text[..byte_idx]),
        None => text.to_string(),
    }
}

fn format_list_or_text(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed == "[]" || trimmed == "{}" {
        return String::new();
    }
    if let Ok(val) = serde_json::from_str::<Value>(trimmed) {
        match val {
            Value::Array(items) => {
                let mut lines = Vec::new();
                for item in items {
                    if let Some(s) = item.as_str() {
                        let st = s.trim();
                        if !st.is_empty() {
                            lines.push(format!("- {st}"));
                        }
                    } else if !item.is_null() {
                        lines.push(format!("- {item}"));
                    }
                }
                return lines.join("\n");
            }
            Value::Object(map) => {
                if let Some(Value::Array(cmds)) = map.get("commands") {
                    let mut lines = Vec::new();
                    for item in cmds {
                        if let Some(s) = item.as_str() {
                            let st = s.trim();
                            if !st.is_empty() {
                                lines.push(format!("- `{st}`"));
                            }
                        }
                    }
                    if !lines.is_empty() {
                        return lines.join("\n");
                    }
                }
            }
            _ => {}
        }
    }
    trimmed.to_string()
}

fn make_session(
    ws_name: &str,
    prd_id: &str,
    session_id: String,
    db_path: &Path,
    user_prompt: String,
    assistant_reply: String,
) -> IrSession {
    IrSession {
        schema_version: IR_SCHEMA_VERSION.to_string(),
        session_id,
        harness: "anvil_state".to_string(),
        source_model: "anvil.first_party".to_string(),
        source_provider: "anvil_state".to_string(),
        timestamp: String::new(),
        tools: Vec::new(),
        messages: vec![
            IrMessage {
                role: "system".to_string(),
                content: ANVIL_STATE_SYSTEM.to_string(),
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
                content: user_prompt,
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
                content: assistant_reply,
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
            source_file: Some(db_path.to_string_lossy().to_string()),
            split_group: Some(format!("anvil_state:{ws_name}:{prd_id}")),
            rejected_response: None,
            source_models: vec!["anvil.first_party".to_string()],
            filter_tags: Vec::new(),
            extra: Map::new(),
        },
        extra: Map::new(),
    }
}

fn str_set_or_default(cfg: &Value, key: &str, defaults: &[&str]) -> HashSet<String> {
    match cfg.get(key).and_then(|v| v.as_array()) {
        Some(arr) => arr
            .iter()
            .filter_map(|v| v.as_str().map(|s| s.trim().to_string()))
            .filter(|s| !s.is_empty())
            .collect(),
        None => defaults.iter().map(|s| (*s).to_string()).collect(),
    }
}

fn str_vec_or_default(cfg: &Value, key: &str, defaults: &[&str]) -> Vec<String> {
    match cfg.get(key).and_then(|v| v.as_array()) {
        Some(arr) => arr
            .iter()
            .filter_map(|v| v.as_str().map(|s| s.trim().to_string()))
            .filter(|s| !s.is_empty())
            .collect(),
        None => defaults.iter().map(|s| (*s).to_string()).collect(),
    }
}

fn discover_workspaces(
    root: &Path,
    exclude_prefixes: &[String],
    include_workspaces: &HashSet<String>,
) -> Result<Vec<(String, PathBuf)>, String> {
    if !root.exists() {
        return Err(format!("anvil_state path does not exist: {}", root.display()));
    }
    if root.is_file() {
        let ws_name = root
            .parent()
            .and_then(|p| {
                if p.file_name().and_then(|n| n.to_str()) == Some(".anvil") {
                    p.parent()
                } else {
                    Some(p)
                }
            })
            .and_then(|p| p.file_name())
            .and_then(|n| n.to_str())
            .filter(|s| !s.is_empty())
            .unwrap_or("default")
            .to_string();
        return Ok(vec![(ws_name, root.to_path_buf())]);
    }
    let direct_db = root.join("state.db");
    if direct_db.is_file() {
        let ws_target = if root.file_name().and_then(|n| n.to_str()) == Some(".anvil") {
            root.parent()
        } else {
            Some(root)
        };
        let ws_name = ws_target
            .and_then(|p| p.file_name())
            .and_then(|n| n.to_str())
            .filter(|s| !s.is_empty())
            .unwrap_or("default")
            .to_string();
        return Ok(vec![(ws_name, direct_db)]);
    }

    let entries = fs::read_dir(root)
        .map_err(|e| format!("failed to read anvil workspaces {}: {e}", root.display()))?;
    let mut found = Vec::new();
    for entry in entries {
        let Ok(entry) = entry else {
            continue;
        };
        let path = entry.path();
        if !path.is_dir() {
            continue;
        }
        let Some(ws_name) = path.file_name().and_then(|s| s.to_str()) else {
            continue;
        };
        if !include_workspaces.is_empty() && !include_workspaces.contains(ws_name) {
            continue;
        }
        if exclude_prefixes.iter().any(|p| ws_name.starts_with(p)) {
            continue;
        }
        let db = path.join(".anvil").join("state.db");
        if db.is_file() {
            found.push((ws_name.to_string(), db));
        }
    }
    found.sort_by(|a, b| a.0.cmp(&b.0));
    Ok(found)
}

fn load_workspace_db(
    ws_name: &str,
    db_path: &Path,
    kinds: &HashSet<String>,
    exclude_prds: &HashSet<String>,
    max_excerpt_chars: usize,
) -> Result<Vec<IrSession>, String> {
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let conn = Connection::open_with_flags(db_path, flags)
        .map_err(|e| format!("failed opening {}: {e}", db_path.display()))?;
    let _ = conn.busy_timeout(Duration::from_millis(5000));

    let mut tables = HashSet::new();
    let mut stmt = conn
        .prepare("SELECT name FROM sqlite_master WHERE type='table'")
        .map_err(|e| format!("failed querying sqlite_master: {e}"))?;
    let rows = stmt
        .query_map([], |row| col_to_string(row, 0))
        .map_err(|e| format!("failed iterating sqlite_master: {e}"))?;
    for row in rows {
        tables.insert(row.map_err(|e| format!("sqlite_master row error: {e}"))?);
    }

    let mut sessions = Vec::new();

    if kinds.contains("prd_to_tasks")
        && tables.contains("prds")
        && tables.contains("features")
        && tables.contains("tasks")
    {
        let mut prd_stmt = conn
            .prepare(
                "SELECT id, COALESCE(title, ''), COALESCE(summary, ''), \
                 COALESCE(goals, ''), COALESCE(non_goals, '') FROM prds ORDER BY id ASC",
            )
            .map_err(|e| format!("failed querying prds: {e}"))?;
        let prd_rows = prd_stmt
            .query_map([], |row| {
                Ok((
                    col_to_string(row, 0)?,
                    col_to_string(row, 1)?,
                    col_to_string(row, 2)?,
                    col_to_string(row, 3)?,
                    col_to_string(row, 4)?,
                ))
            })
            .map_err(|e| format!("failed iterating prds: {e}"))?;

        for prd_res in prd_rows {
            let (prd_id, title, summary, goals, non_goals) =
                prd_res.map_err(|e| format!("prd row error: {e}"))?;
            if prd_id.is_empty() || exclude_prds.contains(&prd_id) {
                continue;
            }

            let mut req_lines = Vec::new();
            if tables.contains("requirements") {
                let mut rstmt = conn
                    .prepare(
                        "SELECT id, COALESCE(text, '') FROM requirements WHERE prd_id = ?1 ORDER BY id ASC",
                    )
                    .map_err(|e| format!("failed preparing requirements query: {e}"))?;
                let rrows = rstmt
                    .query_map([&prd_id], |r| Ok((col_to_string(r, 0)?, col_to_string(r, 1)?)))
                    .map_err(|e| format!("failed querying requirements: {e}"))?;
                for rr in rrows {
                    let (rid, rtxt) = rr.map_err(|e| format!("requirements row error: {e}"))?;
                    let t = rtxt.trim();
                    if !t.is_empty() {
                        req_lines.push(format!("- {rid}: {t}"));
                    }
                }
            }
            if summary.trim().is_empty() && req_lines.is_empty() {
                continue;
            }

            let mut feat_lines = Vec::new();
            let mut fstmt = conn
                .prepare(
                    "SELECT id, COALESCE(title, ''), COALESCE(description, '') \
                     FROM features WHERE prd_id = ?1 ORDER BY id ASC",
                )
                .map_err(|e| format!("failed preparing features query: {e}"))?;
            let frows = fstmt
                .query_map([&prd_id], |r| {
                    Ok((
                        col_to_string(r, 0)?,
                        col_to_string(r, 1)?,
                        col_to_string(r, 2)?,
                    ))
                })
                .map_err(|e| format!("failed querying features: {e}"))?;
            for fr in frows {
                let (fid, ftitle, fdesc) = fr.map_err(|e| format!("features row error: {e}"))?;
                let d = fdesc.trim();
                if d.is_empty() {
                    feat_lines.push(format!("- **{fid}**: {ftitle}"));
                } else {
                    feat_lines.push(format!("- **{fid}**: {ftitle} — {d}"));
                }
            }

            let mut task_blocks = Vec::new();
            let mut tstmt = conn
                .prepare(
                    "SELECT id, COALESCE(feature_id, ''), COALESCE(title, ''), COALESCE(priority, ''), \
                     COALESCE(dependencies, ''), COALESCE(acceptance_criteria, ''), COALESCE(verification, '') \
                     FROM tasks WHERE prd_id = ?1 ORDER BY id ASC",
                )
                .map_err(|e| format!("failed preparing tasks query: {e}"))?;
            let trows = tstmt
                .query_map([&prd_id], |r| {
                    Ok((
                        col_to_string(r, 0)?,
                        col_to_string(r, 1)?,
                        col_to_string(r, 2)?,
                        col_to_string(r, 3)?,
                        col_to_string(r, 4)?,
                        col_to_string(r, 5)?,
                        col_to_string(r, 6)?,
                    ))
                })
                .map_err(|e| format!("failed querying tasks: {e}"))?;
            for tr in trows {
                let (tid, fid, ttitle, prio, deps, ac, ver) =
                    tr.map_err(|e| format!("tasks row error: {e}"))?;
                let mut block = vec![format!("### {tid}: {ttitle}")];
                if !fid.is_empty() || !prio.is_empty() {
                    block.push(format!("Feature: `{fid}` | Priority: `{prio}`"));
                }
                let deps_fmt = format_list_or_text(&deps);
                if !deps_fmt.is_empty() {
                    block.push(format!("Dependencies:\n{deps_fmt}"));
                }
                let ac_fmt = format_list_or_text(&ac);
                if !ac_fmt.is_empty() {
                    block.push(format!("Acceptance criteria:\n{ac_fmt}"));
                }
                let ver_fmt = format_list_or_text(&ver);
                if !ver_fmt.is_empty() {
                    block.push(format!("Verification:\n{ver_fmt}"));
                }
                task_blocks.push(block.join("\n"));
            }

            if task_blocks.is_empty() {
                continue;
            }

            let heading_title = if title.trim().is_empty() {
                prd_id.as_str()
            } else {
                title.trim()
            };
            let mut prompt_parts = vec![format!(
                "Generate an Anvil State feature and task plan for PRD `{prd_id}` ({heading_title})."
            )];
            if !summary.trim().is_empty() {
                prompt_parts.push(format!("## Summary\n{}", summary.trim()));
            }
            let goals_fmt = format_list_or_text(&goals);
            if !goals_fmt.is_empty() {
                prompt_parts.push(format!("## Goals\n{goals_fmt}"));
            }
            let ng_fmt = format_list_or_text(&non_goals);
            if !ng_fmt.is_empty() {
                prompt_parts.push(format!("## Non-Goals\n{ng_fmt}"));
            }
            if !req_lines.is_empty() {
                prompt_parts.push(format!("## Requirements\n{}", req_lines.join("\n")));
            }

            let mut reply_parts = Vec::new();
            if !feat_lines.is_empty() {
                reply_parts.push(format!("## Features\n{}", feat_lines.join("\n")));
            }
            reply_parts.push(format!("## Tasks\n{}", task_blocks.join("\n\n")));

            sessions.push(make_session(
                ws_name,
                &prd_id,
                format!("anvil_state:{ws_name}:{prd_id}:prd_to_tasks"),
                db_path,
                prompt_parts.join("\n\n"),
                reply_parts.join("\n\n"),
            ));
        }
    }

    if kinds.contains("task_to_evidence") && tables.contains("tasks") && tables.contains("evidence")
    {
        let mut tstmt = conn
            .prepare(
                "SELECT id, COALESCE(prd_id, ''), COALESCE(feature_id, ''), COALESCE(title, ''), \
                 COALESCE(description, ''), COALESCE(acceptance_criteria, ''), COALESCE(verification, '') \
                 FROM tasks WHERE status = 'done' ORDER BY id ASC",
            )
            .map_err(|e| format!("failed querying done tasks: {e}"))?;
        let trows = tstmt
            .query_map([], |r| {
                Ok((
                    col_to_string(r, 0)?,
                    col_to_string(r, 1)?,
                    col_to_string(r, 2)?,
                    col_to_string(r, 3)?,
                    col_to_string(r, 4)?,
                    col_to_string(r, 5)?,
                    col_to_string(r, 6)?,
                ))
            })
            .map_err(|e| format!("failed iterating done tasks: {e}"))?;

        let mut ev_stmt = conn
            .prepare(
                "SELECT COALESCE(commands_run, ''), COALESCE(files_changed, ''), \
                 COALESCE(output_excerpt, ''), COALESCE(known_limitations, '') \
                 FROM evidence WHERE task_id = ?1 \
                 ORDER BY COALESCE(submitted_at, '') DESC, id DESC LIMIT 1",
            )
            .map_err(|e| format!("failed preparing evidence query: {e}"))?;

        for tr in trows {
            let (tid, prd_id, fid, title, desc, ac, ver) =
                tr.map_err(|e| format!("task row error: {e}"))?;
            if exclude_prds.contains(&prd_id) {
                continue;
            }
            let ev = ev_stmt
                .query_map([&tid], |r| {
                    Ok((
                        col_to_string(r, 0)?,
                        col_to_string(r, 1)?,
                        col_to_string(r, 2)?,
                        col_to_string(r, 3)?,
                    ))
                })
                .map_err(|e| format!("failed querying evidence for {tid}: {e}"))?
                .next()
                .transpose()
                .map_err(|e| format!("evidence row error for {tid}: {e}"))?;
            let Some((cmds, files, excerpt, limits)) = ev else {
                continue;
            };

            let files_fmt = format_list_or_text(&files);
            let cmds_fmt = format_list_or_text(&cmds);
            if files_fmt.is_empty() && cmds_fmt.is_empty() {
                continue;
            }

            let mut prompt_parts = vec![format!(
                "Produce verified Anvil State completion evidence for task `{tid}` (feature `{fid}`): {title}."
            )];
            if !desc.trim().is_empty() {
                prompt_parts.push(format!("## Description\n{}", desc.trim()));
            }
            let ac_fmt = format_list_or_text(&ac);
            if !ac_fmt.is_empty() {
                prompt_parts.push(format!("## Acceptance Criteria\n{ac_fmt}"));
            }
            let ver_fmt = format_list_or_text(&ver);
            if !ver_fmt.is_empty() {
                prompt_parts.push(format!("## Required Verification\n{ver_fmt}"));
            }

            let mut reply_parts = Vec::new();
            if !files_fmt.is_empty() {
                reply_parts.push(format!("## Files Changed\n{files_fmt}"));
            }
            if !cmds_fmt.is_empty() {
                reply_parts.push(format!("## Verification Commands\n{cmds_fmt}"));
            }
            if !excerpt.trim().is_empty() {
                reply_parts.push(format!(
                    "## Output Excerpt\n{}",
                    truncate_chars(excerpt.trim(), max_excerpt_chars)
                ));
            }
            if !limits.trim().is_empty() {
                reply_parts.push(format!("## Known Limitations\n{}", limits.trim()));
            }

            let effective_prd = if prd_id.is_empty() { "_none" } else { &prd_id };
            sessions.push(make_session(
                ws_name,
                effective_prd,
                format!("anvil_state:{ws_name}:{tid}:task_to_evidence"),
                db_path,
                prompt_parts.join("\n\n"),
                reply_parts.join("\n\n"),
            ));
        }
    }

    if kinds.contains("review_verdict") && tables.contains("reviews") && tables.contains("tasks") {
        let mut rstmt = conn
            .prepare(
                "SELECT r.id, r.target_id, COALESCE(r.decision, ''), \
                 COALESCE(r.rejection_category, ''), COALESCE(r.notes, ''), \
                 COALESCE(r.claim_id, ''), COALESCE(t.prd_id, ''), COALESCE(t.title, ''), \
                 COALESCE(t.acceptance_criteria, '') \
                 FROM reviews r JOIN tasks t ON t.id = r.target_id \
                 WHERE r.target_kind = 'task' AND length(trim(coalesce(r.notes, ''))) >= 20 \
                 ORDER BY r.id ASC",
            )
            .map_err(|e| format!("failed querying reviews: {e}"))?;
        let rrows = rstmt
            .query_map([], |r| {
                Ok((
                    col_to_string(r, 0)?,
                    col_to_string(r, 1)?,
                    col_to_string(r, 2)?,
                    col_to_string(r, 3)?,
                    col_to_string(r, 4)?,
                    col_to_string(r, 5)?,
                    col_to_string(r, 6)?,
                    col_to_string(r, 7)?,
                    col_to_string(r, 8)?,
                ))
            })
            .map_err(|e| format!("failed iterating reviews: {e}"))?;

        let mut ev_by_claim = if tables.contains("evidence") {
            Some(
                conn.prepare(
                    "SELECT COALESCE(commands_run, ''), COALESCE(files_changed, ''), COALESCE(output_excerpt, '') \
                     FROM evidence WHERE task_id = ?1 AND claim_id = ?2 \
                     ORDER BY COALESCE(submitted_at, '') DESC, id DESC LIMIT 1",
                )
                .map_err(|e| format!("failed preparing claim evidence query: {e}"))?,
            )
        } else {
            None
        };
        let mut ev_latest = if tables.contains("evidence") {
            Some(
                conn.prepare(
                    "SELECT COALESCE(commands_run, ''), COALESCE(files_changed, ''), COALESCE(output_excerpt, '') \
                     FROM evidence WHERE task_id = ?1 \
                     ORDER BY COALESCE(submitted_at, '') DESC, id DESC LIMIT 1",
                )
                .map_err(|e| format!("failed preparing latest evidence query: {e}"))?,
            )
        } else {
            None
        };

        for rr in rrows {
            let (rev_id, tid, decision, rej_cat, notes, claim_id, prd_id, title, ac) =
                rr.map_err(|e| format!("review row error: {e}"))?;
            if exclude_prds.contains(&prd_id) {
                continue;
            }

            let mut ev_tuple: Option<(String, String, String)> = None;
            if !claim_id.is_empty() {
                if let Some(ref mut stmt) = ev_by_claim {
                    let mut it = stmt
                        .query_map([&tid, &claim_id], |r| {
                            Ok((
                                col_to_string(r, 0)?,
                                col_to_string(r, 1)?,
                                col_to_string(r, 2)?,
                            ))
                        })
                        .map_err(|e| format!("failed querying claim evidence: {e}"))?;
                    ev_tuple = it
                        .next()
                        .transpose()
                        .map_err(|e| format!("claim evidence row error: {e}"))?;
                }
            }
            if ev_tuple.is_none() {
                if let Some(ref mut stmt) = ev_latest {
                    let mut it = stmt
                        .query_map([&tid], |r| {
                            Ok((
                                col_to_string(r, 0)?,
                                col_to_string(r, 1)?,
                                col_to_string(r, 2)?,
                            ))
                        })
                        .map_err(|e| format!("failed querying latest evidence: {e}"))?;
                    ev_tuple = it
                        .next()
                        .transpose()
                        .map_err(|e| format!("latest evidence row error: {e}"))?;
                }
            }

            let mut prompt_parts = vec![format!(
                "Perform an adversarial Anvil State task review for `{tid}`: {title}."
            )];
            let ac_fmt = format_list_or_text(&ac);
            if !ac_fmt.is_empty() {
                prompt_parts.push(format!("## Acceptance Criteria\n{ac_fmt}"));
            }
            if let Some((cmds, files, excerpt)) = ev_tuple {
                let files_fmt = format_list_or_text(&files);
                if !files_fmt.is_empty() {
                    prompt_parts.push(format!("## Submitted Files\n{files_fmt}"));
                }
                let cmds_fmt = format_list_or_text(&cmds);
                if !cmds_fmt.is_empty() {
                    prompt_parts.push(format!("## Submitted Commands\n{cmds_fmt}"));
                }
                if !excerpt.trim().is_empty() {
                    prompt_parts.push(format!(
                        "## Submitted Output Excerpt\n{}",
                        truncate_chars(excerpt.trim(), max_excerpt_chars)
                    ));
                }
            }

            let mut reply_lines = vec![format!("Decision: {decision}")];
            if !rej_cat.trim().is_empty() {
                reply_lines.push(format!("Category: {}", rej_cat.trim()));
            }
            reply_lines.push(format!("Notes: {}", notes.trim()));

            let effective_prd = if prd_id.is_empty() { "_none" } else { &prd_id };
            sessions.push(make_session(
                ws_name,
                effective_prd,
                format!("anvil_state:{ws_name}:{tid}:review:{rev_id}"),
                db_path,
                prompt_parts.join("\n\n"),
                reply_lines.join("\n"),
            ));
        }
    }

    Ok(sessions)
}

pub fn load_anvil_state_sessions(
    raw_path: &str,
    limit: Option<usize>,
    config: &Value,
) -> Result<IngestResult, String> {
    let kinds = str_set_or_default(config, "kinds", DEFAULT_KINDS);
    let exclude_prefixes = str_vec_or_default(
        config,
        "exclude_workspace_prefixes",
        DEFAULT_EXCLUDE_PREFIXES,
    );
    let include_workspaces = str_set_or_default(config, "include_workspaces", &[]);
    let exclude_prds = str_set_or_default(config, "exclude_prds", &[]);
    let max_excerpt_chars = config
        .get("max_excerpt_chars")
        .and_then(|v| v.as_u64())
        .map(|n| n as usize)
        .unwrap_or(2000);

    let workspaces = discover_workspaces(
        Path::new(raw_path),
        &exclude_prefixes,
        &include_workspaces,
    )?;

    let mut out = IngestResult {
        sources_scanned: workspaces.len(),
        ..Default::default()
    };

    for (ws_name, db_path) in workspaces {
        match load_workspace_db(
            &ws_name,
            &db_path,
            &kinds,
            &exclude_prds,
            max_excerpt_chars,
        ) {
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

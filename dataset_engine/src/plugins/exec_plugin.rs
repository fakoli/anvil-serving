//! External `exec` plugin runner speaking `anvil.dataset.plugin/v1` over stdio JSONL.

use crate::ir::{IrSession, PluginSpec, PLUGIN_PROTOCOL_VERSION};
use serde::{Deserialize, Serialize};
use std::io::{BufRead, BufReader, Read, Write};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

#[derive(Serialize)]
struct PluginRequest<'a> {
    protocol: &'static str,
    plugin_id: &'a str,
    stage: &'a str,
    record: &'a IrSession,
}

#[derive(Deserialize)]
struct PluginResponse {
    action: String,
    #[serde(default)]
    record: Option<IrSession>,
    #[serde(default)]
    reason: Option<String>,
    #[serde(default)]
    tags: Vec<String>,
}

pub fn run_exec_plugin_batch(
    spec: &PluginSpec,
    sessions: Vec<IrSession>,
) -> Result<(Vec<IrSession>, Vec<(IrSession, String)>), String> {
    if sessions.is_empty() {
        return Ok((Vec::new(), Vec::new()));
    }
    if spec.command.is_empty() {
        return Err(format!("exec plugin '{}' has empty command", spec.id));
    }

    let cfg_json = serde_json::to_string(&spec.config)
        .map_err(|e| format!("failed serializing config for plugin '{}': {e}", spec.id))?;

    let mut child = Command::new(&spec.command[0])
        .args(&spec.command[1..])
        .env("ANVIL_DATASET_PLUGIN_PROTOCOL", PLUGIN_PROTOCOL_VERSION)
        .env("ANVIL_DATASET_PLUGIN_ID", &spec.id)
        .env("ANVIL_DATASET_PLUGIN_CONFIG", cfg_json)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("failed spawning exec plugin '{}': {e}", spec.id))?;

    let mut stdin = child
        .stdin
        .take()
        .ok_or_else(|| format!("missing stdin for exec plugin '{}'", spec.id))?;
    let stdout = child
        .stdout
        .take()
        .ok_or_else(|| format!("missing stdout for exec plugin '{}'", spec.id))?;
    let stderr = child
        .stderr
        .take()
        .ok_or_else(|| format!("missing stderr for exec plugin '{}'", spec.id))?;

    // Pre-serialize requests on caller thread so serialization errors return immediately.
    let mut payload = Vec::new();
    for sess in &sessions {
        let req = PluginRequest {
            protocol: PLUGIN_PROTOCOL_VERSION,
            plugin_id: &spec.id,
            stage: &spec.stage,
            record: sess,
        };
        serde_json::to_writer(&mut payload, &req)
            .map_err(|e| format!("failed encoding record for plugin '{}': {e}", spec.id))?;
        payload.push(b'\n');
    }

    // Multiplex stdin/stdout/stderr on separate threads to prevent 64 KiB pipe deadlocks.
    let writer_handle = thread::spawn(move || -> std::io::Result<()> {
        let res = stdin.write_all(&payload);
        drop(stdin);
        res
    });

    let stdout_handle = thread::spawn(move || -> std::io::Result<Vec<String>> {
        let reader = BufReader::new(stdout);
        let mut lines = Vec::new();
        for line_res in reader.lines() {
            let line = line_res?;
            let trimmed = line.trim();
            if !trimmed.is_empty() {
                lines.push(trimmed.to_string());
            }
        }
        Ok(lines)
    });

    let stderr_handle = thread::spawn(move || -> std::io::Result<Vec<u8>> {
        let mut buf = Vec::new();
        let mut err_reader = stderr;
        err_reader.read_to_end(&mut buf)?;
        Ok(buf)
    });

    let timeout = Duration::from_millis(spec.timeout_ms.max(1));
    let deadline = Instant::now() + timeout;
    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break st,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    let _ = writer_handle.join();
                    let _ = stdout_handle.join();
                    let _ = stderr_handle.join();
                    return Err(format!(
                        "exec plugin '{}' timed out after {} ms",
                        spec.id, spec.timeout_ms
                    ));
                }
                thread::sleep(Duration::from_millis(10));
            }
            Err(e) => {
                let _ = child.kill();
                return Err(format!("failed waiting on exec plugin '{}': {e}", spec.id));
            }
        }
    };

    let write_res = writer_handle
        .join()
        .map_err(|_| format!("stdin writer thread panicked for plugin '{}'", spec.id))?;
    let lines = stdout_handle
        .join()
        .map_err(|_| format!("stdout reader thread panicked for plugin '{}'", spec.id))?
        .map_err(|e| format!("failed reading stdout from '{}': {e}", spec.id))?;
    let stderr_bytes = stderr_handle
        .join()
        .map_err(|_| format!("stderr reader thread panicked for plugin '{}'", spec.id))?
        .map_err(|e| format!("failed reading stderr from '{}': {e}", spec.id))?;

    if !status.success() {
        let stderr_str = String::from_utf8_lossy(&stderr_bytes);
        return Err(format!(
            "exec plugin '{}' exited with {}: {}",
            spec.id,
            status,
            stderr_str.trim()
        ));
    }

    if let Err(e) = write_res {
        return Err(format!("failed writing to exec plugin '{}': {e}", spec.id));
    }

    if lines.len() != sessions.len() {
        return Err(format!(
            "exec plugin '{}' protocol mismatch: sent {} records, received {} responses",
            spec.id,
            sessions.len(),
            lines.len()
        ));
    }

    let mut kept = Vec::new();
    let mut dropped = Vec::new();
    for (mut sess, resp_line) in sessions.into_iter().zip(lines.into_iter()) {
        let resp: PluginResponse = serde_json::from_str(&resp_line).map_err(|e| {
            format!(
                "exec plugin '{}' returned invalid JSON response: {e}",
                spec.id
            )
        })?;
        match resp.action.as_str() {
            "keep" => {
                if !resp.tags.is_empty() {
                    sess.metadata.filter_tags.extend(resp.tags);
                }
                kept.push(sess);
            }
            "transform" => {
                let mut updated = resp.record.ok_or_else(|| {
                    format!(
                        "exec plugin '{}' returned action='transform' without record",
                        spec.id
                    )
                })?;
                if !resp.tags.is_empty() {
                    updated.metadata.filter_tags.extend(resp.tags);
                }
                kept.push(updated);
            }
            "drop" => {
                let reason = resp
                    .reason
                    .filter(|r| !r.trim().is_empty())
                    .unwrap_or_else(|| "plugin_dropped".to_string());
                dropped.push((sess, reason));
            }
            other => {
                return Err(format!(
                    "exec plugin '{}' returned unsupported action '{}'",
                    spec.id, other
                ));
            }
        }
    }

    Ok((kept, dropped))
}

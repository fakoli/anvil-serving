//! Dataset exporters (`flare_qwen4_sft`, `openai_sft`, `preference_jsonl`) and shared atomic I/O.

pub mod flare_qwen4_sft;
pub mod openai_sft;
pub mod preference_jsonl;

use crate::ir::{sha256_hex, DropRecord, IrSession, ManifestArtifacts, ManifestTarget};
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::{BufWriter, Write};
use std::path::Path;

pub struct ExportSummary {
    pub train_records: usize,
    pub val_records: usize,
    pub artifacts: ManifestArtifacts,
    pub target_meta: ManifestTarget,
}

pub(crate) struct HashingWriter {
    writer: BufWriter<File>,
    hasher: Sha256,
}

impl HashingWriter {
    pub(crate) fn create(path: &Path) -> Result<Self, String> {
        let f = File::create(path)
            .map_err(|e| format!("failed creating {}: {e}", path.display()))?;
        Ok(Self {
            writer: BufWriter::new(f),
            hasher: Sha256::new(),
        })
    }

    pub(crate) fn write_line(&mut self, line: &str) -> Result<(), String> {
        self.hasher.update(line.as_bytes());
        self.hasher.update(b"\n");
        self.writer
            .write_all(line.as_bytes())
            .and_then(|_| self.writer.write_all(b"\n"))
            .map_err(|e| format!("failed writing jsonl line: {e}"))
    }

    pub(crate) fn finish(mut self) -> Result<String, String> {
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

pub(crate) fn deterministic_split_key(
    session_id: &str,
    split_group: Option<&str>,
    val_percent: u8,
) -> &'static str {
    if val_percent == 0 {
        return "train";
    }
    if val_percent >= 100 {
        return "val";
    }
    let custom_group = split_group.map(str::trim).filter(|s| !s.is_empty());
    let base_id =
        custom_group.unwrap_or_else(|| crate::filters::turn_chunker::base_session_id(session_id));
    let hex = sha256_hex(base_id.as_bytes());
    let bucket = u8::from_str_radix(&hex[..2], 16).unwrap_or(0) % 100;
    if bucket < val_percent {
        "val"
    } else {
        "train"
    }
}

pub(crate) fn deterministic_split(session: &IrSession, val_percent: u8) -> &'static str {
    deterministic_split_key(
        &session.session_id,
        session.metadata.split_group.as_deref(),
        val_percent,
    )
}

pub(crate) fn write_dropped_ledger(dropped_tmp: &Path, dropped_path: &Path, drops: &[DropRecord]) -> Result<(), String> {
    let drop_file = File::create(dropped_tmp)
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
    fs::rename(dropped_tmp, dropped_path)
        .map_err(|e| format!("failed renaming {}: {e}", dropped_path.display()))
}

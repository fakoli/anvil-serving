//! Session source extractors (Pi JSONL trees and Hermes SQLite state).

pub mod hermes;
pub mod pi;

use crate::ir::{IrSession, SourceSpec};

#[derive(Debug, Default)]
pub struct IngestResult {
    pub sessions: Vec<IrSession>,
    pub sources_scanned: usize,
    pub parse_errors: usize,
}

pub fn ingest_all(sources: &[SourceSpec]) -> Result<IngestResult, String> {
    let mut out = IngestResult::default();
    for src in sources {
        match src.kind.as_str() {
            "pi" => {
                let res = pi::load_pi_sessions(&src.path, src.limit)?;
                out.sources_scanned += res.sources_scanned;
                out.parse_errors += res.parse_errors;
                out.sessions.extend(res.sessions);
            }
            "hermes" => {
                let res = hermes::load_hermes_sessions(&src.path, src.limit)?;
                out.sources_scanned += res.sources_scanned;
                out.parse_errors += res.parse_errors;
                out.sessions.extend(res.sessions);
            }
            other => {
                return Err(format!("unsupported source kind: {other}"));
            }
        }
    }
    Ok(out)
}

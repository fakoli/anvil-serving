use std::collections::BTreeMap;
use std::fs::{self, File, OpenOptions, TryLockError};
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};

use crate::git::{
    git_blob_oid, list_eligible_files, read_blobs_batch, repo_toplevel, resolve_commit, sha256_hex,
    MAX_FILES, MAX_TOTAL_BYTES,
};

pub const DEFAULT_AUTO_MAX_FILES: usize = 200;
pub const DEFAULT_AUTO_MAX_BYTES: usize = 4 * 1024 * 1024;
const MAX_SPEC_FILE_BYTES: u64 = 1024 * 1024;
const LOCK_WAIT_DEADLINE: Duration = Duration::from_millis(1200);
const LOCK_POLL_INTERVAL: Duration = Duration::from_millis(20);

/// RAII guard holding a kernel advisory exclusive lock on a spec cache lockfile.
struct SpecLockGuard {
    _file: File,
}

enum LockOutcome {
    Acquired(SpecLockGuard),
    CacheHit(Spec),
    TimedOut,
    IoError(&'static str),
}

fn acquire_spec_lock(
    lock_path: &Path,
    deadline: Instant,
    poll_interval: Duration,
    check_cache: impl Fn() -> Option<Spec>,
) -> LockOutcome {
    let file = match OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .open(lock_path)
    {
        Ok(file) => file,
        Err(_) => return LockOutcome::IoError("lock_io_error"),
    };
    loop {
        match file.try_lock() {
            Ok(()) => return LockOutcome::Acquired(SpecLockGuard { _file: file }),
            Err(TryLockError::WouldBlock) => {
                let remaining = deadline.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    return LockOutcome::TimedOut;
                }
                std::thread::sleep(poll_interval.min(remaining));
                if let Some(existing) = check_cache() {
                    return LockOutcome::CacheHit(existing);
                }
            }
            Err(TryLockError::Error(_)) => return LockOutcome::IoError("lock_io_error"),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Spec {
    pub root: String,
    pub collection: String,
    pub revision: String,
    pub epoch: u64,
    pub reviewed: BTreeMap<String, String>,
    pub approved_manifest: String,
}

#[derive(Debug, Serialize)]
struct ManifestRecord<'a> {
    bytes: usize,
    label: &'a str,
    lines: usize,
    oid: String,
    sha256: String,
}

#[derive(Debug, Serialize)]
struct ManifestDoc<'a> {
    algorithm: &'a str,
    collection: &'a str,
    destination: &'a str,
    epoch: u64,
    records: Vec<ManifestRecord<'a>>,
    revision: &'a str,
    schema: &'a str,
}

/// Canonical manifest JSON matching Python `anvil_serving/context/export.py::Snapshot.manifest`.
pub fn compute_manifest_sha256(
    collection: &str,
    revision: &str,
    epoch: u64,
    destination: &str,
    files: &BTreeMap<String, Vec<u8>>,
) -> String {
    let algorithm = if revision.len() == 40 {
        "sha1"
    } else {
        "sha256"
    };
    let records: Vec<ManifestRecord<'_>> = files
        .iter()
        .map(|(label, data)| {
            let nl_count = data.iter().filter(|&&b| b == b'\n').count();
            let extra = usize::from(!data.is_empty() && !data.ends_with(b"\n"));
            ManifestRecord {
                bytes: data.len(),
                label: label.as_str(),
                lines: nl_count + extra,
                oid: git_blob_oid(algorithm, data),
                sha256: sha256_hex(data),
            }
        })
        .collect();
    let doc = ManifestDoc {
        algorithm,
        collection,
        destination,
        epoch,
        records,
        revision,
        schema: "anvil-serving.context-export/v1",
    };
    let bytes = serde_json::to_vec(&doc).unwrap_or_default();
    sha256_hex(&bytes)
}

pub fn load_spec(path: &Path) -> Result<Spec, String> {
    let meta = fs::symlink_metadata(path).map_err(|_| "spec_not_found".to_owned())?;
    if !meta.file_type().is_file() || meta.len() > MAX_SPEC_FILE_BYTES {
        return Err("invalid_spec_file".to_owned());
    }
    let raw = fs::read_to_string(path).map_err(|_| "invalid_spec_file".to_owned())?;
    let spec: Spec = serde_json::from_str(&raw).map_err(|_| "invalid_spec_json".to_owned())?;
    if spec.root.is_empty() || spec.collection.is_empty() || spec.reviewed.is_empty() {
        return Err("invalid_spec_fields".to_owned());
    }
    if spec.reviewed.len() > MAX_FILES {
        return Err("too_many_files".to_owned());
    }
    Ok(spec)
}

pub fn sanitize_collection(raw: &str) -> String {
    let mut out = String::new();
    for ch in raw.chars() {
        if ch.is_ascii_alphanumeric() || ch == '_' || ch == '-' {
            out.push(ch.to_ascii_lowercase());
        } else if !out.ends_with('-') {
            out.push('-');
        }
    }
    let trimmed = out.trim_matches('-').chars().take(63).collect::<String>();
    if trimmed.is_empty()
        || !trimmed
            .chars()
            .next()
            .is_some_and(|c| c.is_ascii_alphanumeric())
    {
        "repository".to_owned()
    } else {
        trimmed
    }
}

pub fn atomic_write_private(path: &Path, data: &[u8]) -> Result<(), String> {
    let parent = path
        .parent()
        .ok_or_else(|| "invalid_output_path".to_owned())?;
    fs::create_dir_all(parent).map_err(|_| "mkdir_failed".to_owned())?;
    let tmp_name = format!(
        ".{}.{}.tmp",
        path.file_name().and_then(|s| s.to_str()).unwrap_or("spec"),
        std::process::id()
    );
    let tmp_path = parent.join(tmp_name);
    let write_res = (|| -> Result<(), String> {
        let mut f = OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(&tmp_path)
            .map_err(|_| "write_failed".to_owned())?;
        f.write_all(data).map_err(|_| "write_failed".to_owned())?;
        f.sync_all().map_err(|_| "sync_failed".to_owned())?;
        Ok(())
    })();
    if let Err(e) = write_res {
        let _ = fs::remove_file(&tmp_path);
        return Err(e);
    }
    fs::rename(&tmp_path, path).map_err(|_| {
        let _ = fs::remove_file(&tmp_path);
        "rename_failed".to_owned()
    })
}

pub struct BuildSpecOptions<'a> {
    pub repo: &'a Path,
    pub out: &'a Path,
    pub collection: Option<&'a str>,
    pub revision: Option<&'a str>,
    pub prefixes: &'a [String],
    pub epoch: u64,
    pub max_files: usize,
    pub max_total_bytes: usize,
    pub prioritize_source: bool,
    pub confirm: bool,
}

#[derive(Debug, Serialize)]
pub struct BuildSpecSummary {
    pub ok: bool,
    pub action: &'static str,
    pub dry_run: bool,
    pub out: String,
    pub collection: String,
    pub revision: String,
    pub epoch: u64,
    pub file_count: usize,
    pub byte_count: usize,
    pub approved_manifest: String,
}

pub fn build_spec(opts: BuildSpecOptions<'_>) -> Result<BuildSpecSummary, String> {
    let repo_root = fs::canonicalize(opts.repo).map_err(|_| "repo_not_found".to_owned())?;
    let rev = resolve_commit(&repo_root, opts.revision)?;
    let candidates = list_eligible_files(
        &repo_root,
        &rev,
        opts.prefixes,
        opts.max_files,
        opts.max_total_bytes,
        opts.prioritize_source,
    )?;
    if candidates.is_empty() {
        return Err("no_eligible_files".to_owned());
    }
    let paths: Vec<String> = candidates.into_iter().map(|e| e.path).collect();
    let files = read_blobs_batch(&repo_root, &rev, &paths, true)?;
    if files.is_empty() {
        return Err("no_eligible_files".to_owned());
    }
    let dir_name = repo_root
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("repository");
    let collection = opts
        .collection
        .map(sanitize_collection)
        .unwrap_or_else(|| sanitize_collection(dir_name));
    let approved_manifest =
        compute_manifest_sha256(&collection, &rev, opts.epoch, "context-local", &files);
    let reviewed: BTreeMap<String, String> = files
        .iter()
        .map(|(k, v)| (k.clone(), sha256_hex(v)))
        .collect();
    let byte_count: usize = files.values().map(|v| v.len()).sum();
    let file_count = files.len();

    if opts.confirm {
        let spec = Spec {
            root: repo_root.to_string_lossy().into_owned(),
            collection: collection.clone(),
            revision: rev.clone(),
            epoch: opts.epoch,
            reviewed,
            approved_manifest: approved_manifest.clone(),
        };
        let encoded =
            serde_json::to_vec_pretty(&spec).map_err(|_| "serialize_failed".to_owned())?;
        atomic_write_private(opts.out, &encoded)?;
    }

    Ok(BuildSpecSummary {
        ok: true,
        action: "spec",
        dry_run: !opts.confirm,
        out: opts.out.to_string_lossy().into_owned(),
        collection,
        revision: rev,
        epoch: opts.epoch,
        file_count,
        byte_count,
        approved_manifest,
    })
}

#[derive(Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Registry {
    #[serde(default)]
    pub repos: BTreeMap<String, RepoRule>,
    #[serde(default)]
    pub auto_workspaces: Vec<String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RepoRule {
    #[serde(default)]
    pub prefixes: Vec<String>,
    pub max_files: Option<usize>,
    pub max_bytes: Option<usize>,
    pub collection: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct PrepareResult {
    pub ok: bool,
    pub matched: bool,
    pub spec: Option<String>,
    pub revision: Option<String>,
    pub refreshed: bool,
    pub file_count: usize,
    pub elapsed_ms: u64,
    pub reason: Option<String>,
}

pub fn prepare_for_cwd(cwd: &Path, registry_path: &Path, cache_dir: &Path) -> PrepareResult {
    let started = Instant::now();
    let miss = |reason: &str| PrepareResult {
        ok: true,
        matched: false,
        spec: None,
        revision: None,
        refreshed: false,
        file_count: 0,
        elapsed_ms: started.elapsed().as_millis() as u64,
        reason: Some(reason.to_owned()),
    };

    let reg_raw = match fs::read_to_string(registry_path) {
        Ok(s) => s,
        Err(_) => return miss("no_registry"),
    };
    let registry: Registry = match serde_json::from_str(&reg_raw) {
        Ok(r) => r,
        Err(_) => return miss("invalid_registry"),
    };

    let toplevel = match repo_toplevel(cwd)
        .and_then(|p| fs::canonicalize(p).map_err(|_| "bad_root".to_owned()))
    {
        Ok(p) => p,
        Err(_) => return miss("not_a_git_repo"),
    };
    let top_str = toplevel.to_string_lossy().into_owned();

    // Exact match in `repos` takes precedence over `autoWorkspaces`.
    let matched_rule: Option<(Vec<String>, usize, usize, Option<String>)> =
        if let Some(rule) = registry.repos.get(&top_str) {
            Some((
                rule.prefixes.clone(),
                rule.max_files
                    .unwrap_or(DEFAULT_AUTO_MAX_FILES)
                    .clamp(1, MAX_FILES),
                rule.max_bytes
                    .unwrap_or(DEFAULT_AUTO_MAX_BYTES)
                    .clamp(1, MAX_TOTAL_BYTES),
                rule.collection.clone(),
            ))
        } else {
            let in_auto = registry.auto_workspaces.iter().any(|root| {
                if let Ok(canon) = fs::canonicalize(Path::new(root)) {
                    toplevel.starts_with(&canon) && toplevel != canon
                } else {
                    false
                }
            });
            if in_auto {
                Some((
                    Vec::new(),
                    DEFAULT_AUTO_MAX_FILES,
                    DEFAULT_AUTO_MAX_BYTES,
                    None,
                ))
            } else {
                None
            }
        };

    let Some((prefixes, max_files, max_bytes, collection)) = matched_rule else {
        return miss("unregistered_repo");
    };

    let head = match resolve_commit(&toplevel, None) {
        Ok(h) => h,
        Err(e) => return miss(&e),
    };

    let key_input = format!(
        "{top_str}|{}|{max_files}|{max_bytes}|{}",
        prefixes.join(","),
        collection.as_deref().unwrap_or("")
    );
    let cache_key = &sha256_hex(key_input.as_bytes())[..16];
    let spec_path: PathBuf = cache_dir.join(format!("{cache_key}.json"));
    let check_cache = || {
        load_spec(&spec_path)
            .ok()
            .filter(|existing| existing.revision == head && existing.root == top_str)
    };
    let cache_hit = |existing: Spec| PrepareResult {
        ok: true,
        matched: true,
        spec: Some(spec_path.to_string_lossy().into_owned()),
        revision: Some(head.clone()),
        refreshed: false,
        file_count: existing.reviewed.len(),
        elapsed_ms: started.elapsed().as_millis() as u64,
        reason: None,
    };

    if let Some(existing) = check_cache() {
        return cache_hit(existing);
    }

    if fs::create_dir_all(cache_dir).is_err() {
        return miss("cache_dir_error");
    }
    let lock_path: PathBuf = cache_dir.join(format!(".{cache_key}.lock"));
    let _lock_guard = match acquire_spec_lock(
        &lock_path,
        Instant::now() + LOCK_WAIT_DEADLINE,
        LOCK_POLL_INTERVAL,
        check_cache,
    ) {
        LockOutcome::Acquired(guard) => guard,
        LockOutcome::CacheHit(existing) => return cache_hit(existing),
        LockOutcome::TimedOut => return miss("lock_timeout"),
        LockOutcome::IoError(code) => return miss(code),
    };

    // Double-check after acquiring the lock so waiters waking right after the winner skip rebuilding.
    if let Some(existing) = check_cache() {
        return cache_hit(existing);
    }

    match build_spec(BuildSpecOptions {
        repo: &toplevel,
        out: &spec_path,
        collection: collection.as_deref(),
        revision: Some(&head),
        prefixes: &prefixes,
        epoch: 1,
        max_files,
        max_total_bytes: max_bytes,
        prioritize_source: true,
        confirm: true,
    }) {
        Ok(summary) => PrepareResult {
            ok: true,
            matched: true,
            spec: Some(summary.out),
            revision: Some(summary.revision),
            refreshed: true,
            file_count: summary.file_count,
            elapsed_ms: started.elapsed().as_millis() as u64,
            reason: None,
        },
        Err(e) => miss(&e),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::process::Command;
    use std::sync::{Arc, Barrier};

    fn init_temp_git_repo(dir: &Path) -> String {
        fs::create_dir_all(dir.join("src")).unwrap();
        fs::write(
            dir.join("src/lib.rs"),
            "pub fn greet() -> &'static str { \"hello\" }\n",
        )
        .unwrap();
        let run = |args: &[&str]| {
            assert!(Command::new("git")
                .current_dir(dir)
                .env("GIT_AUTHOR_NAME", "Test")
                .env("GIT_AUTHOR_EMAIL", "test@example.test")
                .env("GIT_COMMITTER_NAME", "Test")
                .env("GIT_COMMITTER_EMAIL", "test@example.test")
                .args(args)
                .status()
                .unwrap()
                .success());
        };
        run(&["init", "-q"]);
        run(&["add", "."]);
        run(&["commit", "-q", "-m", "init"]);
        let out = Command::new("git")
            .current_dir(dir)
            .args(["rev-parse", "HEAD"])
            .output()
            .unwrap();
        String::from_utf8(out.stdout).unwrap().trim().to_owned()
    }

    #[test]
    fn concurrent_prepare_single_flight() {
        let base =
            std::env::temp_dir().join(format!("anvil-ctx-single-flight-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        let ws = base.join("ws");
        let repo = ws.join("demo");
        let rev = init_temp_git_repo(&repo);
        let reg = base.join("repos.json");
        let cache = base.join("cache");
        fs::write(
            &reg,
            serde_json::json!({ "autoWorkspaces": [ws.to_string_lossy()] }).to_string(),
        )
        .unwrap();

        let barrier = Arc::new(Barrier::new(4));
        let mut handles = Vec::new();
        for _ in 0..4 {
            let repo = repo.clone();
            let reg = reg.clone();
            let cache = cache.clone();
            let barrier = Arc::clone(&barrier);
            handles.push(std::thread::spawn(move || {
                barrier.wait();
                prepare_for_cwd(&repo, &reg, &cache)
            }));
        }

        let results: Vec<PrepareResult> = handles.into_iter().map(|h| h.join().unwrap()).collect();
        let refreshed_count = results.iter().filter(|r| r.refreshed).count();
        for res in &results {
            assert!(res.ok);
            assert!(res.matched);
            assert!(res.spec.as_deref().is_some_and(|p| Path::new(p).is_file()));
            assert_eq!(res.revision.as_deref(), Some(rev.as_str()));
        }
        assert_eq!(refreshed_count, 1);

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn lock_contention_and_io_errors_are_distinct() {
        let base =
            std::env::temp_dir().join(format!("anvil-ctx-lock-errors-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(&base).unwrap();
        let lock_path = base.join(".demo.lock");

        // Holding an exclusive lock makes a competing waiter time out; releasing lets it succeed.
        let holder = match acquire_spec_lock(
            &lock_path,
            Instant::now() + Duration::from_millis(200),
            Duration::from_millis(10),
            || None,
        ) {
            LockOutcome::Acquired(guard) => guard,
            _ => panic!("expected initial lock acquisition"),
        };
        assert!(matches!(
            acquire_spec_lock(
                &lock_path,
                Instant::now() + Duration::from_millis(40),
                Duration::from_millis(10),
                || None,
            ),
            LockOutcome::TimedOut
        ));
        drop(holder);
        assert!(matches!(
            acquire_spec_lock(
                &lock_path,
                Instant::now() + Duration::from_millis(200),
                Duration::from_millis(10),
                || None,
            ),
            LockOutcome::Acquired(_)
        ));

        // Non-existent parent directory returns IoError rather than TimedOut.
        let missing_lock = base.join("missing-dir").join(".demo.lock");
        assert!(matches!(
            acquire_spec_lock(
                &missing_lock,
                Instant::now() + Duration::from_millis(200),
                Duration::from_millis(10),
                || None,
            ),
            LockOutcome::IoError("lock_io_error")
        ));

        // cache_dir pointing to a regular file returns cache_dir_error rather than lock_timeout.
        let repo = base.join("ws").join("demo");
        let _ = init_temp_git_repo(&repo);
        let reg = base.join("repos.json");
        fs::write(
            &reg,
            serde_json::json!({ "autoWorkspaces": [base.join("ws").to_string_lossy()] })
                .to_string(),
        )
        .unwrap();
        let bad_cache = base.join("not-a-dir");
        fs::write(&bad_cache, "file").unwrap();
        let res = prepare_for_cwd(&repo, &reg, &bad_cache);
        assert!(res.ok);
        assert!(!res.matched);
        assert_eq!(res.reason.as_deref(), Some("cache_dir_error"));

        let _ = fs::remove_dir_all(&base);
    }
}

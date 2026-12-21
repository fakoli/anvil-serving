use std::collections::BTreeMap;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use sha1::Sha1;
use sha2::{Digest, Sha256};

pub const MAX_FILE_BYTES: usize = 262_144; // 256 KiB per file
pub const MAX_TOTAL_BYTES: usize = 8 * 1024 * 1024; // 8 MiB per context-local spec
pub const MAX_FILES: usize = 2000;

pub const SAFE_EXTENSIONS: &[&str] = &[
    "py", "pyi", "rs", "go", "js", "mjs", "cjs", "ts", "tsx", "jsx", "c", "h", "cc", "cpp", "hpp",
    "java", "kt", "swift", "sh", "bash", "toml", "yaml", "yml", "json", "ini", "cfg", "md", "txt",
    "sql",
];

const PRIORITY_EXTENSIONS: &[&str] = &[
    "py", "pyi", "rs", "go", "ts", "tsx", "js", "mjs", "cjs", "jsx", "c", "h", "cc", "cpp", "hpp",
    "java", "kt", "swift",
];

const PRIORITY_DIRS: &[&str] = &[
    "src/",
    "crates/",
    "lib/",
    "pkg/",
    "app/",
    "internal/",
    "cmd/",
    "anvil_serving/",
];

pub fn sha256_hex(data: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(data);
    hex::encode(h.finalize())
}

pub fn git_blob_oid(algorithm: &str, data: &[u8]) -> String {
    let header = format!("blob {}\0", data.len());
    if algorithm == "sha256" {
        let mut h = Sha256::new();
        h.update(header.as_bytes());
        h.update(data);
        hex::encode(h.finalize())
    } else {
        let mut h = Sha1::new();
        h.update(header.as_bytes());
        h.update(data);
        hex::encode(h.finalize())
    }
}

fn base_git_command(repo: &Path) -> Command {
    let mut cmd = Command::new("git");
    cmd.arg("--no-replace-objects")
        .arg("--literal-pathspecs")
        .arg("-c")
        .arg("core.fsmonitor=false")
        .arg("-c")
        .arg("core.hooksPath=/dev/null")
        .arg("-c")
        .arg("core.quotepath=false")
        .current_dir(repo)
        .env_clear()
        .env("PATH", "/usr/local/bin:/usr/bin:/bin")
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_NO_LAZY_FETCH", "1")
        .env("GIT_ALLOW_PROTOCOL", "")
        .env("GIT_TERMINAL_PROMPT", "0");
    cmd
}

pub fn repo_toplevel(cwd: &Path) -> Result<PathBuf, String> {
    if !cwd.is_dir() {
        return Err("cwd_not_directory".to_owned());
    }
    let out = base_git_command(cwd)
        .args(["rev-parse", "--show-toplevel"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .map_err(|_| "git_unavailable".to_owned())?;
    if !out.status.success() {
        return Err("not_a_git_repo".to_owned());
    }
    let s = String::from_utf8(out.stdout)
        .map_err(|_| "invalid_path".to_owned())?
        .trim()
        .to_owned();
    if s.is_empty() {
        return Err("not_a_git_repo".to_owned());
    }
    Ok(PathBuf::from(s))
}

pub fn resolve_commit(repo: &Path, rev: Option<&str>) -> Result<String, String> {
    let target = match rev {
        Some(r) if !r.trim().is_empty() => format!("{}^{{commit}}", r.trim()),
        _ => "HEAD".to_owned(),
    };
    let out = base_git_command(repo)
        .args(["rev-parse", &target])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .map_err(|_| "git_unavailable".to_owned())?;
    if !out.status.success() {
        return Err("invalid_revision".to_owned());
    }
    let sha = String::from_utf8(out.stdout)
        .map_err(|_| "invalid_revision".to_owned())?
        .trim()
        .to_owned();
    let valid_len = sha.len() == 40 || sha.len() == 64;
    if !valid_len
        || !sha
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    {
        return Err("invalid_revision".to_owned());
    }
    Ok(sha)
}

pub fn is_safe_path(rel_path: &str) -> bool {
    if rel_path.is_empty() || rel_path.len() > 256 || rel_path.starts_with('/') {
        return false;
    }
    for part in rel_path.split('/') {
        if part.is_empty() || part == "." || part == ".." || part.starts_with('.') {
            return false;
        }
    }
    let lower = rel_path.to_ascii_lowercase();
    for bad in [
        ".env",
        "secret",
        "credential",
        "id_rsa",
        "id_ed25519",
        ".pem",
        ".key",
        "node_modules/",
        "target/",
        "dist/",
        "__pycache__/",
    ] {
        if lower.contains(bad) {
            return false;
        }
    }
    let ext = Path::new(rel_path)
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase())
        .unwrap_or_default();
    SAFE_EXTENSIONS.contains(&ext.as_str())
}

fn path_priority(rel_path: &str) -> (u8, u8, u8, &str) {
    let lower = rel_path.to_ascii_lowercase();
    let is_test = u8::from(
        lower.contains("/tests/")
            || lower.starts_with("tests/")
            || lower.contains("_test.")
            || lower.contains("test_"),
    );
    let ext = Path::new(rel_path)
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase())
        .unwrap_or_default();
    let is_non_code = u8::from(!PRIORITY_EXTENSIONS.contains(&ext.as_str()));
    let not_priority_dir = u8::from(!PRIORITY_DIRS.iter().any(|p| lower.starts_with(p)));
    (is_test, is_non_code, not_priority_dir, rel_path)
}

#[derive(Debug, Clone)]
pub struct TreeEntry {
    pub path: String,
    pub size: usize,
}

/// List eligible regular tracked blobs using a single `git ls-tree -r -z -l` call,
/// skipping symlinks, submodules, dotfiles, secret-like paths, and files > 256 KiB.
pub fn list_eligible_files(
    repo: &Path,
    rev: &str,
    prefixes: &[String],
    max_files: usize,
    max_total_bytes: usize,
    prioritize_source: bool,
) -> Result<Vec<TreeEntry>, String> {
    let mut cmd = base_git_command(repo);
    cmd.args(["ls-tree", "-r", "-z", "-l", rev, "--"]);
    for p in prefixes {
        let trimmed = p.trim().trim_matches('/');
        if !trimmed.is_empty() {
            cmd.arg(trimmed);
        }
    }
    let out = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .map_err(|_| "git_unavailable".to_owned())?;
    if !out.status.success() {
        return Err("git_ls_tree_failed".to_owned());
    }

    let mut entries = Vec::new();
    for raw in out.stdout.split(|&b| b == 0) {
        if raw.is_empty() {
            continue;
        }
        let Some(tab_pos) = raw.iter().position(|&b| b == b'\t') else {
            continue;
        };
        let meta = std::str::from_utf8(&raw[..tab_pos]).unwrap_or("");
        let path_str = match std::str::from_utf8(&raw[tab_pos + 1..]) {
            Ok(s) => s,
            Err(_) => continue,
        };
        let mut cols = meta.split_whitespace();
        let mode = cols.next().unwrap_or("");
        let kind = cols.next().unwrap_or("");
        let _oid = cols.next().unwrap_or("");
        let size_s = cols.next().unwrap_or("");
        if kind != "blob" || (mode != "100644" && mode != "100755") {
            continue;
        }
        let Ok(size) = size_s.parse::<usize>() else {
            continue;
        };
        if size == 0 || size > MAX_FILE_BYTES {
            continue;
        }
        if !is_safe_path(path_str) {
            continue;
        }
        entries.push(TreeEntry {
            path: path_str.to_owned(),
            size,
        });
    }

    if prioritize_source {
        entries.sort_by(|a, b| path_priority(&a.path).cmp(&path_priority(&b.path)));
    } else {
        entries.sort_by(|a, b| a.path.cmp(&b.path));
    }

    let file_cap = max_files.clamp(1, MAX_FILES);
    let byte_cap = max_total_bytes.clamp(1, MAX_TOTAL_BYTES);
    let mut selected = Vec::new();
    let mut total = 0usize;
    for entry in entries {
        if selected.len() >= file_cap {
            break;
        }
        if total.saturating_add(entry.size) > byte_cap {
            continue;
        }
        total += entry.size;
        selected.push(entry);
    }
    selected.sort_by(|a, b| a.path.cmp(&b.path));
    Ok(selected)
}

/// Stream all requested blobs from one `git cat-file --batch` invocation.
pub fn read_blobs_batch(
    repo: &Path,
    rev: &str,
    paths: &[String],
    skip_invalid_text: bool,
) -> Result<BTreeMap<String, Vec<u8>>, String> {
    if paths.is_empty() {
        return Ok(BTreeMap::new());
    }
    let mut child = base_git_command(repo)
        .args(["cat-file", "--batch"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| "git_unavailable".to_owned())?;

    let stdin = child
        .stdin
        .take()
        .ok_or_else(|| "git_stdin_failed".to_owned())?;
    let (write_res, output_res) = std::thread::scope(|s| {
        let writer = s.spawn(move || -> Result<(), String> {
            let mut buf = std::io::BufWriter::new(stdin);
            for p in paths {
                writeln!(buf, "{rev}:{p}").map_err(|_| "git_write_failed".to_owned())?;
            }
            buf.flush().map_err(|_| "git_write_failed".to_owned())?;
            drop(buf);
            Ok(())
        });
        let output_res = child
            .wait_with_output()
            .map_err(|_| "git_unavailable".to_owned());
        let write_res = writer
            .join()
            .unwrap_or_else(|_| Err("git_write_failed".to_owned()));
        (write_res, output_res)
    });
    let output = output_res?;
    if !output.status.success() {
        return Err("git_cat_file_failed".to_owned());
    }
    write_res?;

    let buf = &output.stdout;
    let mut cursor = 0usize;
    let mut total = 0usize;
    let mut map = BTreeMap::new();

    for p in paths {
        let Some(nl_rel) = buf[cursor..].iter().position(|&b| b == b'\n') else {
            return Err("git_batch_truncated".to_owned());
        };
        let header = std::str::from_utf8(&buf[cursor..cursor + nl_rel])
            .map_err(|_| "git_batch_invalid".to_owned())?;
        cursor += nl_rel + 1;
        if header.ends_with(" missing") {
            if skip_invalid_text {
                continue;
            }
            return Err("blob_missing".to_owned());
        }
        let mut parts = header.split_whitespace();
        let _oid = parts.next().unwrap_or("");
        let kind = parts.next().unwrap_or("");
        let size_s = parts.next().unwrap_or("");
        let size = size_s
            .parse::<usize>()
            .map_err(|_| "git_batch_invalid".to_owned())?;
        if cursor + size + 1 > buf.len() {
            return Err("git_batch_truncated".to_owned());
        }
        let blob = &buf[cursor..cursor + size];
        cursor += size + 1; // skip trailing LF

        if kind != "blob" || size > MAX_FILE_BYTES {
            if skip_invalid_text {
                continue;
            }
            return Err("invalid_blob".to_owned());
        }
        if blob.contains(&0) || std::str::from_utf8(blob).is_err() {
            if skip_invalid_text {
                continue;
            }
            return Err("non_utf8_blob".to_owned());
        }
        total = total.saturating_add(size);
        if total > MAX_TOTAL_BYTES {
            if skip_invalid_text {
                continue;
            }
            return Err("export_too_large".to_owned());
        }
        map.insert(p.clone(), blob.to_vec());
    }

    Ok(map)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::time::{SystemTime, UNIX_EPOCH};

    #[test]
    fn read_blobs_batch_handles_large_concurrent_batches_without_deadlock() {
        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        let repo = std::env::temp_dir().join(format!(
            "anvil-context-git-batch-{}-{stamp}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&repo);
        fs::create_dir_all(repo.join("src")).expect("create repo dir");

        let run_git = |args: &[&str]| {
            let status = Command::new("git")
                .current_dir(&repo)
                .args(args)
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status()
                .expect("run git");
            assert!(status.success(), "git {args:?} failed");
        };

        run_git(&["init"]);
        run_git(&["config", "user.email", "test@example.test"]);
        run_git(&["config", "user.name", "Test"]);

        let body = "pub fn sample_line() -> usize { 42 }\n".repeat(60); // > 2 KiB each
        let mut paths = Vec::new();
        for idx in 0..180 {
            let rel = format!("src/mod_{idx:03}.rs");
            fs::write(repo.join(&rel), &body).expect("write fixture file");
            paths.push(rel);
        }

        run_git(&["add", "."]);
        run_git(&["commit", "-m", "init"]);
        let rev = resolve_commit(&repo, None).expect("resolve commit");

        let results: Vec<Result<BTreeMap<String, Vec<u8>>, String>> = std::thread::scope(|s| {
            let handles: Vec<_> = (0..3)
                .map(|_| {
                    let repo_ref = &repo;
                    let rev_ref = rev.as_str();
                    let paths_ref = &paths;
                    s.spawn(move || read_blobs_batch(repo_ref, rev_ref, paths_ref, true))
                })
                .collect();
            handles.into_iter().map(|h| h.join().unwrap()).collect()
        });

        let _ = fs::remove_dir_all(&repo);
        for res in results {
            let map = res.expect("read_blobs_batch succeeds");
            assert_eq!(map.len(), 180);
            assert_eq!(map["src/mod_000.rs"], body.as_bytes());
        }
    }
}

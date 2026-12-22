#![forbid(unsafe_code)]

mod ast;
mod git;
mod spec;
mod v5;

use std::io::{self, Read};
use std::path::PathBuf;
use std::process::ExitCode;

use crate::git::{read_blobs_batch, sha256_hex};
use crate::spec::{
    build_spec, compute_manifest_sha256, load_spec, prepare_for_cwd, BuildSpecOptions,
    DEFAULT_AUTO_MAX_BYTES, DEFAULT_AUTO_MAX_FILES,
};
use crate::v5::search_v5;

const VERSION: &str = env!("CARGO_PKG_VERSION");

fn take_val(args: &[String], idx: &mut usize, flag: &str) -> Result<String, String> {
    *idx += 1;
    args.get(*idx)
        .cloned()
        .ok_or_else(|| format!("missing value for {flag}"))
}

fn cmd_spec(args: &[String]) -> Result<(), String> {
    let mut repo: Option<PathBuf> = None;
    let mut out: Option<PathBuf> = None;
    let mut collection: Option<String> = None;
    let mut revision: Option<String> = None;
    let mut prefixes: Vec<String> = Vec::new();
    let mut epoch = 1u64;
    let mut max_files = DEFAULT_AUTO_MAX_FILES;
    let mut confirm = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--repo" => repo = Some(PathBuf::from(take_val(args, &mut i, "--repo")?)),
            "--out" => out = Some(PathBuf::from(take_val(args, &mut i, "--out")?)),
            "--collection" => collection = Some(take_val(args, &mut i, "--collection")?),
            "--revision" => revision = Some(take_val(args, &mut i, "--revision")?),
            "--prefix" => prefixes.push(take_val(args, &mut i, "--prefix")?),
            "--epoch" => {
                epoch = take_val(args, &mut i, "--epoch")?
                    .parse::<u64>()
                    .map_err(|_| "invalid_epoch".to_owned())?;
            }
            "--max-files" => {
                max_files = take_val(args, &mut i, "--max-files")?
                    .parse::<usize>()
                    .map_err(|_| "invalid_max_files".to_owned())?;
            }
            "--confirm" => confirm = true,
            other => return Err(format!("unknown flag: {other}")),
        }
        i += 1;
    }

    let repo = repo.ok_or_else(|| "missing --repo".to_owned())?;
    let out = out.ok_or_else(|| "missing --out".to_owned())?;
    let summary = build_spec(BuildSpecOptions {
        repo: &repo,
        out: &out,
        collection: collection.as_deref(),
        revision: revision.as_deref(),
        prefixes: &prefixes,
        epoch,
        max_files,
        max_total_bytes: DEFAULT_AUTO_MAX_BYTES * 2,
        prioritize_source: false,
        confirm,
    })?;
    println!(
        "{}",
        serde_json::to_string_pretty(&summary).map_err(|_| "serialize_failed".to_owned())?
    );
    Ok(())
}

fn cmd_prepare(args: &[String]) -> Result<(), String> {
    let mut cwd: Option<PathBuf> = None;
    let mut registry: Option<PathBuf> = None;
    let mut cache_dir: Option<PathBuf> = None;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--cwd" => cwd = Some(PathBuf::from(take_val(args, &mut i, "--cwd")?)),
            "--registry" => registry = Some(PathBuf::from(take_val(args, &mut i, "--registry")?)),
            "--cache-dir" => {
                cache_dir = Some(PathBuf::from(take_val(args, &mut i, "--cache-dir")?))
            }
            other => return Err(format!("unknown flag: {other}")),
        }
        i += 1;
    }
    let cwd = cwd.unwrap_or_else(|| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
    let registry = registry.ok_or_else(|| "missing --registry".to_owned())?;
    let cache_dir = cache_dir.ok_or_else(|| "missing --cache-dir".to_owned())?;
    let result = prepare_for_cwd(&cwd, &registry, &cache_dir);
    println!(
        "{}",
        serde_json::to_string(&result).map_err(|_| "serialize_failed".to_owned())?
    );
    Ok(())
}

fn cmd_query(args: &[String]) -> Result<(), String> {
    let mut spec_path: Option<PathBuf> = None;
    let mut question_arg: Option<String> = None;
    let mut timeout_ms = 1400u64;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--spec" => spec_path = Some(PathBuf::from(take_val(args, &mut i, "--spec")?)),
            "--question" => question_arg = Some(take_val(args, &mut i, "--question")?),
            "--strategy" => {
                let s = take_val(args, &mut i, "--strategy")?;
                if s != "v5" {
                    return Err("unsupported_strategy".to_owned());
                }
            }
            "--timeout-ms" => {
                timeout_ms = take_val(args, &mut i, "--timeout-ms")?
                    .parse::<u64>()
                    .map_err(|_| "invalid_timeout".to_owned())?;
            }
            other => return Err(format!("unknown flag: {other}")),
        }
        i += 1;
    }

    let spec_path = spec_path.ok_or_else(|| "missing --spec".to_owned())?;
    let question_arg = question_arg.ok_or_else(|| "missing --question".to_owned())?;
    let question = if question_arg == "-" {
        let mut buf = Vec::new();
        io::stdin()
            .take(8193)
            .read_to_end(&mut buf)
            .map_err(|_| "stdin_failed".to_owned())?;
        if buf.len() > 8192 {
            return Err("invalid_query".to_owned());
        }
        String::from_utf8(buf).map_err(|_| "invalid_query".to_owned())?
    } else {
        question_arg
    };

    let spec = load_spec(&spec_path)?;
    let repo_root = PathBuf::from(&spec.root);
    let paths: Vec<String> = spec.reviewed.keys().cloned().collect();
    let files = read_blobs_batch(&repo_root, &spec.revision, &paths, false)?;
    for (label, expected_sha) in &spec.reviewed {
        let data = files.get(label).ok_or_else(|| "blob_missing".to_owned())?;
        if &sha256_hex(data) != expected_sha {
            return Err("hash_mismatch".to_owned());
        }
    }
    let manifest = compute_manifest_sha256(
        &spec.collection,
        &spec.revision,
        spec.epoch,
        "context-local",
        &files,
    );
    if manifest != spec.approved_manifest {
        return Err("manifest_mismatch".to_owned());
    }

    let response = search_v5(&files, &manifest, &question, timeout_ms)?;
    println!(
        "{}",
        serde_json::to_string(&response).map_err(|_| "serialize_failed".to_owned())?
    );
    Ok(())
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.is_empty() || args[0] == "--help" || args[0] == "-h" {
        eprintln!("anvil-context {VERSION}");
        eprintln!("Usage: anvil-context <spec|prepare|query> [options]");
        return ExitCode::SUCCESS;
    }
    if args[0] == "--version" || args[0] == "-V" {
        println!("anvil-context {VERSION}");
        return ExitCode::SUCCESS;
    }
    let res = match args[0].as_str() {
        "spec" => cmd_spec(&args[1..]),
        "prepare" => cmd_prepare(&args[1..]),
        "query" => cmd_query(&args[1..]),
        other => Err(format!("unknown subcommand: {other}")),
    };
    match res {
        Ok(()) => ExitCode::SUCCESS,
        Err(msg) => {
            eprintln!("Context lookup failed ({msg})");
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ast::{complete_line_window, expand_code_section, line_offsets, parse_file_ast};
    use std::collections::BTreeMap;
    use std::fs;
    use std::process::Command;

    fn init_git_repo(dir: &std::path::Path) -> String {
        fs::create_dir_all(dir.join("src")).unwrap();
        fs::write(
            dir.join("src/discount.py"),
            "@retry(2)\ndef apply_discount(total, code):\n    rate = lookup_rate(code)\n    return round(total * (1 - rate), 2)\n\ndef lookup_rate(code):\n    return 0.15 if code else 0.0\n",
        )
        .unwrap();
        fs::write(
            dir.join("src/engine.rs"),
            "/// Guarded cache helper.\npub fn compute_budget(limit: usize, used: usize) -> usize {\n    clamp_remaining(limit, used)\n}\n\nfn clamp_remaining(limit: usize, used: usize) -> usize {\n    limit.saturating_sub(used)\n}\n",
        )
        .unwrap();
        fs::write(
            dir.join("src/app.ts"),
            "export function handleRequest(id: string): string {\n    return formatToken(id);\n}\n\nfunction formatToken(id: string): string {\n    return `tok:${id}`;\n}\n",
        )
        .unwrap();
        fs::write(
            dir.join("src/server.go"),
            "package main\n\nfunc StartServer(addr string) error {\n    return bindAddr(addr)\n}\n\nfunc bindAddr(addr string) error {\n    return nil\n}\n",
        )
        .unwrap();
        fs::write(
            dir.join("README.md"),
            "# Demo\napply_discount is mentioned here.\n",
        )
        .unwrap();
        // Oversized > 256 KiB file must be skipped cleanly by build_spec.
        fs::write(dir.join("src/huge.txt"), vec![b'a'; 270_000]).unwrap();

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
    fn ast_scopes_and_single_line_overflow_guard() {
        let py = b"@dec\ndef foo(x):\n    return bar(x)\n\ndef bar(x):\n    return x + 1\n";
        let info = parse_file_ast("a.py", py);
        assert!(info.has_ast);
        let (_, l, r) = expand_code_section("a.py", py, 18, 28, Some(&info), 4096).unwrap();
        let text = std::str::from_utf8(&py[l..r]).unwrap();
        assert!(text.starts_with("@dec\ndef foo(x):"));
        assert!(text.contains("return bar(x)"));
        assert!(!text.contains("def bar"));

        let long_line = vec![b'x'; 5000];
        let offsets = line_offsets(&long_line);
        assert!(
            complete_line_window(&long_line, &offsets, 10, 20, 0, long_line.len(), 4096).is_none()
        );
    }

    #[test]
    fn multi_language_tree_sitter_and_one_hop_boost() {
        let mut files = BTreeMap::new();
        files.insert(
            "src/engine.rs".to_owned(),
            b"pub fn compute_budget(limit: usize, used: usize) -> usize {\n    clamp_remaining(limit, used)\n}\n\nfn clamp_remaining(limit: usize, used: usize) -> usize {\n    limit.saturating_sub(used)\n}\n".to_vec(),
        );
        files.insert(
            "src/app.ts".to_owned(),
            b"export function handleRequest(id: string): string {\n    return formatToken(id);\n}\n\nfunction formatToken(id: string): string {\n    return id;\n}\n".to_vec(),
        );
        files.insert(
            "src/server.go".to_owned(),
            b"package main\n\nfunc StartServer(addr string) error {\n    return bindAddr(addr)\n}\n\nfunc bindAddr(addr string) error {\n    return nil\n}\n".to_vec(),
        );

        let r1 = search_v5(&files, "m", "How does compute_budget work?", 1000).unwrap();
        assert_eq!(r1.status, "matched");
        assert!(r1.records.iter().any(|r| r.text.contains("compute_budget")));
        assert!(r1
            .records
            .iter()
            .any(|r| r.text.contains("clamp_remaining")));

        let r2 = search_v5(&files, "m", "Where is handleRequest implemented?", 1000).unwrap();
        assert!(r2.records.iter().any(|r| r.text.contains("handleRequest")));
        assert!(r2.records.iter().any(|r| r.text.contains("formatToken")));

        let r3 = search_v5(&files, "m", "Where is StartServer defined?", 1000).unwrap();
        assert!(r3.records.iter().any(|r| r.text.contains("StartServer")));
        assert!(r3.records.iter().any(|r| r.text.contains("bindAddr")));
    }

    #[test]
    fn spec_prepare_cache_hit_and_dirty_isolation() {
        let base = std::env::temp_dir().join(format!("anvil-ctx-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        let ws = base.join("ws");
        let repo = ws.join("demo");
        let rev = init_git_repo(&repo);

        // Dirty working tree must stay invisible.
        fs::write(
            repo.join("src/discount.py"),
            "def dirty_secret_fn():\n    return 42\n",
        )
        .unwrap();

        let reg = base.join("repos.json");
        let cache = base.join("cache");
        fs::write(
            &reg,
            serde_json::json!({ "autoWorkspaces": [ws.to_string_lossy()] }).to_string(),
        )
        .unwrap();

        let p1 = prepare_for_cwd(&repo, &reg, &cache);
        assert!(p1.matched);
        assert!(p1.refreshed);
        assert_eq!(p1.revision.as_deref(), Some(rev.as_str()));
        assert_eq!(p1.file_count, 5); // huge.txt (>256 KiB) skipped

        let p2 = prepare_for_cwd(&repo, &reg, &cache);
        assert!(p2.matched);
        assert!(!p2.refreshed); // cache hit!

        // Outside autoWorkspaces -> clean no-op
        let p3 = prepare_for_cwd(&base, &reg, &cache);
        assert!(!p3.matched);

        // Verify query ignores dirty working tree edit
        let spec = load_spec(std::path::Path::new(p1.spec.as_ref().unwrap())).unwrap();
        let paths: Vec<String> = spec.reviewed.keys().cloned().collect();
        let files = read_blobs_batch(&repo, &spec.revision, &paths, false).unwrap();
        let q = search_v5(
            &files,
            &spec.approved_manifest,
            "Where is apply_discount defined?",
            1000,
        )
        .unwrap();
        assert!(q.records.iter().any(|r| r.text.contains("apply_discount")));
        assert!(q
            .records
            .iter()
            .all(|r| !r.text.contains("dirty_secret_fn")));

        let _ = fs::remove_dir_all(&base);
    }
}

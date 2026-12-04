"""Stdlib-only Python reference batch engine matching ``anvil-dataset-engine``."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import zlib
from typing import Any

from .plugins import PLUGIN_PROTOCOL_VERSION

IR_SCHEMA_VERSION = "anvil.dataset.ir/v1"
MANIFEST_SCHEMA_VERSION = "anvil.dataset.manifest/v1"
PYTHON_ENGINE_VERSION = "0.1.0"

_DEFAULT_ALLOW_EXACT = ("llm.primary", "llm.secondary", "llm.thinking")
_DEFAULT_DENY_PATTERNS = (
    "gpt-",
    "claude-",
    "codex",
    "openai",
    "anthropic",
    "gemini",
    "o1",
    "o3",
    "o4",
    "stealth/",
)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sort_json_value(val: Any) -> Any:
    if isinstance(val, dict):
        return {k: _sort_json_value(val[k]) for k in sorted(val)}
    if isinstance(val, list):
        return [_sort_json_value(x) for x in val]
    return val


def _normalize_arguments_object(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return _sort_json_value(raw)
    if isinstance(raw, str):
        trimmed = raw.strip()
        if not trimmed:
            return {}
        try:
            parsed = json.loads(trimmed)
        except json.JSONDecodeError:
            return {"raw": raw}
        if isinstance(parsed, dict):
            return _sort_json_value(parsed)
        return {"value": _sort_json_value(parsed)}
    return {"value": _sort_json_value(raw)}


def _value_as_id_str(val: Any) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, int) and not isinstance(val, bool):
        return str(val)
    return ""


def _non_empty_val_str(val: Any) -> str | None:
    if isinstance(val, str) and val:
        return val
    if isinstance(val, int) and not isinstance(val, bool):
        return str(val)
    return None


def _extract_pi_text_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                if item:
                    parts.append(item)
            elif isinstance(item, dict):
                t = item.get("type") or ""
                if t in {"", "text"}:
                    txt = item.get("text")
                    if isinstance(txt, str) and txt:
                        parts.append(txt)
        return "\n".join(parts)
    return ""


def _parse_pi_file(rel: str, path: Path) -> dict[str, Any] | None:
    raw = path.read_text(encoding="utf-8", errors="replace")
    entries: list[dict[str, Any]] = []
    id_to_idx: dict[str, int] = {}
    session_id: str | None = None
    session_ts = ""
    last_msg_idx: int | None = None

    for line in raw.splitlines():
        trimmed = line.strip()
        if not trimmed:
            continue
        val = json.loads(trimmed)
        if not isinstance(val, dict):
            raise ValueError(f"expected JSON object in {path}")
        etype = val.get("type") or ""
        if etype == "session":
            if isinstance(val.get("id"), str):
                session_id = val["id"]
            if isinstance(val.get("timestamp"), str):
                session_ts = val["timestamp"]
        idx = len(entries)
        if isinstance(val.get("id"), str):
            id_to_idx[val["id"]] = idx
        if etype == "message":
            last_msg_idx = idx
        entries.append(val)

    if last_msg_idx is None:
        return None

    branch_indices: list[int] = []
    visited: set[int] = set()
    cur: int | None = last_msg_idx
    while cur is not None and cur not in visited:
        visited.add(cur)
        branch_indices.append(cur)
        pid = entries[cur].get("parentId")
        cur = id_to_idx.get(pid) if isinstance(pid, str) else None
    branch_indices.reverse()

    current_model = ""
    current_provider = ""
    seen_models: set[str] = set()
    messages: list[dict[str, Any]] = []

    for idx in branch_indices:
        entry = entries[idx]
        etype = entry.get("type") or ""
        if etype == "model_change":
            mid = entry.get("modelId")
            if isinstance(mid, str) and mid:
                current_model = mid
                seen_models.add(mid)
            prov = entry.get("provider")
            if isinstance(prov, str) and prov:
                current_provider = prov
            continue
        if etype != "message":
            continue
        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        if isinstance(msg.get("model"), str) and msg["model"]:
            current_model = msg["model"]
            seen_models.add(current_model)
        if isinstance(msg.get("provider"), str) and msg["provider"]:
            current_provider = msg["provider"]

        role = msg.get("role") or ""
        if role in {"system", "user"}:
            messages.append(
                {
                    "role": role,
                    "content": _extract_pi_text_blocks(msg.get("content")),
                    "reasoning_content": None,
                    "tool_calls": [],
                    "tool_call_id": None,
                    "tool_name": None,
                    "finish_reason": None,
                }
            )
        elif role == "assistant":
            text_parts: list[str] = []
            think_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            content = msg.get("content")
            if isinstance(content, str):
                if content:
                    text_parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type") or ""
                    if btype == "text":
                        txt = block.get("text")
                        if isinstance(txt, str) and txt:
                            text_parts.append(txt)
                    elif btype == "thinking":
                        th = block.get("thinking")
                        if isinstance(th, str) and th:
                            think_parts.append(th)
                    elif btype == "toolCall":
                        name = block.get("name") or ""
                        if isinstance(name, str) and name:
                            tool_calls.append(
                                {
                                    "id": _value_as_id_str(block.get("id")),
                                    "type": "function",
                                    "function": {
                                        "name": name,
                                        "arguments": _normalize_arguments_object(
                                            block.get("arguments")
                                        ),
                                    },
                                }
                            )
            sr = msg.get("stopReason")
            messages.append(
                {
                    "role": "assistant",
                    "content": "\n".join(text_parts),
                    "reasoning_content": "\n".join(think_parts) if think_parts else None,
                    "tool_calls": tool_calls,
                    "tool_call_id": None,
                    "tool_name": None,
                    "finish_reason": sr if isinstance(sr, str) and sr else None,
                }
            )
        elif role == "toolResult":
            tcid = msg.get("toolCallId")
            tname = msg.get("toolName")
            messages.append(
                {
                    "role": "tool",
                    "content": _extract_pi_text_blocks(msg.get("content")),
                    "reasoning_content": None,
                    "tool_calls": [],
                    "tool_call_id": tcid if isinstance(tcid, str) and tcid else None,
                    "tool_name": tname if isinstance(tname, str) and tname else None,
                    "finish_reason": None,
                }
            )

    if not messages:
        return None
    sid = session_id or path.stem
    return {
        "schema_version": IR_SCHEMA_VERSION,
        "session_id": f"pi:{sid}",
        "harness": "pi",
        "source_model": current_model,
        "source_provider": current_provider,
        "timestamp": session_ts,
        "tools": [],
        "messages": messages,
        "metadata": {
            "source_file": rel,
            "source_models": sorted(seen_models),
            "filter_tags": [],
        },
    }


def _load_pi_sessions(pi_dir: str, limit: int | None) -> tuple[list[dict[str, Any]], int, int]:
    root = Path(pi_dir)
    if not root.exists():
        raise RuntimeError(f"pi sessions directory does not exist: {pi_dir}")
    files = sorted(
        ((p.relative_to(root).as_posix(), p) for p in root.rglob("*.jsonl") if p.is_file()),
        key=lambda item: item[0],
    )
    if limit is not None:
        files = files[:limit]

    sessions: list[dict[str, Any]] = []
    parse_errors = 0
    for rel, path in files:
        try:
            sess = _parse_pi_file(rel, path)
            if sess is not None:
                sessions.append(sess)
        except Exception:
            parse_errors += 1
    return sessions, len(files), parse_errors


def _parse_hermes_tool_calls(raw: str | None) -> list[dict[str, Any]]:
    if not raw or not raw.strip():
        return []
    try:
        items = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else {}
        name = _non_empty_val_str(fn.get("name")) or _non_empty_val_str(item.get("name")) or ""
        if not name:
            continue
        cid = _non_empty_val_str(item.get("id")) or _non_empty_val_str(item.get("call_id")) or ""
        raw_args = fn.get("arguments") if "arguments" in fn else item.get("arguments")
        out.append(
            {
                "id": cid,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": _normalize_arguments_object(raw_args),
                },
            }
        )
    return out


def _col_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def _load_hermes_sessions(db_path: str, limit: int | None) -> tuple[list[dict[str, Any]], int, int]:
    p = Path(db_path)
    if not p.is_file():
        raise RuntimeError(f"hermes database does not exist: {db_path}")
    uri = f"{p.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        sql = (
            "SELECT s.id, COALESCE(s.model, ''), COALESCE(s.billing_provider, ''), "
            "COALESCE(CAST(s.started_at AS TEXT), ''), "
            "COALESCE(sp.prompt, s.system_prompt, '') "
            "FROM sessions s "
            "LEFT JOIN system_prompts sp ON sp.hash = s.system_prompt_hash "
            "ORDER BY COALESCE(s.started_at, 0) ASC, s.id ASC"
        )
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        srows = conn.execute(sql).fetchall()

        usage_models: dict[str, set[str]] = {}
        try:
            for sid, m in conn.execute(
                "SELECT session_id, COALESCE(model, '') FROM session_model_usage WHERE model IS NOT NULL"
            ):
                sid_s = _col_str(sid)
                m_s = _col_str(m)
                if sid_s and m_s:
                    usage_models.setdefault(sid_s, set()).add(m_s)
        except sqlite3.Error:
            pass

        msg_sql = (
            "SELECT role, COALESCE(content, ''), "
            "COALESCE(NULLIF(reasoning_content, ''), NULLIF(reasoning, '')), "
            "tool_calls, tool_call_id, tool_name, finish_reason "
            "FROM messages "
            "WHERE session_id = ? "
            "  AND COALESCE(active, 1) = 1 "
            "  AND COALESCE(compacted, 0) = 0 "
            "  AND COALESCE(_compressed_summary, 0) = 0 "
            "  AND role IN ('system', 'user', 'assistant', 'tool') "
            "ORDER BY id ASC"
        )

        sessions: list[dict[str, Any]] = []
        for sid, model, provider, started_at, sys_prompt in srows:
            sid_s = _col_str(sid)
            model_s = _col_str(model)
            provider_s = _col_str(provider)
            started_s = _col_str(started_at)
            sys_s = _col_str(sys_prompt)

            messages: list[dict[str, Any]] = []
            for role, content, reasoning, tc_raw, tcid, tname, finish in conn.execute(
                msg_sql, (sid_s,)
            ):
                role_s = _col_str(role)
                content_s = _col_str(content)
                reasoning_s = _col_str(reasoning) if reasoning is not None else ""
                tc_raw_s = _col_str(tc_raw) if tc_raw is not None else None
                tcid_s = _col_str(tcid)
                tname_s = _col_str(tname)
                finish_s = _col_str(finish)

                tcs = _parse_hermes_tool_calls(tc_raw_s) if role_s == "assistant" else []
                messages.append(
                    {
                        "role": role_s,
                        "content": content_s,
                        "reasoning_content": reasoning_s if reasoning_s else None,
                        "tool_calls": tcs,
                        "tool_call_id": tcid_s if tcid_s else None,
                        "tool_name": tname_s if tname_s else None,
                        "finish_reason": finish_s if finish_s else None,
                    }
                )
            if not messages:
                continue
            if sys_s.strip() and messages[0]["role"] != "system":
                messages.insert(
                    0,
                    {
                        "role": "system",
                        "content": sys_s,
                        "reasoning_content": None,
                        "tool_calls": [],
                        "tool_call_id": None,
                        "tool_name": None,
                        "finish_reason": None,
                    },
                )
            models = set(usage_models.get(sid_s, ()))
            if model_s:
                models.add(model_s)
            sessions.append(
                {
                    "schema_version": IR_SCHEMA_VERSION,
                    "session_id": f"hermes:{sid_s}",
                    "harness": "hermes",
                    "source_model": model_s,
                    "source_provider": provider_s,
                    "timestamp": started_s,
                    "tools": [],
                    "messages": messages,
                    "metadata": {
                        "source_file": db_path,
                        "source_models": sorted(models),
                        "filter_tags": [],
                    },
                }
            )
        return sessions, len(srows), 0
    finally:
        conn.close()


def _str_list(cfg: dict[str, Any], key: str, defaults: tuple[str, ...]) -> list[str]:
    raw = cfg.get(key)
    if not isinstance(raw, list):
        return list(defaults)
    return [str(x).strip().lower() for x in raw if isinstance(x, str) and x.strip()]


def _matches_deny_pattern(norm: str, deny: str) -> bool:
    if deny in {"o1", "o3", "o4"}:
        tail = norm.rsplit("/", 1)[-1]
        return (
            tail == deny
            or tail.startswith(f"{deny}-")
            or norm == deny
            or norm.startswith(f"{deny}-")
        )
    return norm.startswith(deny) or deny in norm


def _apply_model_allowlist(cfg: dict[str, Any], sess: dict[str, Any]) -> tuple[str, Any, int]:
    allow_exact = _str_list(cfg, "allow_exact", _DEFAULT_ALLOW_EXACT)
    allow_prefixes = _str_list(cfg, "allow_prefixes", ())
    deny_patterns = _str_list(cfg, "deny_patterns", _DEFAULT_DENY_PATTERNS)

    models: list[str] = []
    if str(sess.get("source_model") or "").strip():
        models.append(str(sess["source_model"]))
    for m in sess.get("metadata", {}).get("source_models", []):
        if str(m).strip() and m not in models:
            models.append(str(m))

    if not models:
        return ("drop", "disallowed_source_model", 0)

    for m in models:
        norm = m.strip().lower()
        if any(_matches_deny_pattern(norm, d) for d in deny_patterns):
            return ("drop", "disallowed_source_model", 0)
        if norm in allow_exact or any(norm.startswith(p) for p in allow_prefixes):
            continue
        return ("drop", "disallowed_source_model", 0)

    sess["metadata"].setdefault("filter_tags", []).append("model_allowlist:pass")
    return ("keep", sess, 0)


def _detect_thinking_loop(
    thinking: str,
    content: str,
    finish_reason: str | None,
    *,
    min_chars: int,
    max_truncated_thinking_chars: int,
    chunk_dup_threshold: float,
    ngram_dup_threshold: float,
    min_compression_ratio: float,
) -> str | None:
    if not thinking:
        return None
    tlen = len(thinking)
    if finish_reason in {"length", "aborted"} and (
        not content.strip() or tlen >= max_truncated_thinking_chars
    ):
        return "length_exhausted_thinking"
    if tlen < min_chars:
        return None
    if tlen > 64:
        chunks = [thinking[i : i + 64] for i in range(0, tlen - 64, 32)]
        if chunks:
            dup = 1.0 - (len(set(chunks)) / len(chunks))
            if dup >= chunk_dup_threshold:
                return "chunk_repetition_loop"
    tail = thinking[-3000:]
    words = tail.split()
    if len(words) >= 6:
        total = len(words) - 5
        ngrams = {tuple(words[i : i + 6]) for i in range(total)}
        dup = 1.0 - (len(ngrams) / total)
        if dup >= ngram_dup_threshold:
            return "tail_ngram_loop"
    raw_bytes = thinking.encode("utf-8", "ignore")
    if raw_bytes:
        comp = len(zlib.compress(raw_bytes, 1)) / len(raw_bytes)
        if comp < min_compression_ratio:
            return "low_entropy_compression"
    return None


def _apply_thinking_loop(cfg: dict[str, Any], sess: dict[str, Any]) -> tuple[str, Any, int]:
    min_chars = int(cfg.get("min_chars", 1500))
    max_trunc = int(cfg.get("max_truncated_thinking_chars", 4000))
    chunk_thresh = float(cfg.get("chunk_dup_threshold", 0.20))
    ng_thresh = float(cfg.get("ngram_dup_threshold", 0.30))
    min_comp = float(cfg.get("min_compression_ratio", 0.22))
    mode = str(cfg.get("mode", "drop_session"))

    bad_indices: set[int] = set()
    dropped_call_ids: set[str] = set()
    first_reason: str | None = None
    for idx, msg in enumerate(sess["messages"]):
        if msg["role"] != "assistant":
            continue
        think = msg.get("reasoning_content")
        if not think:
            continue
        reason = _detect_thinking_loop(
            think,
            msg.get("content") or "",
            msg.get("finish_reason"),
            min_chars=min_chars,
            max_truncated_thinking_chars=max_trunc,
            chunk_dup_threshold=chunk_thresh,
            ngram_dup_threshold=ng_thresh,
            min_compression_ratio=min_comp,
        )
        if reason is not None:
            if first_reason is None:
                first_reason = reason
            if mode != "drop_turn":
                return ("drop", reason, 0)
            bad_indices.add(idx)
            for tc in msg.get("tool_calls") or ():
                if tc.get("id"):
                    dropped_call_ids.add(tc["id"])

    if not bad_indices:
        sess["metadata"].setdefault("filter_tags", []).append("thinking_loop:pass")
        return ("keep", sess, 0)

    if dropped_call_ids:
        for idx, msg in enumerate(sess["messages"]):
            if msg["role"] == "tool" and (msg.get("tool_call_id") or "") in dropped_call_ids:
                bad_indices.add(idx)

    sess["messages"] = [m for i, m in enumerate(sess["messages"]) if i not in bad_indices]
    if first_reason:
        sess["metadata"].setdefault("filter_tags", []).append(
            f"thinking_loop:trimmed:{first_reason}"
        )
    return ("keep", sess, len(bad_indices))


def _message_char_len(msg: dict[str, Any]) -> int:
    tc_len = 0
    for tc in msg.get("tool_calls") or ():
        fn = tc.get("function") or {}
        args_s = json.dumps(
            fn.get("arguments") or {},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        tc_len += len(fn.get("name") or "") + len(args_s)
    return len(msg.get("content") or "") + len(msg.get("reasoning_content") or "") + tc_len


def _apply_turn_hygiene(cfg: dict[str, Any], sess: dict[str, Any]) -> tuple[str, Any, int]:
    max_total_chars = int(cfg.get("max_total_chars", 65_536))
    seen_call_ids: set[str] = set()
    cleaned: list[dict[str, Any]] = []
    turns_dropped = 0

    for msg in sess["messages"]:
        role = msg["role"]
        if role in {"system", "developer", "user"}:
            if (msg.get("content") or "").strip():
                cleaned.append(msg)
            else:
                turns_dropped += 1
        elif role == "assistant":
            for tc in msg.get("tool_calls") or ():
                fn = tc["function"]
                fn["arguments"] = _normalize_arguments_object(fn.get("arguments"))
                if tc.get("id"):
                    seen_call_ids.add(tc["id"])
            has_body = (
                bool((msg.get("content") or "").strip())
                or bool((msg.get("reasoning_content") or "").strip())
                or bool(msg.get("tool_calls"))
            )
            if has_body:
                cleaned.append(msg)
            else:
                turns_dropped += 1
        elif role == "tool":
            cid = msg.get("tool_call_id") or ""
            if cid and cid in seen_call_ids:
                cleaned.append(msg)
            else:
                turns_dropped += 1
        else:
            turns_dropped += 1

    if max_total_chars > 0:
        total = sum(_message_char_len(m) for m in cleaned)
        if total > max_total_chars:
            sys_prefix = (
                cleaned.pop(0)
                if cleaned and cleaned[0]["role"] in {"system", "developer"}
                else None
            )
            sys_cost = _message_char_len(sys_prefix) if sys_prefix else 0
            budget = max(0, max_total_chars - sys_cost)
            kept_tail: list[dict[str, Any]] = []
            acc = 0
            for m in reversed(cleaned):
                c = _message_char_len(m)
                if kept_tail and acc + c > budget:
                    break
                if not kept_tail and c > budget:
                    break
                acc += c
                kept_tail.append(m)
            kept_tail.reverse()
            while kept_tail and kept_tail[0]["role"] != "user":
                kept_tail.pop(0)
            turns_dropped += max(0, len(cleaned) - len(kept_tail))

            valid_ids: set[str] = set()
            final_msgs: list[dict[str, Any]] = [sys_prefix] if sys_prefix else []
            for m in kept_tail:
                if m["role"] == "assistant":
                    for tc in m.get("tool_calls") or ():
                        if tc.get("id"):
                            valid_ids.add(tc["id"])
                    final_msgs.append(m)
                elif m["role"] == "tool":
                    if (m.get("tool_call_id") or "") in valid_ids:
                        final_msgs.append(m)
                    else:
                        turns_dropped += 1
                else:
                    final_msgs.append(m)
            cleaned = final_msgs

    if not any(m["role"] == "user" for m in cleaned) or not any(
        m["role"] == "assistant" for m in cleaned
    ):
        return ("drop", "empty_or_no_valid_turns", 0)

    sess["messages"] = cleaned
    sess["metadata"].setdefault("filter_tags", []).append("turn_hygiene:pass")
    return ("keep", sess, turns_dropped)


def _run_exec_plugin(
    plugin: dict[str, Any], sessions: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    if not sessions:
        return [], []
    cmd = plugin.get("command") or []
    if not cmd:
        raise RuntimeError(f"exec plugin '{plugin['id']}' has empty command")

    env = os.environ.copy()
    env["ANVIL_DATASET_PLUGIN_PROTOCOL"] = PLUGIN_PROTOCOL_VERSION
    env["ANVIL_DATASET_PLUGIN_ID"] = str(plugin["id"])
    env["ANVIL_DATASET_PLUGIN_CONFIG"] = json.dumps(plugin.get("config") or {})

    stdin_lines = "".join(
        json.dumps(
            {
                "protocol": PLUGIN_PROTOCOL_VERSION,
                "plugin_id": plugin["id"],
                "stage": plugin["stage"],
                "record": sess,
            },
            separators=(",", ":"),
            ensure_ascii=False,
        )
        + "\n"
        for sess in sessions
    )
    timeout_ms = int(plugin.get("timeout_ms", 30_000))
    timeout_s = max(0.001, timeout_ms / 1000.0)
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_lines,
            text=True,
            capture_output=True,
            env=env,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"exec plugin '{plugin['id']}' timed out after {timeout_ms} ms"
        ) from exc

    if proc.returncode != 0:
        raise RuntimeError(
            f"exec plugin '{plugin['id']}' exited {proc.returncode}: {proc.stderr.strip()}"
        )
    resp_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if len(resp_lines) != len(sessions):
        raise RuntimeError(
            f"exec plugin '{plugin['id']}' protocol mismatch: sent {len(sessions)}, got {len(resp_lines)}"
        )

    kept: list[dict[str, Any]] = []
    dropped: list[tuple[dict[str, Any], str]] = []
    for sess, line in zip(sessions, resp_lines):
        resp = json.loads(line)
        action = resp.get("action")
        tags = resp.get("tags") or []
        if action == "keep":
            if tags:
                sess["metadata"].setdefault("filter_tags", []).extend(tags)
            kept.append(sess)
        elif action == "transform":
            updated = resp.get("record")
            if not isinstance(updated, dict):
                raise RuntimeError(f"exec plugin '{plugin['id']}' transform missing record")
            if tags:
                updated.setdefault("metadata", {}).setdefault("filter_tags", []).extend(tags)
            kept.append(updated)
        elif action == "drop":
            reason = str(resp.get("reason") or "plugin_dropped").strip() or "plugin_dropped"
            dropped.append((sess, reason))
        else:
            raise RuntimeError(f"exec plugin '{plugin['id']}' unsupported action {action!r}")
    return kept, dropped


def _deterministic_split(session_id: str, val_percent: int) -> str:
    if val_percent <= 0:
        return "train"
    if val_percent >= 100:
        return "val"
    bucket = int(_sha256_hex(session_id.encode("utf-8"))[:2], 16) % 100
    return "val" if bucket < val_percent else "train"


def run_python_engine(spec: dict[str, Any]) -> dict[str, Any]:
    """Execute the full dataset pipeline in pure stdlib Python."""
    t0 = time.monotonic()
    sources_scanned = 0
    parse_errors = 0
    active: list[dict[str, Any]] = []
    source_kinds = [src["kind"] for src in spec["sources"]]

    for src in spec["sources"]:
        kind = src["kind"]
        lim = src.get("limit")
        if kind == "pi":
            sess, scanned, errs = _load_pi_sessions(src["path"], lim)
        elif kind == "hermes":
            sess, scanned, errs = _load_hermes_sessions(src["path"], lim)
        else:
            raise RuntimeError(f"unsupported source kind: {kind}")
        sources_scanned += scanned
        parse_errors += errs
        active.extend(sess)

    sessions_ingested = len(active)
    active.sort(key=lambda s: s["session_id"])

    dropped_by_plugin: dict[str, dict[str, int]] = {}
    drops: list[dict[str, str]] = []
    turns_dropped = 0
    applied_plugins: list[dict[str, Any]] = []

    def _rec_drop(sess: dict[str, Any], pid: str, reason: str) -> None:
        bucket = dropped_by_plugin.setdefault(pid, {})
        bucket[reason] = bucket.get(reason, 0) + 1
        drops.append(
            {
                "session_id": sess["session_id"],
                "harness": sess["harness"],
                "source_model": sess["source_model"],
                "plugin": pid,
                "reason": reason,
            }
        )

    for plugin in spec["plugins"]:
        pid = plugin["id"]
        kind = plugin["kind"]
        cfg = plugin.get("config") or {}
        applied_plugins.append(
            {
                "id": pid,
                "stage": plugin["stage"],
                "kind": kind,
                "version": plugin.get("version", "1.0.0"),
                "config": cfg,
            }
        )
        if kind == "builtin":
            next_active: list[dict[str, Any]] = []
            for sess in active:
                if pid == "model_allowlist":
                    act, val, td = _apply_model_allowlist(cfg, sess)
                elif pid == "thinking_loop":
                    act, val, td = _apply_thinking_loop(cfg, sess)
                elif pid == "turn_hygiene":
                    act, val, td = _apply_turn_hygiene(cfg, sess)
                else:
                    raise RuntimeError(f"unknown builtin plugin: {pid}")
                if act == "keep":
                    turns_dropped += td
                    next_active.append(val)
                else:
                    _rec_drop(sess, pid, val)
            active = next_active
        elif kind == "exec":
            kept, exec_drops = _run_exec_plugin(plugin, active)
            for sess, reason in exec_drops:
                _rec_drop(sess, pid, reason)
            active = kept
        else:
            raise RuntimeError(f"unsupported plugin kind: {kind}")

    target = spec["target"]
    if target["exporter"] != "flare_qwen4_sft":
        raise RuntimeError(f"unsupported exporter: {target['exporter']}")

    dry_run = bool(spec.get("dry_run", False))
    val_percent = int(target.get("val_percent", 10))
    target_engine = str(target.get("engine", "flare"))
    target_family = str(target.get("model_family", "qwen4"))
    sessions_kept = len(active)
    sessions_dropped = len(drops)

    if dry_run:
        train_records = 0
        val_records = 0
        artifacts = {
            "train_jsonl": "",
            "val_jsonl": "",
            "train_sha256": "",
            "val_sha256": "",
            "dropped_report_jsonl": "",
        }
        manifest_path: str | None = None
    else:
        out_dir = Path(spec["out_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        train_path = out_dir / "train.jsonl"
        val_path = out_dir / "val.jsonl"
        dropped_path = out_dir / "dropped.jsonl"
        train_tmp = out_dir / ".train.jsonl.tmp"
        val_tmp = out_dir / ".val.jsonl.tmp"
        dropped_tmp = out_dir / ".dropped.jsonl.tmp"

        train_hash = hashlib.sha256()
        val_hash = hashlib.sha256()
        train_records = 0
        val_records = 0

        with (
            train_tmp.open("wb") as ft,
            val_tmp.open("wb") as fv,
        ):
            for sess in sorted(active, key=lambda s: s["session_id"]):
                has_thinking = any(
                    m["role"] == "assistant" and bool(m.get("reasoning_content"))
                    for m in sess["messages"]
                )
                split = _deterministic_split(sess["session_id"], val_percent)
                msgs_out: list[dict[str, Any]] = []
                for m in sess["messages"]:
                    mo: dict[str, Any] = {"role": m["role"], "content": m["content"]}
                    if m.get("reasoning_content"):
                        mo["reasoning_content"] = m["reasoning_content"]
                    if m.get("tool_calls"):
                        mo["tool_calls"] = [
                            {
                                "id": tc["id"],
                                "type": tc.get("type", "function"),
                                "function": {
                                    "name": tc["function"]["name"],
                                    "arguments": _normalize_arguments_object(
                                        tc["function"].get("arguments")
                                    ),
                                },
                            }
                            for tc in m["tool_calls"]
                        ]
                    if m.get("tool_call_id"):
                        mo["tool_call_id"] = m["tool_call_id"]
                    msgs_out.append(mo)

                rec: dict[str, Any] = {
                    "id": sess["session_id"],
                    "harness": sess["harness"],
                    "source_model": sess["source_model"],
                    "split": split,
                    "reasoning_effort": "high" if has_thinking else "off",
                    "preserve_thinking": True,
                    "loss_mask_policy": "assistant_only",
                }
                if sess.get("tools"):
                    rec["tools"] = _sort_json_value(sess["tools"])
                rec["messages"] = msgs_out
                rec["flare_target"] = {
                    "engine": target_engine,
                    "model_family": target_family,
                    "chat_template_contract": "qwen4-flare-v1",
                }
                encoded_bytes = (
                    json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n"
                ).encode("utf-8")
                if split == "val":
                    val_hash.update(encoded_bytes)
                    fv.write(encoded_bytes)
                    val_records += 1
                else:
                    train_hash.update(encoded_bytes)
                    ft.write(encoded_bytes)
                    train_records += 1

        train_tmp.replace(train_path)
        val_tmp.replace(val_path)

        with dropped_tmp.open("w", encoding="utf-8") as fd:
            for d in drops:
                fd.write(json.dumps(d, separators=(",", ":"), ensure_ascii=False) + "\n")
        dropped_tmp.replace(dropped_path)

        artifacts = {
            "train_jsonl": str(train_path),
            "val_jsonl": str(val_path),
            "train_sha256": train_hash.hexdigest(),
            "val_sha256": val_hash.hexdigest(),
            "dropped_report_jsonl": str(dropped_path),
        }
        manifest_path = str(out_dir / "manifest.json")

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "created_at_utc": spec.get("created_at_utc", ""),
        "engine": "python",
        "engine_version": PYTHON_ENGINE_VERSION,
        "sources": source_kinds,
        "target": {
            "engine": target_engine,
            "model_family": target_family,
            "exporter": target["exporter"],
            "val_percent": val_percent,
            "chat_template_contract": "qwen4-flare-v1",
            "loss_mask_policy": "assistant_only",
        },
        "config_sha256": spec.get("config_sha256", ""),
        "plugins_applied": applied_plugins,
        "counts": {
            "sources_scanned": sources_scanned,
            "sessions_ingested": sessions_ingested,
            "sessions_kept": sessions_kept,
            "sessions_dropped": sessions_dropped,
            "train_records": train_records,
            "val_records": val_records,
            "turns_dropped": turns_dropped,
            "parse_errors": parse_errors,
            "dropped_by_plugin": {
                k: dict(sorted(v.items())) for k, v in sorted(dropped_by_plugin.items())
            },
        },
        "artifacts": artifacts,
        "elapsed_ms": elapsed_ms,
    }

    if not dry_run and manifest_path is not None:
        mpath = Path(manifest_path)
        tmp = mpath.with_name(".manifest.json.tmp")
        tmp.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        tmp.replace(mpath)

    return {
        "ok": True,
        "dry_run": dry_run,
        "manifest_path": manifest_path,
        "manifest": manifest,
    }

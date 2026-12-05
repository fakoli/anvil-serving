"""Stdlib-only Python reference batch engine matching ``anvil-dataset-engine``."""

from __future__ import annotations

import copy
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

_DEFAULT_ALLOW_EXACT = ("llm.primary", "llm.secondary", "llm.thinking", "anvil.first_party")
_LOCAL_MODEL_ALIASES = frozenset({"llm.primary", "llm.secondary", "llm.thinking"})
_ANVIL_DOCS_SYSTEM = (
    "You are an expert assistant for Anvil Serving and Anvil State workflows."
)
_ANVIL_STATE_SYSTEM = (
    "You are an expert assistant for Anvil State project coordination, "
    "planning, verification, and adversarial review."
)
_DEFAULT_ANVIL_STATE_EXCLUDE_PREFIXES = (
    "fixture-",
    "anvil-smoke",
    "actual-native-",
    "json-audit-",
    "ledger-summary-",
)
_DEFAULT_ANVIL_STATE_KINDS = ("prd_to_tasks", "task_to_evidence", "review_verdict")
_ANVIL_DOCS_SKIP_DIRS = frozenset({".git", "node_modules", "target", ".venv", "__pycache__"})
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
    txt, _ = _extract_text_and_multimodal(content, frozenset({"", "text"}))
    return txt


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
            txt, mm = _extract_text_and_multimodal(msg.get("content"), frozenset({"", "text"}))
            m_obj: dict[str, Any] = {
                "role": role,
                "content": txt,
                "reasoning_content": None,
                "tool_calls": [],
                "tool_call_id": None,
                "tool_name": None,
                "finish_reason": None,
            }
            if mm:
                m_obj["multimodal_parts"] = mm
            messages.append(m_obj)
        elif role == "assistant":
            text_parts: list[str] = []
            think_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            mm_parts: list[dict[str, Any]] = []
            content = msg.get("content")
            if isinstance(content, str):
                if content:
                    text_parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    mm_desc = _extract_multimodal_descriptor(block)
                    if mm_desc is not None:
                        mm_parts.append(mm_desc)
                        continue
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
            a_obj: dict[str, Any] = {
                "role": "assistant",
                "content": "\n".join(text_parts),
                "reasoning_content": "\n".join(think_parts) if think_parts else None,
                "tool_calls": tool_calls,
                "tool_call_id": None,
                "tool_name": None,
                "finish_reason": sr if isinstance(sr, str) and sr else None,
            }
            if mm_parts:
                a_obj["multimodal_parts"] = mm_parts
            messages.append(a_obj)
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


def _collect_files_by_extension(
    raw_path: str,
    label: str,
    ext: str,
    skip_dirs: frozenset[str] = frozenset(),
) -> list[tuple[str, Path]]:
    root = Path(raw_path)
    if not root.exists():
        raise RuntimeError(f"{label} path does not exist: {raw_path}")
    if root.is_file():
        return [(root.name or "input", root)]
    found: list[tuple[str, Path]] = []
    visited: set[Path] = set()
    suffix = f".{ext}"

    def _walk(cur: Path) -> None:
        try:
            canon = cur.resolve()
        except OSError:
            canon = cur
        if canon in visited:
            return
        visited.add(canon)
        for entry in sorted(cur.iterdir(), key=lambda p: p.name):
            if entry.is_dir():
                if entry.name in skip_dirs:
                    continue
                _walk(entry)
            elif entry.is_file() and entry.name.endswith(suffix) and entry.name != suffix:
                found.append((entry.relative_to(root).as_posix(), entry))

    _walk(root)
    found.sort(key=lambda item: item[0])
    return found


def _non_empty_val_str_trimmed(val: Any) -> str | None:
    if isinstance(val, str):
        s = val.strip()
        return s if s else None
    if isinstance(val, int) and not isinstance(val, bool):
        return str(val)
    if isinstance(val, float):
        return str(val)
    return None


def _make_tool_call_dict(cid: str, name: str, raw_args: Any) -> dict[str, Any]:
    return {
        "id": cid,
        "type": "function",
        "function": {
            "name": name,
            "arguments": _normalize_arguments_object(raw_args),
        },
    }


def _extract_multimodal_descriptor(block: Any) -> dict[str, str] | None:
    if not isinstance(block, dict):
        return None
    btype = str(block.get("type") or "").strip().lower()
    kind_map = {
        "image": "image",
        "image_url": "image",
        "input_image": "image",
        "audio": "audio",
        "input_audio": "audio",
        "document": "document",
        "file": "document",
        "video": "video",
    }
    kind = kind_map.get(btype)
    if not kind:
        return None
    src = block.get("source") if isinstance(block.get("source"), dict) else {}
    media_type: str | None = None
    for cand in (block.get("media_type"), block.get("mime_type"), src.get("media_type")):
        if isinstance(cand, str) and cand.strip():
            media_type = cand.strip()
            break
    if media_type is None and btype == "input_audio":
        ia = block.get("input_audio")
        if isinstance(ia, dict) and isinstance(ia.get("format"), str) and ia["format"].strip():
            media_type = f"audio/{ia['format'].strip()}"
    if isinstance(src.get("type"), str) and src["type"].strip():
        source_type = src["type"].strip()
    elif btype == "image_url" or "image_url" in block:
        source_type = "url"
    else:
        source_type = btype
    out: dict[str, str] = {"kind": kind}
    if media_type is not None:
        out["media_type"] = media_type
    out["source_type"] = source_type
    return out


def _extract_text_and_multimodal(
    content: Any, allowed_types: frozenset[str]
) -> tuple[str, list[dict[str, str]]]:
    if isinstance(content, str):
        return content, []
    if isinstance(content, list):
        texts: list[str] = []
        mm: list[dict[str, str]] = []
        for item in content:
            if isinstance(item, str):
                if item:
                    texts.append(item)
                continue
            desc = _extract_multimodal_descriptor(item)
            if desc is not None:
                mm.append(desc)
                continue
            if isinstance(item, dict):
                t = item.get("type") or ""
                if t in allowed_types:
                    txt = item.get("text")
                    if isinstance(txt, str) and txt:
                        texts.append(txt)
        return "\n".join(texts), mm
    return "", []


def _extract_part_texts(
    val: Any, allowed_types: frozenset[str], *, serialize_other: bool = False
) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts: list[str] = []
        for item in val:
            if isinstance(item, str):
                if item:
                    parts.append(item)
            elif isinstance(item, dict):
                t = item.get("type") or ""
                if t in allowed_types:
                    txt = item.get("text")
                    if isinstance(txt, str) and txt:
                        parts.append(txt)
        return "\n".join(parts)
    if serialize_other and val is not None:
        return json.dumps(_sort_json_value(val), separators=(",", ":"), ensure_ascii=False)
    return ""


def _extract_claude_text_value(val: Any) -> str:
    return _extract_part_texts(val, frozenset({"", "text"}), serialize_other=True)


def _parse_claude_file(
    rel: str,
    path: Path,
    *,
    strip_cloud_thinking: bool,
    include_sidechains: bool,
) -> dict[str, Any] | None:
    raw = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    parent_by_uuid: dict[str, str | None] = {}
    kept_entries: list[dict[str, Any]] = []
    uuid_to_kept_idx: dict[str, int] = {}
    session_id: str | None = None
    session_ts = ""

    for line in raw.split("\n"):
        trimmed = line.strip()
        if not trimmed:
            continue
        val = json.loads(trimmed)
        if not isinstance(val, dict):
            raise ValueError(f"expected JSON object in {path}")

        if session_id is None:
            sid = val.get("sessionId")
            if isinstance(sid, str) and sid:
                session_id = sid
        if not session_ts:
            ts = val.get("timestamp")
            if isinstance(ts, str) and ts:
                session_ts = ts

        u = val.get("uuid")
        if isinstance(u, str) and u:
            pu = val.get("parentUuid")
            parent_by_uuid[u] = pu if isinstance(pu, str) and pu else None

        etype = val.get("type") or ""
        if etype not in {"user", "assistant"}:
            continue
        if val.get("isApiErrorMessage") is True:
            continue
        if not include_sidechains and val.get("isSidechain") is True:
            continue
        if not isinstance(val.get("message"), dict):
            continue

        idx = len(kept_entries)
        if isinstance(u, str) and u:
            uuid_to_kept_idx[u] = idx
        kept_entries.append(val)

    if not kept_entries:
        return None

    last_idx = len(kept_entries) - 1
    leaf_uuid = kept_entries[last_idx].get("uuid")
    if isinstance(leaf_uuid, str) and leaf_uuid:
        rev: list[int] = []
        seen_kept: set[int] = set()
        cur_kept: int | None = last_idx
        while cur_kept is not None and cur_kept not in seen_kept:
            seen_kept.add(cur_kept)
            rev.append(cur_kept)
            pu = kept_entries[cur_kept].get("parentUuid")
            next_uuid: str | None = pu if isinstance(pu, str) and pu else None
            walked: set[str] = set()
            found_kept: int | None = None
            while next_uuid is not None and next_uuid not in walked:
                walked.add(next_uuid)
                if next_uuid in uuid_to_kept_idx:
                    found_kept = uuid_to_kept_idx[next_uuid]
                    break
                next_uuid = parent_by_uuid.get(next_uuid)
            cur_kept = found_kept
        rev.reverse()
        branch_indices = rev
    else:
        branch_indices = list(range(len(kept_entries)))

    current_model = ""
    seen_models: set[str] = set()
    messages: list[dict[str, Any]] = []

    for idx in branch_indices:
        entry = kept_entries[idx]
        etype = entry.get("type") or ""
        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        raw_m = msg.get("model")
        if isinstance(raw_m, str):
            m_clean = raw_m.strip()
            if m_clean and m_clean != "<synthetic>":
                current_model = m_clean
                seen_models.add(m_clean)

        role = msg.get("role")
        if not isinstance(role, str) or not role:
            role = etype

        if role == "user":
            content = msg.get("content")
            if isinstance(content, str):
                if content:
                    messages.append(
                        {
                            "role": "user",
                            "content": content,
                            "reasoning_content": None,
                            "tool_calls": [],
                            "tool_call_id": None,
                            "tool_name": None,
                            "finish_reason": None,
                        }
                    )
            elif isinstance(content, list):
                text_parts: list[str] = []
                mm_parts: list[dict[str, str]] = []
                for item in content:
                    if isinstance(item, str):
                        if item:
                            text_parts.append(item)
                        continue
                    mm_desc = _extract_multimodal_descriptor(item)
                    if mm_desc is not None:
                        mm_parts.append(mm_desc)
                        continue
                    if not isinstance(item, dict):
                        continue
                    btype = item.get("type") or ""
                    if btype == "tool_result":
                        tuid = item.get("tool_use_id")
                        messages.append(
                            {
                                "role": "tool",
                                "content": _extract_claude_text_value(item.get("content")),
                                "reasoning_content": None,
                                "tool_calls": [],
                                "tool_call_id": tuid if isinstance(tuid, str) and tuid else None,
                                "tool_name": None,
                                "finish_reason": None,
                            }
                        )
                    elif btype in {"", "text"}:
                        txt = item.get("text")
                        if isinstance(txt, str) and txt:
                            text_parts.append(txt)
                if text_parts or mm_parts:
                    u_obj: dict[str, Any] = {
                        "role": "user",
                        "content": "\n".join(text_parts),
                        "reasoning_content": None,
                        "tool_calls": [],
                        "tool_call_id": None,
                        "tool_name": None,
                        "finish_reason": None,
                    }
                    if mm_parts:
                        u_obj["multimodal_parts"] = mm_parts
                    messages.append(u_obj)
        elif role == "assistant":
            turn_model = current_model
            if isinstance(raw_m, str):
                mc = raw_m.strip()
                if mc and mc != "<synthetic>":
                    turn_model = mc
            allow_thinking = (not strip_cloud_thinking) or (
                turn_model.strip().lower() in _LOCAL_MODEL_ALIASES
            )

            text_parts = []
            think_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            mm_parts = []
            content = msg.get("content")
            if isinstance(content, str):
                if content:
                    text_parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    mm_desc = _extract_multimodal_descriptor(block)
                    if mm_desc is not None:
                        mm_parts.append(mm_desc)
                        continue
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type") or ""
                    if btype == "text":
                        txt = block.get("text")
                        if isinstance(txt, str) and txt:
                            text_parts.append(txt)
                    elif btype == "thinking":
                        if allow_thinking:
                            th = block.get("thinking")
                            if isinstance(th, str) and th:
                                think_parts.append(th)
                    elif btype == "tool_use":
                        name = block.get("name") or ""
                        if isinstance(name, str) and name:
                            tool_calls.append(
                                {
                                    "id": _value_as_id_str(block.get("id")),
                                    "type": "function",
                                    "function": {
                                        "name": name,
                                        "arguments": _normalize_arguments_object(
                                            block.get("input")
                                        ),
                                    },
                                }
                            )
            if not text_parts and not think_parts and not tool_calls and not mm_parts:
                continue
            sr = msg.get("stop_reason")
            a_msg: dict[str, Any] = {
                "role": "assistant",
                "content": "\n".join(text_parts),
                "reasoning_content": "\n".join(think_parts) if think_parts else None,
                "tool_calls": tool_calls,
                "tool_call_id": None,
                "tool_name": None,
                "finish_reason": sr if isinstance(sr, str) and sr else None,
            }
            if mm_parts:
                a_msg["multimodal_parts"] = mm_parts
            messages.append(a_msg)

    if not messages:
        return None
    sid = session_id or Path(rel).stem or "unknown"
    return {
        "schema_version": IR_SCHEMA_VERSION,
        "session_id": f"claude:{sid}",
        "harness": "claude",
        "source_model": current_model,
        "source_provider": "claude",
        "timestamp": session_ts,
        "tools": [],
        "messages": messages,
        "metadata": {
            "source_file": rel,
            "source_models": sorted(seen_models),
            "filter_tags": [],
        },
    }


def _load_claude_sessions(
    raw_path: str, limit: int | None, config: dict[str, Any]
) -> tuple[list[dict[str, Any]], int, int]:
    strip_cloud_thinking = bool(config.get("strip_cloud_thinking", True))
    include_sidechains = bool(config.get("include_sidechains", False))
    files = _collect_files_by_extension(raw_path, "claude", "jsonl")
    if limit is not None:
        files = files[:limit]
    sessions: list[dict[str, Any]] = []
    parse_errors = 0
    for rel, path in files:
        try:
            sess = _parse_claude_file(
                rel,
                path,
                strip_cloud_thinking=strip_cloud_thinking,
                include_sidechains=include_sidechains,
            )
            if sess is not None:
                sessions.append(sess)
        except Exception:
            parse_errors += 1
    return sessions, len(files), parse_errors


def _extract_codex_message_text(content: Any) -> str:
    return _extract_part_texts(content, frozenset({"", "text", "input_text", "output_text"}))


def _parse_codex_file(rel: str, path: Path) -> dict[str, Any] | None:
    raw = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    session_id: str | None = None
    source_provider = "codex"
    timestamp = ""
    base_instructions = ""
    current_model = ""
    seen_models: set[str] = set()
    messages: list[dict[str, Any]] = []

    for line in raw.split("\n"):
        trimmed = line.strip()
        if not trimmed:
            continue
        val = json.loads(trimmed)
        if not isinstance(val, dict):
            raise ValueError(f"expected JSON object in {path}")
        etype = val.get("type") or ""
        pl = val.get("payload")
        if etype == "session_meta" and isinstance(pl, dict):
            if session_id is None:
                sid = (
                    _non_empty_val_str_trimmed(pl.get("session_id"))
                    if isinstance(pl.get("session_id"), str)
                    else None
                ) or (
                    _non_empty_val_str_trimmed(pl.get("id"))
                    if isinstance(pl.get("id"), str)
                    else None
                )
                if sid:
                    session_id = sid
            prov = pl.get("model_provider")
            if isinstance(prov, str) and prov.strip():
                source_provider = prov.strip()
            if not timestamp:
                for cand in (pl.get("timestamp"), val.get("timestamp")):
                    if isinstance(cand, str) and cand.strip():
                        timestamp = cand.strip()
                        break
            if not base_instructions:
                bi = pl.get("base_instructions")
                if isinstance(bi, str) and bi.strip():
                    base_instructions = bi
                elif isinstance(bi, dict):
                    bt = bi.get("text")
                    if isinstance(bt, str) and bt.strip():
                        base_instructions = bt
        elif etype == "turn_context" and isinstance(pl, dict):
            m = pl.get("model")
            if isinstance(m, str) and m.strip():
                current_model = m.strip()
                seen_models.add(current_model)
        elif etype == "response_item" and isinstance(pl, dict):
            ptype = pl.get("type") or ""
            if ptype == "reasoning":
                continue
            if ptype == "message":
                raw_role = pl.get("role") or ""
                if raw_role in {"developer", "system"}:
                    role = "system"
                elif raw_role in {"user", "assistant"}:
                    role = raw_role
                else:
                    continue
                text, mm_parts = _extract_text_and_multimodal(
                    pl.get("content"), frozenset({"", "text", "input_text", "output_text"})
                )
                if text or mm_parts:
                    cx_msg: dict[str, Any] = {
                        "role": role,
                        "content": text,
                        "reasoning_content": None,
                        "tool_calls": [],
                        "tool_call_id": None,
                        "tool_name": None,
                        "finish_reason": None,
                    }
                    if mm_parts:
                        cx_msg["multimodal_parts"] = mm_parts
                    messages.append(cx_msg)
            elif ptype in {"function_call", "custom_tool_call"}:
                name = pl.get("name") or ""
                if not isinstance(name, str) or not name:
                    continue
                cid = _value_as_id_str(pl.get("call_id")) or _value_as_id_str(pl.get("id"))
                raw_args = pl.get("arguments") if ptype == "function_call" else pl.get("input")
                tc = {
                    "id": cid,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": _normalize_arguments_object(raw_args),
                    },
                }
                if messages and messages[-1]["role"] == "assistant":
                    messages[-1]["tool_calls"].append(tc)
                else:
                    messages.append(
                        {
                            "role": "assistant",
                            "content": "",
                            "reasoning_content": None,
                            "tool_calls": [tc],
                            "tool_call_id": None,
                            "tool_name": None,
                            "finish_reason": None,
                        }
                    )
            elif ptype in {"function_call_output", "custom_tool_call_output"}:
                cid = _value_as_id_str(pl.get("call_id"))
                raw_out = pl.get("output")
                if isinstance(raw_out, str):
                    out_s = raw_out
                elif raw_out is None:
                    out_s = ""
                else:
                    out_s = json.dumps(
                        _sort_json_value(raw_out), separators=(",", ":"), ensure_ascii=False
                    )
                messages.append(
                    {
                        "role": "tool",
                        "content": out_s,
                        "reasoning_content": None,
                        "tool_calls": [],
                        "tool_call_id": cid if cid else None,
                        "tool_name": None,
                        "finish_reason": None,
                    }
                )

    if not messages:
        return None
    if base_instructions.strip() and messages[0]["role"] != "system":
        messages.insert(
            0,
            {
                "role": "system",
                "content": base_instructions,
                "reasoning_content": None,
                "tool_calls": [],
                "tool_call_id": None,
                "tool_name": None,
                "finish_reason": None,
            },
        )
    sid = session_id or Path(rel).stem or "unknown"
    return {
        "schema_version": IR_SCHEMA_VERSION,
        "session_id": f"codex:{sid}",
        "harness": "codex",
        "source_model": current_model,
        "source_provider": source_provider,
        "timestamp": timestamp,
        "tools": [],
        "messages": messages,
        "metadata": {
            "source_file": rel,
            "source_models": sorted(seen_models),
            "filter_tags": [],
        },
    }


def _load_codex_sessions(
    raw_path: str, limit: int | None, _config: dict[str, Any]
) -> tuple[list[dict[str, Any]], int, int]:
    files = _collect_files_by_extension(raw_path, "codex", "jsonl")
    if limit is not None:
        files = files[:limit]
    sessions: list[dict[str, Any]] = []
    parse_errors = 0
    for rel, path in files:
        try:
            sess = _parse_codex_file(rel, path)
            if sess is not None:
                sessions.append(sess)
        except Exception:
            parse_errors += 1
    return sessions, len(files), parse_errors


def _parse_jsonl_openai_messages(items: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_role = str(item.get("role") or "").strip().lower()
        if raw_role == "developer":
            role = "system"
        elif raw_role in {"system", "user", "assistant", "tool"}:
            role = raw_role
        else:
            continue
        content, mm_parts = _extract_text_and_multimodal(
            item.get("content"), frozenset({"", "text", "input_text", "output_text"})
        )
        rc = item.get("reasoning_content")
        tcid = item.get("tool_call_id")
        tname = item.get("tool_name")
        fr = item.get("finish_reason")
        tcs: list[dict[str, Any]] = []
        if role == "assistant" and isinstance(item.get("tool_calls"), list):
            for tc in item["tool_calls"]:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                raw_fn_name = fn.get("name")
                raw_top_name = tc.get("name")
                name = (
                    (raw_fn_name.strip() if isinstance(raw_fn_name, str) and raw_fn_name.strip() else None)
                    or (raw_top_name.strip() if isinstance(raw_top_name, str) and raw_top_name.strip() else None)
                )
                if not name:
                    continue
                raw_args = fn.get("arguments") if "arguments" in fn else tc.get("arguments")
                tcs.append(_make_tool_call_dict(_value_as_id_str(tc.get("id")), name, raw_args))
        msg_obj: dict[str, Any] = {
            "role": role,
            "content": content,
            "reasoning_content": rc if isinstance(rc, str) and rc else None,
            "tool_calls": tcs,
            "tool_call_id": tcid if isinstance(tcid, str) and tcid else None,
            "tool_name": tname if isinstance(tname, str) and tname else None,
            "finish_reason": fr if isinstance(fr, str) and fr else None,
        }
        if mm_parts:
            msg_obj["multimodal_parts"] = mm_parts
        out.append(msg_obj)
    return out


def _parse_jsonl_sharegpt(items: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_from = str(item.get("from") or item.get("role") or "").strip().lower()
        if raw_from in {"human", "user"}:
            role = "user"
        elif raw_from in {"gpt", "assistant", "model"}:
            role = "assistant"
        elif raw_from == "system":
            role = "system"
        elif raw_from in {"tool", "observation"}:
            role = "tool"
        else:
            continue
        raw_val = item.get("value") if "value" in item else item.get("content")
        content = raw_val if isinstance(raw_val, str) else ""
        out.append(
            {
                "role": role,
                "content": content,
                "reasoning_content": None,
                "tool_calls": [],
                "tool_call_id": None,
                "tool_name": None,
                "finish_reason": None,
            }
        )
    return out


def _extract_choice_text(val: Any) -> str | None:
    if isinstance(val, str) and val.strip():
        return val
    if isinstance(val, dict):
        c = val.get("content")
        if isinstance(c, str) and c.strip():
            return c
    return None


def _load_jsonl_sessions(
    raw_path: str, limit: int | None, config: dict[str, Any]
) -> tuple[list[dict[str, Any]], int, int]:
    default_model = str(config.get("default_model") or "").strip() or "anvil.first_party"
    files = _collect_files_by_extension(raw_path, "jsonl", "jsonl")
    sessions: list[dict[str, Any]] = []
    parse_errors = 0
    for rel, path in files:
        try:
            raw = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        except OSError:
            parse_errors += 1
            continue
        for line_idx, line in enumerate(raw.split("\n")):
            trimmed = line.strip()
            if not trimmed:
                continue
            try:
                val = json.loads(trimmed)
            except json.JSONDecodeError:
                parse_errors += 1
                continue
            if not isinstance(val, dict):
                parse_errors += 1
                continue
            rejected_response = _extract_choice_text(
                val.get("rejected_response")
            ) or _extract_choice_text(val.get("rejected"))
            if isinstance(val.get("messages"), list):
                messages = _parse_jsonl_openai_messages(val["messages"])
            elif isinstance(val.get("conversations"), list):
                messages = _parse_jsonl_sharegpt(val["conversations"])
            else:
                chosen_text = _extract_choice_text(val.get("chosen"))
                if not chosen_text:
                    continue
                raw_prompt = val.get("prompt")
                if isinstance(raw_prompt, list):
                    dpo_msgs = _parse_jsonl_openai_messages(raw_prompt)
                elif isinstance(raw_prompt, str) and raw_prompt.strip():
                    dpo_msgs = [
                        {
                            "role": "user",
                            "content": raw_prompt,
                            "reasoning_content": None,
                            "tool_calls": [],
                            "tool_call_id": None,
                            "tool_name": None,
                            "finish_reason": None,
                        }
                    ]
                else:
                    dpo_msgs = []
                if not dpo_msgs:
                    continue
                dpo_msgs.append(
                    {
                        "role": "assistant",
                        "content": chosen_text,
                        "reasoning_content": None,
                        "tool_calls": [],
                        "tool_call_id": None,
                        "tool_name": None,
                        "finish_reason": "stop",
                    }
                )
                messages = dpo_msgs
            if not messages:
                continue
            raw_id = (
                _non_empty_val_str_trimmed(val.get("session_id"))
                or _non_empty_val_str_trimmed(val.get("id"))
                or f"{rel}#{line_idx + 1}"
            )
            sid = raw_id if raw_id.startswith("jsonl:") else f"jsonl:{raw_id}"
            harness = _non_empty_val_str_trimmed(val.get("harness")) or "jsonl"
            smodel = (
                _non_empty_val_str_trimmed(val.get("source_model"))
                or _non_empty_val_str_trimmed(val.get("model"))
                or default_model
            )
            sprov = _non_empty_val_str_trimmed(val.get("source_provider")) or "jsonl"
            ts = val.get("timestamp") if isinstance(val.get("timestamp"), str) else ""
            meta: dict[str, Any] = {
                "source_file": rel,
                "source_models": [smodel],
                "filter_tags": [],
            }
            if rejected_response is not None:
                meta["rejected_response"] = rejected_response
            sessions.append(
                {
                    "schema_version": IR_SCHEMA_VERSION,
                    "session_id": sid,
                    "harness": harness,
                    "source_model": smodel,
                    "source_provider": sprov,
                    "timestamp": ts,
                    "tools": [],
                    "messages": messages,
                    "metadata": meta,
                }
            )
            if limit is not None and len(sessions) >= limit:
                return sessions, len(files), parse_errors
    return sessions, len(files), parse_errors


def _load_anvil_docs_sessions(
    raw_path: str, limit: int | None, config: dict[str, Any]
) -> tuple[list[dict[str, Any]], int, int]:
    min_chars = int(config.get("min_section_chars", 80))
    files = _collect_files_by_extension(
        raw_path, "anvil_docs", "md", skip_dirs=_ANVIL_DOCS_SKIP_DIRS
    )
    sessions: list[dict[str, Any]] = []
    parse_errors = 0

    for rel, path in files:
        try:
            raw = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        except OSError:
            parse_errors += 1
            continue
        lines = raw.split("\n")
        start_idx = 0
        if lines and lines[0].strip() == "---":
            for i in range(1, len(lines)):
                if lines[i].strip() == "---":
                    start_idx = i + 1
                    break

        doc_title: str | None = None
        in_fence = False
        sections: list[tuple[str, list[str]]] = []
        current_heading: str | None = None
        current_lines: list[str] = []
        intro_lines: list[str] = []

        for line in lines[start_idx:]:
            trimmed = line.strip()
            if trimmed.startswith("```") or trimmed.startswith("~~~"):
                in_fence = not in_fence
            if not in_fence:
                if trimmed.startswith("# "):
                    rest = trimmed[2:].strip()
                    if doc_title is None and rest:
                        doc_title = rest
                    continue
                if trimmed.startswith("### ") or trimmed.startswith("## "):
                    heading = trimmed[4:].strip() if trimmed.startswith("### ") else trimmed[3:].strip()
                    if heading:
                        if current_heading is not None:
                            sections.append((current_heading, current_lines))
                            current_lines = []
                        current_heading = heading
                        continue
            if current_heading is not None:
                current_lines.append(line)
            else:
                intro_lines.append(line)
        if current_heading is not None:
            sections.append((current_heading, current_lines))

        title = doc_title or path.stem or "documentation"
        if not sections:
            sections = [(title, intro_lines)]

        split_group = f"anvil_docs:{rel}"
        sec_idx = 0
        for heading, body_lines in sections:
            body = "\n".join(body_lines).strip()
            if len(body) < min_chars:
                continue
            sessions.append(
                {
                    "schema_version": IR_SCHEMA_VERSION,
                    "session_id": f"anvil_docs:{rel}#{sec_idx}",
                    "harness": "anvil_docs",
                    "source_model": "anvil.first_party",
                    "source_provider": "anvil_docs",
                    "timestamp": "",
                    "tools": [],
                    "messages": [
                        {
                            "role": "system",
                            "content": _ANVIL_DOCS_SYSTEM,
                            "reasoning_content": None,
                            "tool_calls": [],
                            "tool_call_id": None,
                            "tool_name": None,
                            "finish_reason": None,
                        },
                        {
                            "role": "user",
                            "content": f"Explain {heading} in Anvil documentation ({title}, `{rel}`).",
                            "reasoning_content": None,
                            "tool_calls": [],
                            "tool_call_id": None,
                            "tool_name": None,
                            "finish_reason": None,
                        },
                        {
                            "role": "assistant",
                            "content": body,
                            "reasoning_content": None,
                            "tool_calls": [],
                            "tool_call_id": None,
                            "tool_name": None,
                            "finish_reason": "stop",
                        },
                    ],
                    "metadata": {
                        "source_file": rel,
                        "split_group": split_group,
                        "source_models": ["anvil.first_party"],
                        "filter_tags": [],
                    },
                }
            )
            sec_idx += 1

    sessions.sort(key=lambda s: s["session_id"])
    if limit is not None:
        sessions = sessions[:limit]
    return sessions, len(files), parse_errors


def _truncate_chars(text: str, max_chars: int) -> str:
    if len(text) > max_chars:
        return f"{text[:max_chars]}\n...[truncated]"
    return text


def _format_list_or_text(raw: str) -> str:
    trimmed = raw.strip()
    if not trimmed or trimmed in {"[]", "{}"}:
        return ""
    try:
        val = json.loads(trimmed)
    except json.JSONDecodeError:
        return trimmed
    if isinstance(val, list):
        lines: list[str] = []
        for item in val:
            if isinstance(item, str):
                st = item.strip()
                if st:
                    lines.append(f"- {st}")
            elif item is not None:
                lines.append(
                    "- "
                    + json.dumps(
                        _sort_json_value(item), separators=(",", ":"), ensure_ascii=False
                    )
                )
        return "\n".join(lines)
    if isinstance(val, dict) and isinstance(val.get("commands"), list):
        cmd_lines = [
            f"- `{c.strip()}`"
            for c in val["commands"]
            if isinstance(c, str) and c.strip()
        ]
        if cmd_lines:
            return "\n".join(cmd_lines)
    return trimmed


def _make_anvil_state_session(
    ws_name: str,
    prd_id: str,
    session_id: str,
    db_path: Path,
    user_prompt: str,
    assistant_reply: str,
) -> dict[str, Any]:
    return {
        "schema_version": IR_SCHEMA_VERSION,
        "session_id": session_id,
        "harness": "anvil_state",
        "source_model": "anvil.first_party",
        "source_provider": "anvil_state",
        "timestamp": "",
        "tools": [],
        "messages": [
            {
                "role": "system",
                "content": _ANVIL_STATE_SYSTEM,
                "reasoning_content": None,
                "tool_calls": [],
                "tool_call_id": None,
                "tool_name": None,
                "finish_reason": None,
            },
            {
                "role": "user",
                "content": user_prompt,
                "reasoning_content": None,
                "tool_calls": [],
                "tool_call_id": None,
                "tool_name": None,
                "finish_reason": None,
            },
            {
                "role": "assistant",
                "content": assistant_reply,
                "reasoning_content": None,
                "tool_calls": [],
                "tool_call_id": None,
                "tool_name": None,
                "finish_reason": "stop",
            },
        ],
        "metadata": {
            "source_file": str(db_path),
            "split_group": f"anvil_state:{ws_name}:{prd_id}",
            "source_models": ["anvil.first_party"],
            "filter_tags": [],
        },
    }


def _discover_anvil_state_dbs(
    root: Path,
    exclude_prefixes: list[str],
    include_workspaces: set[str],
) -> list[tuple[str, Path]]:
    if not root.exists():
        raise RuntimeError(f"anvil_state path does not exist: {root}")
    if root.is_file():
        parent = root.parent
        ws_parent = parent.parent if parent.name == ".anvil" else parent
        return [(ws_parent.name or "default", root)]
    direct_db = root / "state.db"
    if direct_db.is_file():
        ws_dir = root.parent if root.name == ".anvil" else root
        return [(ws_dir.name or "default", direct_db)]
    found: list[tuple[str, Path]] = []
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        ws_name = entry.name
        if include_workspaces and ws_name not in include_workspaces:
            continue
        if any(ws_name.startswith(p) for p in exclude_prefixes):
            continue
        db = entry / ".anvil" / "state.db"
        if db.is_file():
            found.append((ws_name, db))
    found.sort(key=lambda item: item[0])
    return found


def _load_single_anvil_workspace(
    ws_name: str,
    db_path: Path,
    *,
    kinds: set[str],
    exclude_prds: set[str],
    max_excerpt_chars: int,
) -> list[dict[str, Any]]:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        tables = {
            _col_str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        sessions: list[dict[str, Any]] = []

        if "prd_to_tasks" in kinds and {"prds", "features", "tasks"} <= tables:
            for row in conn.execute(
                "SELECT id, COALESCE(title, ''), COALESCE(summary, ''), "
                "COALESCE(goals, ''), COALESCE(non_goals, '') FROM prds ORDER BY id ASC"
            ).fetchall():
                prd_id, title, summary, goals, non_goals = (_col_str(c) for c in row)
                if not prd_id or prd_id in exclude_prds:
                    continue
                req_lines: list[str] = []
                if "requirements" in tables:
                    for rid_raw, rtxt_raw in conn.execute(
                        "SELECT id, COALESCE(text, '') FROM requirements WHERE prd_id = ? ORDER BY id ASC",
                        (prd_id,),
                    ).fetchall():
                        rtxt = _col_str(rtxt_raw).strip()
                        if rtxt:
                            req_lines.append(f"- {_col_str(rid_raw)}: {rtxt}")
                if not summary.strip() and not req_lines:
                    continue

                feat_lines: list[str] = []
                for fid_raw, ft_raw, fd_raw in conn.execute(
                    "SELECT id, COALESCE(title, ''), COALESCE(description, '') "
                    "FROM features WHERE prd_id = ? ORDER BY id ASC",
                    (prd_id,),
                ).fetchall():
                    fid, ftitle, fdesc = _col_str(fid_raw), _col_str(ft_raw), _col_str(fd_raw).strip()
                    feat_lines.append(
                        f"- **{fid}**: {ftitle}" + (f" — {fdesc}" if fdesc else "")
                    )

                task_blocks: list[str] = []
                for trow in conn.execute(
                    "SELECT id, COALESCE(feature_id, ''), COALESCE(title, ''), COALESCE(priority, ''), "
                    "COALESCE(dependencies, ''), COALESCE(acceptance_criteria, ''), COALESCE(verification, '') "
                    "FROM tasks WHERE prd_id = ? ORDER BY id ASC",
                    (prd_id,),
                ).fetchall():
                    tid, fid, ttitle, prio, deps, ac, ver = (_col_str(c) for c in trow)
                    blk = [f"### {tid}: {ttitle}"]
                    if fid or prio:
                        blk.append(f"Feature: `{fid}` | Priority: `{prio}`")
                    deps_fmt = _format_list_or_text(deps)
                    if deps_fmt:
                        blk.append(f"Dependencies:\n{deps_fmt}")
                    ac_fmt = _format_list_or_text(ac)
                    if ac_fmt:
                        blk.append(f"Acceptance criteria:\n{ac_fmt}")
                    ver_fmt = _format_list_or_text(ver)
                    if ver_fmt:
                        blk.append(f"Verification:\n{ver_fmt}")
                    task_blocks.append("\n".join(blk))

                if not task_blocks:
                    continue

                heading_title = title.strip() or prd_id
                prompt_parts = [
                    f"Generate an Anvil State feature and task plan for PRD `{prd_id}` ({heading_title})."
                ]
                if summary.strip():
                    prompt_parts.append(f"## Summary\n{summary.strip()}")
                goals_fmt = _format_list_or_text(goals)
                if goals_fmt:
                    prompt_parts.append(f"## Goals\n{goals_fmt}")
                ng_fmt = _format_list_or_text(non_goals)
                if ng_fmt:
                    prompt_parts.append(f"## Non-Goals\n{ng_fmt}")
                if req_lines:
                    prompt_parts.append("## Requirements\n" + "\n".join(req_lines))

                reply_parts: list[str] = []
                if feat_lines:
                    reply_parts.append("## Features\n" + "\n".join(feat_lines))
                reply_parts.append("## Tasks\n" + "\n\n".join(task_blocks))

                sessions.append(
                    _make_anvil_state_session(
                        ws_name,
                        prd_id,
                        f"anvil_state:{ws_name}:{prd_id}:prd_to_tasks",
                        db_path,
                        "\n\n".join(prompt_parts),
                        "\n\n".join(reply_parts),
                    )
                )

        if "task_to_evidence" in kinds and {"tasks", "evidence"} <= tables:
            trows = conn.execute(
                "SELECT id, COALESCE(prd_id, ''), COALESCE(feature_id, ''), COALESCE(title, ''), "
                "COALESCE(description, ''), COALESCE(acceptance_criteria, ''), COALESCE(verification, '') "
                "FROM tasks WHERE status = 'done' ORDER BY id ASC"
            ).fetchall()
            for trow in trows:
                tid, prd_id, fid, title, desc, ac, ver = (_col_str(c) for c in trow)
                if prd_id in exclude_prds:
                    continue
                ev = conn.execute(
                    "SELECT COALESCE(commands_run, ''), COALESCE(files_changed, ''), "
                    "COALESCE(output_excerpt, ''), COALESCE(known_limitations, '') "
                    "FROM evidence WHERE task_id = ? "
                    "ORDER BY COALESCE(submitted_at, '') DESC, id DESC LIMIT 1",
                    (tid,),
                ).fetchone()
                if ev is None:
                    continue
                cmds, files, excerpt, limits = (_col_str(c) for c in ev)
                files_fmt = _format_list_or_text(files)
                cmds_fmt = _format_list_or_text(cmds)
                if not files_fmt and not cmds_fmt:
                    continue

                prompt_parts = [
                    f"Produce verified Anvil State completion evidence for task `{tid}` (feature `{fid}`): {title}."
                ]
                if desc.strip():
                    prompt_parts.append(f"## Description\n{desc.strip()}")
                ac_fmt = _format_list_or_text(ac)
                if ac_fmt:
                    prompt_parts.append(f"## Acceptance Criteria\n{ac_fmt}")
                ver_fmt = _format_list_or_text(ver)
                if ver_fmt:
                    prompt_parts.append(f"## Required Verification\n{ver_fmt}")

                reply_parts = []
                if files_fmt:
                    reply_parts.append(f"## Files Changed\n{files_fmt}")
                if cmds_fmt:
                    reply_parts.append(f"## Verification Commands\n{cmds_fmt}")
                if excerpt.strip():
                    reply_parts.append(
                        f"## Output Excerpt\n{_truncate_chars(excerpt.strip(), max_excerpt_chars)}"
                    )
                if limits.strip():
                    reply_parts.append(f"## Known Limitations\n{limits.strip()}")

                sessions.append(
                    _make_anvil_state_session(
                        ws_name,
                        prd_id or "_none",
                        f"anvil_state:{ws_name}:{tid}:task_to_evidence",
                        db_path,
                        "\n\n".join(prompt_parts),
                        "\n\n".join(reply_parts),
                    )
                )

        if "review_verdict" in kinds and {"reviews", "tasks"} <= tables:
            rrows = conn.execute(
                "SELECT r.id, r.target_id, COALESCE(r.decision, ''), "
                "COALESCE(r.rejection_category, ''), COALESCE(r.notes, ''), "
                "COALESCE(r.claim_id, ''), COALESCE(t.prd_id, ''), COALESCE(t.title, ''), "
                "COALESCE(t.acceptance_criteria, '') "
                "FROM reviews r JOIN tasks t ON t.id = r.target_id "
                "WHERE r.target_kind = 'task' AND length(trim(coalesce(r.notes, ''))) >= 20 "
                "ORDER BY r.id ASC"
            ).fetchall()
            has_ev = "evidence" in tables
            for rrow in rrows:
                rev_id, tid, decision, rej_cat, notes, claim_id, prd_id, title, ac = (
                    _col_str(c) for c in rrow
                )
                if prd_id in exclude_prds:
                    continue
                ev = None
                if has_ev and claim_id:
                    ev = conn.execute(
                        "SELECT COALESCE(commands_run, ''), COALESCE(files_changed, ''), COALESCE(output_excerpt, '') "
                        "FROM evidence WHERE task_id = ? AND claim_id = ? "
                        "ORDER BY COALESCE(submitted_at, '') DESC, id DESC LIMIT 1",
                        (tid, claim_id),
                    ).fetchone()
                if ev is None and has_ev:
                    ev = conn.execute(
                        "SELECT COALESCE(commands_run, ''), COALESCE(files_changed, ''), COALESCE(output_excerpt, '') "
                        "FROM evidence WHERE task_id = ? "
                        "ORDER BY COALESCE(submitted_at, '') DESC, id DESC LIMIT 1",
                        (tid,),
                    ).fetchone()

                prompt_parts = [
                    f"Perform an adversarial Anvil State task review for `{tid}`: {title}."
                ]
                ac_fmt = _format_list_or_text(ac)
                if ac_fmt:
                    prompt_parts.append(f"## Acceptance Criteria\n{ac_fmt}")
                if ev is not None:
                    cmds, files, excerpt = (_col_str(c) for c in ev)
                    files_fmt = _format_list_or_text(files)
                    if files_fmt:
                        prompt_parts.append(f"## Submitted Files\n{files_fmt}")
                    cmds_fmt = _format_list_or_text(cmds)
                    if cmds_fmt:
                        prompt_parts.append(f"## Submitted Commands\n{cmds_fmt}")
                    if excerpt.strip():
                        prompt_parts.append(
                            f"## Submitted Output Excerpt\n{_truncate_chars(excerpt.strip(), max_excerpt_chars)}"
                        )

                reply_lines = [f"Decision: {decision}"]
                if rej_cat.strip():
                    reply_lines.append(f"Category: {rej_cat.strip()}")
                reply_lines.append(f"Notes: {notes.strip()}")

                sessions.append(
                    _make_anvil_state_session(
                        ws_name,
                        prd_id or "_none",
                        f"anvil_state:{ws_name}:{tid}:review:{rev_id}",
                        db_path,
                        "\n\n".join(prompt_parts),
                        "\n".join(reply_lines),
                    )
                )

        return sessions
    finally:
        conn.close()


def _load_anvil_state_sessions(
    raw_path: str, limit: int | None, config: dict[str, Any]
) -> tuple[list[dict[str, Any]], int, int]:
    kinds = set(config.get("kinds") or _DEFAULT_ANVIL_STATE_KINDS)
    exclude_prefixes = list(
        config.get("exclude_workspace_prefixes")
        if "exclude_workspace_prefixes" in config
        else _DEFAULT_ANVIL_STATE_EXCLUDE_PREFIXES
    )
    include_workspaces = set(config.get("include_workspaces") or ())
    exclude_prds = set(config.get("exclude_prds") or ())
    max_excerpt_chars = int(config.get("max_excerpt_chars", 2000))

    workspaces = _discover_anvil_state_dbs(
        Path(raw_path), exclude_prefixes, include_workspaces
    )
    sessions: list[dict[str, Any]] = []
    parse_errors = 0
    for ws_name, db_path in workspaces:
        try:
            sessions.extend(
                _load_single_anvil_workspace(
                    ws_name,
                    db_path,
                    kinds=kinds,
                    exclude_prds=exclude_prds,
                    max_excerpt_chars=max_excerpt_chars,
                )
            )
        except Exception:
            parse_errors += 1

    sessions.sort(key=lambda s: s["session_id"])
    if limit is not None:
        sessions = sessions[:limit]
    return sessions, len(workspaces), parse_errors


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
    mm_len = sum(
        len(json.dumps(p, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
        for p in (msg.get("multimodal_parts") or ())
    )
    return len(msg.get("content") or "") + len(msg.get("reasoning_content") or "") + tc_len + mm_len


def _apply_turn_hygiene(cfg: dict[str, Any], sess: dict[str, Any]) -> tuple[str, Any, int]:
    max_total_chars = int(cfg.get("max_total_chars", 65_536))
    seen_call_ids: set[str] = set()
    cleaned: list[dict[str, Any]] = []
    turns_dropped = 0

    for msg in sess["messages"]:
        role = msg["role"]
        if role in {"system", "developer", "user"}:
            if (msg.get("content") or "").strip() or msg.get("multimodal_parts"):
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
                or bool(msg.get("multimodal_parts"))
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


_PEM_BEGIN_PREFIX = "-----BEGIN "
_PEM_KEY_SUFFIXES = ("PRIVATE KEY-----", "PRIVATE KEY BLOCK-----")
_PEM_END_PREFIX = "-----END "

_BYTE_UNDERSCORE = ord("_")
_BYTE_DASH = ord("-")
_OPENAI_CHARSET = frozenset(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_-")
_ALNUM_BYTES = frozenset(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")
_ALNUM_UNDERSCORE = frozenset(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")
_UPPER_ALNUM = frozenset(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ")
_SLACK_CHARSET = frozenset(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz-")
_BEARER_CHARSET = frozenset(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz._~+/=-")
_GH_PREFIXES = (b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_")


def _find_pem_marker_end(text: str, start: int) -> int | None:
    best: int | None = None
    for suffix in _PEM_KEY_SUFFIXES:
        idx = text.find(suffix, start)
        if idx != -1:
            candidate = idx + len(suffix)
            if best is None or candidate < best:
                best = candidate
    return best


def _redact_pem_blocks(text: str) -> tuple[str, bool]:
    if _PEM_BEGIN_PREFIX not in text:
        return text, False
    out: list[str] = []
    changed = False
    i = 0
    while True:
        begin_idx = text.find(_PEM_BEGIN_PREFIX, i)
        if begin_idx == -1:
            break
        after_begin = begin_idx + len(_PEM_BEGIN_PREFIX)
        header_end = _find_pem_marker_end(text, after_begin)
        if header_end is None:
            out.append(text[i:])
            return "".join(out), changed
        if "\n" in text[after_begin:header_end]:
            out.append(text[i:after_begin])
            i = after_begin
            continue
        end_prefix = text.find(_PEM_END_PREFIX, header_end)
        if end_prefix == -1:
            out.append(text[i:])
            return "".join(out), changed
        after_end = end_prefix + len(_PEM_END_PREFIX)
        footer_end = _find_pem_marker_end(text, after_end)
        if footer_end is None:
            out.append(text[i:])
            return "".join(out), changed
        if "\n" in text[after_end:footer_end]:
            out.append(text[i:after_begin])
            i = after_begin
            continue
        out.append(text[i:begin_idx])
        out.append("[REDACTED:PRIVATE_KEY]")
        changed = True
        i = footer_end
    out.append(text[i:])
    return "".join(out), changed


def _is_left_boundary_bytes(raw: bytes, idx: int) -> bool:
    if idx == 0:
        return True
    return raw[idx - 1] not in _ALNUM_UNDERSCORE


def _match_secret_bytes(raw: bytes, i: int) -> tuple[int, bytes] | None:
    if not _is_left_boundary_bytes(raw, i):
        return None
    n = len(raw)

    if raw.startswith(b"github_pat_", i):
        end = i + 11
        while end < n and raw[end] in _ALNUM_UNDERSCORE:
            end += 1
        if end - (i + 11) >= 20:
            return end, b"[REDACTED:GITHUB_TOKEN]"

    for gh_prefix in _GH_PREFIXES:
        if raw.startswith(gh_prefix, i):
            plen = len(gh_prefix)
            end = i + plen
            while end < n and raw[end] in _ALNUM_BYTES:
                end += 1
            if end - (i + plen) >= 20:
                return end, b"[REDACTED:GITHUB_TOKEN]"

    if raw.startswith(b"sk-", i):
        end = i + 3
        while end < n and raw[end] in _OPENAI_CHARSET:
            end += 1
        if end - (i + 3) >= 20:
            return end, b"[REDACTED:OPENAI_KEY]"

    if raw.startswith(b"hf_", i):
        end = i + 3
        while end < n and raw[end] in _ALNUM_BYTES:
            end += 1
        if end - (i + 3) >= 20:
            return end, b"[REDACTED:HF_TOKEN]"

    if raw.startswith(b"AKIA", i) and i + 20 <= n:
        body_ok = all(b in _UPPER_ALNUM for b in raw[i + 4 : i + 20])
        right_ok = i + 20 == n or raw[i + 20] not in _ALNUM_UNDERSCORE
        if body_ok and right_ok:
            return i + 20, b"[REDACTED:AWS_KEY]"

    if raw.startswith(b"xox", i) and i + 5 <= n and raw[i + 3] in b"baprs" and raw[i + 4] == _BYTE_DASH:
        end = i + 5
        while end < n and raw[end] in _SLACK_CHARSET:
            end += 1
        if end - (i + 5) >= 10:
            return end, b"[REDACTED:SLACK_TOKEN]"

    if i + 7 <= n and raw[i : i + 7].lower() == b"bearer ":
        tok_start = i + 7
        while tok_start < n and raw[tok_start] in (32, 9):
            tok_start += 1
        if not raw.startswith(b"[REDACTED:", tok_start):
            end = tok_start
            while end < n and raw[end] in _BEARER_CHARSET:
                end += 1
            if end - tok_start >= 16:
                return end, b"Bearer [REDACTED:BEARER_TOKEN]"

    return None


def _redact_text(text: str) -> tuple[str, bool]:
    after_pem, pem_changed = _redact_pem_blocks(text)
    raw = after_pem.encode("utf-8", errors="surrogatepass")
    n = len(raw)
    out: list[bytes] = []
    changed = pem_changed
    last_copied = 0
    i = 0
    trigger_bytes = frozenset(b"gshAxBb")

    while i < n:
        match = _match_secret_bytes(raw, i) if raw[i] in trigger_bytes else None
        if match is not None:
            end, replacement = match
            out.append(raw[last_copied:i])
            out.append(replacement)
            changed = True
            last_copied = end
            i = end
        else:
            b = raw[i]
            if b < 0x80:
                i += 1
            elif b < 0xE0:
                i += 2
            elif b < 0xF0:
                i += 3
            else:
                i += 4

    if not changed:
        return text, False
    out.append(raw[last_copied:])
    return b"".join(out).decode("utf-8", errors="surrogatepass"), True


def _redact_value(val: Any) -> tuple[Any, bool]:
    if isinstance(val, str):
        return _redact_text(val)
    if isinstance(val, list):
        changed = False
        new_list: list[Any] = []
        for item in val:
            nv, ch = _redact_value(item)
            if ch:
                changed = True
            new_list.append(nv)
        return (new_list if changed else val), changed
    if isinstance(val, dict):
        changed = False
        new_dict: dict[str, Any] = {}
        for k, v in val.items():
            nv, ch = _redact_value(v)
            if ch:
                changed = True
            new_dict[k] = nv
        return (new_dict if changed else val), changed
    return val, False


def _apply_redact_secrets(cfg: dict[str, Any], sess: dict[str, Any]) -> tuple[str, Any, int]:
    del cfg
    any_redacted = False
    for msg in sess["messages"]:
        new_c, ch_c = _redact_text(msg.get("content") or "")
        if ch_c:
            msg["content"] = new_c
            any_redacted = True
        rc = msg.get("reasoning_content")
        if isinstance(rc, str):
            new_rc, ch_r = _redact_text(rc)
            if ch_r:
                msg["reasoning_content"] = new_rc
                any_redacted = True
        for tc in msg.get("tool_calls") or ():
            fn = tc.get("function") or {}
            new_args, ch_a = _redact_value(fn.get("arguments"))
            if ch_a:
                fn["arguments"] = new_args
                any_redacted = True
    meta = sess.setdefault("metadata", {})
    rej = meta.get("rejected_response")
    if isinstance(rej, str):
        new_rej, ch_rej = _redact_text(rej)
        if ch_rej:
            meta["rejected_response"] = new_rej
            any_redacted = True
    if any_redacted:
        tags = sess.setdefault("metadata", {}).setdefault("filter_tags", [])
        if "redacted:secrets" not in tags:
            tags.append("redacted:secrets")
    return ("keep", sess, 0)


def _is_tool_error(content: str) -> bool:
    trimmed = content.strip()
    if trimmed.startswith(("Error", "Traceback")):
        return True
    if trimmed.startswith("Command exited with code "):
        rest = trimmed[len("Command exited with code ") :]
        code_tok = rest.split(None, 1)[0] if rest.split() else ""
        stripped = code_tok[1:] if code_tok.startswith(("+", "-")) else code_tok
        if stripped.isascii() and stripped.isdigit() and int(code_tok) != 0:
            return True
    if (
        '"isError": true' in trimmed
        or '"isError":true' in trimmed
        or '"is_error": true' in trimmed
        or '"is_error":true' in trimmed
    ):
        return True
    return False


def _apply_quality_filter(cfg: dict[str, Any], sess: dict[str, Any]) -> tuple[str, Any, int]:
    min_assistant_turns = int(cfg.get("min_assistant_turns", 1))
    max_tool_error_ratio = float(cfg.get("max_tool_error_ratio", 0.75))
    require_final = bool(cfg.get("require_final_assistant_text", False))
    require_kws = [
        str(k).strip().lower() for k in (cfg.get("require_any_keywords") or ()) if str(k).strip()
    ]
    exclude_kws = [
        str(k).strip().lower() for k in (cfg.get("exclude_any_keywords") or ()) if str(k).strip()
    ]

    assistant_count = sum(1 for m in sess["messages"] if m["role"] == "assistant")
    if assistant_count < min_assistant_turns:
        return ("drop", "too_few_assistant_turns", 0)

    tool_total = 0
    tool_errors = 0
    for msg in sess["messages"]:
        if msg["role"] == "tool":
            tool_total += 1
            if _is_tool_error(msg.get("content") or ""):
                tool_errors += 1
    if tool_total > 0 and (float(tool_errors) / float(tool_total)) > max_tool_error_ratio:
        return ("drop", "high_tool_error_ratio", 0)

    if require_final:
        last_non_sys = next(
            (m for m in reversed(sess["messages"]) if m["role"] not in {"system", "developer"}),
            None,
        )
        valid_final = bool(
            last_non_sys is not None
            and last_non_sys["role"] == "assistant"
            and (last_non_sys.get("content") or "").strip()
            and not (last_non_sys.get("tool_calls") or ())
        )
        if not valid_final:
            return ("drop", "missing_final_assistant_text", 0)

    if require_kws or exclude_kws:
        parts: list[str] = []
        for msg in sess["messages"]:
            if msg.get("content"):
                parts.append(msg["content"].lower())
            if msg.get("reasoning_content"):
                parts.append(str(msg["reasoning_content"]).lower())
            for tc in msg.get("tool_calls") or ():
                fn = tc.get("function") or {}
                if fn.get("name"):
                    parts.append(str(fn["name"]).lower())
                parts.append(
                    json.dumps(
                        fn.get("arguments"),
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ).lower()
                )
        corpus = "\n".join(parts)
        if require_kws and not any(kw in corpus for kw in require_kws):
            return ("drop", "missing_required_keyword", 0)
        if any(kw in corpus for kw in exclude_kws):
            return ("drop", "excluded_keyword", 0)

    sess.setdefault("metadata", {}).setdefault("filter_tags", []).append("quality_filter:pass")
    return ("keep", sess, 0)


def _split_chunk_session_id(session_id: str) -> tuple[str, str | None]:
    base, sep, suffix = session_id.rpartition("#c")
    if sep and suffix and suffix.isascii() and suffix.isdigit():
        trimmed = suffix.lstrip("0") or "0"
        return base, trimmed
    return session_id, None


def _base_session_id(session_id: str) -> str:
    return _split_chunk_session_id(session_id)[0]


def _apply_dedup_sessions_batch(
    cfg: dict[str, Any], sessions: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    include_system = bool(cfg.get("include_system", False))
    ordered = sorted(sessions, key=lambda s: s["session_id"])
    seen: set[str] = set()
    kept: list[dict[str, Any]] = []
    dropped: list[tuple[dict[str, Any], str]] = []
    for sess in ordered:
        turns = [
            [m["role"], (m.get("content") or "").strip()]
            for m in sess["messages"]
            if m["role"] in {"user", "assistant"}
            or (include_system and m["role"] in {"system", "developer"})
        ]
        digest = _sha256_hex(
            json.dumps(turns, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        )
        if digest not in seen:
            seen.add(digest)
            kept.append(sess)
        else:
            dropped.append((sess, "duplicate_session"))
    return kept, dropped


def _group_atomic_units(messages: list[dict[str, Any]]) -> list[tuple[list[int], int]]:
    units: list[tuple[list[int], int]] = []
    i = 0
    while i < len(messages):
        if messages[i]["role"] == "assistant" and (messages[i].get("tool_calls") or ()):
            idxs = [i]
            chars = _message_char_len(messages[i])
            j = i + 1
            while j < len(messages) and messages[j]["role"] == "tool":
                idxs.append(j)
                chars += _message_char_len(messages[j])
                j += 1
            units.append((idxs, chars))
            i = j
        else:
            units.append(([i], _message_char_len(messages[i])))
            i += 1
    return units


def _apply_turn_chunker_batch(
    cfg: dict[str, Any], sessions: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    max_chunk_chars = int(cfg.get("max_chunk_chars", 16_000))
    overlap_turns = int(cfg.get("overlap_turns", 2))
    min_chunk_assistant_turns = int(cfg.get("min_chunk_assistant_turns", 1))

    kept: list[dict[str, Any]] = []
    dropped: list[tuple[dict[str, Any], str]] = []

    for sess in sessions:
        total_chars = sum(_message_char_len(m) for m in sess["messages"])
        if total_chars <= max_chunk_chars:
            kept.append(sess)
            continue

        sys_end = 0
        for m in sess["messages"]:
            if m["role"] in {"system", "developer"}:
                sys_end += 1
            else:
                break
        sys_prefix = sess["messages"][:sys_end]
        rest = sess["messages"][sys_end:]
        sys_chars = sum(_message_char_len(m) for m in sys_prefix)

        units = _group_atomic_units(rest)
        if not units:
            dropped.append((sess, "chunk_too_few_assistant_turns"))
            continue

        chunks_msgs: list[list[dict[str, Any]]] = []
        pos = 0
        last_emitted_end = 0
        while pos < len(units):
            end = pos
            used = sys_chars
            while end < len(units):
                u_chars = units[end][1]
                if end > pos and used + u_chars > max_chunk_chars:
                    break
                used += u_chars
                end += 1

            if end > last_emitted_end:
                msgs = [copy.deepcopy(m) for m in sys_prefix]
                for u_idx in range(pos, end):
                    for msg_idx in units[u_idx][0]:
                        msgs.append(copy.deepcopy(rest[msg_idx]))
                asst_cnt = sum(1 for m in msgs if m["role"] == "assistant")
                if asst_cnt >= min_chunk_assistant_turns:
                    chunks_msgs.append(msgs)
                last_emitted_end = end

            if end >= len(units):
                break
            packed = end - pos
            step = max(1, packed - overlap_turns)
            pos += step

        if not chunks_msgs:
            dropped.append((sess, "chunk_too_few_assistant_turns"))
            continue

        for c_idx, c_msgs in enumerate(chunks_msgs):
            chunk_sess = copy.deepcopy(sess)
            chunk_sess["session_id"] = f"{sess['session_id']}#c{c_idx}"
            chunk_sess["messages"] = c_msgs
            tags = chunk_sess.setdefault("metadata", {}).setdefault("filter_tags", [])
            if "chunked" not in tags:
                tags.append("chunked")
            kept.append(chunk_sess)

    return kept, dropped


def _apply_harness_balance_batch(
    cfg: dict[str, Any], sessions: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    raw_caps = cfg.get("max_per_harness") or {}
    caps = {str(k): int(v) for k, v in raw_caps.items()}
    if not caps:
        return sessions, []

    def _sort_key(s: dict[str, Any]) -> tuple[str, int, int, str, str]:
        base_id, c_norm = _split_chunk_session_id(s["session_id"])
        has_chunk = 1 if c_norm is not None else 0
        digit_len = len(c_norm) if c_norm is not None else 0
        digits = c_norm if c_norm is not None else ""
        return (_sha256_hex(base_id.encode("utf-8")), has_chunk, digit_len, digits, s["session_id"])

    ordered = sorted(sessions, key=_sort_key)
    counts: dict[str, int] = {}
    kept: list[dict[str, Any]] = []
    dropped: list[tuple[dict[str, Any], str]] = []
    for sess in ordered:
        h = sess["harness"]
        if h in caps:
            cur = counts.get(h, 0)
            if cur >= caps[h]:
                dropped.append((sess, "harness_cap_exceeded"))
                continue
            counts[h] = cur + 1
        kept.append(sess)
    return kept, dropped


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


def _fn_tool(
    name: str, description: str, properties: dict[str, Any], required: list[str]
) -> dict[str, Any]:
    return _sort_json_value(
        {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            },
        }
    )


_TOOL_SCHEMA_PRESETS: dict[str, list[dict[str, Any]]] = {
    "pi": [
        _fn_tool("bash", "Execute a shell command.", {"command": {"type": "string"}}, ["command"]),
        _fn_tool(
            "edit",
            "Replace an exact string in a file.",
            {"path": {"type": "string"}, "oldText": {"type": "string"}, "newText": {"type": "string"}},
            ["path", "oldText", "newText"],
        ),
        _fn_tool(
            "read",
            "Read lines from a file.",
            {"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}},
            ["path"],
        ),
        _fn_tool(
            "write",
            "Write contents to a file.",
            {"path": {"type": "string"}, "content": {"type": "string"}},
            ["path", "content"],
        ),
    ],
    "hermes": [
        _fn_tool("read_file", "Read contents of a file.", {"path": {"type": "string"}}, ["path"]),
        _fn_tool(
            "search_files",
            "Search files for a pattern.",
            {"pattern": {"type": "string"}, "path": {"type": "string"}},
            ["pattern"],
        ),
        _fn_tool("terminal", "Run a command in a terminal.", {"command": {"type": "string"}}, ["command"]),
        _fn_tool(
            "write_file",
            "Write contents to a file.",
            {"path": {"type": "string"}, "content": {"type": "string"}},
            ["path", "content"],
        ),
    ],
    "claude": [
        _fn_tool("Bash", "Run a shell command.", {"command": {"type": "string"}}, ["command"]),
        _fn_tool(
            "Edit",
            "Edit an existing file.",
            {
                "file_path": {"type": "string"},
                "old_string": {"type": "string"},
                "new_string": {"type": "string"},
            },
            ["file_path", "old_string", "new_string"],
        ),
        _fn_tool("Read", "Read a file from disk.", {"file_path": {"type": "string"}}, ["file_path"]),
        _fn_tool(
            "Write",
            "Write a file to disk.",
            {"file_path": {"type": "string"}, "content": {"type": "string"}},
            ["file_path", "content"],
        ),
    ],
    "codex": [
        _fn_tool("apply_patch", "Apply a unified file patch.", {"patch": {"type": "string"}}, ["patch"]),
        _fn_tool("exec_command", "Execute a shell command.", {"cmd": {"type": "string"}}, ["cmd"]),
        _fn_tool("read_file", "Read a file from disk.", {"path": {"type": "string"}}, ["path"]),
    ],
}


def _apply_tool_schemas(cfg: dict[str, Any], sess: dict[str, Any]) -> tuple[str, Any, int]:
    use_builtin_presets = bool(cfg.get("use_builtin_presets", True))
    overwrite_existing = bool(cfg.get("overwrite_existing", False))
    only_if_tool_calls_present = bool(cfg.get("only_if_tool_calls_present", False))

    if only_if_tool_calls_present and not any(
        bool(m.get("tool_calls")) for m in sess["messages"]
    ):
        return ("keep", sess, 0)
    if not overwrite_existing and sess.get("tools"):
        return ("keep", sess, 0)

    attach_map = cfg.get("attach_by_harness")
    selected: list[dict[str, Any]] | None = None
    if isinstance(attach_map, dict) and isinstance(attach_map.get(sess["harness"]), list):
        selected = [_sort_json_value(t) for t in attach_map[sess["harness"]]]
    elif use_builtin_presets and sess["harness"] in _TOOL_SCHEMA_PRESETS:
        selected = copy.deepcopy(_TOOL_SCHEMA_PRESETS[sess["harness"]])

    if selected:
        sess["tools"] = selected
        sess["metadata"].setdefault("filter_tags", []).append("tool_schemas:attached")
    return ("keep", sess, 0)


def _format_multimodal_placeholder(part: dict[str, Any]) -> str:
    kind = str(part.get("kind") or "").strip() or "binary"
    mt = str(part.get("media_type") or "").strip()
    return f"[multimodal:{kind}:{mt}]" if mt else f"[multimodal:{kind}]"


def _apply_multimodal_policy(cfg: dict[str, Any], sess: dict[str, Any]) -> tuple[str, Any, int]:
    policy = str(cfg.get("policy") or "strip_with_placeholder")
    has_mm = any(bool(m.get("multimodal_parts")) for m in sess["messages"])
    if not has_mm:
        return ("keep", sess, 0)
    if policy == "drop_session":
        return ("drop", "multimodal_content_dropped", 0)
    if policy == "preserve_metadata":
        sess["metadata"].setdefault("filter_tags", []).append("multimodal:preserved")
        return ("keep", sess, 0)
    for m in sess["messages"]:
        parts = m.get("multimodal_parts") or []
        if not parts:
            continue
        suffix = "\n".join(_format_multimodal_placeholder(p) for p in parts)
        m["content"] = f"{m['content']}\n{suffix}" if m.get("content") else suffix
        m.pop("multimodal_parts", None)
    sess["metadata"].setdefault("filter_tags", []).append("multimodal:placeholder")
    return ("keep", sess, 0)


def _deterministic_split_key(session_id: str, split_group: str | None, val_percent: int) -> str:
    if val_percent <= 0:
        return "train"
    if val_percent >= 100:
        return "val"
    base_id = (
        split_group.strip()
        if isinstance(split_group, str) and split_group.strip()
        else _base_session_id(session_id)
    )
    bucket = int(_sha256_hex(base_id.encode("utf-8"))[:2], 16) % 100
    return "val" if bucket < val_percent else "train"


def _deterministic_split(sess: dict[str, Any], val_percent: int) -> str:
    return _deterministic_split_key(
        sess["session_id"],
        (sess.get("metadata") or {}).get("split_group"),
        val_percent,
    )


def _parse_anvil_state_task_key(session_id: str) -> tuple[str, str, bool] | None:
    if not session_id.startswith("anvil_state:"):
        return None
    rest = session_id[len("anvil_state:") :]
    if ":" not in rest:
        return None
    ws, after_ws = rest.split(":", 1)
    if after_ws.endswith(":task_to_evidence"):
        task_id = after_ws[: -len(":task_to_evidence")]
        if ws and task_id:
            return (ws, task_id, True)
    elif ":review:" in after_ws:
        task_id, _ = after_ws.rsplit(":review:", 1)
        if ws and task_id:
            return (ws, task_id, False)
    return None


def _build_preference_pairs(
    sessions: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    ordered = sorted(sessions, key=lambda s: s["session_id"])
    pairs: list[dict[str, Any]] = []
    explicit_ids: set[str] = set()
    contrast_groups: dict[tuple[str, str], dict[str, Any]] = {}

    for sess in ordered:
        meta = sess.get("metadata") or {}
        rej = meta.get("rejected_response")
        msgs = sess.get("messages") or []
        if (
            isinstance(rej, str)
            and rej.strip()
            and len(msgs) >= 2
            and msgs[-1]["role"] == "assistant"
            and (msgs[-1].get("content") or "").strip()
        ):
            pairs.append(
                {
                    "id": sess["session_id"],
                    "split_group": meta.get("split_group"),
                    "harness": sess["harness"],
                    "source_model": sess["source_model"],
                    "pair_source": "explicit",
                    "prompt": [(m["role"], m["content"]) for m in msgs[:-1]],
                    "chosen": msgs[-1]["content"],
                    "rejected": rej.strip(),
                }
            )
            explicit_ids.add(sess["session_id"])
            continue

        if sess["harness"] == "anvil_state":
            parsed = _parse_anvil_state_task_key(sess["session_id"])
            if parsed is not None:
                ws, task_id, is_evidence = parsed
                grp = contrast_groups.setdefault(
                    (ws, task_id), {"evidence": None, "rejected": None}
                )
                if is_evidence:
                    if (
                        grp["evidence"] is None
                        and len(msgs) >= 2
                        and msgs[-1]["role"] == "assistant"
                        and (msgs[-1].get("content") or "").strip()
                    ):
                        grp["evidence"] = sess
                elif grp["rejected"] is None:
                    if (
                        msgs
                        and msgs[-1]["role"] == "assistant"
                        and (msgs[-1].get("content") or "").startswith("Decision: rejected")
                    ):
                        grp["rejected"] = msgs[-1]["content"]

    paired_keys: set[tuple[str, str]] = set()
    for (ws, task_id), grp in sorted(contrast_groups.items()):
        ev_sess = grp["evidence"]
        rej_txt = grp["rejected"]
        if ev_sess is not None and rej_txt is not None:
            msgs = ev_sess["messages"]
            pairs.append(
                {
                    "id": f"anvil_state:{ws}:{task_id}:preference",
                    "split_group": (ev_sess.get("metadata") or {}).get("split_group"),
                    "harness": ev_sess["harness"],
                    "source_model": ev_sess["source_model"],
                    "pair_source": "anvil_state_review_contrast",
                    "prompt": [(m["role"], m["content"]) for m in msgs[:-1]],
                    "chosen": msgs[-1]["content"],
                    "rejected": rej_txt,
                }
            )
            paired_keys.add((ws, task_id))

    pairs.sort(key=lambda p: p["id"])
    unpaired: list[tuple[dict[str, Any], str]] = []
    for sess in ordered:
        if sess["session_id"] in explicit_ids:
            continue
        if sess["harness"] == "anvil_state":
            parsed = _parse_anvil_state_task_key(sess["session_id"])
            if parsed is not None and (parsed[0], parsed[1]) in paired_keys:
                continue
        unpaired.append((sess, "no_preference_pair"))
    return pairs, unpaired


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
        scfg = src.get("config") or {}
        if kind == "pi":
            sess, scanned, errs = _load_pi_sessions(src["path"], lim)
        elif kind == "hermes":
            sess, scanned, errs = _load_hermes_sessions(src["path"], lim)
        elif kind == "claude":
            sess, scanned, errs = _load_claude_sessions(src["path"], lim, scfg)
        elif kind == "codex":
            sess, scanned, errs = _load_codex_sessions(src["path"], lim, scfg)
        elif kind == "jsonl":
            sess, scanned, errs = _load_jsonl_sessions(src["path"], lim, scfg)
        elif kind == "anvil_docs":
            sess, scanned, errs = _load_anvil_docs_sessions(src["path"], lim, scfg)
        elif kind == "anvil_state":
            sess, scanned, errs = _load_anvil_state_sessions(src["path"], lim, scfg)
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
            if pid in {"dedup_sessions", "turn_chunker", "harness_balance"}:
                if pid == "dedup_sessions":
                    kept, batch_drops = _apply_dedup_sessions_batch(cfg, active)
                elif pid == "turn_chunker":
                    kept, batch_drops = _apply_turn_chunker_batch(cfg, active)
                else:
                    kept, batch_drops = _apply_harness_balance_batch(cfg, active)
                for sess, reason in batch_drops:
                    _rec_drop(sess, pid, reason)
                active = kept
            else:
                next_active: list[dict[str, Any]] = []
                for sess in active:
                    if pid == "model_allowlist":
                        act, val, td = _apply_model_allowlist(cfg, sess)
                    elif pid == "thinking_loop":
                        act, val, td = _apply_thinking_loop(cfg, sess)
                    elif pid == "turn_hygiene":
                        act, val, td = _apply_turn_hygiene(cfg, sess)
                    elif pid == "redact_secrets":
                        act, val, td = _apply_redact_secrets(cfg, sess)
                    elif pid == "quality_filter":
                        act, val, td = _apply_quality_filter(cfg, sess)
                    elif pid == "tool_schemas":
                        act, val, td = _apply_tool_schemas(cfg, sess)
                    elif pid == "multimodal_policy":
                        act, val, td = _apply_multimodal_policy(cfg, sess)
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
    exporter_id = target["exporter"]
    if exporter_id not in {"flare_qwen4_sft", "openai_sft", "preference_jsonl"}:
        raise RuntimeError(f"unsupported exporter: {exporter_id}")

    dry_run = bool(spec.get("dry_run", False))
    val_percent = int(target.get("val_percent", 10))
    target_engine = str(target.get("engine", "flare"))
    target_family = str(target.get("model_family", "qwen4"))

    pref_pairs: list[dict[str, Any]] = []
    if exporter_id == "preference_jsonl":
        pref_pairs, unpaired = _build_preference_pairs(active)
        for sess, reason in unpaired:
            _rec_drop(sess, "preference_jsonl", reason)
        sessions_kept = len(pref_pairs)
        chat_contract = "preference-dpo-v1"
        loss_mask_policy = "preference_pair"
    elif exporter_id == "openai_sft":
        sessions_kept = len(active)
        chat_contract = "openai-chat-v1"
        loss_mask_policy = "assistant_only"
    else:
        sessions_kept = len(active)
        chat_contract = "qwen4-flare-v1"
        loss_mask_policy = "assistant_only"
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
            if exporter_id == "preference_jsonl":
                for pair in pref_pairs:
                    split = _deterministic_split_key(
                        pair["id"], pair.get("split_group"), val_percent
                    )
                    rec = {
                        "id": pair["id"],
                        "split": split,
                        "prompt": [{"role": r, "content": c} for r, c in pair["prompt"]],
                        "chosen": {"role": "assistant", "content": pair["chosen"]},
                        "rejected": {"role": "assistant", "content": pair["rejected"]},
                        "metadata": {
                            "harness": pair["harness"],
                            "source_model": pair["source_model"],
                            "pair_source": pair["pair_source"],
                        },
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
            elif exporter_id == "openai_sft":
                for sess in sorted(active, key=lambda s: s["session_id"]):
                    split = _deterministic_split(sess, val_percent)
                    msgs_out: list[dict[str, Any]] = []
                    for m in sess["messages"]:
                        mo: dict[str, Any] = {"role": m["role"], "content": m["content"]}
                        if m.get("tool_calls"):
                            mo["tool_calls"] = [
                                {
                                    "id": tc["id"],
                                    "type": tc.get("type", "function"),
                                    "function": {
                                        "name": tc["function"]["name"],
                                        "arguments": json.dumps(
                                            _normalize_arguments_object(
                                                tc["function"].get("arguments")
                                            ),
                                            separators=(",", ":"),
                                            ensure_ascii=False,
                                        ),
                                    },
                                }
                                for tc in m["tool_calls"]
                            ]
                        if m.get("multimodal_parts"):
                            mo["multimodal_parts"] = _sort_json_value(m["multimodal_parts"])
                        if m.get("tool_call_id"):
                            mo["tool_call_id"] = m["tool_call_id"]
                        msgs_out.append(mo)
                    rec = {
                        "id": sess["session_id"],
                        "messages": msgs_out,
                    }
                    if sess.get("tools"):
                        rec["tools"] = _sort_json_value(sess["tools"])
                    rec["metadata"] = {
                        "harness": sess["harness"],
                        "source_model": sess["source_model"],
                        "split": split,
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
            else:
                for sess in sorted(active, key=lambda s: s["session_id"]):
                    has_thinking = any(
                        m["role"] == "assistant" and bool(m.get("reasoning_content"))
                        for m in sess["messages"]
                    )
                    split = _deterministic_split(sess, val_percent)
                    msgs_out = []
                    for m in sess["messages"]:
                        mo = {"role": m["role"], "content": m["content"]}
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
                        if m.get("multimodal_parts"):
                            mo["multimodal_parts"] = _sort_json_value(m["multimodal_parts"])
                        if m.get("tool_call_id"):
                            mo["tool_call_id"] = m["tool_call_id"]
                        msgs_out.append(mo)

                    rec = {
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
            "exporter": exporter_id,
            "val_percent": val_percent,
            "chat_template_contract": chat_contract,
            "loss_mask_policy": loss_mask_policy,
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

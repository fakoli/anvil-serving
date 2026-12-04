#!/usr/bin/env python3
"""Example external ``anvil.dataset.plugin/v1`` secret-redaction plugin.

Reads IR JSONL envelopes from stdin and redacts common token/credential patterns
across message ``content`` and ``reasoning_content`` fields without calling any LLM.
"""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any

_DEFAULT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_like_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("hf_token", re.compile(r"\bhf_[A-Za-z0-9]{16,}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    (
        "private_key_block",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
    ),
)

_REPLACEMENT = "[REDACTED_SECRET]"


def _scrub_text(text: str, extra_patterns: list[re.Pattern[str]]) -> tuple[str, bool]:
    changed = False
    out = text
    for _name, pat in _DEFAULT_PATTERNS:
        new_out, n = pat.subn(_REPLACEMENT, out)
        if n > 0:
            changed = True
            out = new_out
    for pat in extra_patterns:
        new_out, n = pat.subn(_REPLACEMENT, out)
        if n > 0:
            changed = True
            out = new_out
    return out, changed


def main() -> int:
    raw_cfg = os.environ.get("ANVIL_DATASET_PLUGIN_CONFIG", "{}").strip() or "{}"
    cfg: dict[str, Any] = json.loads(raw_cfg)
    drop_on_match = bool(cfg.get("drop_on_match", False))
    extra_patterns = [re.compile(p) for p in cfg.get("extra_regexes", []) if isinstance(p, str)]

    for line in sys.stdin:
        stripped = line.strip()
        if not stripped:
            continue
        envelope = json.loads(stripped)
        record = envelope["record"]
        matched = False
        for msg in record.get("messages", []):
            for field in ("content", "reasoning_content"):
                val = msg.get(field)
                if isinstance(val, str) and val:
                    scrubbed, changed = _scrub_text(val, extra_patterns)
                    if changed:
                        matched = True
                        msg[field] = scrubbed

        if matched and drop_on_match:
            resp = {"action": "drop", "reason": "secret_detected"}
        elif matched:
            resp = {
                "action": "transform",
                "record": record,
                "tags": ["redact_secrets:redacted"],
            }
        else:
            resp = {"action": "keep"}
        sys.stdout.write(json.dumps(resp, separators=(",", ":"), ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

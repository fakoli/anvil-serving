"""Built-in plugin metadata and external ``anvil.dataset.plugin/v1`` catalog."""

from __future__ import annotations

from typing import Any

PLUGIN_PROTOCOL_VERSION = "anvil.dataset.plugin/v1"

BUILTIN_PLUGINS: dict[str, dict[str, Any]] = {
    "model_allowlist": {
        "id": "model_allowlist",
        "stage": "filter",
        "kind": "builtin",
        "version": "1.0.0",
        "summary": "Enforce ToS-clean local model allowlist (drops proprietary/cloud traces).",
    },
    "thinking_loop": {
        "id": "thinking_loop",
        "stage": "filter",
        "kind": "builtin",
        "version": "1.0.0",
        "summary": "Detect and drop repetitive or length-exhausted thinking loops (e.g. GLM-5.3 loops).",
    },
    "turn_hygiene": {
        "id": "turn_hygiene",
        "stage": "transform",
        "kind": "builtin",
        "version": "1.0.0",
        "summary": "Drop empty/orphan turns, normalize tool_call arguments to JSON objects, and window cleanly.",
    },
    "redact_secrets": {
        "id": "redact_secrets",
        "stage": "transform",
        "kind": "builtin",
        "version": "1.0.0",
        "summary": "Redact secret tokens (API keys, Bearer tokens, PEM blocks) across messages, thinking, and tool args.",
    },
    "quality_filter": {
        "id": "quality_filter",
        "stage": "filter",
        "kind": "builtin",
        "version": "1.0.0",
        "summary": "Filter by assistant turn count, tool error ratio, final assistant response, and keyword rules.",
    },
    "dedup_sessions": {
        "id": "dedup_sessions",
        "stage": "filter",
        "kind": "builtin",
        "version": "1.0.0",
        "summary": "Deterministically deduplicate identical normalized conversation trajectories.",
    },
    "turn_chunker": {
        "id": "turn_chunker",
        "stage": "transform",
        "kind": "builtin",
        "version": "1.0.0",
        "summary": "Chunk oversized sessions with overlap while preserving atomic tool call/result groups and train/val split affinity.",
    },
    "harness_balance": {
        "id": "harness_balance",
        "stage": "filter",
        "kind": "builtin",
        "version": "1.0.0",
        "summary": "Deterministically cap surviving sessions per harness.",
    },
    "tool_schemas": {
        "id": "tool_schemas",
        "stage": "transform",
        "kind": "builtin",
        "version": "1.0.0",
        "summary": "Attach canonical OpenAI-style tool schema definitions per harness.",
    },
    "multimodal_policy": {
        "id": "multimodal_policy",
        "stage": "transform",
        "kind": "builtin",
        "version": "1.0.0",
        "summary": "Enforce explicit handling of multimodal content parts (strip_with_placeholder, drop_session, preserve_metadata).",
    },
}

BUILTIN_EXPORTERS: dict[str, dict[str, Any]] = {
    "flare_qwen4_sft": {
        "id": "flare_qwen4_sft",
        "version": "1.0.0",
        "summary": "Emit Qwen4 FLARE SFT JSONL aligned to frontend.chat-template with assistant-only loss mask metadata.",
    },
    "openai_sft": {
        "id": "openai_sft",
        "version": "1.0.0",
        "summary": "Emit standard OpenAI chat-completions SFT JSONL with stringified tool_calls arguments.",
    },
    "preference_jsonl": {
        "id": "preference_jsonl",
        "version": "1.0.0",
        "summary": "Emit DPO/ORPO preference pairs from explicit rejected turns or paired anvil_state rejection verdicts.",
    },
}


def list_plugins(config: Any | None = None) -> dict[str, Any]:
    """Return structured metadata for built-in and configured plugins."""
    configured = [p.as_dict() for p in config.plugins] if config is not None else []
    return {
        "protocol": PLUGIN_PROTOCOL_VERSION,
        "builtin_plugins": [dict(BUILTIN_PLUGINS[k]) for k in BUILTIN_PLUGINS],
        "builtin_exporters": [dict(BUILTIN_EXPORTERS[k]) for k in BUILTIN_EXPORTERS],
        "configured_plugins": configured,
    }

"""Isolated OpenAI-compatible 127.0.0.1 A/B inference server (Base BF16 vs LoRA adapter).

Top-level imports are strictly Python stdlib so ``anvil_serving`` core stays
dependency-free; ``torch``, ``transformers``, and ``peft`` are imported only
inside :class:`ABModelRuntime` when executed by an external ``trainer_python``.
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any
import uuid

_EFFORT_MAP = {
    "off": "off",
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "xhigh",
    "max": "xhigh",
}


def _is_qwen4_model_dir(model_dir: Path) -> bool:
    cfg_path = model_dir / "config.json"
    if cfg_path.is_file():
        try:
            cfg_obj = json.loads(cfg_path.read_text(encoding="utf-8"))
        except ValueError:
            cfg_obj = {}
        if isinstance(cfg_obj, dict):
            archs = cfg_obj.get("architectures") or []
            model_type = str(cfg_obj.get("model_type") or "").lower()
            if any("qwen4" in str(a).lower() for a in archs) or "qwen4" in model_type:
                return True
    return (model_dir / "encoding_qwen4.py").is_file()


def _verify_base_model_revision(model_dir: Path, expected_revision: str | None) -> None:
    if expected_revision is None:
        return
    observed: list[str] = []
    cfg_path = model_dir / "config.json"
    if cfg_path.is_file():
        try:
            cfg_obj = json.loads(cfg_path.read_text(encoding="utf-8"))
        except ValueError:
            cfg_obj = {}
        if isinstance(cfg_obj, dict):
            for key in ("_commit_hash", "revision", "base_model_revision"):
                val = cfg_obj.get(key)
                if isinstance(val, str) and val.strip():
                    observed.append(val.strip())
    rev_file = model_dir / "REVISION"
    if rev_file.is_file():
        text = rev_file.read_text(encoding="utf-8").strip()
        if text:
            observed.append(text)
    git_head = model_dir / ".git" / "HEAD"
    if git_head.is_file():
        head_text = git_head.read_text(encoding="utf-8").strip()
        if head_text.startswith("ref: "):
            ref_path = model_dir / ".git" / head_text[5:].strip()
            if ref_path.is_file():
                observed.append(ref_path.read_text(encoding="utf-8").strip())
        elif head_text:
            observed.append(head_text)
    if not observed:
        raise RuntimeError(
            f"base_model_revision={expected_revision!r} requested, but {model_dir} "
            "exposes no revision in config.json, REVISION, or .git/HEAD"
        )
    if expected_revision not in observed:
        raise RuntimeError(
            f"base_model_revision mismatch: expected {expected_revision!r}, observed {observed!r}"
        )


def _load_qwen4_encoding_module(model_dir: Path) -> Any | None:
    enc_path = model_dir / "encoding_qwen4.py"
    if not enc_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("qwen4_encoding", str(enc_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _parse_max_memory(raw: str | None) -> dict[int, str] | None:
    if not raw:
        return None
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("--max-memory-json must decode to a JSON object")
    out: dict[int, str] = {}
    for k, v in parsed.items():
        out[int(k)] = str(v)
    return out


class ABModelRuntime:
    """Thread-safe dual-mode runtime serving Base (adapter disabled) and LoRA on 127.0.0.1."""

    def __init__(
        self,
        *,
        base_model_dir: Path,
        adapter_dir: Path,
        base_model_id: str,
        adapter_model_id: str,
        base_model_revision: str | None = None,
        max_tokens_cap: int = 1536,
        max_memory: dict[int, str] | None = None,
    ) -> None:
        import torch  # noqa: PLC0415
        from peft import PeftModel  # noqa: PLC0415
        from transformers import AutoModelForCausalLM, AutoTokenizer  # noqa: PLC0415

        if not base_model_dir.is_dir():
            raise FileNotFoundError(f"base_model_path directory not found: {base_model_dir}")
        if not adapter_dir.is_dir():
            raise FileNotFoundError(f"adapter_dir directory not found: {adapter_dir}")
        _verify_base_model_revision(base_model_dir, base_model_revision)

        self._torch = torch
        self.base_model_dir = base_model_dir
        self.adapter_dir = adapter_dir
        self.base_model_id = base_model_id
        self.adapter_model_id = adapter_model_id
        self.max_tokens_cap = max_tokens_cap
        self.lock = threading.Lock()

        is_qwen4 = _is_qwen4_model_dir(base_model_dir)
        self.enc_mod = _load_qwen4_encoding_module(base_model_dir) if is_qwen4 else None
        self.tokenizer = AutoTokenizer.from_pretrained(str(base_model_dir), trust_remote_code=True)
        self.encoder = (
            self.enc_mod.Qwen4ChatEncoder(self.tokenizer) if self.enc_mod is not None else None
        )

        has_cuda = bool(torch.cuda.is_available() and torch.cuda.device_count() > 0)
        load_kwargs: dict[str, Any] = {
            "dtype": torch.bfloat16 if has_cuda else torch.float32,
            "trust_remote_code": True,
        }
        if has_cuda:
            load_kwargs["device_map"] = "auto"
            if max_memory is not None:
                load_kwargs["max_memory"] = max_memory

        base = None
        if is_qwen4:
            try:
                from transformers import Qwen4MoeForConditionalGeneration  # noqa: PLC0415

                qwen_kwargs = {k: v for k, v in load_kwargs.items() if k != "trust_remote_code"}
                base = Qwen4MoeForConditionalGeneration.from_pretrained(
                    str(base_model_dir),
                    **qwen_kwargs,
                )
            except ImportError:
                base = None
        if base is None:
            try:
                base = AutoModelForCausalLM.from_pretrained(str(base_model_dir), **load_kwargs)
            except TypeError:
                # Compatibility with older transformers using torch_dtype instead of dtype
                legacy_kwargs = dict(load_kwargs)
                legacy_kwargs["torch_dtype"] = legacy_kwargs.pop("dtype")
                base = AutoModelForCausalLM.from_pretrained(str(base_model_dir), **legacy_kwargs)

        self.model = PeftModel.from_pretrained(base, str(adapter_dir))
        if not hasattr(self.model, "disable_adapter"):
            raise RuntimeError("Loaded PeftModel missing disable_adapter()")
        self.model.eval()
        self.model.config.use_cache = True
        self.input_device = self.model.get_input_embeddings().weight.device

        eos_raw = self.tokenizer.eos_token_id
        self.eos_token_id = eos_raw[0] if isinstance(eos_raw, list) and eos_raw else eos_raw
        eos_set: list[int] = []
        if isinstance(eos_raw, list):
            eos_set.extend(int(x) for x in eos_raw if isinstance(x, int))
        elif isinstance(eos_raw, int):
            eos_set.append(eos_raw)

        self.im_end_id: int | None = None
        self.think_open_id: int | None = None
        self.think_close_id: int | None = None
        if self.enc_mod is not None and hasattr(self.tokenizer, "tokenize_segment"):
            self.im_end_id = self.tokenizer.tokenize_segment(self.enc_mod.IM_END, allow_special=True)[0]
            self.think_open_id = self.tokenizer.tokenize_segment(self.enc_mod.THINK_O, allow_special=True)[0]
            self.think_close_id = self.tokenizer.tokenize_segment(self.enc_mod.THINK_C, allow_special=True)[0]
            if self.im_end_id is not None and self.im_end_id not in eos_set:
                eos_set.append(int(self.im_end_id))
        else:
            im_end_cand = self.tokenizer.convert_tokens_to_ids("<|im_end|>")
            unk_id = getattr(self.tokenizer, "unk_token_id", None)
            if isinstance(im_end_cand, int) and im_end_cand >= 0 and im_end_cand != unk_id:
                self.im_end_id = im_end_cand
                if im_end_cand not in eos_set:
                    eos_set.append(im_end_cand)
        self.eos_ids = eos_set or [0]

    @staticmethod
    def _normalize_effort(raw: Any) -> str:
        if isinstance(raw, str):
            mapped = _EFFORT_MAP.get(raw.strip().lower())
            if mapped:
                return mapped
        return "low"

    @staticmethod
    def _sanitize_messages(messages: list[Any]) -> list[dict[str, Any]]:
        cleaned: list[dict[str, Any]] = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            item = dict(msg)
            if item.get("role") == "assistant" and not item.get("reasoning_content"):
                if item.get("reasoning"):
                    item["reasoning_content"] = item["reasoning"]
            cleaned.append(item)
        return cleaned

    def _encode_prompt(
        self, messages: list[dict[str, Any]], *, tools: Any, effort: str
    ) -> list[int]:
        if self.encoder is not None:
            return self.encoder.to_tokens(
                self.encoder.encode(
                    messages,
                    tools=tools,
                    add_generation_prompt=True,
                    reasoning_effort=effort,
                    preserve_thinking=True,
                )
            )
        base_kwargs: dict[str, Any] = {
            "tokenize": True,
            "add_generation_prompt": True,
        }
        if tools:
            base_kwargs["tools"] = tools
        try:
            rendered = self.tokenizer.apply_chat_template(
                messages, return_dict=False, **base_kwargs
            )
        except TypeError:
            try:
                rendered = self.tokenizer.apply_chat_template(messages, **base_kwargs)
            except TypeError:
                base_kwargs.pop("tools", None)
                rendered = self.tokenizer.apply_chat_template(messages, **base_kwargs)
        if hasattr(rendered, "input_ids"):
            return list(rendered.input_ids)
        if isinstance(rendered, dict) and "input_ids" in rendered:
            return list(rendered["input_ids"])
        return [int(x) for x in rendered]

    def generate_chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        requested_model = payload.get("model") or self.adapter_model_id
        if requested_model not in (self.base_model_id, self.adapter_model_id):
            raise ValueError(
                f"Unknown model {requested_model!r}; expected {self.base_model_id!r} or {self.adapter_model_id!r}"
            )
        messages = self._sanitize_messages(payload.get("messages") or [])
        if not messages:
            raise ValueError("messages must be a non-empty list")
        tools = payload.get("tools") or None
        effort = self._normalize_effort(
            payload.get("reasoning_effort")
            or (
                payload.get("reasoning", {}).get("effort")
                if isinstance(payload.get("reasoning"), dict)
                else None
            )
        )
        if "max_tokens" in payload and payload["max_tokens"] is not None:
            raw_max = payload["max_tokens"]
        elif "max_completion_tokens" in payload and payload["max_completion_tokens"] is not None:
            raw_max = payload["max_completion_tokens"]
        else:
            raw_max = 1024

        if isinstance(raw_max, bool) or not isinstance(raw_max, int):
            raise ValueError(f"max_tokens must be an integer >= 1, got {raw_max!r}")
        if raw_max < 1:
            raise ValueError(f"max_tokens must be >= 1, got {raw_max}")
        max_new = min(raw_max, self.max_tokens_cap)

        prompt_ids = self._encode_prompt(messages, tools=tools, effort=effort)
        torch = self._torch
        with self.lock:
            input_tensor = torch.tensor([prompt_ids], dtype=torch.long, device=self.input_device)
            attention_mask = torch.ones_like(input_tensor)
            t0 = time.monotonic()

            def _run_gen() -> list[int]:
                with torch.no_grad():
                    out = self.model.generate(
                        input_ids=input_tensor,
                        attention_mask=attention_mask,
                        max_new_tokens=max_new,
                        do_sample=False,
                        use_cache=True,
                        eos_token_id=self.eos_ids,
                        pad_token_id=self.eos_token_id if self.eos_token_id is not None else 0,
                    )
                return out[0, len(prompt_ids) :].tolist()

            if requested_model == self.base_model_id:
                with self.model.disable_adapter():
                    new_ids = _run_gen()
            else:
                new_ids = _run_gen()
            gen_elapsed = time.monotonic() - t0

        hit_im_end = self.im_end_id is not None and self.im_end_id in new_ids
        reasoning_content: str | None = None
        content: str | None = None
        tool_calls_out: list[dict[str, Any]] = []
        parse_fallback = False

        if self.enc_mod is not None and self.think_open_id is not None and self.think_close_id is not None:
            prefill_ids = (
                [self.think_open_id, self.think_close_id]
                if effort == "off"
                else [self.think_open_id]
            )
            try:
                parsed = self.enc_mod.parse_assistant_response_ids(
                    prefill_ids + new_ids, self.tokenizer
                )
                reasoning_content = parsed.get("reasoning_content")
                content = parsed.get("content")
                for tc in parsed.get("tool_calls") or []:
                    tool_calls_out.append(
                        {
                            "id": f"call_{uuid.uuid4().hex[:12]}",
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                            },
                        }
                    )
            except Exception:
                parse_fallback = True
                raw_text = self.tokenizer.decode(new_ids, skip_special_tokens=False)
                if self.enc_mod.THINK_C in raw_text:
                    head, tail = raw_text.split(self.enc_mod.THINK_C, 1)
                    reasoning_content = head
                    content = tail.replace(self.enc_mod.IM_END, "")
                elif effort != "off":
                    reasoning_content = raw_text
                    content = ""
                else:
                    content = raw_text.replace(self.enc_mod.IM_END, "")
        else:
            content = self.tokenizer.decode(new_ids, skip_special_tokens=True)

        if tool_calls_out:
            finish_reason = "tool_calls"
        elif (not hit_im_end and len(new_ids) >= max_new) or parse_fallback:
            finish_reason = "length"
        else:
            finish_reason = "stop"

        if content is None and not tool_calls_out:
            content = ""

        return {
            "model": requested_model,
            "reasoning_content": reasoning_content,
            "content": content,
            "tool_calls": tool_calls_out,
            "finish_reason": finish_reason,
            "usage": {
                "prompt_tokens": len(prompt_ids),
                "completion_tokens": len(new_ids),
                "total_tokens": len(prompt_ids) + len(new_ids),
            },
            "elapsed_s": round(gen_elapsed, 3),
        }


def make_handler(runtime: Any) -> type[BaseHTTPRequestHandler]:
    """Create an HTTP handler exposing ``/health``, ``/v1/models``, and ``/v1/chat/completions``."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            sys.stderr.write(f"[ab_server] {format % args}\n")

        def _send_json(
            self, status: int, body: dict[str, Any], *, close: bool = False
        ) -> None:
            raw = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in ("/health", "/healthz"):
                self._send_json(
                    200,
                    {"status": "ok", "models": [runtime.base_model_id, runtime.adapter_model_id]},
                )
                return
            if path == "/v1/models":
                now = int(time.time())
                self._send_json(
                    200,
                    {
                        "object": "list",
                        "data": [
                            {"id": runtime.base_model_id, "object": "model", "created": now, "owned_by": "anvil-forge-ab"},
                            {"id": runtime.adapter_model_id, "object": "model", "created": now, "owned_by": "anvil-forge-ab"},
                        ],
                    },
                )
                return
            self._send_json(404, {"error": {"message": f"Not found: {path}"}})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path != "/v1/chat/completions":
                self._send_json(404, {"error": {"message": f"Not found: {path}"}})
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 8 * 1024 * 1024:
                    raise ValueError(f"invalid Content-Length: {length}")
                raw_body = self.rfile.read(length)
            except Exception as exc:
                self._send_json(400, {"error": {"message": f"Bad request: {exc}"}}, close=True)
                return

            try:
                payload = json.loads(
                    raw_body.decode("utf-8"),
                    parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"non-finite JSON {c}")),
                )
                if not isinstance(payload, dict):
                    raise ValueError("JSON body must be an object")
            except Exception as exc:
                self._send_json(400, {"error": {"message": f"Bad request: {exc}"}})
                return

            try:
                res = runtime.generate_chat(payload)
            except ValueError as exc:
                self._send_json(400, {"error": {"message": str(exc)}})
                return
            except Exception as exc:
                self._send_json(500, {"error": {"message": f"Generation error: {exc}"}})
                return

            comp_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
            created = int(time.time())
            if not payload.get("stream"):
                msg_obj: dict[str, Any] = {"role": "assistant", "content": res["content"]}
                if res.get("reasoning_content"):
                    msg_obj["reasoning_content"] = res["reasoning_content"]
                if res.get("tool_calls"):
                    msg_obj["tool_calls"] = res["tool_calls"]
                self._send_json(
                    200,
                    {
                        "id": comp_id,
                        "object": "chat.completion",
                        "created": created,
                        "model": res["model"],
                        "choices": [{"index": 0, "message": msg_obj, "finish_reason": res["finish_reason"]}],
                        "usage": res["usage"],
                    },
                )
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            def _emit(chunk: dict[str, Any]) -> None:
                data = f"data: {json.dumps(chunk, ensure_ascii=False, allow_nan=False)}\n\n".encode("utf-8")
                self.wfile.write(data)
                self.wfile.flush()

            base_meta = {"id": comp_id, "object": "chat.completion.chunk", "created": created, "model": res["model"]}
            first_chunk = True

            def _emit_delta(delta_fields: dict[str, Any]) -> None:
                nonlocal first_chunk
                delta = {"role": "assistant", **delta_fields} if first_chunk else dict(delta_fields)
                first_chunk = False
                _emit({**base_meta, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]})

            if res.get("reasoning_content"):
                _emit_delta({"reasoning_content": res["reasoning_content"]})
            if res.get("content"):
                _emit_delta({"content": res["content"]})
            elif not res.get("reasoning_content") and not res.get("tool_calls"):
                _emit_delta({"content": ""})
            if res.get("tool_calls"):
                stream_tcs = [
                    {"index": idx, "id": tc["id"], "type": "function", "function": tc["function"]}
                    for idx, tc in enumerate(res["tool_calls"])
                ]
                _emit_delta({"tool_calls": stream_tcs})
            _emit({**base_meta, "choices": [{"index": 0, "delta": {}, "finish_reason": res["finish_reason"]}], "usage": res["usage"]})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="127.0.0.1 OpenAI-compatible A/B LoRA inference server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=39399)
    parser.add_argument("--base-model", required=True)
    parser.add_argument("--adapter-dir", required=True)
    parser.add_argument("--base-model-id", default="base-bf16")
    parser.add_argument("--adapter-model-id", default="adapter-bf16")
    parser.add_argument("--base-model-revision", default=None)
    parser.add_argument("--max-tokens-cap", type=int, default=1536)
    parser.add_argument("--max-memory-json", default=None)
    args = parser.parse_args(argv)

    if args.host != "127.0.0.1":
        raise SystemExit(f"refusing non-127.0.0.1 bind host: {args.host!r}")
    if not (1 <= args.port <= 65535):
        raise SystemExit(f"invalid --port {args.port}")

    runtime = ABModelRuntime(
        base_model_dir=Path(os.path.abspath(os.path.expanduser(args.base_model))),
        adapter_dir=Path(os.path.abspath(os.path.expanduser(args.adapter_dir))),
        base_model_id=args.base_model_id,
        adapter_model_id=args.adapter_model_id,
        base_model_revision=args.base_model_revision,
        max_tokens_cap=args.max_tokens_cap,
        max_memory=_parse_max_memory(args.max_memory_json),
    )
    server = ThreadingHTTPServer((args.host, args.port), make_handler(runtime))
    print(f"[ab_server] listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

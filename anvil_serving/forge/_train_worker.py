"""Isolated ML worker executed inside an external trainer virtual environment.

This module intentionally imports ``torch``, ``transformers``, and ``peft`` only
inside runtime functions called from ``__main__`` so importing any module under
``anvil_serving`` stays strictly stdlib-only.
"""

from __future__ import annotations

import argparse
import gc
import importlib.util
import json
import math
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time
from typing import Any

_DEFAULT_PROMPTS: tuple[dict[str, str], ...] = (
    {
        "id": "anvil_managed_lifecycle",
        "prompt": (
            "In Anvil Serving, how should an operator inspect logs or unload a live "
            "managed model serve instead of using raw docker commands?"
        ),
    },
    {
        "id": "evidence_first",
        "prompt": (
            "When reporting verification and test results after finishing a code "
            "change, what rules govern reporting exact test counts, command outputs, "
            "and failures?"
        ),
    },
)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(
        path,
        json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n",
    )


def _detect_repetition_loop(text: str) -> dict[str, Any]:
    words = text.split()
    max_ngram = 0
    if len(words) >= 6:
        ngrams: dict[tuple[str, ...], int] = {}
        for idx in range(len(words) - 5):
            gram = tuple(words[idx : idx + 6])
            ngrams[gram] = ngrams.get(gram, 0) + 1
        max_ngram = max(ngrams.values(), default=0)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    max_line = 0
    if lines:
        counts: dict[str, int] = {}
        for ln in lines:
            counts[ln] = counts.get(ln, 0) + 1
        max_line = max(counts.values(), default=0)
    return {
        "word_count": len(words),
        "max_6gram_repeat": max_ngram,
        "max_line_repeat": max_line,
        "loop_detected": max_ngram >= 6 or max_line >= 5,
    }


def _load_qwen4_encoder(model_dir: Path, tokenizer: Any) -> tuple[Any, int] | None:
    enc_path = model_dir / "encoding_qwen4.py"
    if not enc_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("qwen4_encoding", str(enc_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    if not hasattr(mod, "Qwen4ChatEncoder"):
        return None
    return mod.Qwen4ChatEncoder(tokenizer), int(getattr(mod, "IGNORE_INDEX", -100))


def _coerce_token_ids(rendered: Any) -> list[int]:
    if isinstance(rendered, dict) or hasattr(rendered, "get"):
        ids = rendered.get("input_ids")
        if ids is not None:
            rendered = ids
    return [int(tok) for tok in rendered]


def _apply_chat_ids(
    tokenizer: Any,
    messages: list[dict[str, Any]],
    *,
    tools: Any,
    add_generation_prompt: bool,
) -> list[int]:
    kwargs: dict[str, Any] = {
        "tokenize": True,
        "add_generation_prompt": add_generation_prompt,
        "return_dict": False,
    }
    if tools:
        kwargs["tools"] = tools
    try:
        rendered = tokenizer.apply_chat_template(messages, **kwargs)
    except TypeError:
        kwargs.pop("return_dict", None)
        if not tools:
            kwargs.pop("tools", None)
        rendered = tokenizer.apply_chat_template(messages, **kwargs)
    return _coerce_token_ids(rendered)


def _preserve_message_fields(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    preserved: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        item: dict[str, Any] = {
            "role": str(msg.get("role") or "user"),
            "content": "" if msg.get("content") is None else str(msg.get("content")),
        }
        for opt_key in ("tool_calls", "tool_call_id", "name", "reasoning_content"):
            if opt_key in msg and msg[opt_key] is not None:
                item[opt_key] = msg[opt_key]
        preserved.append(item)
    return preserved


def _render_generic_chat_tokens(
    tokenizer: Any,
    messages: list[dict[str, Any]],
    tools: Any,
    ignore_index: int,
) -> tuple[list[int], list[int]]:
    clean_msgs = _preserve_message_fields(messages)
    full_ids = _apply_chat_ids(tokenizer, clean_msgs, tools=tools, add_generation_prompt=False)
    labels = [ignore_index] * len(full_ids)

    # Unmask ONLY assistant turn token spans using incremental chat-template prefixes.
    for idx, msg in enumerate(clean_msgs):
        if msg["role"] != "assistant":
            continue
        end_ids = _apply_chat_ids(
            tokenizer, clean_msgs[: idx + 1], tools=tools, add_generation_prompt=False
        )
        end_pos = len(end_ids)
        if full_ids[:end_pos] != end_ids:
            raise ValueError(
                f"chat template tokenization prefix mismatch at message index {idx}"
            )
        if idx == 0:
            start_pos = 0
        else:
            start_ids = _apply_chat_ids(
                tokenizer, clean_msgs[:idx], tools=tools, add_generation_prompt=True
            )
            start_pos = len(start_ids)
            if full_ids[:start_pos] != start_ids:
                # Some templates omit assistant header until assistant turn closes
                prev_ids = _apply_chat_ids(
                    tokenizer, clean_msgs[:idx], tools=tools, add_generation_prompt=False
                )
                if full_ids[: len(prev_ids)] != prev_ids:
                    raise ValueError(
                        f"chat template start prefix mismatch at message index {idx}"
                    )
                start_pos = len(prev_ids)
        if end_pos > start_pos:
            for pos in range(start_pos, min(end_pos, len(full_ids))):
                labels[pos] = full_ids[pos]
    return full_ids, labels


def _microbatch_grad_accum_denom(micro_idx: int, total_examples: int, grad_accum: int) -> int:
    tail_start = (total_examples // grad_accum) * grad_accum
    if micro_idx >= tail_start:
        return total_examples - tail_start
    return grad_accum


def _load_and_tokenize_split(
    jsonl_path: Path,
    tokenizer: Any,
    qwen4_pair: tuple[Any, int] | None,
    max_seq_len: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    ignore_index = qwen4_pair[1] if qwen4_pair is not None else -100
    encoder = qwen4_pair[0] if qwen4_pair is not None else None
    kept: list[dict[str, Any]] = []
    dropped_zero_trainable = 0
    errors: list[str] = []
    truncated = 0
    total_tokens = 0
    trainable_tokens = 0

    with jsonl_path.open("r", encoding="utf-8") as handle:
        for line_no, raw in enumerate(handle, start=1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
                effort = rec.get("reasoning_effort") or "high"
                if effort not in ("xhigh", "high", "low", "off"):
                    effort = "high"
                preserve_thinking = bool(rec.get("preserve_thinking", True))
                tools = rec.get("tools") or None
                if encoder is not None:
                    ids, labels = encoder.render_tokens_and_labels(
                        rec["messages"],
                        tools=tools,
                        reasoning_effort=effort,
                        preserve_thinking=preserve_thinking,
                        add_generation_prompt=False,
                    )
                else:
                    ids, labels = _render_generic_chat_tokens(
                        tokenizer, rec["messages"], tools, ignore_index
                    )
            except Exception as exc:
                errors.append(f"line {line_no}: {exc}")
                continue

            if len(ids) > max_seq_len:
                truncated += 1
                # Prefer keeping a window containing valid shifted loss targets (labels[1:]).
                if any(lbl != ignore_index for lbl in labels[1:max_seq_len]):
                    ids = ids[:max_seq_len]
                    labels = labels[:max_seq_len]
                else:
                    ids = ids[-max_seq_len:]
                    labels = labels[-max_seq_len:]

            n_shifted_train = sum(1 for lbl in labels[1:] if lbl != ignore_index)
            if len(ids) < 2 or n_shifted_train == 0:
                dropped_zero_trainable += 1
                continue

            kept.append(
                {
                    "id": rec.get("id", f"line-{line_no}"),
                    "harness": rec.get("harness", "unknown"),
                    "input_ids": ids,
                    "labels": labels,
                    "n_tokens": len(ids),
                    "n_trainable": n_shifted_train,
                }
            )
            total_tokens += len(ids)
            trainable_tokens += n_shifted_train

    return kept, {
        "source": str(jsonl_path),
        "kept": len(kept),
        "dropped_zero_trainable": dropped_zero_trainable,
        "errors": len(errors),
        "error_samples": errors[:5],
        "truncated": truncated,
        "total_tokens": total_tokens,
        "trainable_tokens": trainable_tokens,
        "avg_seq_len": round(total_tokens / max(1, len(kept)), 1),
        "avg_trainable_len": round(trainable_tokens / max(1, len(kept)), 1),
    }


def _is_qwen4_model_dir(model_dir: Path, family_preset: str) -> bool:
    if family_preset == "qwen4_moe":
        return True
    cfg_path = model_dir / "config.json"
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        archs = raw.get("architectures") or []
        mtype = str(raw.get("model_type") or "").lower()
        return any("Qwen4" in str(a) for a in archs) or "qwen4" in mtype
    return False


def _verify_base_model_revision(model_dir: Path, expected_rev: str | None) -> str | None:
    if not expected_rev:
        return None
    git_dir = model_dir / ".git"
    if git_dir.exists():
        res = subprocess.run(
            ["git", "-C", str(model_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode == 0:
            actual = res.stdout.strip()
            if actual != expected_rev:
                raise RuntimeError(
                    f"base_model_revision mismatch in {model_dir}: expected {expected_rev}, got {actual}"
                )
            return actual
    rev_file = model_dir / "REVISION"
    if rev_file.is_file():
        actual = rev_file.read_text(encoding="utf-8").strip()
        if actual != expected_rev:
            raise RuntimeError(
                f"base_model_revision mismatch in {rev_file}: expected {expected_rev}, got {actual}"
            )
        return actual
    return expected_rev


def _run_worker(spec_path: Path) -> int:
    import torch
    import torch.nn.functional as F
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForCausalLM, AutoTokenizer

    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    model_dir = Path(spec["base_model_path"])
    adapter_dir = Path(spec["adapter_dir"])
    evidence_dir = Path(spec["evidence_dir"])
    train_jsonl = Path(spec["train_jsonl"])
    val_jsonl = Path(spec["val_jsonl"])
    base_model_revision = spec.get("base_model_revision")
    run_id = spec.get("run_id")
    evidence_dir.mkdir(parents=True, exist_ok=True)
    adapter_dir.mkdir(parents=True, exist_ok=True)

    verified_rev = _verify_base_model_revision(model_dir, base_model_revision)
    tok_kwargs: dict[str, Any] = {"trust_remote_code": True}
    if base_model_revision and not (model_dir / ".git").exists():
        tok_kwargs["revision"] = base_model_revision
    tokenizer = AutoTokenizer.from_pretrained(str(model_dir), **tok_kwargs)
    qwen4_pair = _load_qwen4_encoder(model_dir, tokenizer)
    ignore_index = qwen4_pair[1] if qwen4_pair is not None else -100
    max_seq_len = int(spec["max_seq_len"])

    t0 = time.monotonic()
    train_examples, train_stats = _load_and_tokenize_split(
        train_jsonl, tokenizer, qwen4_pair, max_seq_len
    )
    val_examples, val_stats = _load_and_tokenize_split(
        val_jsonl, tokenizer, qwen4_pair, max_seq_len
    )
    tok_summary = {
        "run_id": run_id,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "max_seq_len": max_seq_len,
        "train": train_stats,
        "val": val_stats,
    }
    _atomic_write_json(evidence_dir / "tokenization-summary.json", tok_summary)
    if train_stats["errors"] > 0 or val_stats["errors"] > 0:
        if spec.get("dry_run_tokenize"):
            return 1
        raise RuntimeError(
            f"tokenization failed with errors (train={train_stats['errors']}, val={val_stats['errors']})"
        )
    if spec.get("dry_run_tokenize"):
        return 0 if train_examples and val_examples else 1
    if not train_examples:
        raise RuntimeError("zero trainable examples produced during tokenization")
    if not val_examples:
        raise RuntimeError("zero validation examples produced during tokenization")

    dev_count = torch.cuda.device_count()
    max_mem = None
    if dev_count > 0 and spec.get("max_memory_gib"):
        cap = f"{int(spec['max_memory_gib'])}GiB"
        max_mem = {idx: cap for idx in range(dev_count)}

    model_cls: Any = AutoModelForCausalLM
    if _is_qwen4_model_dir(model_dir, str(spec.get("family_preset") or "")):
        try:
            from transformers import Qwen4MoeForConditionalGeneration

            model_cls = Qwen4MoeForConditionalGeneration
        except ImportError:
            model_cls = AutoModelForCausalLM

    load_kwargs: dict[str, Any] = {"dtype": torch.bfloat16}
    if base_model_revision and not (model_dir / ".git").exists():
        load_kwargs["revision"] = base_model_revision
    if dev_count > 0:
        load_kwargs["device_map"] = "auto"
        if max_mem is not None:
            load_kwargs["max_memory"] = max_mem
    model = model_cls.from_pretrained(str(model_dir), **load_kwargs)
    for param in model.parameters():
        param.requires_grad_(False)
    input_device = model.get_input_embeddings().weight.device

    def _compute_val(val_rows: list[dict[str, Any]]) -> dict[str, Any]:
        model.eval()
        total_nll = 0.0
        total_tok = 0
        per_ex: list[float] = []
        with torch.no_grad():
            for ex in val_rows:
                in_ids = torch.tensor([ex["input_ids"]], dtype=torch.long, device=input_device)
                lbls = torch.tensor([ex["labels"]], dtype=torch.long, device=input_device)
                logits = model(input_ids=in_ids, use_cache=False).logits
                shift_logits = logits[:, :-1, :]
                shift_labels = lbls[:, 1:].to(shift_logits.device)
                n_valid = int((shift_labels != ignore_index).sum().item())
                if n_valid == 0:
                    continue
                nll = F.cross_entropy(
                    shift_logits.reshape(-1, shift_logits.size(-1)).float(),
                    shift_labels.reshape(-1),
                    ignore_index=ignore_index,
                    reduction="sum",
                ).item()
                total_nll += nll
                total_tok += n_valid
                per_ex.append(nll / n_valid)
        if total_tok == 0:
            raise RuntimeError("validation split produced zero trainable shifted tokens")
        mean_loss = total_nll / total_tok
        return {
            "val_examples_scored": len(per_ex),
            "val_trainable_tokens": total_tok,
            "mean_token_loss": round(mean_loss, 6),
            "perplexity": round(math.exp(min(mean_loss, 20.0)), 4),
        }

    def _run_prompts() -> list[dict[str, Any]]:
        model.eval()
        out_rows: list[dict[str, Any]] = []
        raw_eos = tokenizer.eos_token_id
        eos_list = list(raw_eos) if isinstance(raw_eos, (list, tuple)) else ([raw_eos] if raw_eos is not None else [])
        im_end_id = tokenizer.convert_tokens_to_ids("<|im_end|>")
        if isinstance(im_end_id, int) and im_end_id >= 0 and im_end_id not in eos_list:
            eos_list.append(im_end_id)
        pad_id = eos_list[0] if eos_list else 0
        eos_arg: Any = eos_list if len(eos_list) > 1 else (eos_list[0] if eos_list else None)
        max_new_tokens = int(spec["max_new_tokens"])
        for item in _DEFAULT_PROMPTS:
            msgs = [{"role": "user", "content": item["prompt"]}]
            if qwen4_pair is not None:
                enc = qwen4_pair[0]
                p_ids = enc.to_tokens(enc.encode(msgs, add_generation_prompt=True, reasoning_effort="low"))
            else:
                p_ids = _apply_chat_ids(tokenizer, msgs, tools=None, add_generation_prompt=True)
            in_t = torch.tensor([p_ids], dtype=torch.long, device=input_device)
            attn = torch.ones_like(in_t)
            t_p = time.monotonic()
            with torch.no_grad():
                gen = model.generate(
                    input_ids=in_t,
                    attention_mask=attn,
                    max_new_tokens=max_new_tokens,
                    do_sample=False,
                    use_cache=True,
                    eos_token_id=eos_arg,
                    pad_token_id=pad_id,
                )
            new_ids = gen[0, len(p_ids) :].tolist()
            decoded = tokenizer.decode(new_ids, skip_special_tokens=False)
            out_rows.append(
                {
                    "id": item["id"],
                    "prompt_tokens": len(p_ids),
                    "generated_tokens": len(new_ids),
                    "elapsed_s": round(time.monotonic() - t_p, 2),
                    "response": decoded,
                    "repetition": _detect_repetition_loop(decoded),
                }
            )
        return out_rows

    baseline_val = _compute_val(val_examples)
    baseline_prompts = _run_prompts()
    _atomic_write_json(
        evidence_dir / "baseline-eval.json",
        {
            "run_id": run_id,
            "stage": "baseline",
            "val_metrics": baseline_val,
            "prompt_generations": baseline_prompts,
        },
    )

    model.config.use_cache = False
    model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    if hasattr(model, "enable_input_require_grads"):
        model.enable_input_require_grads()

    lora_cfg = LoraConfig(
        r=int(spec["lora_r"]),
        lora_alpha=int(spec["lora_alpha"]),
        lora_dropout=float(spec["lora_dropout"]),
        bias="none",
        task_type="CAUSAL_LM",
        target_modules=spec["target_modules"],
    )
    model = get_peft_model(model, lora_cfg)
    trainable_params = sum(p.numel() for p in model.parameters() if p.requires_grad)
    total_params = sum(p.numel() for p in model.parameters())

    rng = random.Random(int(spec["seed"]))
    epochs = int(spec["epochs"])
    grad_accum = int(spec["grad_accum"])
    steps_per_epoch = math.ceil(len(train_examples) / grad_accum)
    total_opt_steps = max(1, steps_per_epoch * epochs)
    warmup_steps = max(1, int(0.05 * total_opt_steps))
    optimizer = torch.optim.AdamW(
        [p for p in model.parameters() if p.requires_grad],
        lr=float(spec["learning_rate"]),
        weight_decay=float(spec["weight_decay"]),
    )

    def _lr_lambda(step: int) -> float:
        if step < warmup_steps:
            return float(step + 1) / float(warmup_steps)
        prog = float(step - warmup_steps) / float(max(1, total_opt_steps - warmup_steps))
        return max(0.1, 0.5 * (1.0 + math.cos(math.pi * prog)))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, _lr_lambda)
    model.train()
    train_t0 = time.monotonic()
    opt_step = 0
    step_logs: list[dict[str, Any]] = []
    all_opt_losses: list[float] = []
    accum_loss = 0.0
    accum_count = 0
    optimizer.zero_grad(set_to_none=True)

    for _epoch in range(epochs):
        order = list(range(len(train_examples)))
        rng.shuffle(order)
        for micro_idx, ex_idx in enumerate(order):
            ex = train_examples[ex_idx]
            in_ids = torch.tensor([ex["input_ids"]], dtype=torch.long, device=input_device)
            lbls = torch.tensor([ex["labels"]], dtype=torch.long, device=input_device)
            logits = model(input_ids=in_ids, use_cache=False).logits
            shift_labels = lbls[:, 1:].to(logits.device)
            n_valid = int((shift_labels != ignore_index).sum().item())
            if n_valid > 0:
                loss = F.cross_entropy(
                    logits[:, :-1, :].reshape(-1, logits.size(-1)).float(),
                    shift_labels.reshape(-1),
                    ignore_index=ignore_index,
                )
                loss_val = float(loss.detach().item())
                if not math.isfinite(loss_val):
                    raise RuntimeError(f"non-finite training loss encountered: {loss_val}")
                denom = _microbatch_grad_accum_denom(micro_idx, len(order), grad_accum)
                (loss / denom).backward()
                accum_loss += loss_val
                accum_count += 1

            is_last = (micro_idx + 1) == len(order)
            if ((micro_idx + 1) % grad_accum == 0) or is_last:
                if accum_count > 0:
                    grad_norm = torch.nn.utils.clip_grad_norm_(
                        [p for p in model.parameters() if p.requires_grad], 1.0
                    )
                    optimizer.step()
                    scheduler.step()
                    optimizer.zero_grad(set_to_none=True)
                    opt_step += 1
                    mean_loss = accum_loss / accum_count
                    all_opt_losses.append(mean_loss)
                    accum_loss = 0.0
                    accum_count = 0
                    if opt_step == 1 or opt_step % 20 == 0 or opt_step == total_opt_steps:
                        step_logs.append(
                            {
                                "opt_step": opt_step,
                                "total_opt_steps": total_opt_steps,
                                "loss": round(mean_loss, 5),
                                "grad_norm": round(float(grad_norm), 4),
                                "lr": round(scheduler.get_last_lr()[0], 8),
                                "elapsed_s": round(time.monotonic() - train_t0, 1),
                            }
                        )

    train_elapsed = round(time.monotonic() - train_t0, 2)
    model.gradient_checkpointing_disable()
    model.config.use_cache = True
    model.eval()
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()

    post_val = _compute_val(val_examples)
    post_prompts = _run_prompts()
    _atomic_write_json(
        evidence_dir / "post-lora-eval.json",
        {
            "run_id": run_id,
            "stage": "post_lora",
            "val_metrics": post_val,
            "prompt_generations": post_prompts,
        },
    )

    metrics_payload: dict[str, Any] = {
        "run_id": run_id,
        "base_model_path": str(model_dir),
        "base_model_revision": verified_rev or base_model_revision,
        "dataset_manifest_sha256": spec["dataset_manifest_sha256"],
        "family_preset": spec["family_preset"],
        "max_seq_len": max_seq_len,
        "epochs": epochs,
        "grad_accum": grad_accum,
        "learning_rate": float(spec["learning_rate"]),
        "lora_r": int(spec["lora_r"]),
        "lora_alpha": int(spec["lora_alpha"]),
        "train_examples": len(train_examples),
        "val_examples": len(val_examples),
        "train_truncated": train_stats["truncated"],
        "val_truncated": val_stats["truncated"],
        "trainable_params": trainable_params,
        "total_params": total_params,
        "trainable_pct": round(100.0 * trainable_params / max(1, total_params), 4),
        "optimizer_steps": opt_step,
        "initial_step_loss": round(all_opt_losses[0], 5) if all_opt_losses else None,
        "final_20step_avg_loss": (
            round(sum(all_opt_losses[-20:]) / len(all_opt_losses[-20:]), 5)
            if all_opt_losses
            else None
        ),
        "baseline_val": baseline_val,
        "post_val": post_val,
        "elapsed_s": train_elapsed,
        "step_logs": step_logs,
    }
    # Validate metrics JSON (allow_nan=False) BEFORE persisting adapter weights on disk.
    _atomic_write_json(evidence_dir / "training-metrics.json", metrics_payload)
    model.save_pretrained(str(adapter_dir))
    tokenizer.save_pretrained(str(adapter_dir))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="_train_worker")
    parser.add_argument("--spec-json", required=True)
    args = parser.parse_args(argv)
    return _run_worker(Path(args.spec_json))


if __name__ == "__main__":
    raise SystemExit(main())

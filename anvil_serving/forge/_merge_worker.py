"""Isolated offline LoRA weight-merge worker (``PeftModel.merge_and_unload()``).

Top-level imports are strictly Python stdlib; ``torch``, ``transformers``, and
``peft`` are imported only inside :func:`_run_merge` when invoked under the
configured external ``trainer_python`` environment.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Mapping


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant is not allowed: {token}")


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _resolve_git_ref(git_dir: Path, ref_name: str) -> str | None:
    loose = git_dir / ref_name
    if loose.is_file():
        text = loose.read_text(encoding="utf-8").strip()
        if text:
            return text
    packed = git_dir / "packed-refs"
    if packed.is_file():
        for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("^"):
                continue
            parts = s.split(None, 1)
            if len(parts) == 2 and parts[1].strip() == ref_name:
                return parts[0].strip()
    return None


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
    git_dir = model_dir / ".git"
    git_head = git_dir / "HEAD"
    if git_head.is_file():
        head_text = git_head.read_text(encoding="utf-8").strip()
        if head_text.startswith("ref: "):
            resolved_ref = _resolve_git_ref(git_dir, head_text[5:].strip())
            if resolved_ref:
                observed.append(resolved_ref)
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


def _from_pretrained_with_dtype(loader: Any, model_dir: Path, kwargs: Mapping[str, Any]) -> Any:
    try:
        return loader.from_pretrained(str(model_dir), **kwargs)
    except TypeError:
        if "dtype" not in kwargs:
            raise
        legacy = dict(kwargs)
        legacy["torch_dtype"] = legacy.pop("dtype")
        return loader.from_pretrained(str(model_dir), **legacy)


def _run_merge(spec: Mapping[str, Any]) -> dict[str, Any]:
    import torch  # noqa: PLC0415
    from peft import PeftModel  # noqa: PLC0415
    from transformers import AutoModelForCausalLM, AutoTokenizer  # noqa: PLC0415

    t0 = time.monotonic()
    run_id = str(spec["run_id"])
    base_dir = Path(str(spec["base_model_path"]))
    adapter_dir = Path(str(spec["adapter_dir"]))
    merged_dir = Path(str(spec["merged_output_dir"]))
    metrics_path = Path(str(spec["metrics_path"]))
    expected_rev = spec.get("base_model_revision")

    if not base_dir.is_dir():
        raise FileNotFoundError(f"base_model_path directory not found: {base_dir}")
    if not adapter_dir.is_dir():
        raise FileNotFoundError(f"adapter_dir directory not found: {adapter_dir}")
    _verify_base_model_revision(base_dir, str(expected_rev) if expected_rev is not None else None)

    is_qwen4 = _is_qwen4_model_dir(base_dir)
    has_cuda = bool(torch.cuda.is_available() and torch.cuda.device_count() > 0)
    effective_dtype = torch.bfloat16 if has_cuda else torch.float32
    load_kwargs: dict[str, Any] = {
        "dtype": effective_dtype,
        "trust_remote_code": True,
    }
    if has_cuda:
        load_kwargs["device_map"] = "auto"

    tokenizer = AutoTokenizer.from_pretrained(str(base_dir), trust_remote_code=True)
    base_model = None
    if is_qwen4:
        try:
            from transformers import Qwen4MoeForConditionalGeneration  # noqa: PLC0415

            q_kwargs = {k: v for k, v in load_kwargs.items() if k != "trust_remote_code"}
            base_model = _from_pretrained_with_dtype(
                Qwen4MoeForConditionalGeneration, base_dir, q_kwargs
            )
        except ImportError:
            base_model = None
    if base_model is None:
        base_model = _from_pretrained_with_dtype(AutoModelForCausalLM, base_dir, load_kwargs)

    peft_model = PeftModel.from_pretrained(base_model, str(adapter_dir))
    merged = peft_model.merge_and_unload()

    merged_dir.mkdir(parents=True, exist_ok=True)
    merged.save_pretrained(str(merged_dir), safe_serialization=True)
    tokenizer.save_pretrained(str(merged_dir))

    output_files = sorted(
        p.relative_to(merged_dir).as_posix() for p in merged_dir.rglob("*") if p.is_file()
    )
    total_params = sum(p.numel() for p in merged.parameters())
    metrics = {
        "schema_version": "anvil.forge.merge-metrics/v1",
        "run_id": run_id,
        "ok": True,
        "effective_dtype": str(effective_dtype),
        "completed_at_utc": _utc_now_iso(),
        "elapsed_s": round(time.monotonic() - t0, 3),
        "total_params": int(total_params),
        "output_file_count": len(output_files),
        "output_files": output_files,
    }
    _atomic_write_json(metrics_path, metrics)
    return metrics


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated PEFT adapter merge worker.")
    parser.add_argument("--spec", required=True, help="JSON worker specification file.")
    args = parser.parse_args(argv)
    spec_path = Path(os.path.abspath(os.path.expanduser(args.spec)))
    spec = json.loads(
        spec_path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant
    )
    if not isinstance(spec, dict):
        raise SystemExit("worker spec must decode to a JSON object")
    _run_merge(spec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Explicit local comparison of the incumbent and experimental context strategies."""

import argparse
import json
import sys
import time
from pathlib import Path

from .context_gateway import _private, _request, _unique_object, _upstream_secret


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--collection", required=True)
    parser.add_argument("--question", required=True)
    parser.add_argument("--candidate", choices=("v3", "v4"), default="v3")
    parser.add_argument("--confirm", action="store_true")
    args = parser.parse_args(argv)
    try:
        if not Path(args.config).is_absolute():
            raise ValueError
        original = _private(args.config)
        config = json.loads(original, object_pairs_hook=_unique_object)
        ports = [config[key] for key in ("listen_port", "router_port", "counter_port")]
        if (
            not all(type(port) is int and 1024 <= port <= 65535 for port in ports)
            or len(set(ports)) != 3
        ):
            raise ValueError
        if (
            type(config["expires"]) is not int
            or not time.time() < config["expires"] <= time.time() + 86400
        ):
            raise ValueError
        if not all(Path(config[key]).is_absolute() for key in ("access_file", "router_env_file")):
            raise ValueError
        access = _private(config["access_file"]).decode().strip()
        upstream = _upstream_secret(config)
        entry = config["collections"][args.collection]
        revision = entry["revision"]
        alias = config["alias"]
        if (
            not all(
                isinstance(value, str) and value.strip()
                for value in (access, upstream, revision, alias, args.question)
            )
            or access == upstream
            or len(access) < 32
        ):
            raise ValueError
        if len(args.question.encode("utf-8")) > 8192:
            raise ValueError
        if not args.confirm:
            print(
                json.dumps(
                    {
                        "applied": False,
                        "collection": args.collection,
                        "strategies": ["incumbent", "v1", args.candidate],
                    }
                )
            )
            return 0
        chat = {
            "model": alias,
            "messages": [{"role": "user", "content": args.question}],
            "max_tokens": 32768,
            "temperature": 0,
            "stream": False,
        }
        results = []
        for strategy in ("incumbent", "v1", args.candidate):
            if (
                _private(args.config) != original
                or time.time() >= config["expires"]
                or _private(config["access_file"]).decode().strip() != access
                or _upstream_secret(config) != upstream
            ):
                raise ValueError
            body = (
                chat
                if strategy == "incumbent"
                else {
                    "collection": args.collection,
                    "revision": revision,
                    "strategy": strategy,
                    "chat": chat,
                }
            )
            port = config["router_port"] if strategy == "incumbent" else config["listen_port"]
            path = (
                "/v1/chat/completions"
                if strategy == "incumbent"
                else "/v1/context/chat/completions"
            )
            started = time.monotonic()
            response = _request(
                port,
                path,
                json.dumps(body).encode(),
                upstream if strategy == "incumbent" else access,
            )
            elapsed = time.monotonic() - started
            answer = response["choices"][0]["message"]["content"]
            usage = response["usage"]
            if not isinstance(answer, str) or not isinstance(usage, dict):
                raise ValueError
            answer = answer.replace(access, "[redacted]").replace(upstream, "[redacted]")
            safe_usage = {
                key: usage[key]
                for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                if type(usage.get(key)) is int and usage[key] >= 0
            }
            results.append(
                {
                    "strategy": strategy,
                    "answer": answer[:16384],
                    "answer_truncated": len(answer) > 16384,
                    "usage": safe_usage,
                    "seconds": round(elapsed, 3),
                }
            )
        print(json.dumps({"applied": True, "results": results, "note": "Quality is not graded."}))
        return 0
    except Exception:
        print("context comparison failed", file=sys.stderr)
        return 1

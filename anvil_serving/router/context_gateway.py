"""Experimental single-principal context gateway. Never registers a live router route."""

import argparse
import http.client
import json
import os
import shlex
import stat
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from anvil_serving.context.authority import Authority, Caller, Destination, Grant
from anvil_serving.context.client import TurnLedger
from anvil_serving.context.export import Collection, ContextError, canonical, digest, preview
from anvil_serving.context.packing import Counter, prepare
from anvil_serving.context.search import search

from .backends.relay import RelayBackend
from .config import Tier
from .context_lab import _MAX_BODY, _invalid_constant, _unique_object, create_server
from .dialects.openai import OpenAIDialect

_JSON = {"Content-Type": "application/json"}
_CALLER = Caller("local-lab", "experiment", True)
_CONTEXT = "/v1/context/chat/completions"
_CHAT = "/v1/chat/completions"


def _private(path):
    """Validate the same descriptor we read, even if a path is replaced."""
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise ContextError("unsupported_platform")
    limit = 2**20
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            meta = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(meta.st_mode)
                or meta.st_mode & 0o077
                or meta.st_uid != os.getuid()
                or meta.st_size > limit
            ):
                raise ContextError("unprotected_file")
            raw = stream.read(limit + 1)
            if len(raw) != meta.st_size:
                raise ContextError("unprotected_file")
            return raw
    except OSError:
        raise ContextError("unprotected_file") from None


def _upstream_secret(config):
    lines = _private(config["router_env_file"]).decode().splitlines()
    values = [
        shlex.split(line.split("=", 1)[1])
        for line in lines
        if line.startswith("ANVIL_ROUTER_TOKEN=")
    ]
    if len(values) != 1 or len(values[0]) != 1 or not values[0][0]:
        raise ContextError("invalid_credential")
    return values[0][0]


def _request(port, path, body=None, token=None):
    headers = dict(_JSON)
    if token:
        headers["Authorization"] = "Bearer " + token
    conn = http.client.HTTPConnection(
        "127.0.0.1", port, timeout=630 if path in (_CHAT, _CONTEXT) else 10
    )
    try:
        conn.request("GET" if body is None else "POST", path, body, headers)
        response = conn.getresponse()
        raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ContextError("upstream")
        if response.status != 200:
            raise ContextError("busy" if response.status == 429 else "upstream")
        try:
            return json.loads(raw, object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            raise ContextError("upstream") from None
    finally:
        conn.close()


def _chat_valid(chat, alias):
    if not isinstance(chat, dict) or set(chat) - {
        "model",
        "messages",
        "max_tokens",
        "temperature",
        "stream",
    }:
        return False
    messages = chat.get("messages")
    return (
        chat.get("model") == alias
        and type(chat.get("max_tokens")) is int
        and 1 <= chat["max_tokens"] <= 32768
        and chat.get("stream", False) is False
        and type(chat.get("temperature")) in (int, float)
        and chat["temperature"] == 0
        and isinstance(messages, list)
        and 1 <= len(messages) <= 128
        and all(
            isinstance(m, dict)
            and set(m) == {"role", "content"}
            and m["role"] in ("system", "user", "assistant")
            and (i == 0 or m["role"] != "system")
            and isinstance(m["content"], str)
            and m["content"].strip()
            for i, m in enumerate(messages)
        )
        and messages[-1]["role"] == "user"
    )


def render_recording_chat(chat, *, served_model):
    """Dry-render the synthetic streaming tier without opening a transport."""
    if chat.get("stream") is not True:
        raise ContextError("unsupported_chat")
    tier = Tier(
        id="recorder",
        base_url="http://127.0.0.1:1/v1",
        dialect="openai",
        context_limit=65536,
        privacy="local",
        tool_support=True,
        auth_env="",
        model=served_model,
    )
    body = RelayBackend(tier, env={})._build_body(OpenAIDialect().parse_request(chat))
    body.update(stream=True, stream_options={"include_usage": True})
    return json.dumps(body, allow_nan=False).encode()


def prepare_recording_request(raw, permit, counter, *, resolve, cancelled=lambda: False):
    """Offline comparison only. No listener, admission, dispatch or tool execution."""
    if type(raw) is not bytes or len(raw) > _MAX_BODY:
        raise ContextError("invalid_request")
    try:
        doc = json.loads(
            raw.decode(), object_pairs_hook=_unique_object, parse_constant=_invalid_constant
        )
    except (ValueError, RecursionError):
        raise ContextError("invalid_request") from None
    if (
        not isinstance(doc, dict)
        or set(doc) != {"version", "collection", "revision", "hints", "chat"}
        or type(doc["version"]) is not int
        or doc["version"] != 1
        or not isinstance(doc["chat"], dict)
        or not isinstance(doc["chat"].get("messages"), list)
        or not isinstance(doc["hints"], list)
    ):
        raise ContextError("invalid_request")
    permit.check()
    grant = permit.grant
    destination = grant.destination
    chat = doc["chat"]
    if (
        destination.endpoint != "context-recorder"
        or not grant.caller.scoped_context_read
        or doc["collection"] != grant.collection
        or doc["revision"] != grant.revision
        or chat.get("model") != destination.alias
    ):
        raise ContextError("denied")
    ledger = TurnLedger(
        permit,
        counter,
        resolve=resolve,
        served_model=destination.model_revision,
        cancelled=cancelled,
        render=lambda chat: render_recording_chat(chat, served_model=destination.model_revision),
    )
    turn = ledger.prepare(
        chat,
        user_index=len(chat["messages"]) - 1,
        lookup=lambda question: search(permit, question, hints=doc["hints"], cancelled=cancelled),
    )
    return ledger, turn


class Gateway:
    def __init__(self, config_path, *, activate=False):
        self.path = Path(config_path)
        self.original = _private(self.path)
        cfg = self.config = json.loads(self.original, object_pairs_hook=_unique_object)
        self.access = _private(cfg["access_file"]).decode().strip()
        self.token = _upstream_secret(cfg)
        ports = [cfg[key] for key in ("listen_port", "router_port", "counter_port")]
        if not (
            len(set(ports)) == 3
            and all(type(p) is int and 1024 <= p <= 65535 for p in ports)
            and self.access != self.token
            and len(self.access) >= 32
            and type(cfg["expires"]) is int
            and time.time() < cfg["expires"] <= time.time() + 86400
            and type(cfg["limit"]) is int
            and cfg["limit"] > 128
            and isinstance(cfg["collections"], dict)
            and 1 <= len(cfg["collections"]) <= 8
            and all(
                isinstance(cfg[k], str) and cfg[k]
                for k in ("alias", "route_revision", "model_revision", "served_model")
            )
        ):
            raise ContextError("invalid_config")
        self.destination = Destination(
            cfg["alias"],
            cfg["route_revision"],
            "context-lab",
            cfg["model_revision"],
            cfg["served_model"],
            "native",
        )
        self.authorities = {}
        self._cleanup = ExitStack()
        self._close_lock = threading.Lock()
        self.committed = False
        self.builds = []
        self.slots = threading.BoundedSemaphore(2)
        self.closed = threading.Event()
        self.counter = Counter(self.destination, "native", cfg["limit"], self.count, ("<|", "<｜"))
        try:
            self._stage_collections(activate)
        except BaseException:
            self.close()
            raise

    def _stage_collections(self, activate):
        cfg = self.config
        total = 0
        for name, entry in cfg["collections"].items():
            root = Path(entry["root"])
            if not root.is_absolute():
                raise ContextError("invalid_root")
            snapshot = preview(
                root,
                collection=name,
                revision=entry["revision"],
                epoch=entry["epoch"],
                destination="context-lab",
                reviewed=entry["reviewed"],
            )
            total += sum(map(len, snapshot.files.values()))
            if snapshot.sha256 != entry["manifest"] or total > 8 * 1024 * 1024:
                raise ContextError("approval_mismatch")
            if not activate:
                continue
            # The foreground lab keeps immutable owners in memory. Stage their
            # receipts privately until every index, binding and listener is ready.
            with tempfile.TemporaryDirectory() as staging:
                owner = Collection(Path(staging), name)
                self._cleanup.callback(owner.deactivate)
                owner.activate(snapshot, approved_sha256=entry["manifest"])
            grant = Grant(
                _CALLER,
                self.destination,
                name,
                snapshot.revision,
                snapshot.sha256,
                snapshot.epoch,
                frozenset(snapshot.files),
                cfg["expires"],
            )
            authority = Authority(owner, field_index=True)
            self._cleanup.callback(authority.replace, None)
            start = time.perf_counter()
            authority.replace(grant)
            self.builds.append(
                dict(
                    collection=name,
                    strategies=["v1", "v3", "v4"],
                    seconds=time.perf_counter() - start,
                )
            )
            for strategy in ("v1", "v3", "v4"):
                self.authorities[name, strategy] = authority

    def commit_epochs(self):
        """Publish all receipts together after binding, before handling any request."""
        import fcntl

        if not self.authorities or self.committed:
            raise ContextError("invalid_activation")
        directory = self.path.parent / "epochs"
        directory.mkdir(mode=0o700, exist_ok=True)
        ledger = directory / ".committed"
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ContextError("unprotected_file")
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            receipts = (
                json.loads(_private(ledger), object_pairs_hook=_unique_object)
                if os.path.lexists(ledger)
                else {}
            )
            if not isinstance(receipts, dict):
                raise ContextError("invalid_receipt")
            for name, entry in self.config["collections"].items():
                previous = receipts[name]["epoch"] if name in receipts else 0
                legacy = directory / (name + ".json")
                older = (
                    json.loads(_private(legacy), object_pairs_hook=_unique_object)["epoch"]
                    if os.path.lexists(legacy)
                    else 0
                )
                if (
                    type(previous) is not int
                    or type(older) is not int
                    or entry["epoch"] <= max(previous, older)
                ):
                    raise ContextError("approval_mismatch")
                receipts[name] = dict(epoch=entry["epoch"], digest=entry["manifest"])
            data = canonical(receipts)
            if len(data) > 2**20:
                raise ContextError("invalid_receipt")
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as staged:
                path = Path(staged.name)
                try:
                    staged.write(data)
                    staged.flush()
                    os.fsync(staged.fileno())
                    if not self.armed():
                        raise ContextError("denied")
                    os.replace(path, ledger)
                    os.fsync(descriptor)
                finally:
                    path.unlink(missing_ok=True)
            self.committed = True
        finally:
            os.close(descriptor)

    def armed(self):
        try:
            return (
                not self.closed.is_set()
                and time.time() < self.config["expires"]
                and _private(self.path) == self.original
                and _private(self.config["access_file"]).decode().strip() == self.access
                and _upstream_secret(self.config) == self.token
            )
        except (ValueError, OSError):
            return False

    def close(self):
        with self._close_lock:
            self.closed.set()
            self.counter.quarantined = True
            self.authorities.clear()
            self._cleanup.close()

    def verify(self):
        if not self.armed():
            raise ContextError("denied")
        cfg = self.config
        status = _request(cfg["router_port"], "/v1/router/routes/status", token=self.token)
        runtime = status["runtime"]
        if (
            status["state"] != "complete"
            or status["publish_pending"]
            or runtime["holds"]
            or str(runtime["route_revision"]) + ":" + runtime["effective_route_sha256"]
            != cfg["route_revision"]
        ):
            raise ContextError("binding_changed")
        self.verify_counter()

    def verify_counter(self):
        if not self.armed():
            raise ContextError("denied")
        cfg = self.config
        models = _request(cfg["counter_port"], "/v1/models")["data"]
        if (
            len(models) != 1
            or models[0]["id"] != cfg["served_model"]
            or models[0]["max_model_len"] != cfg["limit"]
        ):
            raise ContextError("binding_changed")
        if not self.armed():
            raise ContextError("denied")

    def count(self, body):
        self.verify_counter()
        doc = json.loads(body)
        cfg = self.config
        payload = canonical(dict(model=cfg["served_model"], messages=doc["messages"]))
        response = _request(cfg["counter_port"], "/tokenize", payload)
        if (
            not isinstance(response, dict)
            or type(response.get("count")) is not int
            or response["count"] <= 0
            or not isinstance(response.get("tokens"), list)
            or response["count"] != len(response["tokens"])
            or response.get("max_model_len") != cfg["limit"]
        ):
            self.counter.quarantined = True
            raise ContextError("invalid_count")
        return response["count"]

    def send(self, body):
        self.verify()
        return self.counter.dispatch(
            body, lambda data: _request(self.config["router_port"], _CHAT, data, self.token)
        )

    def dispatch(self, path, raw):
        if self.closed.is_set():
            return 403, b"", {}
        if not self.committed:
            return 503, b"", {}
        if not self.slots.acquire(blocking=False):
            return 429, b"", {}
        try:
            try:
                doc = json.loads(raw.decode(), object_pairs_hook=_unique_object)
            except (ValueError, RecursionError):
                return 400, b"", {}
            return self._dispatch(path, doc)
        except ContextError as exc:
            status = {
                "denied": 403,
                "inactive": 403,
                "missing": 422,
                "busy": 429,
                "deadline": 504,
                "binding_changed": 409,
                "no_fit": 413,
                "upstream": 502,
                "invalid_count": 502,
                "negative_delta": 502,
                "unsupported_counter": 502,
            }.get(str(exc), 400)
            return status, b"", {}
        except (
            ValueError,
            OSError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
            RecursionError,
            http.client.HTTPException,
        ):
            return 502, b"", {}
        finally:
            self.slots.release()

    def _dispatch(self, path, doc):
        if path not in (_CHAT, _CONTEXT) or not isinstance(doc, dict):
            return 400, b"", {}
        chat = doc.get("chat") if path == _CONTEXT else doc
        if not _chat_valid(chat, self.destination.alias):
            return 400, b"", {}
        try:
            for message in chat["messages"]:
                message["content"].encode()
        except UnicodeEncodeError:
            return 400, b"", {}
        headers = dict(_JSON)
        if path == _CHAT:
            original = canonical(chat)
            self.verify()
            tokens = self.counter.measure(original)
            if tokens + chat["max_tokens"] + 128 > self.counter.limit:
                raise ContextError("no_fit")
            result = self.send(original)
        else:
            if set(doc) != {"collection", "revision", "strategy", "chat"}:
                return 400, b"", {}
            if not all(isinstance(doc[k], str) for k in ("collection", "strategy", "revision")):
                return 400, b"", {}
            key = doc["collection"], doc["strategy"]
            authority = self.authorities.get(key)
            if not authority:
                return 403, b"", {}
            permit = authority.bind(_CALLER, self.destination, doc["collection"])
            if permit.grant.revision != doc["revision"]:
                return 409, b"", {}
            self.verify()

            def lookup(question):
                start = time.perf_counter()
                found = search(permit, question, strategy=doc["strategy"])
                headers["X-Anvil-Lookup-Us"] = str(round((time.perf_counter() - start) * 1e6))
                return found

            packed = prepare(chat, permit, self.counter, lookup)
            headers["X-Anvil-Context-Tokens"] = str(packed.final - packed.base)
            headers["X-Anvil-Context-Count"] = str(len(packed.records))
            headers["X-Anvil-Context-Digest"] = digest(packed.body)
            headers["X-Anvil-Index-Builds"] = str(authority.index_stats["builds"])
            self.verify()
            result = packed.dispatch(
                self.destination,
                lambda body: _request(self.config["router_port"], _CHAT, body, self.token),
            )
            tokens = packed.final
        usage = result.get("usage") if isinstance(result, dict) else None
        reported = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        if type(reported) is not int or reported != tokens:
            self.counter.quarantined = True
            raise ContextError("invalid_count")
        if not self.armed():
            raise ContextError("denied")
        return 200, canonical(result), headers


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--confirm", action="store_true")
    args = parser.parse_args(argv)
    try:
        return _run(args)
    except (
        ValueError,
        OSError,
        KeyError,
        IndexError,
        AttributeError,
        TypeError,
        RecursionError,
        OverflowError,
        http.client.HTTPException,
    ):
        print(
            "Context lab unavailable. Check the protected configuration, bindings and listener.",
            file=sys.stderr,
        )
        return 1


def _run(args):
    gateway = Gateway(args.config, activate=args.confirm)
    cfg = gateway.config
    if not args.confirm:
        print(
            json.dumps(
                dict(applied=False, port=cfg["listen_port"], collections=list(cfg["collections"]))
            )
        )
        return 0
    try:
        gateway.verify()
        with create_server(cfg["listen_port"], gateway.access, gateway.dispatch) as server:
            server.timeout = 1
            gateway.commit_epochs()
            print(
                json.dumps(dict(applied=True, port=server.server_port, builds=gateway.builds)),
                flush=True,
            )
            while gateway.armed():
                server.handle_request()
    except KeyboardInterrupt:
        pass
    finally:
        gateway.close()
    return 0

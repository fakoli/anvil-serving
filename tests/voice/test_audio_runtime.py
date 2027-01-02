"""The managed MLX Audio launcher gates real preload and cleans up its broker."""
import asyncio
from contextlib import asynccontextmanager
import importlib
import json
import queue
import sys
import threading
import types

import pytest


COMMIT = "70f4add32911bab6f869b824864ad9f1e24dcb97"


def runtime():
    return importlib.import_module("anvil_serving.voice.audio_runtime")


def snapshot(tmp_path):
    path = tmp_path / "hub" / "models--org--audio" / "snapshots" / ("a" * 40)
    blobs = path.parent.parent / "blobs"
    blobs.mkdir(parents=True)
    path.mkdir(parents=True)
    (blobs / ("b" * 40)).write_text('{"model_type":"qwen3_tts"}')
    (blobs / ("c" * 64)).write_bytes(b"synthetic weights")
    (path / "config.json").symlink_to("../../blobs/" + "b" * 40)
    (path / "model.safetensors").symlink_to("../../blobs/" + "c" * 64)
    return path


class Distribution:
    version = "0.5.8"
    def read_text(self, name):
        assert name == "direct_url.json"
        return json.dumps({"url": "https://github.com/Blaizzy/mlx-audio", "vcs_info": {
            "vcs": "git", "commit_id": COMMIT}})


def upstream(*, fail_load=False, missing_metadata=False, loaded_model=None, after_load=None):
    events = []
    class Provider:
        def __init__(self):
            self.models = {}
            self.lock = asyncio.Lock()
        def load_model(self, name):
            events.append(("load", threading.get_ident(), name))
            if fail_load:
                raise RuntimeError("synthetic load failure")
            if name not in self.models:
                self.models[name] = object() if loaded_model is None else loaded_model
            return self.models[name]
        async def get_available_models(self):
            return [] if missing_metadata else list(self.models)
        async def remove_model(self, name):
            self.models.pop(name, None)
            return True
    module = types.SimpleNamespace(ModelProvider=Provider, model_provider=Provider(),
                                   INFERENCE_BROKER=None, events=events,
                                   app=types.SimpleNamespace(router=types.SimpleNamespace()))
    class Broker:
        def __init__(self):
            self.stopped = False
        def submit(self, **kwargs):
            result = queue.Queue()
            cancel = threading.Event()
            def worker():
                try:
                    assert kwargs == {"endpoint_kind": "model-load", "model_name": kwargs["model_name"], "payload": None}
                    loaded = module.model_provider.load_model(kwargs["model_name"])
                    if after_load is not None:
                        after_load(loaded)
                except Exception as exc:
                    result.put(types.SimpleNamespace(kind="error", error=exc))
                result.put(types.SimpleNamespace(kind="done"))
            thread = threading.Thread(target=worker)
            thread.start()
            thread.join()
            return types.SimpleNamespace(result_queue=result, cancel=cancel.set)
        def stop_and_join(self):
            self.stopped = True
            events.append("stopped")
    def broker():
        if module.INFERENCE_BROKER is None:
            module.INFERENCE_BROKER = Broker()
        return module.INFERENCE_BROKER
    @asynccontextmanager
    async def lifespan(app):
        events.append("upstream_start")
        try:
            yield
        finally:
            if module.INFERENCE_BROKER is not None:
                module.INFERENCE_BROKER.stop_and_join()
                module.INFERENCE_BROKER = None
            events.append("upstream_shutdown")
    module.get_inference_broker = broker
    module.app_lifespan = lifespan
    module.app.router.lifespan_context = lifespan
    return module


def test_normal_operator_import_does_not_import_optional_engine():
    before = set(sys.modules)
    runtime()
    assert not {"mlx", "mlx.core", "mlx_audio", "uvicorn", "fastapi"} & (set(sys.modules) - before)


def test_runtime_pin_requires_exact_version_and_direct_git_commit():
    runtime().verify_runtime_pin("0.5.8", COMMIT, _distribution=lambda name: Distribution())
    for dist in [types.SimpleNamespace(version="0.5.7", read_text=lambda name: Distribution().read_text(name)),
                 types.SimpleNamespace(version="0.5.8", read_text=lambda name: None),
                 types.SimpleNamespace(version="0.5.8", read_text=lambda name: json.dumps({"vcs_info": {"vcs": "git", "commit_id": "a" * 40}}))]:
        with pytest.raises(runtime().AudioRuntimeError):
            runtime().verify_runtime_pin("0.5.8", COMMIT, _distribution=lambda name: dist)
    with pytest.raises(runtime().AudioRuntimeError, match="reviewed"):
        runtime().verify_runtime_pin("0.5.8", "a" * 40, _distribution=lambda name: Distribution())


def test_second_reviewed_pin_is_accepted_only_as_its_exact_pair(monkeypatch):
    new_commit = "602f00a469c025b8f48d6d95565f593aa49e12b6"
    dist = types.SimpleNamespace(version="0.6.10", read_text=lambda name: json.dumps({
        "url": "https://github.com/Blaizzy/mlx-audio.git",
        "vcs_info": {"vcs": "git", "commit_id": new_commit}}))
    assert runtime().verify_runtime_pin("0.6.10", new_commit, _distribution=lambda name: dist)["version"] == "0.6.10"
    # Versions and commits never cross between reviewed pairs.
    for version, commit in [("0.6.10", COMMIT), ("0.5.8", new_commit)]:
        with pytest.raises(runtime().AudioRuntimeError, match="reviewed"):
            runtime().verify_runtime_pin(version, commit, _distribution=lambda name: dist)
    # Memory controls check the MLX release reviewed for the selected pin.
    monkeypatch.setattr(runtime().importlib.metadata, "version", lambda name: "0.32.5")
    runtime()._verify_memory_runtime(runtime().REVIEWED_PINS[("0.6.10", new_commit)])
    with pytest.raises(runtime().AudioRuntimeError, match="0.32.3"):
        runtime()._verify_memory_runtime()


def test_runtime_shutdown_requested_during_preload_cancels_and_cleans_worker(tmp_path):
    module = upstream()
    def pending(**kwargs):
        handle = types.SimpleNamespace(result_queue=queue.Queue(), cancel=lambda: module.events.append("cancelled"))
        return handle
    broker = module.get_inference_broker()
    broker.submit = pending
    module.INFERENCE_BROKER = None
    def start_broker():
        module.INFERENCE_BROKER = broker
        return broker
    module.get_inference_broker = start_broker
    app = runtime().prepare_app(module, str(snapshot(tmp_path)), startup_timeout=1,
                                stop_requested=lambda: True)
    async def check():
        with pytest.raises(runtime().AudioRuntimeError, match="shutdown"):
            async with app.router.lifespan_context(app):
                pytest.fail("startup survived requested shutdown")
    asyncio.run(check())
    assert module.events[-3:] == ["cancelled", "stopped", "upstream_shutdown"]


def test_runtime_runs_one_process_uvicorn_and_keeps_runtime_offline(tmp_path, monkeypatch):
    module = upstream()
    path = snapshot(tmp_path)
    monkeypatch.setattr(runtime(), "verify_runtime_pin", lambda *_a, **_k: None)
    for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_HUB_DISABLE_IMPLICIT_TOKEN"):
        monkeypatch.setenv(name, "0")
    seen = {}
    class Config:
        def __init__(self, app, **kwargs):
            self.app, self.kwargs = app, kwargs
    class Server:
        should_exit = False
        started = False
        def __init__(self, config):
            self.config = config
        def run(self):
            seen.update(self.config.kwargs)
            async def serve():
                async with self.config.app.router.lifespan_context(self.config.app):
                    self.started = True
            asyncio.run(serve())
    uvicorn = types.SimpleNamespace(Config=Config, Server=Server)
    assert runtime().run(str(path), host="127.0.0.1", port=30101,
                          _load_upstream=lambda: (module, uvicorn)) == 0
    assert seen["host"] == "127.0.0.1" and seen["port"] == 30101
    assert seen["workers"] == 1 and seen["reload"] is False and seen["lifespan"] == "on"
    assert runtime().os.environ["HF_HUB_OFFLINE"] == "1"
    assert runtime().os.environ["TRANSFORMERS_OFFLINE"] == "1"
    assert module.events[-2:] == ["stopped", "upstream_shutdown"]


class Memory:
    def __init__(self, events=None):
        self.events = events if events is not None else []
        self.active, self.cache, self.peak = 100, 200, 300
    def _call(self, name):
        self.events.append((name, threading.get_ident()))
    def set_cache_limit(self, limit):
        self._call("cache_limit")
        self.limit = limit
        return 999
    def get_active_memory(self):
        self._call("active")
        return self.active
    def get_cache_memory(self):
        self._call("cache")
        return self.cache
    def get_peak_memory(self):
        self._call("peak")
        return self.peak
    def reset_peak_memory(self):
        self._call("reset_peak")
        self.peak = 0


def test_memory_cli_options_reach_runtime_and_help_is_explicit(monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr(runtime(), "run", lambda model, **kwargs: seen.update(model=model, **kwargs) or 0)
    assert runtime().main(["--model", "/synthetic/snapshot", "--mlx-cache-limit-mib", "0", "--mlx-memory-trace"]) == 0
    assert seen["mlx_cache_limit_mib"] == 0 and seen["mlx_memory_trace"] is True
    with pytest.raises(SystemExit) as help_exit:
        runtime().main(["--help"])
    assert help_exit.value.code == 0
    help_text = capsys.readouterr().out
    assert "--mlx-cache-limit-mib" in help_text and "0 disables cache" in help_text


def test_provider_traces_cached_serial_model_once_with_separate_request_peaks(tmp_path, caplog):
    memory = Memory()
    def generate(text):
        memory.active, memory.cache, memory.peak = 400, 500, 600
        yield text
    model = types.SimpleNamespace(generate=generate)
    observed = []
    def after_load(loaded):
        observed.append(list(loaded.generate("cold")))
        observed.append(list(loaded.generate("warm")))
    module = upstream(loaded_model=model, after_load=after_load)
    module.mx = memory
    path = snapshot(tmp_path)
    with caplog.at_level("INFO", logger="anvil-serving.mlx-audio"):
        app = runtime().prepare_app(module, str(path), mlx_memory_trace=True)
        async def check():
            async with app.router.lifespan_context(app):
                loaded = module.model_provider.load_model(str(path))
                wrapped = loaded.generate
                assert module.model_provider.load_model(str(path)) is loaded
                assert loaded.generate is wrapped
                calls_before = len(memory.events)
                assert list(loaded.generate("outside-worker")) == ["outside-worker"]
                assert len(memory.events) == calls_before
        asyncio.run(check())
    assert observed == [["cold"], ["warm"]]
    assert all(item[1] != threading.get_ident() for item in memory.events)
    records = [json.loads(record.message) for record in caplog.records if "mlx_generation_memory" in record.message]
    assert sum(record["phase"] == "bypass" for record in records) == 1
    records = [record for record in records if record["phase"] != "bypass"]
    assert [(record["request_index"], record["phase"]) for record in records] == [
        (1, "start"), (1, "end"), (2, "start"), (2, "end")]
    assert sum(item[0] == "reset_peak" for item in memory.events) == 2


def _make_voice_catalog_file(tmp_path, *, default_voice="cycle"):
    voices_dir = tmp_path / "voices"
    voices_dir.mkdir()
    v1 = voices_dir / "alpha.safetensors"
    v2 = voices_dir / "beta.safetensors"
    v1.write_bytes(b"synthetic-voice-1")
    v2.write_bytes(b"synthetic-voice-2")
    catalog_path = tmp_path / "voice-catalog.json"
    catalog_path.write_text(json.dumps({
        "schema_version": "voice-catalog/v1",
        "default_voice": default_voice,
        "voices": [
            {
                "id": "alpha",
                "name": "Alpha",
                "locale": "en-US",
                "gender": "female",
                "source_id": "SrcAlpha1",
                "file": str(v1),
            },
            {
                "id": "beta",
                "name": "Beta",
                "locale": "en-US",
                "gender": "male",
                "source_id": "SrcBeta2",
                "file": str(v2),
            },
        ],
    }))
    return catalog_path, v1, v2


def test_voice_catalog_fixed_cycle_random_and_validation(tmp_path):
    catalog_path, v1, v2 = _make_voice_catalog_file(tmp_path, default_voice="cycle")
    chosen = []
    catalog = runtime().load_voice_catalog(
        str(catalog_path),
        chooser=lambda items: chosen.append(items[-1].id) or items[-1],
    )
    assert catalog.voice_ids == ("alpha", "beta")
    # Default is cycle: wraps around cleanly
    assert [catalog.resolve(None).id for _ in range(3)] == ["alpha", "beta", "alpha"]
    # Explicit lookup by id (case-insensitive) and by source_id
    assert catalog.resolve("BETA").backend_value == str(v2)
    assert catalog.resolve("SrcAlpha1").id == "alpha"
    # Random delegates to chooser
    assert catalog.resolve("random").id == "beta"
    assert chosen == ["beta"]
    # Unknown voice fails closed
    with pytest.raises(runtime().UnknownVoiceError) as err:
        catalog.resolve("nonexistent")
    assert err.value.available_voices == ("alpha", "beta")
    # Public payload omits local filesystem paths
    pub = catalog.public_payload("/synthetic/model")
    assert pub["default_voice"] == "cycle"
    assert pub["modes"] == ["fixed", "cycle", "random"]
    assert pub["voices"] == pub["data"]  # custom OpenAI-compatible WebUI discovery
    assert "file" not in json.dumps(pub) and str(v1) not in json.dumps(pub)

    # Validation refuses symlinks, reserved ids, and invalid defaults
    link = tmp_path / "link.safetensors"
    link.symlink_to(v1)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({
        "schema_version": "voice-catalog/v1",
        "voices": [{"id": "alpha", "file": str(link)}],
    }))
    with pytest.raises(runtime().AudioRuntimeError, match="regular local file"):
        runtime().load_voice_catalog(str(bad))

    bad_reserved = tmp_path / "bad-reserved.json"
    bad_reserved.write_text(json.dumps({
        "schema_version": "voice-catalog/v1",
        "voices": [{"id": "random", "backend_voice": "v1"}],
    }))
    with pytest.raises(runtime().AudioRuntimeError, match="invalid voice id"):
        runtime().load_voice_catalog(str(bad_reserved))


def test_voice_catalog_asgi_lists_voices_routes_speech_and_rejects_unknown(tmp_path):
    catalog_path, v1, v2 = _make_voice_catalog_file(tmp_path, default_voice="cycle")
    received_speech = []
    generated_voices = []

    def fake_generate(text, voice=None):
        generated_voices.append(voice)
        yield b"\x00\x00"

    model = types.SimpleNamespace(generate=fake_generate)
    module = upstream(loaded_model=model)

    async def inner_asgi(scope, receive, send):
        msg = await receive()
        payload = json.loads(msg["body"].decode("utf-8"))
        received_speech.append(payload)
        loaded = module.model_provider.load_model(payload["model"])
        list(loaded.generate(payload["input"], voice=payload.get("voice")))
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"audio/pcm")],
        })
        await send({"type": "http.response.body", "body": b"\x01\x00\x02\x00", "more_body": False})

    inner_asgi.router = module.app.router
    module.app = inner_asgi
    snap = snapshot(tmp_path)
    app = runtime().prepare_app(module, str(snap), voice_catalog=str(catalog_path))

    async def call_asgi(method, path, body=None):
        sent = []
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        done = False
        async def receive():
            nonlocal done
            if not done:
                done = True
                return {"type": "http.request", "body": raw, "more_body": False}
            return {"type": "http.disconnect"}
        async def send(event):
            sent.append(event)
        await app({"type": "http", "method": method, "path": path, "headers": []}, receive, send)
        start = next(e for e in sent if e["type"] == "http.response.start")
        headers = {k.decode().lower(): v.decode() for k, v in start.get("headers", [])}
        resp_body = b"".join(e.get("body", b"") for e in sent if e["type"] == "http.response.body")
        return start["status"], headers, resp_body

    async def run_all():
        async with app.router.lifespan_context(app):
            status, headers, raw = await call_asgi("GET", "/v1/audio/voices")
            assert status == 200 and headers["cache-control"] == "no-store"
            listing = json.loads(raw)
            assert [v["id"] for v in listing["data"]] == ["alpha", "beta"]
            assert listing["default_voice"] == "cycle"
            assert listing["voices"] == listing["data"]
            assert str(v1) not in raw.decode()

            # Omitted voice uses catalog default (cycle): alpha then beta without double-cycling
            s1, h1, _ = await call_asgi("POST", "/v1/audio/speech", {"model": str(snap), "input": "hi"})
            s2, h2, _ = await call_asgi("POST", "/v1/audio/speech", {"model": str(snap), "input": "hi"})
            assert s1 == 200 and h1["x-anvil-voice-id"] == "alpha"
            assert s2 == 200 and h2["x-anvil-voice-id"] == "beta"
            assert received_speech[0]["voice"] == str(v1)
            assert received_speech[1]["voice"] == str(v2)
            assert generated_voices == [str(v1), str(v2)]

            # Explicit voice by source_id
            s3, h3, _ = await call_asgi("POST", "/v1/audio/speech", {
                "model": str(snap), "input": "hi", "voice": "SrcBeta2",
            })
            assert s3 == 200 and h3["x-anvil-voice-id"] == "beta"

            # Random mode picks a valid voice
            s4, h4, _ = await call_asgi("POST", "/v1/audio/speech", {
                "model": str(snap), "input": "hi", "voice": "random",
            })
            assert s4 == 200 and h4["x-anvil-voice-id"] in {"alpha", "beta"}

            # Unknown voice is rejected with 400 before hitting inner app
            before_calls = len(received_speech)
            s5, _, err_raw = await call_asgi("POST", "/v1/audio/speech", {
                "model": str(snap), "input": "hi", "voice": "ghost",
            })
            assert s5 == 400 and len(received_speech) == before_calls
            err = json.loads(err_raw)["error"]
            assert err["available_voices"] == ["alpha", "beta"]

    asyncio.run(run_all())


def test_voice_catalog_cli_flag_reaches_run(monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr(runtime(), "run", lambda model, **kwargs: seen.update(model=model, **kwargs) or 0)
    assert runtime().main(["--model", "/synthetic/snapshot", "--voice-catalog", "/synthetic/voices.json"]) == 0
    assert seen["voice_catalog"] == "/synthetic/voices.json"
    with pytest.raises(SystemExit):
        runtime().main(["--help"])
    assert "--voice-catalog" in capsys.readouterr().out


def test_reference_profiles_preserve_random_choice_and_named_voice_through_broker(tmp_path):
    reference = tmp_path / "reference.wav"
    reference.write_bytes(b"synthetic-reference")
    path = tmp_path / "catalog.json"
    entries = [
        {"id": name, "backend_voice": "S0", "instruct": f"The {name} voice",
         "ref_audio": str(reference), "ref_text": f"Reference for {name}"}
        for name in ("alpha", "beta")
    ]
    path.write_text(json.dumps({"schema_version": "voice-catalog/v1", "default_voice": "random", "voices": entries}))
    choices = []
    catalog = runtime().load_voice_catalog(str(path), chooser=lambda items: choices.append("beta") or items[1])
    generated = []

    def generate(text, voice=None, instruct=None, ref_audio=None, ref_text=None):
        generated.append((text, voice, instruct, ref_audio, ref_text))
        yield b"audio"

    routed = runtime()._voice_routed_generate(generate, catalog)
    async def upstream_app(scope, receive, send):
        payload = json.loads((await receive())["body"])
        list(routed(payload["input"], voice=payload["voice"], instruct="caller override", ref_audio=None))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"audio"})

    app = runtime()._VoiceCatalogASGI(upstream_app, catalog, "org/model")
    async def request(voice):
        payload = {"model": "org/model", "input": "hello"}
        if voice is not None:
            payload["voice"] = voice
        async def receive():
            return {"type": "http.request", "body": json.dumps(payload).encode()}
        sent = []
        async def send(event):
            sent.append(event)
        await app({"type": "http", "method": "POST", "path": "/v1/audio/speech"}, receive, send)
        return dict(sent[0]["headers"])[b"x-anvil-voice-id"]

    assert asyncio.run(request(None)) == b"beta"
    assert choices == ["beta"]  # one draw per request, no second draw in the broker
    assert generated[-1] == ("hello", "S0", "The beta voice", str(reference), "Reference for beta")
    assert asyncio.run(request("alpha")) == b"alpha"
    assert choices == ["beta"]
    assert generated[-1][2:] == ("The alpha voice", str(reference), "Reference for alpha")
    list(routed("positional", "alpha", "ignored", "ignored", "ignored"))
    assert generated[-1][2:] == ("The alpha voice", str(reference), "Reference for alpha")
    public = json.dumps(catalog.public_payload("org/model"))
    assert str(reference) not in public and "Reference for" not in public and "instruct" not in public

    # A raw backend must not shadow a conditioned profile during broker dispatch.
    for raw_target in ("beta", "BETA"):
        path.write_text(json.dumps({"schema_version": "voice-catalog/v1", "voices": [
            {"id": "raw", "backend_voice": raw_target}, *entries,
        ]}))
        with pytest.raises(runtime().AudioRuntimeError, match="conflicts with another catalog identifier"):
            runtime().load_voice_catalog(str(path))

    for changes, error in [
        ({"ref_text": None}, "requires ref_audio and ref_text together"),
        ({"ref_audio": "https://example.test/audio.wav"}, "absolute path"),
        ({"instruct": "x" * 8193}, "bounded string"),
    ]:
        invalid = dict(entries[0], **changes)
        path.write_text(json.dumps({"schema_version": "voice-catalog/v1", "voices": [invalid]}))
        with pytest.raises(runtime().AudioRuntimeError, match=error):
            runtime().load_voice_catalog(str(path))


def test_0613_reviewed_pin_and_health_and_public_model_alias(tmp_path, monkeypatch):
    commit_0613 = "5dbdf617b5d130fc4187f0267d46ad18fd6096b7"
    dist = types.SimpleNamespace(version="0.6.13", read_text=lambda name: json.dumps({
        "url": "https://github.com/Blaizzy/mlx-audio.git",
        "vcs_info": {"vcs": "git", "commit_id": commit_0613},
    }))
    assert runtime().verify_runtime_pin("0.6.13", commit_0613, _distribution=lambda name: dist)["version"] == "0.6.13"
    monkeypatch.setattr(runtime().importlib.metadata, "version", lambda name: "0.33.0")
    runtime()._verify_memory_runtime(runtime().REVIEWED_PINS[("0.6.13", commit_0613)])

    catalog_path, v1, _v2 = _make_voice_catalog_file(tmp_path, default_voice="cycle")
    received_speech = []

    def fake_generate(text, voice=None):
        yield b"\x00\x00"

    model = types.SimpleNamespace(generate=fake_generate)
    module = upstream(loaded_model=model)

    async def inner_asgi(scope, receive, send):
        msg = await receive()
        payload = json.loads(msg["body"].decode("utf-8"))
        received_speech.append(payload)
        loaded = module.model_provider.load_model(payload["model"])
        list(loaded.generate(payload["input"], voice=payload.get("voice")))
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"audio/pcm")],
        })
        await send({"type": "http.response.body", "body": b"\x01\x00", "more_body": False})

    inner_asgi.router = module.app.router
    module.app = inner_asgi
    snap = snapshot(tmp_path)
    app = runtime().prepare_app(module, str(snap), voice_catalog=str(catalog_path))

    async def call_asgi(method, path, body=None):
        sent = []
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        done = False
        async def receive():
            nonlocal done
            if not done:
                done = True
                return {"type": "http.request", "body": raw, "more_body": False}
            return {"type": "http.disconnect"}
        async def send(event):
            sent.append(event)
        await app({"type": "http", "method": method, "path": path, "headers": []}, receive, send)
        start = next(e for e in sent if e["type"] == "http.response.start")
        headers = {k.decode().lower(): v.decode() for k, v in start.get("headers", [])}
        resp_body = b"".join(e.get("body", b"") for e in sent if e["type"] == "http.response.body")
        return start["status"], headers, resp_body

    async def run_all():
        # Before preload, /health reports 503 starting without leaking snapshot paths.
        s0, h0, b0 = await call_asgi("GET", "/health")
        assert s0 == 503 and h0["cache-control"] == "no-store"
        assert json.loads(b0) == {"status": "starting", "model": "org/audio"}
        assert str(snap) not in b0.decode()

        async with app.router.lifespan_context(app):
            s1, _, b1 = await call_asgi("GET", "/health")
            assert s1 == 200 and json.loads(b1) == {"status": "healthy", "model": "org/audio"}

            # Public model label is rewritten to exact pinned snapshot path before inner ASGI.
            s2, h2, _ = await call_asgi("POST", "/v1/audio/speech", {
                "model": "org/audio",
                "input": "hello",
            })
            assert s2 == 200 and h2["x-anvil-voice-id"] == "alpha"
            assert received_speech[-1]["model"] == str(snap)
            assert received_speech[-1]["voice"] == str(v1)

            # Unrelated model is not rewritten and does not advance the cycle cursor.
            with pytest.raises(runtime().AudioRuntimeError, match="exact pinned"):
                await call_asgi("POST", "/v1/audio/speech", {
                    "model": "other/model",
                    "input": "hello",
                    "voice": "cycle",
                })
            # Next valid call still receives beta (cursor did not advance on rejected model).
            s3, h3, _ = await call_asgi("POST", "/v1/audio/speech", {
                "model": "org/audio",
                "input": "hello again",
                "voice": "cycle",
            })
            assert s3 == 200 and h3["x-anvil-voice-id"] == "beta"

    asyncio.run(run_all())

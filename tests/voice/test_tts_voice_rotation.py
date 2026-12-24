"""Unit tests for TTSStage per-turn voice pool rotation (fixed/cycle/random)."""
from __future__ import annotations

import queue
import pytest

from anvil_serving.voice.config import ConfigError, validate_manifest
from anvil_serving.voice.messages import AudioOut, EndOfResponse, TTSInput
from anvil_serving.voice.pipeline import real_pipeline_factory_from_manifest
from anvil_serving.voice.stages.tts import TTSStage, TTSStageConfig, VoicePoolSelector


def _base_manifest(tts_extra=None):
    tts = {
        "base_url": "http://127.0.0.1:30111/v1",
        "model": "phonon-31m-en",
        "response_format": "pcm",
        "source_sample_rate": 24000,
        "target_sample_rate": 16000,
        "lifecycle": "external",
    }
    tts.update(tts_extra or {})
    return {
        "voice": {
            "name": "test-voice",
            "stt": {
                "base_url": "http://127.0.0.1:30110/v1",
                "model": "tdt-0.6b-v3",
                "lifecycle": "external",
            },
            "llm": {
                "base_url": "http://127.0.0.1:30113/v1",
                "model": "qwen3-4b",
            },
            "tts": tts,
        }
    }


def test_tts_stage_keeps_same_voice_within_turn_and_cycles_across_turns():
    seen_voices = []

    def fake_stream(text, cfg):
        seen_voices.append((text, cfg.voice_id))
        yield b"\x01\x00\x02\x00\x03\x00\x04\x00"

    cfg = TTSStageConfig(
        voice_pool=("voice_a", "voice_b", "voice_c"),
        voice_selection="cycle",
    )
    stage = TTSStage(queue.Queue(), [], config=cfg, stream_fn=fake_stream)

    # Two sentence chunks in turn 1 must keep the exact same voice
    out1 = list(stage.process(TTSInput(turn_id="t1", turn_revision=1, generation=1, text="First sentence.")))
    out2 = list(stage.process(TTSInput(turn_id="t1", turn_revision=1, generation=1, text="Second sentence.")))
    assert any(isinstance(x, AudioOut) for x in out1)
    assert any(isinstance(x, AudioOut) for x in out2)
    # Next turns rotate cleanly and wrap around
    list(stage.process(TTSInput(turn_id="t2", turn_revision=1, generation=2, text="Turn two.")))
    list(stage.process(TTSInput(turn_id="t3", turn_revision=1, generation=3, text="Turn three.")))
    list(stage.process(TTSInput(turn_id="t4", turn_revision=1, generation=4, text="Turn four.")))
    list(stage.process(EndOfResponse(turn_id="t4", turn_revision=1, generation=4)))

    assert seen_voices == [
        ("First sentence.", "voice_a"),
        ("Second sentence.", "voice_a"),
        ("Turn two.", "voice_b"),
        ("Turn three.", "voice_c"),
        ("Turn four.", "voice_a"),
    ]


def test_tts_stage_random_voice_selection_uses_pool():
    picks = ["voice_c", "voice_a"]
    idx = [0]

    def chooser(voices):
        v = picks[idx[0] % len(picks)]
        idx[0] += 1
        return v

    seen = []

    def fake_stream(text, cfg):
        seen.append(cfg.voice_id)
        yield b"\x01\x00\x02\x00"

    selector = VoicePoolSelector(("voice_a", "voice_b", "voice_c"), mode="random", chooser=chooser)
    stage = TTSStage(
        queue.Queue(), [],
        config=TTSStageConfig(voice_pool=("voice_a", "voice_b", "voice_c"), voice_selection="random"),
        stream_fn=fake_stream,
        voice_selector=selector,
    )
    list(stage.process(TTSInput(turn_id="t1", turn_revision=1, generation=1, text="Chunk A.")))
    list(stage.process(TTSInput(turn_id="t1", turn_revision=1, generation=1, text="Chunk B.")))
    list(stage.process(TTSInput(turn_id="t2", turn_revision=1, generation=2, text="Turn 2.")))
    assert seen == ["voice_c", "voice_c", "voice_a"]


def test_fixed_mode_preserves_explicit_voice_id_even_when_voice_pool_is_declared():
    seen = []

    def fake_stream(text, config, **kwargs):
        seen.append(config.voice_id)
        yield b"\x00\x00" * 160

    stage = TTSStage(
        queue.Queue(), [],
        config=TTSStageConfig(
            voice_id="voice_c",
            voice_pool=("voice_a", "voice_b", "voice_c"),
            voice_selection="fixed",
        ),
        stream_fn=fake_stream,
    )
    list(stage.process(TTSInput(turn_id="t1", turn_revision=1, generation=1, text="Hello.")))
    assert seen == ["voice_c"]

    # When voice_id is None and voice_pool is set in fixed mode, pool[0] is selected.
    seen_default = []

    def fake_stream_default(text, config, **kwargs):
        seen_default.append(config.voice_id)
        yield b"\x00\x00" * 160

    stage_default = TTSStage(
        queue.Queue(), [],
        config=TTSStageConfig(
            voice_id=None,
            voice_pool=("voice_a", "voice_b"),
            voice_selection="fixed",
        ),
        stream_fn=fake_stream_default,
    )
    list(stage_default.process(TTSInput(turn_id="t1", turn_revision=1, generation=1, text="Hi.")))
    assert seen_default == ["voice_a"]


def test_manifest_validation_and_cross_session_shared_selector():
    data = _base_manifest({
        "voice_pool": ["voice_a", "voice_b", "voice_c"],
        "voice_selection": "cycle",
    })
    validate_manifest(data)
    factory = real_pipeline_factory_from_manifest(data)
    p1 = factory()
    p2 = factory()
    assert p1.tts._voice_selector is p2.tts._voice_selector
    assert p1.tts._voice_selector.next_voice() == "voice_a"
    assert p2.tts._voice_selector.next_voice() == "voice_b"

    bad = _base_manifest({"voice_selection": "cycle"})
    with pytest.raises(ConfigError, match="voice_pool"):
        validate_manifest(bad)

    bad_mode_entry = _base_manifest({"voice_pool": ["voice_a", "cycle"], "voice_selection": "cycle"})
    with pytest.raises(ConfigError, match="concrete voice ids"):
        validate_manifest(bad_mode_entry)

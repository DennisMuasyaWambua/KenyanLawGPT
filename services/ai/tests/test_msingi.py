"""Msingi hosted STT provider and TTS client, against a fake HTTP transport
(no network, no real key)."""
import io
import wave

import httpx
import numpy as np
import pytest

from app.config import Config
from app.diarization import Turn
from app.speech import MsingiSpeech
from app.transcription import (
    FallbackTranscriber,
    MsingiTranscriptionProvider,
    _clips_from_turns,
    _split_bounds,
    _wav_bytes,
    make_transcriber,
)

SR = 16000


def _cfg(**kw) -> Config:
    cfg = Config()
    cfg.msingi_api_key = "msk_test"
    cfg.msingi_base_url = "https://msingi.test"
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def _wav(seconds: float) -> bytes:
    rng = np.random.default_rng(0)
    return _wav_bytes(rng.uniform(-0.3, 0.3, int(seconds * SR)).astype("float32"))


def test_needs_key():
    cfg = Config()
    cfg.msingi_api_key = ""
    with pytest.raises(RuntimeError, match="MSINGI_API_KEY"):
        MsingiTranscriptionProvider(cfg)


def test_auto_never_selects_msingi(monkeypatch):
    monkeypatch.setattr("app.transcription._faster_whisper_available", lambda: False)
    cfg = _cfg()
    cfg.transcribe_provider = "auto"
    assert not isinstance(make_transcriber(cfg), MsingiTranscriptionProvider)


def test_explicit_msingi_selected_with_local_fallback():
    cfg = _cfg()
    cfg.transcribe_provider = "msingi"
    t = make_transcriber(cfg)
    assert isinstance(t, FallbackTranscriber) and isinstance(t._primary, MsingiTranscriptionProvider)
    cfg.msingi_fallback_local = False
    assert isinstance(make_transcriber(cfg), MsingiTranscriptionProvider)


class _Stub:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, 0

    async def transcribe(self, audio, filename, mime_type="", **kw):
        self.calls += 1
        if self.error:
            raise self.error
        return self.result


@pytest.mark.asyncio
async def test_falls_back_to_local_when_msingi_fails():
    from app.transcription import TranscriptResult
    local = _Stub(result=TranscriptResult(text="on-box", provider="faster-whisper"))
    f = FallbackTranscriber(_Stub(error=RuntimeError("Msingi balance is exhausted")), _cfg())
    f._fallback = local
    r = await f.transcribe(b"x", "a.wav")
    assert (r.text, r.provider, local.calls) == ("on-box", "faster-whisper", 1)


@pytest.mark.asyncio
async def test_msingi_result_used_when_it_works_and_local_untouched():
    from app.transcription import TranscriptResult
    local = _Stub(result=TranscriptResult(text="on-box"))
    f = FallbackTranscriber(_Stub(result=TranscriptResult(text="msingi", provider="msingi")), _cfg())
    f._fallback = local
    assert (await f.transcribe(b"x", "a.wav")).text == "msingi" and local.calls == 0


@pytest.mark.asyncio
async def test_error_propagates_when_no_local_whisper(monkeypatch):
    monkeypatch.setattr("app.transcription._faster_whisper_available", lambda: False)
    f = FallbackTranscriber(_Stub(error=RuntimeError("boom")), _cfg())
    with pytest.raises(RuntimeError, match="boom"):
        await f.transcribe(b"x", "a.wav")


def test_wav_roundtrip():
    data = _wav(1.0)
    with wave.open(io.BytesIO(data)) as w:
        assert (w.getnchannels(), w.getframerate(), w.getnframes()) == (1, SR, SR)


def test_split_bounds_short_audio_is_one_piece():
    assert _split_bounds(np.zeros(5 * SR, dtype="float32"), 540) == [(0.0, 5.0)]


def test_split_bounds_cuts_in_the_quietest_spot():
    x = np.full(100 * SR, 0.3, dtype="float32")
    x[int(55.0 * SR): int(55.5 * SR)] = 0.0  # a pause inside the last 10 s before 60 s
    bounds = _split_bounds(x, 60)
    assert len(bounds) == 2
    assert 55.0 <= bounds[0][1] <= 55.5
    assert bounds[0][0] == 0.0 and bounds[1][1] == pytest.approx(100.0)


def test_clips_merge_same_speaker_pauses_but_not_speaker_changes():
    turns = [Turn(0.0, 2.0, 0), Turn(2.5, 4.0, 0), Turn(4.2, 6.0, 1), Turn(6.1, 7.0, 0)]
    clips = _clips_from_turns(turns, 7.0, 540)
    assert [c[2] for c in clips] == [0, 1, 0]
    assert clips[0][0] == 0.0 and clips[0][1] == pytest.approx(4.2)


def test_clips_split_over_the_limit():
    clips = _clips_from_turns([Turn(0.0, 100.0, 0)], 100.0, 40)
    assert all(b - a <= 40 for a, b, _ in clips) and len(clips) == 3


def _provider(handler, **cfg_kw) -> MsingiTranscriptionProvider:
    p = MsingiTranscriptionProvider(_cfg(**cfg_kw))
    p._transport = httpx.MockTransport(handler)
    return p


@pytest.mark.asyncio
async def test_transcribe_posts_wav_with_bearer_key():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["auth"] = req.headers["authorization"]
        seen["url"] = str(req.url)
        assert b"RIFF" in req.content  # the clip went up as a WAV file
        return httpx.Response(200, json={"text": "Habari yako, how are you", "speech_detected": True})

    r = await _provider(handler).transcribe(_wav(2.0), "a.wav", "audio/wav")
    assert r.text == "Habari yako, how are you" and r.provider == "msingi" and r.segments == []
    assert seen["auth"] == "Bearer msk_test"
    assert seen["url"] == "https://msingi.test/v1/audio/transcriptions"


@pytest.mark.asyncio
async def test_long_audio_is_split_under_the_limit():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(len(req.content))
        return httpx.Response(200, json={"text": f"part{len(calls)}", "speech_detected": True})

    r = await _provider(handler, msingi_max_clip_seconds=30, msingi_concurrency=1).transcribe(
        _wav(70.0), "long.wav", "audio/wav")
    assert len(calls) == 3
    assert r.text.split() == ["part1", "part2", "part3"]


@pytest.mark.asyncio
async def test_speaker_turns_become_labelled_segments():
    class FakeDiarizer:
        def diarize(self, samples, num_speakers=0):
            return [Turn(0.0, 3.0, 7), Turn(3.5, 6.0, 2)]

    texts = iter(["Habari, naitwa Wanjiku", "Nice to meet you"])
    p = _provider(lambda req: httpx.Response(200, json={"text": next(texts), "speech_detected": True}),
                  msingi_concurrency=1)
    p._diarizer, p._diarizer_built = FakeDiarizer(), True
    r = await p.transcribe(_wav(6.0), "m.wav", "audio/wav", diarize=True)
    assert [(s["speaker"], s["text"]) for s in r.segments] == [
        (1, "Habari, naitwa Wanjiku"), (2, "Nice to meet you")]


@pytest.mark.asyncio
async def test_retries_rate_limit_then_succeeds(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr("app.transcription.asyncio.sleep", no_sleep)
    n = {"c": 0}

    def handler(req):
        n["c"] += 1
        return (httpx.Response(429, json={}) if n["c"] == 1
                else httpx.Response(200, json={"text": "sawa", "speech_detected": True}))

    assert (await _provider(handler).transcribe(_wav(1.0), "a.wav")).text == "sawa"
    assert n["c"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status,msg", [(402, "balance"), (403, "API key")])
async def test_billing_and_permission_errors_are_explained(status, msg):
    with pytest.raises(RuntimeError, match=msg):
        await _provider(lambda req: httpx.Response(status, json={})).transcribe(_wav(1.0), "a.wav")


@pytest.mark.asyncio
async def test_no_speech_gives_empty_text():
    r = await _provider(lambda req: httpx.Response(
        200, json={"text": "um", "speech_detected": False})).transcribe(_wav(1.0), "a.wav")
    assert r.text == ""


@pytest.mark.asyncio
async def test_tts_synthesize_and_voices():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/audio/speech":
            import json
            assert json.loads(req.content) == {"text": "Karibu.", "voice_id": "female"}
            assert req.headers["authorization"] == "Bearer msk_test"
            return httpx.Response(200, content=b"RIFFwav", headers={"X-Sample-Rate": "24000", "X-Request-ID": "r1"})
        return httpx.Response(200, json={"voices": [{"id": "male", "label": "Male", "kind": "catalog"}]})

    tts = MsingiSpeech(_cfg())
    tts._transport = httpx.MockTransport(handler)
    s = await tts.synthesize("Karibu.", "female")
    assert (s.wav, s.sample_rate, s.request_id) == (b"RIFFwav", 24000, "r1")
    assert (await tts.voices())[0]["id"] == "male"


@pytest.mark.asyncio
async def test_tts_rejects_empty_and_oversized_text():
    tts = MsingiSpeech(_cfg())
    with pytest.raises(ValueError):
        await tts.synthesize("  ")
    with pytest.raises(ValueError, match="2000"):
        await tts.synthesize("a" * 2001)

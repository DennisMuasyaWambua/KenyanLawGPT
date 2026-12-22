"""Speech-to-text provider abstraction (multilingual).

Client-conversation audio is privileged, KDPA-sensitive material, so this
follows the same swappable-provider pattern as ``make_llm``/``make_embedder``
with one hard rule: the cloud provider is **never** selected automatically.
``auto`` prefers a locally-run Whisper (no audio leaves the box) and otherwise
falls back to the deterministic offline mock. Sending audio to an external ASR
requires an explicit ``TRANSCRIBE_PROVIDER=openai`` (or ``msingi``) opt-in.

Whisper auto-detects the spoken language, which covers the multilingual case
(English, Swahili, Sheng-inflected mixes, etc.) without per-call configuration.
"""
from __future__ import annotations

import asyncio
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field
from typing import Protocol

from .config import Config
from .logging_setup import log

AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".ogg", ".oga", ".flac", ".webm", ".mp4", ".aac", ".amr")


def is_audio(filename: str, mime_type: str = "") -> bool:
    if mime_type.startswith("audio/"):
        return True
    if mime_type in ("video/webm", "video/mp4"):  # common recorder containers
        return True
    return filename.lower().endswith(AUDIO_EXTS)


@dataclass
class TranscriptResult:
    text: str
    language: str = ""
    provider: str = ""
    # Speaker-attributed utterances ([{speaker, start, end, text}]) when
    # diarization was requested and succeeded; empty otherwise.
    segments: list[dict] = field(default_factory=list)


def _join_hotwords(*parts: str) -> str:
    """Per-recording hotwords first: Whisper keeps only the first ~220 tokens
    of the prompt, and the case's own names matter most."""
    return ", ".join(p.strip() for p in parts if p and p.strip())


class TranscriptionProvider(Protocol):
    # ``hotwords``: names and terms likely to be spoken in this recording (the
    # client, the case, the court), added to the TRANSCRIBE_HOTWORDS vocabulary.
    async def transcribe(self, audio: bytes, filename: str, mime_type: str = "", *,
                         diarize: bool = False, num_speakers: int = 0,
                         hotwords: str = "") -> TranscriptResult: ...


class MockTranscriptionProvider:
    """Deterministic offline transcriber: no real ASR, clearly watermarked so a
    mock transcript is never mistaken for a real client conversation."""

    async def transcribe(self, audio: bytes, filename: str, mime_type: str = "", *,
                         diarize: bool = False, num_speakers: int = 0,
                         hotwords: str = "") -> TranscriptResult:
        return TranscriptResult(
            text=(f"[offline mock transcript for {filename} — configure a transcription "
                  f"provider (TRANSCRIBE_PROVIDER=whisper|openai|msingi) for real speech-to-text; "
                  f"received {len(audio)} bytes of audio]"),
            language="und", provider="mock",
        )


# Clip building for code-switched audio (measured on FLEURS sw_ke/en_us mixes,
# large-v3-turbo on 4 CPU cores: WER 48% -> 29% when a meeting moves from
# English into Swahili; 41% -> 23% on alternating turns).
_CLIP_PAUSE_S = 1.0   # a pause at least this long starts a new clip
_CLIP_MAX_S = 30.0    # Whisper's window; longer speech is split by faster-whisper


def _speech_clips(samples) -> list[list[float]]:
    """VAD speech regions grouped into clips of at most 30 s that break at
    pauses, as [[start_s, end_s], ...]. [] if VAD finds nothing or fails."""
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        stamps = get_speech_timestamps(samples, VadOptions(min_silence_duration_ms=500, speech_pad_ms=200))
    except Exception as exc:  # noqa: BLE001 — fall back to fixed windows
        log().warning("speech clipping failed (%s); using fixed 30 s windows", exc)
        return []
    clips: list[list[float]] = []
    for t in stamps:
        start, end = t["start"] / 16000, t["end"] / 16000
        if clips and start - clips[-1][1] < _CLIP_PAUSE_S and end - clips[-1][0] <= _CLIP_MAX_S:
            clips[-1][1] = end
        else:
            clips.append([start, end])
    return [[round(a, 2), round(b, 2)] for a, b in clips]


_GAP_MIN_S = 1.5        # uncovered speech shorter than this is left alone
_GAP_MAX_COVERED = 0.3  # "uncovered": decoded words span under 30% of it
_WORD_MAX_S = 1.0


def _uncovered_speech(samples, segments) -> list[list[float]]:
    """Speech (fine-grained VAD) that the decoded words do not cover, as
    [[start_s, end_s], ...] clips of at most 30 s.

    When one language dominates a window, Whisper decodes in that language and
    the other language's speech in it often comes out as no words at all (a
    Swahili remark inside English discussion, or the reverse). That speech is
    still in the audio, so it shows up here."""
    import bisect

    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        stamps = get_speech_timestamps(samples, VadOptions(min_silence_duration_ms=300, speech_pad_ms=100))
    except Exception as exc:  # noqa: BLE001 — recovery is best-effort
        log().warning("gap check skipped (%s)", exc)
        return []
    spans = []
    for seg in segments:
        words = getattr(seg, "words", None)
        # Whisper's alignment can stretch a word over seconds of speech it never
        # decoded (the dropped stretch is often right there); no real word is
        # that long, so a word counts for at most _WORD_MAX_S of coverage.
        spans += ([(w.start, min(w.end, w.start + _WORD_MAX_S)) for w in words] if words
                  else [(seg.start, seg.end)])
    spans.sort()
    ends = [b for _, b in spans]
    gaps: list[list[float]] = []
    for t in stamps:
        start, end = t["start"] / 16000, t["end"] / 16000
        if end - start < _GAP_MIN_S:
            continue
        covered = 0.0
        for a, b in spans[bisect.bisect_right(ends, start):]:
            if a >= end:
                break
            covered += max(0.0, min(end, b) - max(start, a))
        if covered / (end - start) >= _GAP_MAX_COVERED:
            continue
        if gaps and start - gaps[-1][1] < 0.5 and end - gaps[-1][0] <= _CLIP_MAX_S:
            gaps[-1][1] = end
        else:
            gaps.append([start, end])
    return [[round(a, 2), round(b, 2)] for a, b in gaps]


def _confident(seg) -> bool:
    """Keep a recovered segment only if Whisper was reasonably sure of it, so the
    second pass can't add hallucinated text over noise the VAD let through."""
    return (bool(seg.text.strip()) and getattr(seg, "avg_logprob", 0.0) > -1.0
            and getattr(seg, "no_speech_prob", 0.0) < 0.6 and getattr(seg, "compression_ratio", 1.0) < 2.4)


# Second opinion on doubtful segments (FasterWhisperProvider._reconsider).
# Whisper's language ID is unreliable on short clips of Kenyan-accented speech:
# a 5 s Swahili remark can score 99% English, and decoded as English it comes
# out as invented English sentences. Those decodes are low-confidence (Whisper
# typically falls back to sampling), while the same audio decoded as Swahili is
# not, so a doubtful segment is decoded again in the other language and the
# more confident reading is kept.
_DOUBT_LOGPROB = -0.8   # avg log-prob below this earns a second opinion
_SWITCH_MARGIN = 0.2    # the other reading must be this much more confident
_ECHO_SHARE = 0.6       # share of a segment's words taken from the hotwords
_ECHO_MIN_LOGPROB = -1.0
# faster-whisper's log_prob_threshold. A segment decoded at temperature > 0 is
# one whose greedy decode failed it (or repeated itself); its sampled reading can
# score well by chance, so it counts as no better than this.
_FALLBACK_LOGPROB = -1.0


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+(?:'[^\W_]+)?", (text or "").lower())


def _vocabulary(hotwords: str) -> set[str]:
    return {w for w in _words(hotwords) if len(w) >= 3}


def _is_echo(text: str, vocab: set[str]) -> bool:
    """The hotwords repeated back instead of speech ("Khaminwa, khaminwa,
    khaminwa."). Whisper does this when it cannot make out the audio: the
    hotwords sit in its prompt and copying them is the likeliest output."""
    words = _words(text)
    if not vocab or len(words) < 2 or (len(words) < 3 and len(set(words)) > 1):
        return False
    return sum(w in vocab for w in words) >= _ECHO_SHARE * len(words)


def _text(tagged) -> str:
    return " ".join(seg.text.strip() for seg, _ in tagged).strip()


def _duration(seg) -> float:
    return max(0.01, getattr(seg, "end", 0.0) - getattr(seg, "start", 0.0))


def _logprob(seg) -> float:
    lp = getattr(seg, "avg_logprob", 0.0)
    return min(lp, _FALLBACK_LOGPROB) if (getattr(seg, "temperature", 0.0) or 0.0) > 0 else lp


def _score(segs) -> float:
    """Duration-weighted average log-prob (see _logprob); -inf for no segments."""
    total = sum(_duration(s) for s in segs)
    if not segs or not total:
        return float("-inf")
    return sum(_logprob(s) * _duration(s) for s in segs) / total


def _spoken_languages(tagged) -> str:
    """"sw", "en+sw", ...: languages by how much of the speech was in each."""
    share: dict[str, float] = {}
    for seg, lang in tagged:
        if lang and seg.text.strip():
            share[lang] = share.get(lang, 0.0) + _duration(seg)
    return "+".join(sorted(share, key=lambda code: -share[code]))


def _units(tagged, clips: list, total: float) -> list[dict]:
    """What _reconsider judges as a whole, in time order: each speech clip with
    the segments decoded from it, and any segment outside every clip on its own
    (its span padded 0.2 s, never into its neighbours)."""
    import bisect

    starts = [a for a, _ in clips]
    by_clip: dict[int, list[int]] = {}
    units: list[dict] = []
    for i, (seg, _) in enumerate(tagged):
        mid = (seg.start + seg.end) / 2
        k = bisect.bisect_right(starts, mid) - 1
        if k >= 0 and mid <= clips[k][1] + 0.01:
            by_clip.setdefault(k, []).append(i)
            continue
        lo = tagged[i - 1][0].end if i > 0 else 0.0
        hi = tagged[i + 1][0].start if i + 1 < len(tagged) else total
        units.append({"idx": [i], "span": [round(min(seg.start, max(lo, seg.start - 0.2)), 2),
                                           round(max(seg.end, min(hi, seg.end + 0.2)), 2)]})
    units += [{"idx": idx, "span": [clips[k][0], clips[k][1]]} for k, idx in by_clip.items()]
    return sorted(units, key=lambda u: u["span"][0])


class _AllowedLanguages:
    """Wraps the CTranslate2 Whisper model so every language detection —
    whole-file and per-window (faster-whisper's ``multilingual`` mode) — only
    chooses among the firm's languages. faster-whisper's per-window detection
    takes the top language out of ~100; on Kenyan accents that is regularly an
    unrelated one, after which the window is transcribed in that language.
    Whisper's own ranking is kept, renormalised over the allowed languages."""

    def __init__(self, model, allowed: list[str]) -> None:
        self._model = model
        self._allowed = {f"<|{c}|>" for c in allowed}
        self._seen = threading.local()

    def detect_language(self, *args, **kwargs):
        out = []
        for langs in self._model.detect_language(*args, **kwargs):
            kept = [(tok, p) for tok, p in langs if tok in self._allowed] or langs
            total = sum(p for _, p in kept) or 1.0
            out.append([(tok, p / total) for tok, p in kept])
            code = out[-1][0][0][2:-2]
            self._seen.last = code
            seen = getattr(self._seen, "langs", None)
            if seen is not None:
                seen.add(code)
        return out

    def track(self) -> set[str]:
        """Start recording the languages chosen on this thread; returns the set."""
        self._seen.langs = set()
        self._seen.last = ""
        return self._seen.langs

    def current(self) -> str:
        """The language of the window being decoded on this thread (faster-whisper
        detects a window's language just before decoding it)."""
        return getattr(self._seen, "last", "")

    def __getattr__(self, name):
        return getattr(self._model, name)


class FasterWhisperProvider:
    """Local Whisper via faster-whisper (CTranslate2). Audio never leaves the
    host — the right default for privileged client recordings. Language is
    auto-detected unless TRANSCRIBE_LANGUAGE pins one."""

    def __init__(self, cfg: Config) -> None:
        from faster_whisper import WhisperModel  # imported lazily; heavy dep

        self._cfg = cfg
        # Use every core explicitly (CTranslate2's default can under-subscribe).
        self._model = WhisperModel(cfg.whisper_model, device="cpu", compute_type="int8",
                                   cpu_threads=os.cpu_count() or 4)
        self._langs: _AllowedLanguages | None = None
        inner = getattr(self._model, "model", None)  # the CTranslate2 Whisper model
        if inner is not None and len(cfg.transcribe_languages) > 1:
            self._langs = _AllowedLanguages(inner, cfg.transcribe_languages)
            self._model.model = self._langs
        self._diarizer = None
        self._diarizer_built = False

    async def transcribe(self, audio: bytes, filename: str, mime_type: str = "", *,
                         diarize: bool = False, num_speakers: int = 0,
                         hotwords: str = "") -> TranscriptResult:
        return await asyncio.to_thread(self._run, audio, filename, diarize, num_speakers, hotwords)

    def _get_diarizer(self):
        # Built on first use (only meeting recordings ask for speakers), once:
        # a missing model is logged a single time, not on every recording.
        if not self._diarizer_built:
            from .diarization import make_diarizer

            self._diarizer = make_diarizer(self._cfg)
            self._diarizer_built = True
        return self._diarizer

    def _pick_language(self, samples) -> str | None:
        """The language to transcribe in. A pinned TRANSCRIBE_LANGUAGE wins.
        Otherwise detect, but only among TRANSCRIBE_LANGUAGES (default en,sw):
        free detection over ~100 languages misfires on Kenyan accents and
        code-switching (e.g. labelling a meeting Yoruba), and Whisper then
        transcribes — or translates — into the wrong language."""
        pinned = self._cfg.transcribe_language
        if pinned not in ("", "auto"):
            return pinned
        allowed = self._cfg.transcribe_languages
        if not allowed:
            return None  # unrestricted auto-detect
        if len(allowed) == 1:
            return allowed[0]
        try:
            # One 30 s window of speech is enough to choose between the allowed
            # languages; each extra window is another full encoder pass.
            _, _, probs = self._model.detect_language(
                samples, vad_filter=True, language_detection_segments=1)
            ranked = [p for p in probs if p[0] in allowed]
            return max(ranked, key=lambda p: p[1])[0] if ranked else allowed[0]
        except Exception as exc:  # noqa: BLE001 — detection is best-effort
            log().warning("language detection failed (%s); using %s", exc, allowed[0])
            return allowed[0]

    def _run(self, audio: bytes, filename: str, diarize: bool = False,
             num_speakers: int = 0, hotwords: str = "") -> TranscriptResult:
        from faster_whisper.audio import decode_audio

        suffix = os.path.splitext(filename)[1] or ".audio"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
            tmp.write(audio)
            tmp.flush()
            samples = decode_audio(tmp.name, sampling_rate=16000)  # decode once
        if len(samples) == 0:
            return TranscriptResult(text="", language="", provider="faster-whisper")
        mode = self._code_switch_mode()
        code_switch = mode != "off"
        # Code-switching: every window detects its own language, so a whole-file
        # detection would only cost an extra encoder pass (and on short clips it
        # is no more reliable than the per-window one).
        language = self._cfg.transcribe_languages[0] if code_switch else self._pick_language(samples)
        opts = dict(
            language=language,
            # Code-switched meetings (English <-> Swahili): each window gets its
            # own language, chosen among TRANSCRIBE_LANGUAGES (see _AllowedLanguages).
            multilingual=code_switch,
            vad_filter=True,  # never off: see below
            beam_size=max(1, self._cfg.whisper_beam_size),
            # Conditioning on the previous window is what lets Whisper fall
            # into repetition loops; independent windows are faster and safer.
            condition_on_previous_text=False,
        )
        vocabulary = _join_hotwords(hotwords, self._cfg.transcribe_hotwords)
        if vocabulary:
            # Domain vocabulary biases every 30 s window (unlike initial_prompt,
            # which only primes the first): Kenyan names, courts and legal
            # terms are spelt as the firm spells them instead of misheard.
            opts["hotwords"] = vocabulary
        if diarize:
            # Word timings let each word be attributed to a speaker turn. They
            # also enable skipping silent stretches where Whisper hallucinates
            # (phantom "Thank you." etc. during pauses in a meeting).
            opts["word_timestamps"] = True
            opts["hallucination_silence_threshold"] = 2.0
        first = dict(opts)
        clips = _speech_clips(samples) if mode == "turns" else []
        if clips:
            # Decode only VAD speech, as clips that end at pauses (where the
            # speaker, and so often the language, changes): a fixed 30 s grid
            # puts both languages in one window and drops the minority one.
            # VAD still decides what is decoded, so silence never is.
            first.update(vad_filter=False, clip_timestamps=[t for c in clips for t in c])
        if code_switch:
            self._langs.track()
        tagged, info = self._decode(samples, first)
        if not _text(tagged):
            # Quiet speech (distant/low-gain mic) can fall under the default
            # VAD threshold. Retry with a more sensitive VAD — but never with
            # VAD disabled: on silence Whisper then hallucinates text and its
            # temperature fallback can grind for many minutes per recording.
            tagged, info = self._decode(samples, dict(opts, vad_parameters={"threshold": 0.25}))
        if code_switch and _text(tagged):
            tagged = self._recover_dropped_speech(samples, tagged, opts)
            tagged = self._reconsider(samples, tagged, opts, clips)
        segments = [seg for seg, _ in tagged]
        text = _text(tagged)
        utterances = self._speakers(samples, segments, num_speakers) if diarize and text else []
        # e.g. "en+sw": the meeting switched languages (main language first).
        spoken = _spoken_languages(tagged) if text else ""
        return TranscriptResult(text=text, language=spoken or language or getattr(info, "language", "") or "",
                                provider="faster-whisper", segments=utterances)

    def _decode(self, samples, opts: dict) -> tuple[list, object]:
        """Whisper's segments, each paired with the language it was decoded in."""
        segments, info = self._model.transcribe(samples, **opts)
        fixed = opts.get("language") or getattr(info, "language", "") or ""
        per_window = opts.get("multilingual") and getattr(self, "_langs", None) is not None
        # Consumed lazily on purpose: faster-whisper detects each window's
        # language just before yielding that window's segments.
        return [(seg, (self._langs.current() if per_window else "") or fixed) for seg in segments], info

    def _recover_dropped_speech(self, samples, tagged: list, opts: dict) -> list:
        """Second pass over speech the first pass returned no words for (see
        _uncovered_speech): each stretch is decoded on its own, where language
        detection sees only it. Costs nothing when nothing was dropped."""
        gaps = _uncovered_speech(samples, [seg for seg, _ in tagged])
        if not gaps:
            return tagged
        retry = dict(opts, vad_filter=False, multilingual=True, clip_timestamps=[t for g in gaps for t in g])
        try:
            found, _ = self._decode(samples, retry)
            found = [(seg, lang) for seg, lang in found if _confident(seg)]
        except Exception as exc:  # noqa: BLE001 — keep the first pass
            log().warning("dropped-speech recovery failed (%s)", exc)
            return tagged
        log().info("recovered %d segment(s) from %d stretch(es) of untranscribed speech (%.0fs)",
                   len(found), len(gaps), sum(b - a for a, b in gaps))
        return sorted(tagged + found, key=lambda item: item[0].start)

    def _reconsider(self, samples, tagged: list, opts: dict, clips: list | None = None) -> list:
        """Second opinion on stretches that are probably wrong:

        * doubtful — low confidence or a temperature fallback (see _logprob),
          typically speech decoded in the wrong language: decoded again in the
          other language(s), and that reading replaces it only if clearly more
          confident;
        * hotword echoes (_is_echo) — decoded again in every language without
          the hotwords; dropped if nothing confident comes out.

        The unit judged and re-decoded is the speech clip the first pass decoded
        (``clips``, turns mode) — a misread segment's own timestamps are as
        unreliable as its text — or, without clips, each segment padded a little.
        All units needing the same language share one decode call."""
        units = [u for u in _units(tagged, clips or [], len(samples) / 16000)]
        vocab = _vocabulary(opts.get("hotwords") or "")
        for u in units:
            segs = [tagged[i][0] for i in u["idx"]]
            u["echo"] = any(_is_echo(seg.text, vocab) for seg in segs)
            u["score"] = _score(segs)
            u["lang"] = _spoken_languages([tagged[i] for i in u["idx"]]).split("+")[0]
        units = [u for u in units if u["echo"] or u["score"] < _DOUBT_LOGPROB]
        if not units:
            return tagged

        plain = {k: v for k, v in opts.items() if k != "hotwords"}
        plain.update(vad_filter=False, multilingual=False)
        candidates: list[list] = [[] for _ in units]
        for alt in self._cfg.transcribe_languages:
            wanted = [k for k, u in enumerate(units) if u["echo"] or u["lang"] != alt]
            stamps, end = [], 0.0
            for k in list(wanted):  # increasing, non-overlapping
                a, b = max(units[k]["span"][0], end), units[k]["span"][1]
                if b - a < 0.1:
                    wanted.remove(k)
                    continue
                stamps += [a, b]
                end = b
            if not wanted:
                continue
            try:
                found, _ = self._decode(samples, dict(plain, language=alt, clip_timestamps=stamps))
            except Exception as exc:  # noqa: BLE001 — keep what we have
                log().warning("second opinion in %s failed (%s)", alt, exc)
                continue
            for k in wanted:
                a, b = units[k]["span"]
                inside = [seg for seg, _ in found if a - 0.01 <= (seg.start + seg.end) / 2 <= b + 0.01
                          and seg.text.strip()]
                candidates[k].append((alt, inside))

        replace: dict[int, list] = {}
        drop: set[int] = set()
        switched = dropped = 0
        for k, u in enumerate(units):
            bar = _ECHO_MIN_LOGPROB if u["echo"] else u["score"] + _SWITCH_MARGIN
            best = None
            for alt, segs in candidates[k]:
                if segs and _score(segs) > bar:
                    best, bar = (alt, segs), _score(segs)
            if best is not None:
                replace[min(u["idx"])] = [(seg, best[0]) for seg in best[1]]
                drop.update(u["idx"])
                switched += 1
            elif u["echo"]:
                drop.update(u["idx"])  # only the hotwords came out: nothing was understood
                dropped += 1
        log().info("second opinion on %d stretch(es): %d re-read, %d hotword echo(es) dropped",
                   len(units), switched, dropped)
        out: list = []
        for i, item in enumerate(tagged):
            out += replace.get(i, [])
            if i not in drop:
                out.append(item)
        return out

    def _code_switch_mode(self) -> str:
        """"turns" | "window" | "off" (see Config.transcribe_code_switch)."""
        if self._langs is None or self._cfg.transcribe_language not in ("", "auto"):
            return "off"  # one language configured or pinned
        mode = (self._cfg.transcribe_code_switch or "").strip().lower()
        return {"true": "turns", "1": "turns", "on": "turns", "false": "off", "0": "off",
                "turns": "turns", "window": "window", "off": "off"}.get(mode, "turns")

    def _speakers(self, samples, segments, num_speakers: int) -> list[dict]:
        """Who said what. Best-effort: on any failure the transcript is kept
        without speaker labels rather than failing the recording."""
        from .diarization import Turn, Word, assign_speakers

        words = [Word(w.start, w.end, w.word) for seg in segments for w in (getattr(seg, "words", None) or [])]
        if num_speakers == 1:
            # One voice: nothing to tell apart, so skip the diarizer (the
            # costliest stage of processing a meeting).
            return assign_speakers(words, [Turn(0.0, float("inf"), 0)])
        diarizer = self._get_diarizer()
        if diarizer is None:
            return []
        try:
            turns = diarizer.diarize(samples, num_speakers)
        except Exception as exc:  # noqa: BLE001
            log().warning("speaker diarization failed (%s); transcript kept without speakers", exc)
            return []
        return assign_speakers(words, turns)


class OpenAITranscriptionProvider:
    """Cloud Whisper via an OpenAI-compatible /audio/transcriptions endpoint.
    Opt-in only (TRANSCRIBE_PROVIDER=openai): this sends audio off-box, so it is
    never auto-selected for potentially-privileged material."""

    def __init__(self, cfg: Config) -> None:
        import httpx

        self._httpx = httpx
        self._cfg = cfg
        self._base = cfg.transcribe_base_url.rstrip("/")

    async def transcribe(self, audio: bytes, filename: str, mime_type: str = "", *,
                         diarize: bool = False, num_speakers: int = 0,
                         hotwords: str = "") -> TranscriptResult:
        # No speaker labels from the cloud endpoint; diarize is accepted and ignored.
        files = {"file": (filename, audio, mime_type or "application/octet-stream")}
        data = {"model": self._cfg.transcribe_openai_model, "response_format": "verbose_json"}
        if self._cfg.transcribe_language not in ("", "auto"):
            data["language"] = self._cfg.transcribe_language
        vocabulary = _join_hotwords(hotwords, self._cfg.transcribe_hotwords)
        if vocabulary:
            data["prompt"] = vocabulary  # the Whisper API's vocabulary hint
        headers = {"Authorization": f"Bearer {self._cfg.transcribe_api_key}"}
        async with self._httpx.AsyncClient(timeout=600) as client:
            resp = await client.post(f"{self._base}/audio/transcriptions",
                                     data=data, files=files, headers=headers)
            resp.raise_for_status()
            body = resp.json()
        return TranscriptResult(text=body.get("text", ""), language=body.get("language", ""),
                                provider="openai")


_SAMPLE_RATE = 16000
_TURN_MERGE_GAP_S = 1.5   # same speaker, pause shorter than this: one utterance
_CLIP_PAD_S = 0.2


def _wav_bytes(samples) -> bytes:
    """16 kHz mono float samples -> 16-bit PCM WAV (what Msingi's endpoint takes)."""
    import io
    import wave

    import numpy as np

    pcm = (np.clip(np.asarray(samples, dtype="float32"), -1.0, 1.0) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(_SAMPLE_RATE)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def _split_bounds(samples, max_s: float) -> list[tuple[float, float]]:
    """Cut long audio into pieces of at most ``max_s`` seconds, each cut at the
    quietest 100 ms frame in the last 10 s before the limit so words aren't split."""
    import numpy as np

    total = len(samples) / _SAMPLE_RATE
    bounds, start = [], 0.0
    while total - start > max_s:
        lo = int((start + max_s - 10.0) * _SAMPLE_RATE)
        hi = int((start + max_s) * _SAMPLE_RATE)
        frame = _SAMPLE_RATE // 10
        n = max(1, (hi - lo) // frame)
        energy = [float(np.sqrt(np.mean(np.square(samples[lo + i * frame: lo + (i + 1) * frame])) + 1e-12))
                  for i in range(n)]
        cut = (lo + int(np.argmin(energy)) * frame) / _SAMPLE_RATE
        bounds.append((start, cut))
        start = cut
    bounds.append((start, total))
    return bounds


def _clips_from_turns(turns, total: float, max_s: float) -> list[tuple[float, float, int]]:
    """Diarizer turns -> (start, end, raw speaker) clips to transcribe. Same-speaker
    turns separated by a short pause are merged: Msingi reads whole utterances far
    better than 1-2 s fragments, which were measured to garble words."""
    merged: list[list] = []
    for t in sorted(turns, key=lambda t: t.start):
        if merged and merged[-1][2] == t.speaker and t.start - merged[-1][1] <= _TURN_MERGE_GAP_S:
            merged[-1][1] = max(merged[-1][1], t.end)
        else:
            merged.append([t.start, t.end, t.speaker])
    clips: list[tuple[float, float, int]] = []
    for start, end, spk in merged:
        start, end = max(0.0, start - _CLIP_PAD_S), min(total, end + _CLIP_PAD_S)
        while end - start > max_s:
            clips.append((start, start + max_s, spk))
            start += max_s
        if end - start > 0.2:
            clips.append((start, end, spk))
    return clips


class MsingiTranscriptionProvider:
    """Msingi AI hosted speech-to-text (POST /v1/audio/transcriptions), which
    handles Swahili/English code-switching. Opt-in only (TRANSCRIBE_PROVIDER=msingi):
    audio is sent to Msingi's servers, so it is never auto-selected.

    Msingi returns plain text only (no timestamps or speakers, max 10 min per
    request), so speaker labels come from the on-box diarizer: each speaker turn is
    cut out and transcribed separately. Hotwords are not supported by the API."""

    def __init__(self, cfg: Config) -> None:
        import httpx

        if not cfg.msingi_api_key:
            raise RuntimeError("TRANSCRIBE_PROVIDER=msingi needs MSINGI_API_KEY to be set")
        self._httpx = httpx
        self._cfg = cfg
        self._url = cfg.msingi_base_url.rstrip("/") + "/v1/audio/transcriptions"
        self._transport = None  # tests inject an httpx.MockTransport
        self._diarizer = None
        self._diarizer_built = False

    def _get_diarizer(self):
        if not self._diarizer_built:
            from .diarization import make_diarizer

            self._diarizer = make_diarizer(self._cfg)
            self._diarizer_built = True
        return self._diarizer

    @staticmethod
    def _decode(audio: bytes, filename: str):
        from faster_whisper.audio import decode_audio

        suffix = os.path.splitext(filename)[1] or ".audio"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
            tmp.write(audio)
            tmp.flush()
            return decode_audio(tmp.name, sampling_rate=_SAMPLE_RATE)

    async def _post(self, client, wav: bytes) -> str:
        headers = {"Authorization": f"Bearer {self._cfg.msingi_api_key}"}
        for attempt in range(4):
            resp = await client.post(self._url, headers=headers,
                                     files={"file": ("clip.wav", wav, "audio/wav")})
            if resp.status_code in (429, 502, 503) and attempt < 3:
                await asyncio.sleep(2 ** attempt)
                continue
            if resp.status_code == 402:
                raise RuntimeError("Msingi balance is exhausted: top up the workspace to transcribe")
            if resp.status_code in (401, 403):
                raise RuntimeError("Msingi rejected the API key (needs a tts_stt or stt_only preset)")
            resp.raise_for_status()
            body = resp.json()
            return (body.get("text") or "").strip() if body.get("speech_detected", True) else ""
        return ""

    async def transcribe(self, audio: bytes, filename: str, mime_type: str = "", *,
                         diarize: bool = False, num_speakers: int = 0,
                         hotwords: str = "") -> TranscriptResult:
        samples = await asyncio.to_thread(self._decode, audio, filename)
        if len(samples) == 0:
            return TranscriptResult(text="", provider="msingi")
        total = len(samples) / _SAMPLE_RATE
        max_s = max(20.0, self._cfg.msingi_max_clip_seconds)

        clips: list[tuple[float, float, int]] = []
        if diarize and num_speakers != 1:
            diarizer = await asyncio.to_thread(self._get_diarizer)
            if diarizer is not None:
                try:
                    turns = await asyncio.to_thread(diarizer.diarize, samples, num_speakers)
                    clips = _clips_from_turns(turns, total, max_s)
                except Exception as exc:  # noqa: BLE001 — keep the transcript, lose the labels
                    log().warning("speaker diarization failed (%s); transcript kept without speakers", exc)
        speakers_known = bool(clips)
        if not clips:
            clips = [(a, b, 0) for a, b in _split_bounds(samples, max_s)]

        sem = asyncio.Semaphore(max(1, self._cfg.msingi_concurrency))
        timeout = self._httpx.Timeout(180.0)
        async with self._httpx.AsyncClient(timeout=timeout, transport=self._transport) as client:
            async def one(a: float, b: float) -> str:
                wav = _wav_bytes(samples[int(a * _SAMPLE_RATE): int(b * _SAMPLE_RATE)])
                async with sem:
                    return await self._post(client, wav)

            texts = await asyncio.gather(*(one(a, b) for a, b, _ in clips))

        if not speakers_known:
            return TranscriptResult(text=" ".join(t for t in texts if t), provider="msingi")
        order: dict[int, int] = {}
        segments: list[dict] = []
        for (a, b, spk), text in zip(clips, texts):
            if not text:
                continue
            label = order.setdefault(spk, len(order) + 1)
            if segments and segments[-1]["speaker"] == label:
                segments[-1]["text"] += " " + text
                segments[-1]["end"] = round(b, 2)
            else:
                segments.append({"speaker": label, "start": round(a, 2), "end": round(b, 2), "text": text})
        return TranscriptResult(text=" ".join(u["text"] for u in segments), provider="msingi",
                                segments=segments)


def _faster_whisper_available() -> bool:
    try:
        import faster_whisper  # noqa: F401

        return True
    except Exception:
        return False


class FallbackTranscriber:
    """Msingi first, local Whisper if Msingi fails (no credit, outage, bad key).

    The fallback runs on this server, so a Msingi failure never sends audio anywhere
    new; the recording is transcribed on-box instead of failing. Built lazily, so
    the Whisper model only loads if it is needed."""

    def __init__(self, primary: TranscriptionProvider, cfg: Config) -> None:
        self._primary = primary
        self._cfg = cfg
        self._fallback: TranscriptionProvider | None = None
        self._lock = threading.Lock()

    def _local(self) -> TranscriptionProvider | None:
        with self._lock:
            if self._fallback is None and _faster_whisper_available():
                self._fallback = FasterWhisperProvider(self._cfg)
            return self._fallback

    async def transcribe(self, audio: bytes, filename: str, mime_type: str = "", *,
                         diarize: bool = False, num_speakers: int = 0,
                         hotwords: str = "") -> TranscriptResult:
        try:
            return await self._primary.transcribe(
                audio, filename, mime_type, diarize=diarize, num_speakers=num_speakers, hotwords=hotwords)
        except Exception as exc:  # noqa: BLE001 — any Msingi failure falls back
            local = await asyncio.to_thread(self._local)
            if local is None:
                raise
            log().warning("Msingi transcription failed (%s); transcribing on this server instead", exc)
            return await local.transcribe(
                audio, filename, mime_type, diarize=diarize, num_speakers=num_speakers, hotwords=hotwords)


def make_transcriber(cfg: Config) -> TranscriptionProvider:
    provider = (cfg.transcribe_provider or "auto").lower()
    if provider == "mock":
        return MockTranscriptionProvider()
    if provider == "whisper":
        return FasterWhisperProvider(cfg)
    if provider == "openai":
        return OpenAITranscriptionProvider(cfg)
    if provider == "msingi":
        # Msingi is the primary for Swahili/English code-switching; local Whisper
        # (if installed and MSINGI_FALLBACK_LOCAL is on) catches a Msingi failure.
        primary = MsingiTranscriptionProvider(cfg)
        return FallbackTranscriber(primary, cfg) if cfg.msingi_fallback_local else primary
    # auto: local Whisper if installed, else offline mock. Cloud is never auto.
    if _faster_whisper_available():
        log().info("auto transcription: local faster-whisper (model %s)", cfg.whisper_model)
        return FasterWhisperProvider(cfg)
    log().warning("No local Whisper available — using MockTranscriptionProvider (offline). "
                  "Install faster-whisper or set TRANSCRIBE_PROVIDER=openai for real STT.")
    return MockTranscriptionProvider()


class LazyTranscriber:
    """One transcriber shared by archive ingestion and the meeting-recording
    worker, built on first use.

    Building a Whisper model loads (and on first run downloads) hundreds of MB.
    Doing that eagerly blocked AI-service startup (and crashed it outright when
    the download failed), and building one per consumer held two copies in RAM.
    The build runs in a thread so the event loop stays responsive; a failed build
    is retried on the next call rather than cached.
    """

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._inner: TranscriptionProvider | None = None
        self._lock = asyncio.Lock()

    async def _get(self) -> TranscriptionProvider:
        if self._inner is None:
            async with self._lock:
                if self._inner is None:
                    self._inner = await asyncio.to_thread(make_transcriber, self._cfg)
        return self._inner

    async def transcribe(self, audio: bytes, filename: str, mime_type: str = "", *,
                         diarize: bool = False, num_speakers: int = 0,
                         hotwords: str = "") -> TranscriptResult:
        return await (await self._get()).transcribe(
            audio, filename, mime_type, diarize=diarize, num_speakers=num_speakers, hotwords=hotwords)

    async def warm(self) -> None:
        """Load the model ahead of the first recording (a cold Whisper load takes
        tens of seconds, plus a one-off download on a fresh cache)."""
        try:
            await self._get()
            log().info("transcriber warmed up")
        except Exception as exc:  # noqa: BLE001 — retried lazily on first use
            log().warning("transcriber warm-up failed (will retry on first use): %s", exc)

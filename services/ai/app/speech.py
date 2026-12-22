"""Msingi AI text-to-speech (Kiswahili): POST /v1/audio/speech and GET /v1/voices.

A thin client, used only when MSINGI_API_KEY is configured. Text sent here leaves
the box, so callers must not pass privileged material without the firm's consent.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import Config

MAX_TEXT_CHARS = 2000  # Msingi's per-request limit


@dataclass
class Speech:
    wav: bytes
    sample_rate: int
    request_id: str


class MsingiSpeech:
    def __init__(self, cfg: Config) -> None:
        import httpx

        if not cfg.msingi_api_key:
            raise RuntimeError("Msingi TTS needs MSINGI_API_KEY to be set")
        self._httpx = httpx
        self._base = cfg.msingi_base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {cfg.msingi_api_key}"}
        self._transport = None  # tests inject an httpx.MockTransport

    def _client(self, timeout: float):
        return self._httpx.AsyncClient(timeout=timeout, transport=self._transport)

    @staticmethod
    def _check(resp) -> None:
        if resp.status_code == 402:
            raise RuntimeError("Msingi balance is exhausted: top up the workspace")
        if resp.status_code in (401, 403):
            raise RuntimeError("Msingi rejected the API key (TTS needs a tts_stt or tts_only preset)")
        resp.raise_for_status()

    async def synthesize(self, text: str, voice_id: str = "male") -> Speech:
        text = (text or "").strip()
        if not text:
            raise ValueError("text is empty")
        if len(text) > MAX_TEXT_CHARS:
            raise ValueError(f"text is {len(text)} characters; Msingi accepts at most {MAX_TEXT_CHARS}")
        async with self._client(60) as client:
            resp = await client.post(f"{self._base}/v1/audio/speech", headers=self._headers,
                                     json={"text": text, "voice_id": voice_id})
        self._check(resp)
        return Speech(wav=resp.content,
                      sample_rate=int(resp.headers.get("X-Sample-Rate", "0") or 0),
                      request_id=resp.headers.get("X-Request-ID", ""))

    async def voices(self) -> list[dict]:
        async with self._client(30) as client:
            resp = await client.get(f"{self._base}/v1/voices", headers=self._headers)
        self._check(resp)
        return resp.json().get("voices", [])

"""
tts/inhouse_tts.py

HTTP client for the Priya TTS service.
Endpoint: http://192.168.30.251:6002/synthesize

Sends the ASR transcript, gets back WAV audio.
The WAV is saved to disk so you can listen and compare
against the original captured audio.

Adjust _build_payload() if Priya's API schema differs.
"""
from __future__ import annotations

import io
import wave

import aiohttp
from loguru import logger

from config.settings import TTSConfig


class PriyaTTSClient:
    """
    Async client for Priya TTS.

    Expected request:
        POST http://192.168.30.251:6002/synthesize
        Content-Type: application/json
        Body: { "text": "...", "voice": "Priya", "format": "wav" }

    Expected response:
        Content-Type: audio/wav  (or audio/x-wav)
        Body: raw WAV bytes
    """

    def __init__(self, config: TTSConfig) -> None:
        self._cfg = config
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self):
        self._session = aiohttp.ClientSession()
        return self

    async def __aexit__(self, *_):
        if self._session:
            await self._session.close()

    async def synthesize(self, text: str) -> bytes:
        """
        text  → Priya TTS  → WAV bytes.

        Returns WAV bytes on success.
        Raises RuntimeError on HTTP error or empty response.
        """
        if not text.strip():
            logger.warning("TTS: empty text — returning 500ms silence")
            return self._silence_wav()

        payload = self._build_payload(text)
        logger.debug(f"TTS request → '{text[:80]}{'…' if len(text) > 80 else ''}'")

        async with self._session.post(self._cfg.api_url, json=payload) as resp:
            if resp.status != 200:
                err = await resp.text()
                raise RuntimeError(f"Priya TTS HTTP {resp.status}: {err[:300]}")
            audio = await resp.read()

        if not audio:
            raise RuntimeError("Priya TTS returned empty response")

        logger.info(f"TTS synthesis OK: {len(audio):,} bytes")
        return audio

    def _build_payload(self, text: str) -> dict:
        """
        Adjust fields to match Priya TTS API contract.
        Common patterns:
            { "text": "...", "voice": "Priya", "format": "wav" }
            { "input": "...", "speaker": "priya" }
        """
        return {
            "text":        text,
            "voice":       self._cfg.voice,        # "Priya"
            "format":      self._cfg.format,        # "wav"
            "sample_rate": self._cfg.sample_rate,   # 16000
        }

    @staticmethod
    def _silence_wav(duration_ms: int = 500, sample_rate: int = 16000) -> bytes:
        n = int(sample_rate * duration_ms / 1000)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(b"\x00\x00" * n)
        return buf.getvalue()

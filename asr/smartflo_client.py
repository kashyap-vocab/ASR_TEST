"""
asr/smartflo_client.py

Streaming WebSocket client for Tata Smartflo ASR.
Returns transcripts only — no WER, no metrics.

Protocol:
  1. Connect with Bearer auth header.
  2. Send JSON config frame (codec, sample_rate, language).
  3. Stream binary PCMU/PCMA/linear16 frames.
  4. Send end_of_stream JSON.
  5. Receive partial + final transcript JSON.
  6. Return final transcript string.

Adjust MSG_TYPE_* and RESULT_FIELD_* constants to match
your exact Smartflo endpoint contract.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

import websockets
from loguru import logger

from config.settings import SmartfloConfig


@dataclass
class TranscriptResult:
    text: str
    is_final: bool
    confidence: float = 0.0
    raw: dict = field(default_factory=dict)


class SmartfloASRClient:
    # ── Adjust these to match Smartflo's wire protocol ─────────────────
    MSG_TYPE_CONFIG     = "configure"
    MSG_TYPE_END        = "end_of_stream"
    RESULT_FIELD_TEXT   = "transcript"
    RESULT_FIELD_TYPE   = "type"         # value: "partial" | "final"
    RESULT_FIELD_CONF   = "confidence"
    # ───────────────────────────────────────────────────────────────────

    def __init__(self, config: SmartfloConfig) -> None:
        self._cfg = config
        self._ws = None
        self._results: list[TranscriptResult] = []
        self._final_event = asyncio.Event()
        self._recv_task = None

    async def __aenter__(self):
        headers = {"Authorization": f"Bearer {self._cfg.api_key}"}
        logger.info(f"Connecting Smartflo ASR: {self._cfg.url}")
        self._ws = await websockets.connect(
            self._cfg.url,
            extra_headers=headers,
            ping_interval=20,
            ping_timeout=10,
        )
        logger.info("✓ Smartflo connected")
        return self

    async def __aexit__(self, *_):
        if self._recv_task and not self._recv_task.done():
            self._recv_task.cancel()
        if self._ws:
            await self._ws.close()

    async def start_stream(self) -> None:
        config_msg = {
            "type": self.MSG_TYPE_CONFIG,
            "config": {
                "encoding":           self._cfg.codec,
                "sample_rate_hertz":  self._cfg.sample_rate,
                "language_code":      self._cfg.language,
                "channels":           1,           # MONO — fixed
                "interim_results":    True,
            },
        }
        await self._ws.send(json.dumps(config_msg))
        self._results.clear()
        self._final_event.clear()
        self._recv_task = asyncio.create_task(self._recv_loop())
        logger.debug("Smartflo stream started")

    async def send_audio(self, audio_bytes: bytes) -> None:
        await self._ws.send(audio_bytes)

    async def end_stream(self, timeout: float = 10.0) -> str:
        """Signal EOS, wait for final transcript, return text."""
        await self._ws.send(json.dumps({"type": self.MSG_TYPE_END}))
        try:
            await asyncio.wait_for(self._final_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("Smartflo final result timeout — using last available")

        # Return the last final; fall back to last partial
        finals = [r for r in self._results if r.is_final]
        if finals:
            return finals[-1].text
        if self._results:
            return self._results[-1].text
        return ""

    async def _recv_loop(self) -> None:
        try:
            async for msg in self._ws:
                if isinstance(msg, bytes):
                    continue
                try:
                    data = json.loads(msg)
                except json.JSONDecodeError:
                    continue

                is_final = data.get(self.RESULT_FIELD_TYPE, "") == "final"
                result = TranscriptResult(
                    text=data.get(self.RESULT_FIELD_TEXT, ""),
                    is_final=is_final,
                    confidence=float(data.get(self.RESULT_FIELD_CONF, 0.0)),
                    raw=data,
                )
                self._results.append(result)

                if is_final:
                    logger.info(f"[Smartflo FINAL] '{result.text}'")
                    self._final_event.set()
                else:
                    logger.debug(f"[Smartflo partial] '{result.text}'")

        except websockets.ConnectionClosed:
            logger.debug("Smartflo WS closed")
        except Exception as e:
            logger.error(f"Smartflo recv error: {e}")

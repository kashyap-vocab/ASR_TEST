import asyncio
import base64
import json
import logging
import os
import struct
from dataclasses import dataclass
from typing import Any, Literal

import aiohttp

from livekit.agents import (
    DEFAULT_API_CONNECT_OPTIONS,
    APIConnectionError,
    APIConnectOptions,
    APIStatusError,
    APITimeoutError,
    tts,
    utils,
)

logger = logging.getLogger(__name__)


PriyaTTSResponseMode = Literal["auto", "raw_audio", "json_base64"]


@dataclass(frozen=True)
class PriyaTTSConfig:
    url: str
    sample_rate: int
    num_channels: int
    mime_type: str
    response_mode: PriyaTTSResponseMode
    request_timeout_s: float


class _PriyaChunkedStream(tts.ChunkedStream):
    def __init__(self, *, tts_instance: "PriyaTTS", text: str, conn_options: APIConnectOptions) -> None:
        super().__init__(tts=tts_instance, input_text=text, conn_options=conn_options)
        self._tts: PriyaTTS = tts_instance
        self._text = text

    async def _run(self, output_emitter: tts.AudioEmitter) -> None:
        request_id = utils.shortuuid()
        frame_ms = int(os.getenv("PRIYA_TTS_FRAME_SIZE_MS", "80"))
        output_emitter.initialize(
            request_id=request_id,
            sample_rate=self._tts.sample_rate,
            num_channels=self._tts.num_channels,
            mime_type=self._tts._config.mime_type,
            stream=True,
            frame_size_ms=max(20, frame_ms),
        )

        segment_id = utils.shortuuid()
        output_emitter.start_segment(segment_id=segment_id)

        text = (self._text or "").strip()
        if not text:
            output_emitter.end_input()
            return

        payload: dict[str, Any] = {"text": text}
        timeout_s = min(self._conn_options.timeout, self._tts._config.request_timeout_s)
        session = utils.http_context.http_session()

        try:
            async with session.post(
                self._tts._config.url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=timeout_s),
            ) as resp:
                if resp.status >= 400:
                    body = (await resp.text())[:600]
                    raise APIStatusError(message=f"Priya TTS HTTP {resp.status}: {body}", status_code=resp.status)

                stream_http = (os.getenv("PRIYA_TTS_STREAM_HTTP", "true") or "").strip().lower() in {
                    "1",
                    "true",
                    "yes",
                    "y",
                    "on",
                }

                if stream_http and self._tts._should_stream_http_response(resp):
                    pushed = await self._tts._stream_http_body_to_emitter(resp, output_emitter)
                    if not pushed:
                        raise APIStatusError(message="Priya TTS returned empty audio", status_code=502)
                else:
                    audio_bytes = await self._tts._read_audio_from_response(resp)
                    if not audio_bytes:
                        raise APIStatusError(message="Priya TTS returned empty audio", status_code=502)
                    output_emitter.push(audio_bytes)

                output_emitter.end_input()
        except asyncio.TimeoutError as e:
            raise APITimeoutError("Priya TTS request timed out") from e
        except APIStatusError:
            raise
        except Exception as e:
            raise APIConnectionError(f"Priya TTS request failed: {e}") from e


class PriyaTTS(tts.TTS):
    """
    LiveKit Agents TTS adapter for Priya TTS HTTP endpoint.

    Expected endpoint: POST {url} with JSON {"text": "<utterance>"}.

    **Streaming playback:** For `audio/*` or `application/octet-stream` responses, the HTTP body
    is pushed to LiveKit in chunks as it downloads (`PRIYA_TTS_STREAM_HTTP=true`), so playback
    can start before the full file is received. JSON/base64 responses are still buffered.

    Response handling (auto):
    - If Content-Type looks like audio/*, treat body as raw audio bytes.
    - Else try to parse JSON and accept any of these keys as base64 audio:
        "audio", "audio_base64", "data.audio", "data.audio_base64"
    """

    def __init__(
        self,
        *,
        url: str | None = None,
        sample_rate: int | None = None,
        num_channels: int = 1,
        mime_type: str = "audio/wav",
        response_mode: PriyaTTSResponseMode = "auto",
        request_timeout_s: float = 20.0,
    ) -> None:
        resolved_url = (url or os.getenv("PRIYA_TTS_URL") or "").strip()
        if not resolved_url:
            raise ValueError("Priya TTS URL is required. Set PRIYA_TTS_URL env var.")
        cfg = PriyaTTSConfig(
            url=resolved_url,
            sample_rate=int(sample_rate or os.getenv("PRIYA_TTS_SAMPLE_RATE", "22050")),
            num_channels=int(os.getenv("PRIYA_TTS_CHANNELS", str(num_channels))),
            mime_type=(os.getenv("PRIYA_TTS_MIME_TYPE", mime_type) or "audio/wav").strip(),
            response_mode=response_mode,
            request_timeout_s=float(os.getenv("PRIYA_TTS_TIMEOUT_S", str(request_timeout_s))),
        )
        self._config = cfg

        # True "streaming" in LiveKit = SynthesizeStream/WebSocket; we use ChunkedStream + HTTP
        # chunk download so the WAV/PCM decoder sees audio incrementally (lower time-to-first-byte).
        super().__init__(
            capabilities=tts.TTSCapabilities(streaming=False),
            sample_rate=cfg.sample_rate,
            num_channels=cfg.num_channels,
        )

        logger.info(
            "PriyaTTS init: url=%s sample_rate=%s channels=%s mime=%s mode=%s",
            cfg.url,
            cfg.sample_rate,
            cfg.num_channels,
            cfg.mime_type,
            cfg.response_mode,
        )

    @property
    def provider(self) -> str:
        return "Priya"

    def synthesize(self, text: str, *, conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS) -> tts.ChunkedStream:
        return _PriyaChunkedStream(tts_instance=self, text=text, conn_options=conn_options)

    def _should_stream_http_response(self, resp: aiohttp.ClientResponse) -> bool:
        """Use chunked HTTP read when the response is clearly audio, not JSON."""
        if self._config.response_mode == "json_base64":
            return False
        ct_main = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ct_main in ("application/json", "text/json") or ct_main.endswith("+json"):
            return False
        if self._config.response_mode == "raw_audio":
            return True
        if ct_main.startswith("audio/") or ct_main == "application/octet-stream":
            return True
        return False

    async def _stream_http_body_to_emitter(
        self,
        resp: aiohttp.ClientResponse,
        output_emitter: tts.AudioEmitter,
    ) -> int:
        """Return total bytes pushed. Streaming-safe for WAV/PCM; raw PCM as WAV may buffer."""
        chunk_size = max(1024, int(os.getenv("PRIYA_TTS_STREAM_CHUNK_BYTES", "8192")))
        mime_lower = (self._config.mime_type or "").lower()
        expect_wav_container = mime_lower == "audio/wav" or mime_lower.endswith("/wav")

        first = await resp.content.read(chunk_size)
        if not first:
            return 0

        # Decoder expects WAV chunks; if server sends raw PCM but MIME is wav, we must wrap — needs full buffer.
        if expect_wav_container and not first.startswith(b"RIFF"):
            rest = await resp.content.read()
            combined = first + rest
            if not combined.startswith(b"RIFF"):
                combined = self._wrap_pcm_as_wav(combined)
            output_emitter.push(combined)
            return len(combined)

        total = len(first)
        output_emitter.push(first)
        while True:
            chunk = await resp.content.read(chunk_size)
            if not chunk:
                break
            total += len(chunk)
            output_emitter.push(chunk)
        return total

    def _wrap_pcm_as_wav(self, pcm: bytes) -> bytes:
        """
        Wrap raw PCM16LE bytes into a minimal WAV container.
        Assumptions (unless you change PRIYA_TTS_MIME_TYPE away from audio/wav):
        - 16-bit little-endian PCM
        - channels/sample_rate come from config
        """
        num_channels = int(self._config.num_channels)
        sample_rate = int(self._config.sample_rate)
        bits_per_sample = 16
        byte_rate = sample_rate * num_channels * bits_per_sample // 8
        block_align = num_channels * bits_per_sample // 8

        # RIFF header sizes are uint32 little-endian.
        data_size = len(pcm)
        riff_size = 36 + data_size

        return b"".join(
            [
                b"RIFF",
                struct.pack("<I", riff_size),
                b"WAVE",
                b"fmt ",
                struct.pack("<I", 16),  # fmt chunk size
                struct.pack("<H", 1),  # PCM
                struct.pack("<H", num_channels),
                struct.pack("<I", sample_rate),
                struct.pack("<I", byte_rate),
                struct.pack("<H", block_align),
                struct.pack("<H", bits_per_sample),
                b"data",
                struct.pack("<I", data_size),
                pcm,
            ]
        )

    async def _read_audio_from_response(self, resp: aiohttp.ClientResponse) -> bytes:
        mode = self._config.response_mode
        content_type = (resp.headers.get("Content-Type") or "").lower()

        if mode in ("auto", "raw_audio"):
            if mode == "raw_audio" or content_type.startswith("audio/") or "application/octet-stream" in content_type:
                audio = await resp.read()
                # If we told LiveKit "audio/wav" but the server returned raw PCM,
                # LiveKit's WAV decoder will fail. Auto-wrap as WAV.
                if (self._config.mime_type or "").lower() == "audio/wav" and not audio.startswith(b"RIFF"):
                    return self._wrap_pcm_as_wav(audio)
                return audio

        raw = await resp.read()
        if not raw:
            return b""

        # Try JSON payload with base64 audio.
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            if mode == "json_base64":
                raise APIStatusError(message="Priya TTS expected JSON but got non-JSON response", status_code=502)
            # auto mode fallback: return raw bytes in case it's audio with wrong header
            if (self._config.mime_type or "").lower() == "audio/wav" and not raw.startswith(b"RIFF"):
                return self._wrap_pcm_as_wav(raw)
            return raw

        def _get_nested(d: Any, path: list[str]) -> Any:
            cur = d
            for k in path:
                if not isinstance(cur, dict):
                    return None
                cur = cur.get(k)
            return cur

        b64 = (
            data.get("audio")
            or data.get("audio_base64")
            or _get_nested(data, ["data", "audio"])
            or _get_nested(data, ["data", "audio_base64"])
        )

        if isinstance(b64, str) and b64.strip():
            try:
                return base64.b64decode(b64)
            except Exception as e:
                raise APIStatusError(message=f"Priya TTS invalid base64 audio: {e}", status_code=502) from e

        if mode == "json_base64":
            raise APIStatusError(message="Priya TTS JSON missing audio/audio_base64 field", status_code=502)

        # auto mode fallback: maybe server returned raw audio but with JSON-ish wrapper we don't recognize
        if (self._config.mime_type or "").lower() == "audio/wav" and not raw.startswith(b"RIFF"):
            return self._wrap_pcm_as_wav(raw)
        return raw

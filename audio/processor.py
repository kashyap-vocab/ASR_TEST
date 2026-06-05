"""
audio/processor.py

Converts LiveKit audio frames to Smartflo-compatible format.

ASR engine is MONO — so we only resample, no channel mixing.
LiveKit delivers 48 kHz mono (or we force mono subscription).
Smartflo expects 8 kHz PCMU/PCMA/linear16, MONO.

Pipeline per frame:
    48 kHz int16 PCM  →  pre-emphasis  →  downsample 48k→8k  →  encode codec
"""
from __future__ import annotations

import io
import struct
import wave
from typing import Optional

import numpy as np
import scipy.signal as signal

from config.settings import AudioPipelineConfig, SmartfloConfig
from loguru import logger


# ── G.711 encoders ────────────────────────────────────────────────────────

def encode_pcmu(pcm_bytes: bytes) -> bytes:
    """16-bit linear PCM → G.711 µ-law (8-bit)."""
    MU, MAX = 255, 32767
    n = len(pcm_bytes) // 2
    samples = struct.unpack(f"<{n}h", pcm_bytes[:n * 2])
    out = []
    for s in samples:
        s = max(-MAX, min(MAX, s))
        sign = 0x80 if s < 0 else 0
        s = abs(s)
        s = int((np.log1p(MU * s / MAX) / np.log1p(MU)) * MAX)
        s = min(s, 0x7F00) >> 8
        out.append((~(sign | s)) & 0xFF)
    return bytes(out)


def encode_pcma(pcm_bytes: bytes) -> bytes:
    """16-bit linear PCM → G.711 A-law (8-bit)."""
    A, MAX = 87.6, 32767
    n = len(pcm_bytes) // 2
    samples = struct.unpack(f"<{n}h", pcm_bytes[:n * 2])
    out = []
    for s in samples:
        s = max(-MAX, min(MAX, s))
        sign = 0x80 if s >= 0 else 0
        s = abs(s)
        if s < MAX / (1 + np.log(A)):
            c = (A * s / MAX) / (1 + np.log(A))
        else:
            c = (1 + np.log(A * s / MAX)) / (1 + np.log(A))
        c = min(int(c * 127), 127)
        out.append((sign | c) ^ 0x55)
    return bytes(out)


# ── AudioProcessor ────────────────────────────────────────────────────────

class AudioProcessor:
    """
    Stateless-per-frame audio processor.
    ASR is MONO — no stereo conversion required.
    """

    def __init__(self, audio_cfg: AudioPipelineConfig, smartflo_cfg: SmartfloConfig) -> None:
        self._input_rate  = audio_cfg.input_sample_rate
        self._target_rate = smartflo_cfg.sample_rate
        self._pre_emphasis = audio_cfg.pre_emphasis
        self._codec        = smartflo_cfg.codec

        logger.info(
            f"AudioProcessor | {self._input_rate} Hz → {self._target_rate} Hz "
            f"| codec={self._codec} | MONO (ASR native)"
        )

    def process_frame(self, raw_bytes: bytes) -> bytes:
        """
        raw_bytes: 16-bit little-endian PCM, MONO, at input_sample_rate.
        Returns: encoded bytes ready for Smartflo.
        """
        audio = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32) / 32768.0

        # Pre-emphasis
        if self._pre_emphasis > 0:
            audio = np.append(audio[0], audio[1:] - self._pre_emphasis * audio[:-1])

        # Resample
        if self._input_rate != self._target_rate:
            audio = signal.resample_poly(audio, up=self._target_rate, down=self._input_rate)

        # Back to int16
        pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16).tobytes()

        if self._codec == "pcmu":
            return encode_pcmu(pcm)
        elif self._codec == "pcma":
            return encode_pcma(pcm)
        else:
            return pcm  # linear16

    def frames_to_wav(self, pcm_frames: list[bytes], sample_rate: Optional[int] = None) -> bytes:
        """Wrap raw PCM frames into a WAV container for saving."""
        sr = sample_rate or self._target_rate
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(b"".join(pcm_frames))
        return buf.getvalue()

    @staticmethod
    def wav_to_pcm(wav_bytes: bytes) -> tuple[bytes, int]:
        buf = io.BytesIO(wav_bytes)
        with wave.open(buf, "rb") as wf:
            return wf.readframes(wf.getnframes()), wf.getframerate()

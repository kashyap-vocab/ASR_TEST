"""
agent/asr_test_agent.py

LiveKit Agent — ASR Testing Pipeline.

Audio flow per utterance (VAD is EXTERNAL — agent receives
already-segmented, speech-only audio from your VAD):

  LiveKit room audio track  (MONO, 48 kHz, 16-bit PCM)
        │
        ▼ AudioProcessor
  Resample 48k → 8k · pre-emphasis · encode PCMU
        │
        ▼ SmartfloASRClient
  Streaming Smartflo ASR  →  final transcript
        │
        ▼ PriyaTTSClient
  POST http://192.168.30.251:6002/synthesize  →  WAV
        │
        ▼ TranscriptLogger
  Save original WAV + TTS WAV + transcript JSON
  Publish transcript to room data channel

NOTE: No VAD / silence detection here.
      Assumes your VAD segments audio before it reaches this agent,
      OR that each LiveKit track publish = one utterance.
      If you send a continuous stream, call process_utterance() from
      your own VAD callback.
"""
from __future__ import annotations

import asyncio
import sys
import time
import uuid
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from livekit import agents, rtc
from livekit.agents import JobContext, WorkerOptions, cli
from loguru import logger

from audio.processor import AudioProcessor
from asr.smartflo_client import SmartfloASRClient
from tts.inhouse_tts import PriyaTTSClient
from evaluation.evaluator import TranscriptLogger
from config.settings import settings

ROOM_TOPIC = "asr-transcript"


async def entrypoint(ctx: JobContext) -> None:
    logger.info(f"Agent job | room={ctx.room.name}")
    await ctx.connect(auto_subscribe=agents.AutoSubscribe.AUDIO_ONLY)
    pipeline = ASRPipeline(ctx)
    await pipeline.run()


class ASRPipeline:

    def __init__(self, ctx: JobContext) -> None:
        self._ctx    = ctx
        self._room   = ctx.room
        self._sid    = str(uuid.uuid4())[:8]
        self._proc   = AudioProcessor(settings.audio, settings.smartflo)
        self._logger = TranscriptLogger(settings.output)
        self._out    = Path(settings.output.output_dir)
        self._out.mkdir(parents=True, exist_ok=True)
        self._utt_idx = 0

    async def run(self) -> None:
        @self._room.on("track_subscribed")
        def on_track(track, pub, participant):
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                logger.info(f"Audio track from {participant.identity}")
                asyncio.ensure_future(self._consume_track(track, participant))

        try:
            await asyncio.sleep(float("inf"))
        except asyncio.CancelledError:
            pass

    async def _consume_track(
        self, track: rtc.Track, participant: rtc.RemoteParticipant
    ) -> None:
        """
        Reads all frames from a track as one utterance.
        Your VAD should control when tracks are published/unpublished,
        so each track = one speech segment.
        """
        audio_stream = rtc.AudioStream(track)
        frames: list[bytes] = []
        raw_frames: list[bytes] = []

        async for event in audio_stream:
            frame: rtc.AudioFrame = event.frame
            raw = bytes(frame.data)
            # Frame is already MONO from LiveKit (we request mono subscription)
            encoded = self._proc.process_frame(raw)
            frames.append(encoded)
            raw_frames.append(raw)

        if frames:
            await self.process_utterance(frames, raw_frames, participant.identity)

    async def process_utterance(
        self,
        encoded_frames: list[bytes],
        raw_frames: list[bytes],
        source_id: str = "unknown",
    ) -> None:
        """
        Public method — can be called directly from an external VAD callback.

        encoded_frames : Smartflo-ready bytes (PCMU/PCMA/linear16)
        raw_frames     : original 48kHz int16 PCM frames (for WAV saving)
        source_id      : participant identity or any label
        """
        utt_id   = f"{self._sid}-{self._utt_idx:04d}"
        self._utt_idx += 1
        t_start  = time.monotonic()

        logger.info(f"[{utt_id}] Processing {len(encoded_frames)} frames from '{source_id}'")

        # ── 1. Save original audio ──────────────────────────────────────
        orig_wav  = self._proc.frames_to_wav(raw_frames, sample_rate=settings.audio.input_sample_rate)
        orig_path = str(self._out / f"{utt_id}_original.wav")
        Path(orig_path).write_bytes(orig_wav)

        # ── 2. ASR via Smartflo ─────────────────────────────────────────
        transcript = ""
        confidence = 0.0
        try:
            async with SmartfloASRClient(settings.smartflo) as asr:
                await asr.start_stream()
                for frame in encoded_frames:
                    await asr.send_audio(frame)
                transcript = await asr.end_stream()

            # Pull confidence from last final result if available
            finals = [r for r in asr._results if r.is_final]
            confidence = finals[-1].confidence if finals else 0.0

        except Exception as exc:
            logger.error(f"[{utt_id}] ASR error: {exc}")
            transcript = ""

        # ── 3. Priya TTS re-synthesis ───────────────────────────────────
        tts_path = ""
        if transcript:
            try:
                async with PriyaTTSClient(settings.tts) as tts:
                    tts_wav = await tts.synthesize(transcript)
                tts_path = str(self._out / f"{utt_id}_tts.wav")
                Path(tts_path).write_bytes(tts_wav)
            except Exception as exc:
                logger.error(f"[{utt_id}] TTS error: {exc}")

        # ── 4. Log transcript + audio paths ────────────────────────────
        duration = time.monotonic() - t_start
        self._logger.record(
            utterance_id=utt_id,
            transcript=transcript,
            original_audio_path=orig_path,
            tts_audio_path=tts_path,
            confidence=confidence,
            duration_s=duration,
            notes=f"source={source_id}",
        )

        # ── 5. Publish to room ──────────────────────────────────────────
        import json
        payload = json.dumps({
            "utterance_id": utt_id,
            "transcript":   transcript,
            "confidence":   confidence,
            "tts_audio":    tts_path,
        }).encode()
        await self._room.local_participant.publish_data(payload, topic=ROOM_TOPIC)


if __name__ == "__main__":
    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            worker_type=agents.WorkerType.ROOM,
        )
    )

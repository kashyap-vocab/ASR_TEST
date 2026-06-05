"""
evaluation/evaluator.py

Saves transcripts and audio paths per session.
No WER/CER — transcript-only logging + JSON report.

Output per utterance:
  output/{id}_original.wav     — audio captured from LiveKit
  output/{id}_tts.wav          — Priya TTS re-synthesis (what ASR heard)
  output/{id}_transcript.json  — session metadata + transcript
  output/session_log.jsonl     — append-only log across all utterances
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path

from loguru import logger
from rich.console import Console

from config.settings import OutputConfig

console = Console()


@dataclass
class TranscriptRecord:
    utterance_id: str
    timestamp: str
    transcript: str
    confidence: float
    original_audio: str   # path to captured WAV
    tts_audio: str        # path to Priya TTS WAV
    duration_s: float
    notes: str = ""


class TranscriptLogger:
    """
    Saves a transcript record + audio paths for every utterance.
    Appends to a JSONL session log for easy downstream parsing.
    """

    def __init__(self, config: OutputConfig) -> None:
        self._cfg = config
        Path(config.output_dir).mkdir(parents=True, exist_ok=True)
        Path(config.logs_dir).mkdir(parents=True, exist_ok=True)
        self._log_path = Path(config.output_dir) / "session_log.jsonl"

    def record(
        self,
        utterance_id: str,
        transcript: str,
        original_audio_path: str,
        tts_audio_path: str,
        confidence: float = 0.0,
        duration_s: float = 0.0,
        notes: str = "",
    ) -> TranscriptRecord:
        rec = TranscriptRecord(
            utterance_id=utterance_id,
            timestamp=datetime.utcnow().isoformat(),
            transcript=transcript,
            confidence=confidence,
            original_audio=original_audio_path,
            tts_audio=tts_audio_path,
            duration_s=duration_s,
            notes=notes,
        )

        # Per-utterance JSON
        out = Path(self._cfg.output_dir) / f"{utterance_id}_transcript.json"
        out.write_text(json.dumps(asdict(rec), indent=2))

        # Append to session log
        with open(self._log_path, "a") as fh:
            fh.write(json.dumps(asdict(rec)) + "\n")

        self._print(rec)
        return rec

    def _print(self, rec: TranscriptRecord) -> None:
        console.print(
            f"\n[bold cyan][{rec.utterance_id}][/] "
            f"[yellow]{rec.transcript or '(empty)'}[/] "
            f"[dim](conf={rec.confidence:.0%} | {rec.duration_s:.1f}s)[/]"
        )
        if rec.tts_audio:
            console.print(f"  [dim]TTS regen → {rec.tts_audio}[/]")

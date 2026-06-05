"""
config/settings.py
Central config — loaded from .env
"""
from __future__ import annotations
import os
from dataclasses import dataclass, field
from dotenv import load_dotenv

load_dotenv()


@dataclass
class LiveKitConfig:
    url: str        = field(default_factory=lambda: os.environ["LIVEKIT_URL"])
    api_key: str    = field(default_factory=lambda: os.environ["LIVEKIT_API_KEY"])
    api_secret: str = field(default_factory=lambda: os.environ["LIVEKIT_API_SECRET"])


@dataclass
class SmartfloConfig:
    """
    Tata Smartflo ASR.
    Audio must arrive as MONO, 8000 Hz, PCMU / PCMA / linear16.
    """
    url: str         = field(default_factory=lambda: os.environ["SMARTFLO_ASR_URL"])
    api_key: str     = field(default_factory=lambda: os.environ["SMARTFLO_API_KEY"])
    language: str    = field(default_factory=lambda: os.getenv("SMARTFLO_LANGUAGE", "en-IN"))
    sample_rate: int = field(default_factory=lambda: int(os.getenv("SMARTFLO_SAMPLE_RATE", "8000")))
    codec: str       = field(default_factory=lambda: os.getenv("SMARTFLO_CODEC", "pcmu"))

    SUPPORTED_SAMPLE_RATES = {8000, 16000}
    SUPPORTED_CODECS       = {"pcmu", "pcma", "linear16"}

    def __post_init__(self) -> None:
        if self.sample_rate not in self.SUPPORTED_SAMPLE_RATES:
            raise ValueError(f"Smartflo: unsupported rate {self.sample_rate}. Use {self.SUPPORTED_SAMPLE_RATES}")
        if self.codec not in self.SUPPORTED_CODECS:
            raise ValueError(f"Smartflo: unsupported codec '{self.codec}'. Use {self.SUPPORTED_CODECS}")


@dataclass
class TTSConfig:
    """Priya TTS service."""
    api_url: str     = field(default_factory=lambda: os.getenv("PRIYA_TTS_API_URL", "http://192.168.30.251:6002/synthesize"))
    voice: str       = field(default_factory=lambda: os.getenv("TTS_VOICE", "Priya"))
    sample_rate: int = field(default_factory=lambda: int(os.getenv("TTS_SAMPLE_RATE", "16000")))
    format: str      = field(default_factory=lambda: os.getenv("TTS_FORMAT", "wav"))


@dataclass
class AudioPipelineConfig:
    """
    ASR engine expects MONO input — no stereo conversion needed.
    LiveKit delivers 48 kHz; we resample down to Smartflo's rate.
    """
    input_sample_rate: int  = field(default_factory=lambda: int(os.getenv("INPUT_SAMPLE_RATE", "48000")))
    target_sample_rate: int = field(default_factory=lambda: int(os.getenv("TARGET_SAMPLE_RATE", "8000")))
    channels: int           = 1   # ASR is MONO — fixed
    frame_duration_ms: int  = field(default_factory=lambda: int(os.getenv("FRAME_DURATION_MS", "20")))
    pre_emphasis: float     = field(default_factory=lambda: float(os.getenv("PRE_EMPHASIS", "0.97")))


@dataclass
class OutputConfig:
    output_dir: str = field(default_factory=lambda: os.getenv("OUTPUT_DIR", "./output"))
    logs_dir: str   = field(default_factory=lambda: os.getenv("LOGS_DIR", "./logs"))


@dataclass
class Settings:
    livekit:  LiveKitConfig      = field(default_factory=LiveKitConfig)
    smartflo: SmartfloConfig     = field(default_factory=SmartfloConfig)
    tts:      TTSConfig          = field(default_factory=TTSConfig)
    audio:    AudioPipelineConfig = field(default_factory=AudioPipelineConfig)
    output:   OutputConfig       = field(default_factory=OutputConfig)


settings = Settings()

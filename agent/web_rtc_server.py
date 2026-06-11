import asyncio
import logging
import os
import sys
import time
from pathlib import Path

# Ensure project root is on sys.path
_project_root = Path(__file__).parent.parent
if str(_project_root) not in sys.path:
    sys.path.insert(0, str(_project_root))

from dotenv import load_dotenv

load_dotenv()


def _bootstrap_ssl_ca_bundle() -> None:
    """Point OpenSSL/Python at Mozilla CA certs when the platform bundle is missing."""
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR") or os.environ.get(
        "REQUESTS_CA_BUNDLE"
    ):
        return
    try:
        import certifi

        pem = certifi.where()
        os.environ["SSL_CERT_FILE"] = pem
        os.environ["REQUESTS_CA_BUNDLE"] = pem
    except ImportError:
        pass


_bootstrap_ssl_ca_bundle()

for _noisy in (
    "livekit",
    "livekit.rtc",
    "livekit.agents",
    "livekit.plugins.elevenlabs",
    "livekit.plugins.deepgram",
    "livekit.plugins.google",
    "livekit.plugins.silero",
    "livekit.plugins.turn_detector",
    "livekit.plugins.noise_cancellation",
    "httpx",
    "httpcore",
    "google_genai",
    "google.genai",
    "grpc",
):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

from livekit import agents, rtc
from livekit.agents import (
    Agent,
    AgentSession,
    MetricsCollectedEvent,
    UserInputTranscribedEvent,
    metrics as lk_metrics,
    room_io,
)
# from livekit.plugins import deepgram  # replaced by in-house CustomASR
from livekit.plugins import noise_cancellation, silero

from agent.custom_asr import CustomASRSTT
from agent.metrics import MetricsTracker
from agent.priya_tts import PriyaTTS


def _env_float(key: str, default: float) -> float:
    raw = (os.getenv(key) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("Invalid float for %s=%r — using %.4f", key, raw, default)
        return default


def _env_int(key: str, default: int) -> int:
    raw = (os.getenv(key) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("Invalid int for %s=%r — using %s", key, raw, default)
        return default


def _silero_min_silence_s() -> float:
    sec_raw = (os.getenv("SILERO_MIN_SILENCE_SECONDS") or "").strip()
    if sec_raw:
        try:
            return max(0.05, float(sec_raw))
        except ValueError:
            pass
    ms = _env_int("SILERO_MIN_SILENCE_MS", 600)
    return max(0.05, ms / 1000.0)


# def _deepgram_endpointing_ms() -> int:
#     raw = (os.getenv("DEEPGRAM_ENDPOINTING_MS") or "25").strip().lower()
#     if raw in ("disable", "none", "off"):
#         return 0
#     try:
#         return max(0, int(float(raw)))
#     except ValueError:
#         return 25


def _session_endpointing_delays() -> tuple[float, float]:
    # Prefer MIN/MAX_ENDPOINTING_DELAY from .env; fall back to AGENT_* keys.
    min_s = max(0.0, _env_float("MIN_ENDPOINTING_DELAY", _env_float("AGENT_MIN_ENDPOINTING_DELAY_S", 0.6)))
    max_s = max(0.0, _env_float("MAX_ENDPOINTING_DELAY", _env_float("AGENT_MAX_ENDPOINTING_DELAY_S", 1.8)))
    if min_s > max_s:
        min_s, max_s = max_s, min_s
    return min_s, max_s


def _build_stt() -> CustomASRSTT:
    """In-house WebSocket ASR — configured via ASR_API_URL and ASR_* in .env."""
    asr_url = (os.getenv("ASR_API_URL") or "").strip()
    if not asr_url:
        raise ValueError("ASR_API_URL is required for CustomASR (e.g. ws://host:5074/ws/transcribe)")
    return CustomASRSTT(
        base_url=asr_url,
        language=(os.getenv("ASR_LANGUAGE") or "hi-IN").strip(),
        sample_rate=_env_int("ASR_SAMPLE_RATE", 16000),
        chunk_size=_env_int("ASR_CHUNK_SIZE", 640),
    )


def _build_tts() -> PriyaTTS:
    """Priya HTTP TTS — configured via PRIYA_TTS_URL and PRIYA_TTS_SAMPLE_RATE."""
    return PriyaTTS()


def _greeting_text() -> str:
    return (
        os.getenv("ECHO_GREETING_TEXT")
        or "नमस्ते। जो आप बोलेंगे, मैं वही दोहराऊँगी।"
    ).strip()


def _bridge_greeting_delay_s() -> float:
    return max(0.0, _env_float("BRIDGE_GREETING_DELAY_SEC", 0.15))


class EchoAgent(Agent):
    """No LLM — only relays user speech through TTS."""

    def __init__(self) -> None:
        super().__init__(instructions="ASR-to-TTS echo. Do not generate replies.")


def prewarm(proc: agents.JobProcess):
    print("🔥 PREWARMING MODELS...")
    vad_min_silence_s = _silero_min_silence_s()
    proc.userdata["vad"] = silero.VAD.load(min_silence_duration=vad_min_silence_s)
    proc.userdata["stt"] = _build_stt()
    # --- Deepgram (disabled) ---
    # dg_endpoint = _deepgram_endpointing_ms()
    # proc.userdata["stt"] = deepgram.STT(
    #     model="nova-3",
    #     language="hi",
    #     interim_results=True,
    #     no_delay=True,
    #     endpointing_ms=dg_endpoint,
    # )


async def my_agent(ctx: agents.JobContext):
    call_id = ctx.room.name or "unknown"
    print(f"✅ Job accepted for room: {call_id}")

    logger.info("[%s] Connecting to LiveKit room...", call_id)
    await ctx.connect()
    logger.info("[%s] ✅ Connected to LiveKit room", call_id)

    disconnect_event = asyncio.Event()

    @ctx.room.on("reconnecting")
    def on_reconnecting():
        logger.warning("[%s] ⚠️ Network fluctuation — room reconnecting", call_id)

    @ctx.room.on("reconnected")
    def on_reconnected():
        logger.info("[%s] ✅ Room reconnected", call_id)

    @ctx.room.on("disconnected")
    def on_room_disconnect(reason=None):
        logger.info("[%s] 🔴 Room disconnected (reason=%s)", call_id, reason)
        disconnect_event.set()

    bridge_connected = asyncio.Event()
    session_tts = _build_tts()
    logger.info(
        "[%s] TTS: Priya (%s, %s Hz)",
        call_id,
        os.getenv("PRIYA_TTS_URL", ""),
        os.getenv("PRIYA_TTS_SAMPLE_RATE", "22050"),
    )
    tracker = MetricsTracker(tts_provider=session_tts.provider)
    tracker.start_turn()

    min_endpoint_s, max_endpoint_s = _session_endpointing_delays()
    silero_s = _silero_min_silence_s()
    logger.info(
        "[%s] ASR: CustomASR (%s, %s Hz, chunk=%s) | EOU min/max=%.3fs/%.3fs silero=%.3fs",
        call_id,
        os.getenv("ASR_API_URL", ""),
        os.getenv("ASR_SAMPLE_RATE", "16000"),
        os.getenv("ASR_CHUNK_SIZE", "640"),
        min_endpoint_s,
        max_endpoint_s,
        silero_s,
    )

    session = AgentSession(
        min_endpointing_delay=min_endpoint_s,
        max_endpointing_delay=max_endpoint_s,
        stt=ctx.proc.userdata["stt"],
        tts=session_tts,
        vad=ctx.proc.userdata["vad"],
        allow_interruptions=True,
    )

    echo_lock = asyncio.Lock()
    transcript_log: list[tuple[str, str, float]] = []

    async def _echo_transcript(text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        async with echo_lock:
            logger.info("[%s] 🔁 Echo TTS: %s", call_id, text)
            transcript_log.append(("assistant", text, time.monotonic()))
            try:
                # allow_interruptions=False: start TTS immediately (do not wait for
                # user silence) and do not cancel playback when mic/VAD sees audio.
                handle = session.say(
                    text,
                    allow_interruptions=False,
                    add_to_chat_ctx=False,
                )
                await handle.wait_for_playout()
                if handle.interrupted:
                    logger.warning("[%s] TTS echo interrupted before playout finished", call_id)
                else:
                    logger.info("[%s] ✅ TTS playout finished", call_id)
            except RuntimeError as exc:
                logger.warning("[%s] TTS echo skipped: %s", call_id, exc)
            except Exception as exc:
                logger.warning("[%s] TTS echo failed: %s", call_id, exc, exc_info=True)
            finally:
                tracker.start_turn()

    @session.on("user_input_transcribed")
    def on_user_input_transcribed(ev: UserInputTranscribedEvent):
        if not ev.is_final:
            return
        transcript = (ev.transcript or "").strip()
        if not transcript:
            return
        logger.info("[%s] 👤 User speech: %s", call_id, transcript)
        transcript_log.append(("user", transcript, time.monotonic()))
        asyncio.create_task(_echo_transcript(transcript))

    @session.on("error")
    def on_session_error(err):
        logger.error("[%s] ❌ Session error: %s", call_id, err)

    @session.on("metrics_collected")
    def on_metrics_collected(ev: MetricsCollectedEvent):
        tracker.on_metrics(ev)
        if isinstance(ev.metrics, lk_metrics.TTSMetrics):
            tracker.start_turn()

    @ctx.room.on("participant_connected")
    def on_participant_connected(participant_details):
        identity = str(participant_details.identity or "")
        logger.info("[%s] 📞 Participant connected: %s", call_id, identity)
        bridge_connected.set()

    if ctx.room.remote_participants:
        bridge_connected.set()

    try:
        await session.start(
            room=ctx.room,
            agent=EchoAgent(),
            room_options=room_io.RoomOptions(
                audio_input=room_io.AudioInputOptions(
                    noise_cancellation=lambda params: (
                        noise_cancellation.BVCTelephony()
                        if params.participant.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP
                        else noise_cancellation.BVC()
                    ),
                ),
            ),
        )
        logger.info("[%s] ✅ AgentSession started — waiting for caller audio path...", call_id)

        try:
            await asyncio.wait_for(bridge_connected.wait(), timeout=120.0)
            await asyncio.sleep(_bridge_greeting_delay_s())
            logger.info("[%s] ✅ Audio path ready", call_id)
        except asyncio.TimeoutError:
            logger.warning("[%s] ⚠️ No participant within 120s — aborting", call_id)
            return

        greeting = _greeting_text()
        if greeting:
            logger.info("[%s] 🎙️ Greeting: %s", call_id, greeting)
            transcript_log.append(("assistant", greeting, time.monotonic()))
            try:
                handle = session.say(
                    greeting,
                    allow_interruptions=False,
                    add_to_chat_ctx=False,
                )
                await asyncio.wait_for(handle.wait_for_playout(), timeout=30.0)
            except Exception as exc:
                logger.warning("[%s] Greeting playback failed: %s", call_id, exc)

        logger.info("[%s] Ready — speak and your words will be echoed back", call_id)

        def on_session_close(_ev):
            disconnect_event.set()

        session.once("close", on_session_close)
        logger.info("[%s] Waiting for room disconnect...", call_id)
        await disconnect_event.wait()

    finally:
        tracker.print_session_summary(call_id=call_id)
        if transcript_log:
            print(f"\n📋 Transcript ({call_id}):")
            prev_t = None
            for idx, (role, text, mono_t) in enumerate(transcript_log, start=1):
                gap = ""
                if prev_t is not None:
                    delta = mono_t - prev_t
                    if delta >= 0.5:
                        gap = f" (+{delta:.1f}s)"
                print(f"   {idx}. [{role}]{gap} {text}")
                prev_t = mono_t


server = agents.WorkerOptions(
    agent_name="LTFS_SurveyAgent-Soma",
    entrypoint_fnc=my_agent,
    prewarm_fnc=prewarm,
    num_idle_processes=1,
)

if __name__ == "__main__":
    agents.cli.run_app(server)

# LTFS LiveKit Survey Agent (Hindi Voice)

End-to-end stack for **एल एंड टी फाइनेंस** outbound **payment-feedback** calls: a **LiveKit Agents** worker handles real-time **Hindi STT → Gemini → Priya TTS**, optional **SmartFlo** telephony bridge, **FastAPI** backend, **React** dashboard, and **PostgreSQL** persistence.

---

## What this system does

1. **Dispatch** a LiveKit room + agent job (manual dialer UI or auto-dialer API).
2. **Bridge** PSTN audio via SmartFlo (WebSocket + audio to LiveKit).
3. **Run** a voice agent that follows a scripted **survey flow** (loan → payment → mode → amounts → field-executive path when applicable).
4. **Store** transcripts and structured feedback in the database when the call ends or disconnects.

---

## High-level architecture

```mermaid
flowchart LR
  subgraph telephony["Telephony"]
    SF[SmartFlo]
  end
  subgraph livekit["LiveKit Cloud"]
    RM[Room]
  end
  subgraph worker["Agent worker"]
    STT[Deepgram STT]
    LLM[Gemini]
    TTS[Priya TTS]
    AG[SurveyAssistant]
  end
  subgraph app["Application"]
    API[FastAPI :8000]
    FE[React build]
    DB[(PostgreSQL)]
  end
  SF <-->|WebSocket / media| RM
  RM <-->|WebRTC| worker
  AG --> STT --> LLM --> TTS
  AG --> RM
  API --> DB
  API --> livekit
  FE --> API
```

- **`agent/web_rtc_server.py`** — LiveKit **Worker** entrypoint (`LTFS_SurveyAgent-Soma`): `AgentSession` with VAD (Silero), turn detection (multilingual), STT (Deepgram `nova-3`, Hindi), LLM (Google Gemini), TTS (Priya over HTTP + Hindi sentence tokenizer).
- **`agent/survey_agent.py`** — System instructions + **function tools** (`store_*`, `complete_survey`, `end_call` via `EndCallTool`).
- **`smart-flo/`** — SmartFlo WebSocket bridge (`/smartflo/stream`) connecting carrier to LiveKit.
- **`api/`** — REST + WebSocket + static UI; creates rooms, metadata, dispatch.
- **`db/`** — SQLAlchemy models and persistence (`agent/db_storage.py` flushes on session end).

---

## Repository layout

| Path | Role |
|------|------|
| `agent/web_rtc_server.py` | LiveKit worker: session lifecycle, greeting, **silence watchdog**, metrics, Gemini patch |
| `agent/survey_agent.py` | `SurveyAssistant` — prompts, tools, feedback session keys |
| `agent/priya_tts.py` | Priya HTTP TTS plugin |
| `agent/db_storage.py` | In-memory `feedback_sessions` + DB flush |
| `agent/callback_schedule.py` | Hindi/Hinglish callback time parser (IST) |
| `agent/metrics.py` | Per-turn latency / cost summaries |
| `agent/latency_fillers.py` | Optional Hindi backchannels while LLM/TTS runs |
| `api/main.py` | FastAPI app: `/api/*`, WebSocket, React static |
| `api/customer_api.py` | Customers, calls, LiveKit room creation |
| `api/auto_dialer.py` | Batch outbound dispatch |
| `api/callback_scheduler.py` | Scheduled callback auto-dial |
| `api/callback_api.py` | Callback queue REST API |
| `api/outbound_calls.py` | Shared LiveKit + SmartFlo outbound helper |
| `smart-flo/smartflow_bridge.py` | SmartFlo ↔ LiveKit bridge |
| `frontend/` | React dashboard (build output served by API) |
| `db/` | Models, migrations helpers, `DATABASE_URL` |
| `docker-compose.yml` | Optional deploy: nginx + bridge API + agent |
| `start.sh` | Local full stack: build FE, download agent assets, agent dev, API |

---

## Prerequisites

- **Python** 3.11+ (3.13 supported; see `requirements.txt` / `audioop-lts`).
- **Node.js** + npm (for `frontend/` builds when using `start.sh`).
- **PostgreSQL** and a valid **`DATABASE_URL`** (SQLAlchemy).
- **LiveKit** project: `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`.
- **Google AI (Gemini)** — `GOOGLE_API_KEY` (used by `livekit-plugins-google`).
- **Deepgram** API key (LiveKit agents plugin env, typically `DEEPGRAM_API_KEY` per LiveKit docs).
- **Priya TTS** endpoint — `PRIYA_TTS_URL` (see `agent/priya_tts.py`).
- Optional **SmartFlo** credentials for real PSTN (`SMARTFLO_*` in `api/smartflo_client.py` / bridge).

Copy `.env.sample` to `.env` if your repo provides it; **`start.sh`** requires `.env` at the project root.

---

## Quick start (local)

```bash
cd Livekit_Flow
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
# Configure .env (see table below)
./start.sh
```

What `start.sh` does:

1. Builds `frontend/` (`npm run build`).
2. Runs `python agent/web_rtc_server.py download-files` (turn-detector assets).
3. Starts the agent in **dev** mode (`python agent/web_rtc_server.py dev`).
4. Starts `python api/main.py` (default port **8000**).

Open **http://localhost:8000** for the UI. Use **Ctrl+C** to stop all background jobs.

Optional public URL for SmartFlo webhook testing:

```bash
./start.sh --ngrok
```

---

## Environment variables (reference)

Values are read via `python-dotenv` where applicable. This is **not** exhaustive; grep the repo for `os.getenv` when adding new features.

### Core

| Variable | Purpose |
|----------|---------|
| `DATABASE_URL` | PostgreSQL connection string (**required** for `db/database.py`) |
| `LIVEKIT_URL` | e.g. `wss://...livekit.cloud` |
| `LIVEKIT_API_KEY` / `LIVEKIT_API_SECRET` | Server API access (room create, dispatch) |
| `GOOGLE_API_KEY` | Gemini / Google GenAI |

### Agent / LLM (`agent/web_rtc_server.py`)

| Variable | Default / notes |
|----------|-----------------|
| `GEMINI_MODEL` | `gemini-2.5-flash` |
| `GEMINI_TEMPERATURE` | `0.1` |
| `GEMINI_MAX_OUTPUT_TOKENS` | optional |
| `GEMINI_TOP_P` / `GEMINI_TOP_K` | optional |
| `GEMINI_EMPTY_STOP_PATCH` | `1` — tolerate Gemini empty STOP after hangup |
| `SILERO_MIN_SILENCE_SECONDS` or `SILERO_MIN_SILENCE_MS` | VAD trailing silence |
| `DEEPGRAM_ENDPOINTING_MS` | `25` (use `disable` / `0` to turn off) |
| `AGENT_MIN_ENDPOINTING_DELAY_S` / `AGENT_MAX_ENDPOINTING_DELAY_S` | LiveKit session end-of-turn delay |

### TTS / Priya (`agent/priya_tts.py`, `web_rtc_server.py`)

| Variable | Purpose |
|----------|---------|
| `PRIYA_TTS_URL` | Synthesis HTTP endpoint |
| `PRIYA_HINDI_STREAMING` | `1` — `StreamAdapter` + Hindi tokenizer (default on) |
| `PRIYA_TTS_SAMPLE_RATE`, `PRIYA_TTS_TIMEOUT_S`, … | See `priya_tts.py` |

### Latency fillers (`agent/latency_fillers.py`)

| Variable | Default |
|----------|---------|
| `LATENCY_FILLER_ENABLED` | `1` |
| `LATENCY_FILLER_PROBABILITY` | `1` |
| `LATENCY_FILLER_DEBOUNCE_S` | `2.5` |
| `LATENCY_FILLER_PHRASES` | optional `|` or newline separated |

### Silence watchdog (`agent/web_rtc_server.py`)

After an **assistant** chat turn finishes playing (debounced TTS idle), if the user sends **no final STT** within **`SILENCE_PROMPT_SECONDS`**, the worker plays **“क्या आप मुझे सुन पा रहे हैं?”** once. If there is still no response within **`SILENCE_DISCONNECT_SECONDS`**, the session shuts down and hangup is signaled.

| Variable | Default |
|----------|---------|
| `SILENCE_PROMPT_SECONDS` | `10` |
| `SILENCE_DISCONNECT_SECONDS` | `10` |
| `SILENCE_TTS_IDLE_DEBOUNCE_S` | `1.5` — quiet time after last TTS chunk (multi-sentence replies) |

### Metrics (`agent/metrics.py`)

| Variable | Purpose |
|----------|---------|
| `METRICS_TTS_LIMIT_MS`, `METRICS_TTS_PROVIDER` | Alert thresholds |
| `METRICS_TTS_USD_PER_10K_CHARS` | Illustrative cost line |

### API / SmartFlo / backfill

| Variable | Purpose |
|----------|---------|
| `SMARTFLO_API_KEY`, `SMARTFLO_API_URL`, `SMARTFLO_FROM_NUMBER`, … | Outbound click-to-call |
| `ENABLE_LLM_FEEDBACK_BACKFILL`, `LLM_FEEDBACK_BACKFILL_INTERVAL_SECONDS` | Scheduled DB backfill |

### Callback scheduler

| Variable | Default | Purpose |
|----------|---------|---------|
| `ENABLE_CALLBACK_SCHEDULER` | `true` | Auto-dial due callbacks |
| `CALLBACK_SCHEDULER_INTERVAL_SECONDS` | `60` | How often to check for due callbacks |
| `CALLBACK_SCHEDULER_MAX_CONCURRENT` | `2` | Max parallel callback dials |
| `UVICORN_WORKERS` | `1` | API worker count (prefer 1 for scheduler) |

See **[docs/CALLBACK.md](docs/CALLBACK.md)** for the full callback flow (capture → DB → auto/manual dial).

---

## Survey agent behaviour (prompt summary)

Implemented in **`agent/survey_agent.py`** (instructions) plus tools:

- **Hindi (देवनागरी)** output, **feminine** grammar, company name **एल एंड टी फाइनेंस**.
- **Flow order:** identity → loan → last-month payment → remaining slots (one question at a time).
- **Summary:** **only once at the end**, after all required fields for that path are collected — **no** step-by-step recap of payment details.
- **Field executive:** when mode is FE, **नाम** and **संपर्क नंबर** are mandatory (`store_field_executive`); then online vs cash / receipt questions as scripted.
- **Third party / relative:** collect **name** and **relation** before continuing.
- **Silence:** the model is told **not** to repeat the “can you hear me” line — the **worker** may play it automatically (see above).
- **End:** `end_call()` through `EndCallTool` after closing thank-you (or on silence disconnect from worker).

Greeting text is spoken from **`web_rtc_server.py`** after the SmartFlo bridge joins the room (so the callee is on the line).

---

## Docker Compose (optional)

`docker-compose.yml` defines:

- **`api`** — bridge/API image (FastAPI on 8000, `env_file: .env`).
- **`agent`** — agent image (command `python start_agent.py start` in the published image; local dev uses `web_rtc_server.py` directly).
- **`nginx`** — TLS front (requires `./nginx.conf`, cert mounts).

Override images: `BRIDGE_IMAGE`, `AGENT_IMAGE`.

---

## Operations and troubleshooting

### Turn detector assets missing

Run once (also done by `start.sh`):

```bash
python agent/web_rtc_server.py download-files
```

### SSL errors to Deepgram / HTTPS

`web_rtc_server.py` sets `SSL_CERT_FILE` from **certifi** when the platform bundle is missing (common on macOS Python.org builds).

### “Double LLM” / high latency in logs

Long transcripts inflate prompt tokens; TTS is chunked (Priya + Hindi tokenizer). Tune **Gemini** env vars, **endpointing**, and **Silero** only with measurement — aggressive cuts can clip Hindi turns.

### Silence watchdog vs long TTS

Multi-chunk replies reset an internal **TTS-idle debounce** (`SILENCE_TTS_IDLE_DEBOUNCE_S`) so the 10 s timer starts **after** playback finishes, not after the first audio chunk.

### Database flush errors

Ensure tool/session types match DB columns (e.g. boolean fields). Persist path: `_persist_feedback_to_db_sync` in `agent/db_storage.py` on session `finally`.

---

## Agent CLI

The worker is registered as:

```text
agent_name="LTFS_SurveyAgent-Soma"
```

Standard LiveKit Agents CLI:

```bash
python agent/web_rtc_server.py dev
# or `download-files`, production entry per your deployment
```

---

## License / ownership

Internal LTFS / project-specific — add your license file if this repository is published.

---

## See also

- **[Callback scheduling & auto-dial](docs/CALLBACK.md)** — capture on live calls, DB fields, scheduler, manual dial, API
- [LiveKit Agents](https://docs.livekit.io/agents/)
- LiveKit Python SDK and plugins versions are pinned in `requirements.txt` (e.g. `livekit-agents==1.4.5`).

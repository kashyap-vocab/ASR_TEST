"""
Backfill customer_feedback rows from conversation transcripts using Gemini.
Usage:
  python scripts/backfill_feedback_with_llm.py
"""
from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from google import genai
from sqlalchemy import func

# Ensure project root is on sys.path when running as a script.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from db.database import SessionLocal
from db.models import Conversation, CustomerFeedback

CONNECTED_SUB_DISPOSITIONS = {
    "Full Survey Completed",
    "Call Disconnected",
    "Customer Refusal",
    "Language Barrier",
    "Call Disconnected (Customer Unresponsive)",
    "Call Disconnected (Mid)",
    "No response from Customer",
    "BOT Silence/No Audio",
    "BOT Not Responding",
    "Speech Recognition Error",
    "Latency/Delay/Interruption",
    "Wrong Number",
    "Scheduled Call Back",
}

# Not-connected maps to a single value: missedcall (no sub-disposition needed)
NOT_CONNECTED_SUB_DISPOSITIONS: set[str] = set()


def _normalize_disposition(value: Any) -> str:
    text = (str(value or "").strip().lower()).replace("-", "_").replace(" ", "_")
    if text in {"connected", "connect"}:
        return "connected"
    if text in {"not_connect", "not_connected", "notconnect", "notconnected"}:
        return "not_connected"
    return "connected"


def _normalize_sub_disposition(value: Any) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    # Preserve your naming format from sheet.
    return text



def _to_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"true", "yes", "y", "1"}:
        return True
    if text in {"false", "no", "n", "0"}:
        return False
    return None


def _to_date(value: Any) -> date | None:
    if not value:
        return None
    text = str(value).strip()
    # Accept YYYY-MM-DD only to avoid ambiguous parsing.
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def _safe_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _apply_callback_fields_ist(
    feedback: CustomerFeedback, sub_disposition: str | None
) -> None:
    """
    Match live `survey_agent.store_callback_requested`: when the outcome is a
    scheduled callback, persist callback_date and callback_time as the current
    Asia/Kolkata instant (the moment the callback request is recorded), not a
    slot parsed from the transcript.

    Backfill uses “now” at classification time because the transcript does not
    carry a reliable separate event timestamp for when the customer asked to be
    called back.

    If sub_disposition is not 'Scheduled Call Back', clear both fields so a
    prior backfill or other source cannot leave stale callback metadata.
    """
    if sub_disposition == "Scheduled Call Back":
        now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
        feedback.callback_date = now_ist.date()
        feedback.callback_time = now_ist.time().replace(microsecond=0)
    else:
        feedback.callback_date = None
        feedback.callback_time = None


def _finalize_remark(
    inferred: dict[str, Any],
    disposition: str,
    sub_disp: str | None,
    six_fields_complete: bool,
) -> str | None:
    """
    Prefer the model's remark; append a short note when post-processing changes
    sub_disposition (invalid sub → Mid, or six-field rule → Full Survey).
    """
    base = _safe_str(inferred.get("remark"))
    llm_sub = _normalize_sub_disposition(inferred.get("sub_disposition"))

    if disposition == "connected" and six_fields_complete and sub_disp == "Full Survey Completed":
        if llm_sub != "Full Survey Completed":
            extra = (
                "Validation: all six core survey fields were present; "
                "sub-disposition set to Full Survey Completed."
            )
            return f"{base.rstrip()} {extra}".strip() if base else extra

    if disposition == "connected" and sub_disp == "Call Disconnected (Mid)":
        if llm_sub is None or llm_sub not in CONNECTED_SUB_DISPOSITIONS:
            extra = (
                "Validation: model sub-disposition was not in the allowed list; "
                "recorded as Call Disconnected (Mid)."
            )
            return f"{base.rstrip()} {extra}".strip() if base else extra

    return base


def _infer_feedback_from_transcript(client: genai.Client, transcript: str) -> dict[str, Any]:
    ref = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    ref_year = ref.year
    this_month_label = date(ref.year, ref.month, 1).strftime("%B %Y")
    if ref.month == 1:
        prev_y, prev_m = ref.year - 1, 12
    else:
        prev_y, prev_m = ref.year, ref.month - 1
    last_month_label = date(prev_y, prev_m, 1).strftime("%B %Y")
    prompt = f"""
You are extracting structured call feedback for a loan payment call.
Given transcript lines, return STRICT JSON only with this exact schema:
{{
  "identity_confirmed": true|false|null,
  "loan_taken": true|false|null,
  "last_month_payment": true|false|null,
  "payee": string|null,
  "payee_name": string|null,
  "payee_contact": string|null,
  "payment_date": "YYYY-MM-DD"|null,
  "payment_amount": string|null,
  "payment_mode": string|null,
  "payment_reason": string|null,
  "field_executive_name": string|null,
  "field_executive_contact": string|null,
  "customer_name": string|null,
  "disposition": "connected"|"not_connected"|null,
  "sub_disposition": string|null,
  "remark": string|null
}}

Rules:
- Use null when unknown. Never invent facts.
- Reference "today" for this extraction: {ref.isoformat()}. Current calendar month: **{this_month_label}** (year {ref_year}). "Last month" / equivalent Hindi phrases mean **{last_month_label}**; "this month" means **{this_month_label}**. Resolve relative months only from this reference — never a stale month/year from training defaults.
- When the transcript implies a date but does not name a year, use {ref_year}. When it implies "last month" with only a day, use month/year of **{last_month_label}**. Do not default payment_date to 2024 (or any stale year) unless the transcript explicitly states that year.
- last_month_payment must be boolean or null.
- payment_date must be YYYY-MM-DD or null.
- disposition: "connected" if the customer answered and any conversation occurred; "not_connected" if the call was never answered (missed call / no pickup).
- For "connected" calls, set sub_disposition to EXACTLY one of these values:
    "Full Survey Completed"                   — MANDATORY when the customer answered ALL 6 of these questions:
                                                  1. Did you take a loan from L&T Finance? (loan_taken is not null)
                                                  2. Did you make a payment last month? (last_month_payment is not null)
                                                  3. On which date did you make the payment? (payment_date is not null)
                                                  4. How much was the payment amount? (payment_amount is not null)
                                                  5. What was the mode of payment? (payment_mode is not null)
                                                  6. What was the reason for the payment? (payment_reason is not null)
                                                If ALL 6 fields above are present and answered, you MUST use "Full Survey Completed". No exceptions.
    "Call Disconnected"                        — Call disconnected at opening before any questions were answered, or went to voicemail.
    "Customer Refusal"                         — Customer connected but refused to participate in the survey.
    "Language Barrier"                         — Customer speaks a language not supported by the BOT.
    "Call Disconnected (Customer Unresponsive)" — Customer stopped responding after partially answering.
    "Call Disconnected (Mid)"                  — Disconnected during conversation after some questions were answered.
    "No response from Customer"                — After opening, customer did not respond even once.
    "BOT Silence/No Audio"                     — Customer could not hear the BOT during the conversation.
    "BOT Not Responding"                       — BOT did not respond from the beginning.
    "Speech Recognition Error"                 — BOT failed to understand customer input multiple times.
    "Latency/Delay/Interruption"               — Long pauses or interruptions caused customer to hang up.
    "Wrong Number"                             — Person answered but confirmed they are not the intended L&T customer.
    "Scheduled Call Back"                      — Customer requested a call at a specific later time.
- For "not_connected" calls, set sub_disposition to null.
- remark: 1–4 short sentences in English explaining why the chosen disposition and sub_disposition match this transcript (cite what was said or what happened). For "not_connected", explain why (e.g. no answer, immediate hangup). For "connected", tie directly to the sub_disposition label (e.g. customer asked to be called later → Scheduled Call Back). Use null only if a remark is impossible; never contradict sub_disposition.
- Return JSON only, no markdown.

Transcript:
{transcript}
""".strip()

    resp = client.models.generate_content(
        model="gemini-2.5-flash-lite",
        contents=prompt,
    )
    raw = (resp.text or "").strip()
    # Guard against fenced responses.
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = raw.replace("json", "", 1).strip()
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def _pick_latest_turn_set(db, agreement_no: str) -> tuple[str | None, list[Conversation]]:
    """
    Return (call_id, turns) for the latest conversation group for an agreement.
    Works even when call_id is NULL.
    """
    latest_call = (
        db.query(
            Conversation.call_id,
            func.max(Conversation.created_at).label("latest_ts"),
        )
        .filter(Conversation.agreement_no == agreement_no)
        .group_by(Conversation.call_id)
        .order_by(func.max(Conversation.created_at).desc())
        .first()
    )

    if not latest_call:
        return None, []

    call_id = latest_call.call_id
    if call_id is None:
        turns = (
            db.query(Conversation)
            .filter(Conversation.agreement_no == agreement_no, Conversation.call_id.is_(None))
            .order_by(Conversation.created_at.asc(), Conversation.id.asc())
            .all()
        )
    else:
        turns = (
            db.query(Conversation)
            .filter(Conversation.call_id == call_id)
            .order_by(Conversation.created_at.asc(), Conversation.id.asc())
            .all()
        )
    return call_id, turns


def run_backfill_once() -> dict[str, int]:
    """Run one LLM backfill pass and return counters."""
    load_dotenv()
    if not os.getenv("GOOGLE_API_KEY"):
        raise RuntimeError("GOOGLE_API_KEY is required for LLM backfill.")

    client = genai.Client()

    inserted = 0
    updated = 0
    skipped = 0

    with SessionLocal() as db:
        # Process all agreements present in conversation (not just missing),
        # so incomplete and technical/no-response style outcomes are updated too.
        conv_agreements = {
            row[0]
            for row in db.query(Conversation.agreement_no)
            .filter(Conversation.agreement_no.isnot(None))
            .distinct()
            .all()
        }
        all_agreements = sorted(conv_agreements)
        print(f"[LLM-BACKFILL] Total agreement_no in conversation to classify: {len(all_agreements)}")

        for agreement_no in all_agreements:
            call_id, turns = _pick_latest_turn_set(db, agreement_no)
            if not turns:
                skipped += 1
                continue

            transcript_lines: list[str] = []
            for t in turns:
                if t.customer_transcript:
                    transcript_lines.append(f"USER: {t.customer_transcript}")
                if t.agent_transcript:
                    transcript_lines.append(f"AGENT: {t.agent_transcript}")
            transcript = "\n".join(transcript_lines).strip()
            if not transcript:
                skipped += 1
                continue

            try:
                inferred = _infer_feedback_from_transcript(client, transcript)
            except Exception as e:
                print(
                    f"[LLM-BACKFILL][WARN] {agreement_no} ({call_id}) - "
                    f"LLM parse error: {e}; using fallback defaults."
                )
                inferred = {}

            # Upsert key: agreement_no only (requested coverage is agreement-based).
            # Do not fallback by call_id, because multiple agreements can share
            # a call_id in this dataset and that would overwrite rows.
            feedback = (
                db.query(CustomerFeedback)
                .filter(CustomerFeedback.agreement_no == agreement_no)
                .first()
            )
            is_new = feedback is None
            if is_new:
                feedback = CustomerFeedback(call_id=call_id)
                db.add(feedback)

            feedback.agreement_no = agreement_no
            feedback.customer_phone = turns[-1].customer_phone
            feedback.identity_confirmed = _to_bool(inferred.get("identity_confirmed"))
            feedback.loan_taken = _to_bool(inferred.get("loan_taken"))
            feedback.last_month_payment = _to_bool(inferred.get("last_month_payment"))
            feedback.payee = _safe_str(inferred.get("payee"))
            feedback.payee_name = _safe_str(inferred.get("payee_name"))
            feedback.payee_contact = _safe_str(inferred.get("payee_contact"))
            feedback.payment_date = _to_date(inferred.get("payment_date"))
            feedback.payment_amount = _safe_str(inferred.get("payment_amount"))
            feedback.payment_mode = _safe_str(inferred.get("payment_mode"))
            feedback.payment_reason = _safe_str(inferred.get("payment_reason"))
            feedback.field_executive_name = _safe_str(inferred.get("field_executive_name"))
            feedback.field_executive_contact = _safe_str(inferred.get("field_executive_contact"))
            feedback.customer_name = _safe_str(inferred.get("customer_name"))
            disposition = _normalize_disposition(inferred.get("disposition"))
            sub_disp = _normalize_sub_disposition(inferred.get("sub_disposition"))

            # Guardrail: connected calls must have a valid sub-disposition.
            if disposition == "connected" and sub_disp not in CONNECTED_SUB_DISPOSITIONS:
                sub_disp = "Call Disconnected (Mid)"
            # Not-connected calls have no sub-disposition.
            if disposition == "not_connected":
                sub_disp = None

            # Hard rule: if all 6 core survey fields are present, force "Full Survey Completed"
            _six_fields = [
                inferred.get("loan_taken"),
                inferred.get("last_month_payment"),
                inferred.get("payment_date"),
                inferred.get("payment_amount"),
                inferred.get("payment_mode"),
                inferred.get("payment_reason"),
            ]
            six_fields_complete = disposition == "connected" and all(
                v is not None and v != "" for v in _six_fields
            )
            if six_fields_complete:
                sub_disp = "Full Survey Completed"

            feedback.disposition = disposition
            feedback.sub_disposition = sub_disp
            feedback.remark = _finalize_remark(inferred, disposition, sub_disp, six_fields_complete)
            feedback.campaign_name = "PL"
            _apply_callback_fields_ist(feedback, sub_disp)
            feedback.conversation_json = [
                {"role": "user", "text": t.customer_transcript}
                if t.customer_transcript
                else {"role": "assistant", "text": t.agent_transcript}
                for t in turns
                if t.customer_transcript or t.agent_transcript
            ]

            if is_new:
                inserted += 1
            else:
                updated += 1

        db.commit()

    print(f"[LLM-BACKFILL] Done. inserted={inserted}, updated={updated}, skipped={skipped}")
    return {"inserted": inserted, "updated": updated, "skipped": skipped}


if __name__ == "__main__":
    run_backfill_once()


"""
CustomerFeedback ORM model.

Maps to: CUSTOMER_FEEDBACK_TABLE
One row per call outcome — stores all structured data collected by the agent
plus post-call disposition fields filled by the ops team.

Links to CallMetadata (via call_id) and Customer (via agreement_no).

If the table predates broader LLM backfill payloads, widen columns once on Postgres via:
  `scripts/sql/widen_customer_feedback_for_llm_backfill.sql`

If `remark` is missing entirely:
  ALTER TABLE customer_feedback ADD COLUMN remark TEXT;
"""
from sqlalchemy import (
    Column,
    BigInteger,
    String,
    Boolean,
    Date,
    Time,
    DateTime,
    JSON,
    Text,
    ForeignKey,
    Index,
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from datetime import datetime
from zoneinfo import ZoneInfo

from db.database import Base


def _now_ist():
    return datetime.now(ZoneInfo("Asia/Kolkata"))


class CustomerFeedback(Base):
    __tablename__ = "customer_feedback"

    id = Column(BigInteger, primary_key=True, autoincrement=True)

    # FK to CallMetadata
    call_id = Column(
        String(64),
        ForeignKey("call_metadata.call_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # FK to Customer
    agreement_no = Column(
        String(64),
        ForeignKey("customer_data.agreement_no", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Denormalised contact reference (allow formatted / international captures)
    customer_phone = Column(String(32))

    # ── Identity & loan ─────────────────────────────────────────────────────
    identity_confirmed = Column(Boolean)
    loan_taken = Column(Boolean)
    last_month_payment = Column(Boolean)

    # ── Payee details ────────────────────────────────────────────────────────
    payee = Column(String(100))
    payee_name = Column(String(100))
    payee_contact = Column(Text)

    # ── Payment details ──────────────────────────────────────────────────────
    payment_date = Column(Date)
    payment_amount = Column(Text)
    payment_mode = Column(String(50))
    payment_reason = Column(String(150))

    # ── Field executive ──────────────────────────────────────────────────────
    field_executive_name = Column(String(100))
    field_executive_contact = Column(Text)

    # ── Call outcome / disposition ───────────────────────────────────────────
    customer_name = Column(String(150))
    # Disposition hierarchy:
    # disposition -> sub_disposition -> sub_sub_disposition
    # Example: Connect -> Complete Call -> Full Survey Completed
    disposition = Column(String(100))
    sub_disposition = Column(String(100))
    sub_sub_disposition = Column(String(100))
    # Short rationale for sub_disposition (e.g. LLM backfill or manual ops notes)
    remark = Column(Text)

    # ── Campaign metadata ────────────────────────────────────────────────────
    campaign_name = Column(String(100), default="PL")
    callback_date = Column(Date)
    callback_time = Column(Time)

    # ── Audit timestamps (all in IST) ────────────────────────────────────────
    started_at = Column(DateTime(timezone=True))
    created_at = Column(
        DateTime(timezone=True),
        default=_now_ist,
        nullable=False,
    )
    call_timestamp = Column(DateTime(timezone=True))

    # ── Full conversation transcript (JSON blob) ──────────────────────────────
    conversation_json = Column(JSON)

    # ── Cross-reference ──────────────────────────────────────────────────────
    conversation_id = Column(String(64))

    # Relationships
    call_record = relationship("CallMetadata", back_populates="feedbacks")
    customer = relationship("Customer", back_populates="feedbacks")

    __table_args__ = (
        Index("idx_feedback_call_id", "call_id"),
        Index("idx_feedback_agreement", "agreement_no"),
        Index("idx_feedback_phone", "customer_phone"),
        Index("idx_feedback_created", "created_at"),
        Index("idx_feedback_disposition", "disposition"),
    )

"""
Initialize the database by creating all tables defined in the ORM models.

Run directly:
    python -m db.init_db
"""
from dotenv import load_dotenv
from sqlalchemy import text

from db.database import engine, Base

# Import every model so SQLAlchemy's metadata registry is fully populated
# before create_all() is called.
from db.models import Customer, CallMetadata, Conversation, CustomerFeedback  # noqa: F401

load_dotenv()


def apply_customer_feedback_schema_patches(eng=None) -> None:
    """
    Align legacy Postgres customer_feedback tables with the ORM (idempotent).

    SQLAlchemy create_all() never adds columns or widens types on existing tables.
    """
    bind = eng or engine
    if bind.dialect.name != "postgresql":
        return
    with bind.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE customer_feedback ADD COLUMN IF NOT EXISTS "
                "sub_sub_disposition VARCHAR(100)"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE customer_feedback ADD COLUMN IF NOT EXISTS remark TEXT"
            )
        )
        conn.execute(
            text(
                """
                ALTER TABLE customer_feedback
                  ALTER COLUMN customer_phone TYPE VARCHAR(32),
                  ALTER COLUMN payee_contact TYPE TEXT USING payee_contact::text,
                  ALTER COLUMN payment_amount TYPE TEXT USING payment_amount::text,
                  ALTER COLUMN field_executive_contact TYPE TEXT USING field_executive_contact::text,
                  ALTER COLUMN remark TYPE TEXT USING remark::text
                """
            )
        )


def init_db() -> None:
    """Create all database tables from ORM models (no-op if they already exist)."""
    print("Creating database tables...")
    try:
        Base.metadata.create_all(bind=engine)
        apply_customer_feedback_schema_patches(engine)
        print("Database tables created successfully.")
    except Exception as exc:
        print(f"Error creating tables: {exc}")
        raise


if __name__ == "__main__":
    init_db()
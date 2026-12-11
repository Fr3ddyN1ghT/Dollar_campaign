"""PostgreSQL helpers for the one-time $1 email donation."""
from __future__ import annotations

import os
import secrets
from typing import Any

import psycopg
from psycopg.rows import dict_row


def connect() -> psycopg.Connection:
    """Open a short-lived connection to the shared PostgreSQL database.

    DATABASE_URL is read at call time so python-dotenv can load the local .env
    before the first database operation. Neon connection strings must use SSL.
    """
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        raise RuntimeError(
            "DATABASE_URL is not set. Add your Neon PostgreSQL connection string "
            "to the local .env file and to Render's environment variables."
        )
    if not database_url.startswith(("postgresql://", "postgres://")):
        raise RuntimeError("DATABASE_URL must be a PostgreSQL connection string.")

    return psycopg.connect(
        database_url,
        connect_timeout=15,
        row_factory=dict_row,
        # Avoid server-side prepared statements when using a pooled Neon URL.
        prepare_threshold=None,
    )


def init_db() -> None:
    """Create campaign tables and indexes if they do not already exist."""
    statements = (
        """
        CREATE TABLE IF NOT EXISTS recipients (
            id BIGSERIAL PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            consent INTEGER NOT NULL DEFAULT 0,
            consent_date TEXT,
            consent_source TEXT,
            payment_token TEXT NOT NULL UNIQUE,
            email_sent_at TEXT,
            last_error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS clicks (
            id BIGSERIAL PRIMARY KEY,
            recipient_id BIGINT NOT NULL REFERENCES recipients(id),
            clicked_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS payment_orders (
            paypal_order_id TEXT PRIMARY KEY,
            recipient_id BIGINT NOT NULL REFERENCES recipients(id),
            status TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS payments (
            id BIGSERIAL PRIMARY KEY,
            recipient_id BIGINT NOT NULL UNIQUE REFERENCES recipients(id),
            paypal_order_id TEXT NOT NULL UNIQUE,
            capture_id TEXT NOT NULL UNIQUE,
            amount TEXT NOT NULL,
            currency TEXT NOT NULL,
            paypal_fee TEXT,
            paid_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS webhook_events (
            event_id TEXT PRIMARY KEY,
            received_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_clicks_recipient ON clicks(recipient_id)",
        "CREATE INDEX IF NOT EXISTS idx_recipients_sent ON recipients(email_sent_at)",
    )
    with connect() as db:
        for statement in statements:
            db.execute(statement)


def upsert_recipient(email: str, consent_date: str, consent_source: str) -> dict[str, Any]:
    """Insert a consented recipient or refresh consent metadata without resetting send status."""
    normalized_email = email.strip().lower()
    token = secrets.token_urlsafe(32)
    with connect() as db:
        db.execute(
            """
            INSERT INTO recipients
                (email, consent, consent_date, consent_source, payment_token)
            VALUES (%s, 1, %s, %s, %s)
            ON CONFLICT (email) DO UPDATE SET
                consent = 1,
                consent_date = EXCLUDED.consent_date,
                consent_source = EXCLUDED.consent_source
            """,
            (normalized_email, consent_date, consent_source, token),
        )
        row = db.execute(
            "SELECT * FROM recipients WHERE email = %s", (normalized_email,)
        ).fetchone()
        if row is None:  # Defensive: the upsert above should always return a row.
            raise RuntimeError("Could not retrieve the recipient after saving it.")
        return row


def recipient_has_paid(recipient_id: int) -> bool:
    with connect() as db:
        return db.execute(
            "SELECT 1 FROM payments WHERE recipient_id = %s", (recipient_id,)
        ).fetchone() is not None


def get_recipient_by_token(token: str) -> dict[str, Any] | None:
    with connect() as db:
        return db.execute(
            "SELECT * FROM recipients WHERE payment_token = %s AND consent = 1",
            (token,),
        ).fetchone()


def mark_click(recipient_id: int) -> None:
    with connect() as db:
        db.execute("INSERT INTO clicks (recipient_id) VALUES (%s)", (recipient_id,))


def save_order(order_id: str, recipient_id: int) -> None:
    with connect() as db:
        db.execute(
            """
            INSERT INTO payment_orders (paypal_order_id, recipient_id, status)
            VALUES (%s, %s, 'CREATED')
            ON CONFLICT (paypal_order_id) DO UPDATE SET
                recipient_id = EXCLUDED.recipient_id,
                status = EXCLUDED.status
            """,
            (order_id, recipient_id),
        )


def update_order_status(order_id: str, status: str) -> None:
    with connect() as db:
        db.execute(
            "UPDATE payment_orders SET status = %s WHERE paypal_order_id = %s",
            (status, order_id),
        )


def save_payment(
    *,
    order_id: str,
    capture_id: str,
    amount: str,
    currency: str,
    paypal_fee: str | None = None,
) -> bool:
    """Save a verified completed payment. Returns False for duplicates or unknown orders."""
    with connect() as db:
        order = db.execute(
            "SELECT recipient_id FROM payment_orders WHERE paypal_order_id = %s",
            (order_id,),
        ).fetchone()
        if not order:
            return False
        cursor = db.execute(
            """
            INSERT INTO payments
                (recipient_id, paypal_order_id, capture_id, amount, currency, paypal_fee)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (order["recipient_id"], order_id, capture_id, amount, currency, paypal_fee),
        )
        db.execute(
            "UPDATE payment_orders SET status = 'COMPLETED' WHERE paypal_order_id = %s",
            (order_id,),
        )
        return cursor.rowcount == 1


def stats() -> dict[str, Any]:
    with connect() as db:
        sent = db.execute(
            "SELECT COUNT(*) AS value FROM recipients WHERE email_sent_at IS NOT NULL"
        ).fetchone()["value"]
        click_count = db.execute("SELECT COUNT(*) AS value FROM clicks").fetchone()["value"]
        unique_clickers = db.execute(
            "SELECT COUNT(DISTINCT recipient_id) AS value FROM clicks"
        ).fetchone()["value"]
        payment_count = db.execute(
            "SELECT COUNT(*) AS value FROM payments"
        ).fetchone()["value"]
        totals = db.execute(
            """
            SELECT
                COALESCE(SUM(amount::numeric), 0) AS gross,
                COALESCE(SUM(COALESCE(paypal_fee, '0')::numeric), 0) AS fees,
                currency
            FROM payments
            GROUP BY currency
            ORDER BY currency
            """
        ).fetchall()
        return {
            "sent": sent,
            "clicks": click_count,
            "unique_clickers": unique_clickers,
            "payments": payment_count,
            "totals": [dict(row) for row in totals],
        }

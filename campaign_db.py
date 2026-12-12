"""PostgreSQL helpers for the one-time $1 email donation."""
from __future__ import annotations

import os
import secrets
from datetime import datetime, timezone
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
        ALTER TABLE recipients
        ADD COLUMN IF NOT EXISTS email_send_status TEXT NOT NULL DEFAULT 'pending'
        """,
        """
        ALTER TABLE recipients
        ADD COLUMN IF NOT EXISTS email_send_started_at TIMESTAMPTZ
        """,
        """
        ALTER TABLE recipients
        ADD COLUMN IF NOT EXISTS email_send_attempt_count INTEGER NOT NULL DEFAULT 0
        """,
        """
        ALTER TABLE recipients
        ADD COLUMN IF NOT EXISTS email_send_simulated_at TIMESTAMPTZ
        """,
        """
        UPDATE recipients
        SET email_send_status = 'sent'
        WHERE email_sent_at IS NOT NULL AND email_send_status <> 'sent'
        """,
        """
        UPDATE recipients
        SET email_send_status = 'unknown'
        WHERE email_sent_at IS NULL
          AND last_error IS NOT NULL
          AND email_send_status = 'pending'
        """,
        "CREATE INDEX IF NOT EXISTS idx_recipients_email_lower ON recipients(LOWER(email))",
        """
        CREATE TABLE IF NOT EXISTS email_send_attempts (
            id BIGSERIAL PRIMARY KEY,
            recipient_id BIGINT NOT NULL REFERENCES recipients(id),
            status TEXT NOT NULL CHECK (status IN ('sending', 'sent', 'failed', 'unknown')),
            error_message TEXT,
            started_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            completed_at TIMESTAMPTZ
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_email_send_attempts_recipient ON email_send_attempts(recipient_id, started_at)",
        "CREATE INDEX IF NOT EXISTS idx_recipients_send_status ON recipients(email_send_status)",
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
    """Save a CSV row marked consent=yes without resetting its send history.

    The caller must validate the consent evidence before calling this function.
    Email matching is case-insensitive, including rows created by older versions.
    """
    normalized_email = email.strip().lower()
    token = secrets.token_urlsafe(32)
    with connect() as db:
        row = db.execute(
            "SELECT * FROM recipients WHERE LOWER(email) = %s ORDER BY id LIMIT 1 FOR UPDATE",
            (normalized_email,),
        ).fetchone()
        if row is not None:
            db.execute(
                """
                UPDATE recipients
                SET consent = 1, consent_date = %s, consent_source = %s
                WHERE id = %s
                """,
                (consent_date, consent_source, row["id"]),
            )
            row = db.execute(
                "SELECT * FROM recipients WHERE id = %s", (row["id"],)
            ).fetchone()
        else:
            row = db.execute(
                """
                INSERT INTO recipients
                    (email, consent, consent_date, consent_source, payment_token)
                VALUES (%s, 1, %s, %s, %s)
                ON CONFLICT (email) DO UPDATE SET
                    consent = 1,
                    consent_date = EXCLUDED.consent_date,
                    consent_source = EXCLUDED.consent_source
                RETURNING *
                """,
                (normalized_email, consent_date, consent_source, token),
            ).fetchone()
        if row is None:
            raise RuntimeError("Could not retrieve the recipient after saving it.")
        return row


def get_recipient_send_states(emails: list[str]) -> dict[str, dict[str, Any]]:
    """Return case-insensitive send state for existing addresses without inserting rows."""
    normalized = sorted({email.strip().lower() for email in emails if email.strip()})
    if not normalized:
        return {}

    result: dict[str, dict[str, Any]] = {}
    with connect() as db:
        rows = db.execute(
            """
            SELECT id, email, payment_token, email_sent_at, email_send_status,
                   email_send_simulated_at
            FROM recipients
            WHERE LOWER(email) = ANY(%s)
            ORDER BY id
            """,
            (normalized,),
        ).fetchall()

    for row in rows:
        key = row["email"].strip().lower()
        state = result.setdefault(key, {
            "id": row["id"],
            "email": row["email"],
            "payment_token": row["payment_token"],
            "sent": False,
            "sending": False,
            "unknown": False,
            "failed": False,
            "simulated": False,
        })
        status = row["email_send_status"] or "pending"
        state["sent"] = state["sent"] or row["email_sent_at"] is not None or status == "sent"
        state["sending"] = state["sending"] or status == "sending"
        state["unknown"] = state["unknown"] or status == "unknown"
        state["failed"] = state["failed"] or status == "failed"
        state["simulated"] = state["simulated"] or status == "simulated"
    return result


def simulate_email_sent(
    email: str, consent_date: str, consent_source: str
) -> dict[str, Any]:
    """Mark one CSV recipient as mock-sent, without contacting an email server.

    This deliberately uses a separate 'simulated' state and timestamp. It does
    not set email_sent_at and therefore does not count as a real send or use the
    rolling 24-hour sending allowance. Existing send/blocked states are never
    overwritten.
    """
    normalized_email = email.strip().lower()
    if not normalized_email:
        raise ValueError("A non-empty email address is required.")

    with connect() as db:
        # Serialize simulations for the same normalized address.
        db.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (normalized_email,))
        row = db.execute(
            "SELECT * FROM recipients WHERE LOWER(email) = %s ORDER BY id LIMIT 1 FOR UPDATE",
            (normalized_email,),
        ).fetchone()

        if row is None:
            token = secrets.token_urlsafe(32)
            row = db.execute(
                """
                INSERT INTO recipients
                    (email, consent, consent_date, consent_source, payment_token,
                     email_send_status, email_send_simulated_at)
                VALUES (%s, 1, %s, %s, %s, 'simulated', CURRENT_TIMESTAMP)
                RETURNING *
                """,
                (normalized_email, consent_date, consent_source, token),
            ).fetchone()
            return {"email": normalized_email, "status": "simulated", "changed": True}

        status = row["email_send_status"] or "pending"
        if status == "pending" and row["email_sent_at"] is None:
            db.execute(
                """
                UPDATE recipients
                SET consent = 1,
                    consent_date = %s,
                    consent_source = %s,
                    email_send_status = 'simulated',
                    email_send_simulated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """,
                (consent_date, consent_source, row["id"]),
            )
            return {"email": normalized_email, "status": "simulated", "changed": True}

        # Idempotent re-run: preserve an existing simulated marker, and never
        # overwrite a genuine send, in-progress send, failure, or unknown state.
        return {"email": normalized_email, "status": status, "changed": False}


def claim_email_send(recipient_id: int) -> int | None:
    """Atomically claim a pending recipient; a second sender cannot claim it."""
    with connect() as db:
        row = db.execute(
            """
            UPDATE recipients
            SET email_send_status = 'sending',
                email_send_started_at = CURRENT_TIMESTAMP,
                email_send_attempt_count = email_send_attempt_count + 1
            WHERE id = %s
              AND consent = 1
              AND email_sent_at IS NULL
              AND email_send_status = 'pending'
            RETURNING id
            """,
            (recipient_id,),
        ).fetchone()
        if row is None:
            return None
        attempt = db.execute(
            """
            INSERT INTO email_send_attempts (recipient_id, status)
            VALUES (%s, 'sending')
            RETURNING id
            """,
            (recipient_id,),
        ).fetchone()
        return attempt["id"]


def finish_email_send(
    recipient_id: int,
    attempt_id: int,
    status: str,
    error_message: str | None = None,
) -> None:
    """Record a terminal result. 'unknown' is blocked from automatic retries."""
    if status not in {"sent", "failed", "unknown"}:
        raise ValueError("Invalid terminal email-send status.")

    with connect() as db:
        if status == "sent":
            db.execute(
                """
                UPDATE recipients
                SET email_send_status = 'sent',
                    email_sent_at = %s,
                    email_send_started_at = NULL,
                    last_error = NULL
                WHERE id = %s AND email_send_status = 'sending'
                """,
                (datetime.now(timezone.utc).isoformat(), recipient_id),
            )
        else:
            db.execute(
                """
                UPDATE recipients
                SET email_send_status = %s,
                    email_send_started_at = NULL,
                    last_error = %s
                WHERE id = %s AND email_send_status = 'sending'
                """,
                (status, (error_message or status)[:500], recipient_id),
            )
        db.execute(
            """
            UPDATE email_send_attempts
            SET status = %s, error_message = %s, completed_at = CURRENT_TIMESTAMP
            WHERE id = %s AND recipient_id = %s
            """,
            (status, (error_message or None)[:500] if error_message else None, attempt_id, recipient_id),
        )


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
        status_rows = db.execute(
            "SELECT email_send_status, COUNT(*) AS value FROM recipients GROUP BY email_send_status"
        ).fetchall()
        email_status_counts = {
            status: 0
            for status in ("pending", "sending", "sent", "failed", "unknown", "simulated")
        }
        for row in status_rows:
            email_status_counts[row["email_send_status"] or "pending"] = row["value"]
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
            "email_status_counts": email_status_counts,
            "clicks": click_count,
            "unique_clickers": unique_clickers,
            "payments": payment_count,
            "totals": [dict(row) for row in totals],
        }

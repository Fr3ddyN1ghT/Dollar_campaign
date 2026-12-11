"""Send individual one-time emails through Gmail SMTP to documented opt-ins."""
from __future__ import annotations

import argparse
import csv
import os
import re
import smtplib
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

from campaign_db import connect, init_db, upsert_recipient

load_dotenv()

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
GMAIL_ADDRESS = os.getenv("GMAIL_ADDRESS", "")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "")
SENDER_NAME = os.getenv("SENDER_NAME", "$1 Donation")
REPLY_TO = os.getenv("REPLY_TO", GMAIL_ADDRESS)
BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
PAYPAL_MODE = os.getenv("PAYPAL_MODE", "sandbox").lower()
PAYPAL_CLIENT_ID = os.getenv("PAYPAL_CLIENT_ID", "")
PAYPAL_CLIENT_SECRET = os.getenv("PAYPAL_CLIENT_SECRET", "")
SEND_INTERVAL = float(os.getenv("SEND_INTERVAL_SECONDS", "2.0"))
DAILY_CAP = int(os.getenv("DAILY_SEND_CAP", "400"))
SUBJECT = "Can I have a dollar?"
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def make_message(to_address: str, payment_url: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = SUBJECT
    msg["From"] = formataddr((SENDER_NAME, GMAIL_ADDRESS))
    msg["To"] = to_address
    msg["Reply-To"] = REPLY_TO
    msg.set_content(
        "Hi,\n\n"
        "Can I have a dollar?\n\n"
        "If you'd like to give me a dollar, use this link:\n"
        f"{payment_url}\n\n"
        f"Thank you,\n{SENDER_NAME}\n\n"
        f"Contact: {REPLY_TO}\n"
    )
    safe_url = payment_url.replace("&", "&amp;").replace('"', "%22")
    safe_name = (SENDER_NAME.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    html = f"""<!doctype html><html><body style="font-family:Arial,sans-serif;line-height:1.6;color:#222;max-width:560px;margin:24px auto;padding:20px">
    <h2>Can I have a dollar?</h2>
    <p>Hi,</p>
    <p>Can I have a dollar?</p>
    <p style="text-align:center;margin:32px 0"><a href="{safe_url}" style="background:#0070ba;color:#fff;padding:14px 24px;text-decoration:none;border-radius:6px;font-weight:bold;display:inline-block">YES — GIVE $1</a></p>
    <p>Thank you,<br>{safe_name}</p>
    <p style="font-size:12px;color:#666">Contact: {REPLY_TO}</p>
    </body></html>"""
    msg.add_alternative(html, subtype="html")
    return msg


def validate_email(address: str) -> bool:
    parsed = parseaddr(address)[1]
    return parsed == address and bool(EMAIL_RE.fullmatch(address))


def read_recipients(csv_path: Path) -> list[dict[str, str]]:
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV file not found: {csv_path}")
    with csv_path.open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        required = {"email", "consent", "consent_date", "consent_source"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError("CSV is missing columns: " + ", ".join(sorted(missing)))
        rows = []
        for row in reader:
            email = (row.get("email") or "").strip()
            consent = (row.get("consent") or "").strip().lower()
            consent_date = (row.get("consent_date") or "").strip()
            consent_source = (row.get("consent_source") or "").strip()
            if consent != "yes":
                continue
            if not (consent_date and consent_source):
                print(f"SKIP {email or '(blank email)'}: consent date/source missing")
                continue
            try:
                datetime.strptime(consent_date, "%Y-%m-%d")
            except ValueError:
                print(f"SKIP {email or '(blank email)'}: consent_date must use YYYY-MM-DD")
                continue
            if not validate_email(email):
                print(f"SKIP {email or '(blank email)'}: invalid email format")
                continue
            rows.append({
                "email": email.lower(),
                "consent_date": consent_date,
                "consent_source": consent_source,
            })
    return rows


def sent_in_last_24h() -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    with connect() as db:
        return db.execute(
            "SELECT COUNT(*) AS value FROM recipients WHERE email_sent_at >= %s", (cutoff,)
        ).fetchone()["value"]


def send_one(server: smtplib.SMTP, to_address: str, payment_url: str) -> None:
    server.send_message(make_message(to_address, payment_url))


def main() -> int:
    parser = argparse.ArgumentParser(description="One-time $1 donation email campaign")
    parser.add_argument("--csv", default="recipients.csv", help="CSV input file")
    parser.add_argument("--send", action="store_true", help="Actually send; without this flag, only preview counts")
    parser.add_argument("--limit", type=int, default=None, help="Maximum messages for this run")
    parser.add_argument("--test-to", help="Send one preview email only to your own address")
    parser.add_argument("--allow-sandbox", action="store_true", help="Allow --send while PAYPAL_MODE=sandbox (testing only; use a test-only CSV)")
    args = parser.parse_args()

    init_db()
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        print("Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in .env first.", file=sys.stderr)
        return 2
    if not REPLY_TO:
        print("Set REPLY_TO in .env.", file=sys.stderr)
        return 2

    if args.test_to:
        if not validate_email(args.test_to.strip()):
            print("Invalid --test-to address.", file=sys.stderr)
            return 2
        # A test message deliberately uses a non-functional placeholder route.
        msg = make_message(args.test_to.strip(), f"{BASE_URL}/TEST-LINK-DO-NOT-PAY")
        try:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
                server.ehlo()
                server.starttls(context=ssl.create_default_context())
                server.ehlo()
                server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
                server.send_message(msg)
            print(f"Preview email sent to {args.test_to}. The TEST-LINK is intentionally non-functional.")
            return 0
        except (smtplib.SMTPException, OSError) as exc:
            print(f"Gmail SMTP error: {exc}", file=sys.stderr)
            return 1

    rows = read_recipients(Path(args.csv))
    eligible = []
    not_previously_sent = 0
    for row in rows:
        recipient = upsert_recipient(
            row["email"], row["consent_date"], row["consent_source"]
        )
        if recipient["email_sent_at"] is None:
            not_previously_sent += 1
            eligible.append((recipient["id"], recipient["email"], recipient["payment_token"]))

    already_sent_24h = sent_in_last_24h()
    remaining_today = max(0, DAILY_CAP - already_sent_24h)
    if args.limit is not None:
        remaining_today = min(remaining_today, max(0, args.limit))
    eligible = eligible[:remaining_today]

    print(f"Opted-in valid rows in CSV: {len(rows)}")
    print(f"Not previously sent: {not_previously_sent}")
    print(f"Eligible to send in this run: {len(eligible)}")
    print(f"Already sent in previous rolling 24 hours: {already_sent_24h}")
    if not args.send:
        print("DRY RUN ONLY. No emails were sent. Add --send to send the eligible messages.")
        return 0

    parsed_base = urlparse(BASE_URL)
    if parsed_base.scheme != "https" or parsed_base.hostname in {"localhost", "127.0.0.1", "0.0.0.0"}:
        print("Refusing to send: BASE_URL must be a public HTTPS URL, not localhost.", file=sys.stderr)
        return 2
    if not PAYPAL_CLIENT_ID or not PAYPAL_CLIENT_SECRET:
        print("Refusing to send: configure PayPal API credentials in .env first.", file=sys.stderr)
        return 2
    if PAYPAL_MODE != "live" and not args.allow_sandbox:
        print("Refusing to send: PAYPAL_MODE is sandbox. For a real campaign, configure live PayPal credentials. For a test-only list, add --allow-sandbox.", file=sys.stderr)
        return 2
    if not eligible:
        print("Nothing to send.")
        return 0

    sent_count = 0
    failed_count = 0
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
            server.ehlo()
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
            server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
            for recipient_id, address, payment_token in eligible:
                payment_url = f"{BASE_URL}/pay/{payment_token}"
                try:
                    send_one(server, address, payment_url)
                    sent_at = datetime.now(timezone.utc).isoformat()
                    with connect() as db:
                        db.execute(
                            "UPDATE recipients SET email_sent_at = %s, last_error = NULL WHERE id = %s AND email_sent_at IS NULL",
                            (sent_at, recipient_id),
                        )
                    sent_count += 1
                    print(f"SENT {address}")
                except smtplib.SMTPException as exc:
                    failed_count += 1
                    with connect() as db:
                        db.execute(
                            "UPDATE recipients SET last_error = %s WHERE id = %s",
                            (str(exc)[:500], recipient_id),
                        )
                    print(f"FAILED {address}: {exc}", file=sys.stderr)
                time.sleep(SEND_INTERVAL)
    except (smtplib.SMTPException, OSError) as exc:
        print(f"Gmail connection/login error: {exc}", file=sys.stderr)
        return 1

    print(f"Finished. Sent: {sent_count}; failed: {failed_count}.")
    return 0 if failed_count == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

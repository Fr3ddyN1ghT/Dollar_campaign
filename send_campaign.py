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

from campaign_db import (
    claim_email_send,
    finish_email_send,
    get_recipient_send_states,
    init_db,
    simulate_email_sent,
    upsert_recipient,
)
from bounce_mailbox import check_gmail_bounces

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

    <p>Hi,</p>
    <p>Can I please get a dollar?</p>
    <p>I really want to go watch the new Avengers movie, so could you please help me out.</p>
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
        seen_emails: set[str] = set()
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
            normalized_email = email.lower()
            if normalized_email in seen_emails:
                print(f"SKIP {normalized_email}: duplicate address in CSV")
                continue
            seen_emails.add(normalized_email)
            rows.append({
                "email": normalized_email,
                "consent_date": consent_date,
                "consent_source": consent_source,
            })
    return rows


def sent_in_last_24h() -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    from campaign_db import connect

    with connect() as db:
        return db.execute(
            "SELECT COUNT(*) AS value FROM recipients WHERE email_sent_at >= %s", (cutoff,)
        ).fetchone()["value"]


def send_one(server: smtplib.SMTP, to_address: str, payment_url: str) -> dict:
    """Send one message and return SMTP-refused recipients, if any."""
    return server.send_message(make_message(to_address, payment_url))


def classify_smtp_refusals(refused: dict) -> str:
    """Classify explicit SMTP recipient refusals by their 4xx/5xx reply codes."""
    codes = []
    for response in refused.values():
        try:
            codes.append(int(response[0]))
        except (TypeError, ValueError, IndexError):
            continue
    if codes and all(code in {550, 551, 553} for code in codes):
        return "bounced"
    if codes and all(500 <= code < 600 for code in codes):
        return "failed"
    if codes and all(400 <= code < 500 for code in codes):
        return "deferred"
    return "failed"


def main() -> int:
    parser = argparse.ArgumentParser(description="One-time $1 donation email campaign")
    parser.add_argument("--csv", default="recipients.csv", help="CSV input file")
    parser.add_argument("--send", action="store_true", help="Actually send; without this flag, only preview counts")
    parser.add_argument("--limit", type=int, default=None, help="Maximum messages for this run")
    parser.add_argument("--test-to", help="Send one preview email only to your own address")
    parser.add_argument("--allow-sandbox", action="store_true", help="Allow --send while PAYPAL_MODE=sandbox (testing only; use a test-only CSV)")
    parser.add_argument(
        "--simulate-sent",
        metavar="EMAIL",
        help="Mark one eligible CSV address as mock-sent in Neon; no email is sent",
    )
    parser.add_argument(
        "--check-bounces", action="store_true",
        help="Check unread Gmail delivery-status reports and update Neon; sends no email",
    )
    args = parser.parse_args()

    if args.simulate_sent and (args.send or args.test_to or args.check_bounces):
        parser.error("--simulate-sent cannot be combined with --send, --test-to or --check-bounces.")
    if args.check_bounces and (args.send or args.test_to):
        parser.error("--check-bounces cannot be combined with --send or --test-to.")

    init_db()
    if args.check_bounces:
        try:
            result = check_gmail_bounces()
        except Exception as exc:
            print(f"Bounce check failed: {exc}", file=sys.stderr)
            return 1
        print("Gmail bounce check complete. No campaign emails were sent.")
        for key, value in result.items():
            print(f"{key.replace('_', ' ').capitalize()}: {value}")
        print("Permanent bounces are blocked from future campaign runs; temporary deferrals are held for review.")
        return 0

    if args.test_to:
        if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
            print("Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in .env first.", file=sys.stderr)
            return 2
        if not REPLY_TO:
            print("Set REPLY_TO in .env.", file=sys.stderr)
            return 2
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

    if args.simulate_sent:
        target = args.simulate_sent.strip().lower()
        matching_row = next((row for row in rows if row["email"] == target), None)
        if matching_row is None:
            print(
                "Refusing simulation: the address must appear as a valid consent=yes row "
                "in the selected CSV.",
                file=sys.stderr,
            )
            return 2

        result = simulate_email_sent(
            matching_row["email"],
            matching_row["consent_date"],
            matching_row["consent_source"],
        )
        if result["changed"]:
            print(f"SIMULATED: {result['email']} is now marked mock-sent in Neon.")
        else:
            print(
                f"NO CHANGE: {result['email']} already has status '{result['status']}'. "
                "Existing send history was preserved."
            )
        print("MOCK ONLY: no SMTP connection was opened and no email was sent.")
        print("Run the normal dry run next; this address should appear as previously simulated.")
        return 0

    existing = get_recipient_send_states([row["email"] for row in rows])
    eligible_rows = []
    already_sent_count = 0
    blocked_sending = 0
    blocked_unknown = 0
    blocked_failed = 0
    blocked_simulated = 0
    blocked_bounced = 0
    blocked_deferred = 0

    for row in rows:
        state = existing.get(row["email"])
        if state is None:
            eligible_rows.append(row)
        elif state["sent"]:
            already_sent_count += 1
        elif state["sending"]:
            blocked_sending += 1
        elif state["unknown"]:
            blocked_unknown += 1
        elif state["failed"]:
            blocked_failed += 1
        elif state["simulated"]:
            blocked_simulated += 1
        elif state.get("bounced"):
            blocked_bounced += 1
        elif state.get("deferred"):
            blocked_deferred += 1
        else:
            eligible_rows.append(row)

    already_sent_24h = sent_in_last_24h()
    remaining_today = max(0, DAILY_CAP - already_sent_24h)
    if args.limit is not None:
        remaining_today = min(remaining_today, max(0, args.limit))
    eligible_rows = eligible_rows[:remaining_today]

    print(f"Valid CSV opt-in rows (consent=yes): {len(rows)}")
    print(f"Already sent previously (will skip): {already_sent_count}")
    print(f"Currently being processed (will skip): {blocked_sending}")
    print(f"Uncertain delivery — manual review required (will skip): {blocked_unknown}")
    print(f"Previously failed — manual review required (will skip): {blocked_failed}")
    print(f"Previously simulated (will skip): {blocked_simulated}")
    print(f"Permanently bounced (will skip): {blocked_bounced}")
    print(f"Temporarily deferred — manual review (will skip): {blocked_deferred}")
    print(f"Eligible in this run after the daily cap: {len(eligible_rows)}")
    print(f"Successfully sent in previous rolling 24 hours: {already_sent_24h}")
    if not args.send:
        print("DRY RUN ONLY. No campaign emails were sent, and CSV recipients were not imported or updated.")
        print("The first run may apply a database schema migration to add and backfill send-status fields.")
        return 0

    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        print("Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in .env first.", file=sys.stderr)
        return 2
    if not REPLY_TO:
        print("Set REPLY_TO in .env.", file=sys.stderr)
        return 2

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
    if not eligible_rows:
        print("Nothing to send.")
        return 0

    sent_count = 0
    failed_count = 0
    unknown_count = 0
    skipped_claim_count = 0
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
            server.ehlo()
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
            server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
            for row in eligible_rows:
                recipient = upsert_recipient(
                    row["email"], row["consent_date"], row["consent_source"]
                )
                recipient_id = recipient["id"]
                address = recipient["email"]
                payment_token = recipient["payment_token"]

                # Claim in PostgreSQL before sending. Concurrent script
                # instances cannot both claim the same pending recipient.
                attempt_id = claim_email_send(recipient_id)
                if attempt_id is None:
                    skipped_claim_count += 1
                    print(f"SKIP {address}: another run already claimed or processed this address")
                    continue

                payment_url = f"{BASE_URL}/pay/{payment_token}"
                try:
                    refused = send_one(server, address, payment_url)
                    if refused:
                        details = str(refused)[:500]
                        delivery_status = classify_smtp_refusals(refused)
                        finish_email_send(recipient_id, attempt_id, delivery_status, details)
                        print(f"{delivery_status.upper()} {address}: SMTP recipient refusal: {details}", file=sys.stderr)
                        if delivery_status == "failed":
                            failed_count += 1
                    else:
                        finish_email_send(recipient_id, attempt_id, "sent")
                        sent_count += 1
                        print(f"ACCEPTED BY GMAIL {address}")
                except smtplib.SMTPRecipientsRefused as exc:
                    details = str(exc)[:500]
                    delivery_status = classify_smtp_refusals(exc.recipients)
                    finish_email_send(recipient_id, attempt_id, delivery_status, details)
                    print(f"{delivery_status.upper()} {address}: {details}", file=sys.stderr)
                    if delivery_status == "failed":
                        failed_count += 1
                except (smtplib.SMTPException, OSError) as exc:
                    # A dropped connection can happen after the server accepted
                    # the message. Mark it unknown and block automatic retries.
                    details = str(exc)[:500]
                    finish_email_send(recipient_id, attempt_id, "unknown", details)
                    unknown_count += 1
                    print(
                        f"UNKNOWN {address}: delivery may or may not have completed; check Gmail Sent before taking action. {details}",
                        file=sys.stderr,
                    )
                    break
                time.sleep(SEND_INTERVAL)
    except (smtplib.SMTPException, OSError) as exc:
        print(f"Gmail connection/login error: {exc}", file=sys.stderr)
        return 1

    print(
        f"Finished. Sent: {sent_count}; failed: {failed_count}; "
        f"unknown delivery outcomes: {unknown_count}; skipped due to concurrent claim: {skipped_claim_count}."
    )
    return 0 if failed_count == 0 and unknown_count == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

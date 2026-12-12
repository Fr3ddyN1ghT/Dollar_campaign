"""Read Gmail delivery-status notifications and suppress bounced addresses.

Only RFC 3464 delivery-status reports are used to change recipient state.
The scan cursor advances over ordinary messages without changing their flags.
"""
from __future__ import annotations

import imaplib
import os
import re
from email import message_from_bytes
from email.message import Message
from email.policy import default
from typing import Any

from campaign_db import (
    advance_bounce_mailbox_cursor,
    get_bounce_mailbox_cursor,
    record_bounce_event,
)

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
EMAIL_RE = re.compile(r"^[^\s<>@;]+@[^\s<>@;]+\.[^\s<>@;]+$")
def _header_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _parse_address(value: str) -> str | None:
    value = value.strip()
    if ";" in value:
        value = value.split(";", 1)[1].strip()
    value = value.strip().strip("<>").strip()
    return value.lower() if EMAIL_RE.fullmatch(value) else None


def parse_delivery_status(raw_message: bytes) -> dict[str, str] | None:
    """Extract one RFC 3464 recipient result; return None for non-DSN mail."""
    msg = message_from_bytes(raw_message, policy=default)
    report_type = msg.get_param("report-type", header="content-type")
    dsn_parts: list[Message] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "message/delivery-status":
                payload = part.get_payload()
                if isinstance(payload, list):
                    dsn_parts.extend(payload)
    if not dsn_parts and report_type != "delivery-status":
        return None
    if not dsn_parts:
        return {
            "email": "", "action": "", "status": "",
            "diagnostic": "Delivery-status report had no parseable recipient block.",
            "message_id": _header_text(msg.get("Message-ID")),
        }

    # This project sends one recipient per message. Use the first recipient block.
    block = next((item for item in dsn_parts if item.get("Final-Recipient") or item.get("Original-Recipient")), dsn_parts[-1])
    address = _parse_address(_header_text(block.get("Final-Recipient")))
    if not address:
        address = _parse_address(_header_text(block.get("Original-Recipient")))
    status = _header_text(block.get("Status"))
    action = _header_text(block.get("Action")).lower()
    diagnostic = _header_text(block.get("Diagnostic-Code"))
    if not diagnostic:
        diagnostic = _header_text(block.get("Final-Log-ID"))
    return {
        "email": address or "",
        "action": action,
        "status": status,
        "diagnostic": diagnostic[:1000],
        "message_id": _header_text(msg.get("Message-ID")),
    }


def classify_delivery_report(report: dict[str, str]) -> str:
    status = report.get("status", "")
    if status.startswith("5.1."):
        return "bounced"
    if status.startswith("5."):
        return "failed"
    if status.startswith("4."):
        return "deferred"
    if report.get("action") == "failed":
        return "unmatched"
    if report.get("action") == "delayed":
        return "deferred"
    return "unmatched"


def check_gmail_bounces() -> dict[str, int]:
    username = os.getenv("BOUNCE_IMAP_USER", os.getenv("GMAIL_ADDRESS", "")).strip()
    password = os.getenv("BOUNCE_IMAP_PASSWORD", os.getenv("GMAIL_APP_PASSWORD", "")).replace(" ", "")
    if not username or not password:
        raise RuntimeError(
            "Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD (or BOUNCE_IMAP_USER and "
            "BOUNCE_IMAP_PASSWORD) in .env before checking bounces."
        )

    counts = {"bounced": 0, "deferred": 0, "failed": 0, "unmatched": 0, "ignored": 0, "already_processed": 0}
    mailbox = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    try:
        mailbox.login(username, password)
        folder = os.getenv("BOUNCE_IMAP_FOLDER", "INBOX")
        typ, _ = mailbox.select(folder)
        if typ != "OK":
            raise RuntimeError(f"Could not open Gmail folder {folder!r}.")
        validity_response = mailbox.response("UIDVALIDITY")[1]
        uidvalidity = (
            validity_response[0].decode("ascii", "replace")
            if validity_response and validity_response[0]
            else "unknown"
        )
        last_uid = get_bounce_mailbox_cursor(folder, uidvalidity)
        typ, data = mailbox.uid("search", None, "UID", f"{last_uid + 1}:*")
        if typ != "OK":
            raise RuntimeError("Gmail did not return the new-message list.")
        uids = data[0].split() if data and data[0] else []

        for uid_bytes in uids:
            uid = uid_bytes.decode("ascii", "replace")
            typ, fetched = mailbox.uid("fetch", uid_bytes, "(BODY.PEEK[])")
            if typ != "OK":
                break
            raw = next((item[1] for item in fetched if isinstance(item, tuple) and isinstance(item[1], bytes)), None)
            if raw is None:
                break
            report = parse_delivery_status(raw)
            if report is None:
                # Normal email is not altered; advance the scan cursor past it.
                advance_bounce_mailbox_cursor(folder, uidvalidity, int(uid))
                continue

            classification = classify_delivery_report(report)
            email_address = report.get("email") or None
            if classification in {"bounced", "deferred", "failed"} and not email_address:
                classification = "unmatched"
            inserted = record_bounce_event(
                mailbox_folder=folder,
                mailbox_uidvalidity=uidvalidity,
                mailbox_uid=uid,
                recipient_email=email_address,
                classification=classification,
                action=report.get("action"),
                diagnostic=(report.get("status", "") + " " + report.get("diagnostic", "")).strip(),
                original_message_id=report.get("message_id"),
            )
            if inserted:
                counts[classification] += 1
            else:
                counts["already_processed"] += 1
            # Advance after persistence. The checker never changes inbox flags.
            advance_bounce_mailbox_cursor(folder, uidvalidity, int(uid))
    finally:
        try:
            mailbox.logout()
        except Exception:
            pass
    return counts

"""Public click-through, PayPal checkout, and private campaign statistics."""
from __future__ import annotations

import os
import secrets
from decimal import Decimal
from html import escape
from typing import Any
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from campaign_db import (
    get_recipient_by_token,
    init_db,
    mark_click,
    recipient_has_paid,
    save_order,
    save_payment,
    payment_order_exists,
    save_hosted_link_payment,
    stats as get_stats,
    update_order_status,
)

load_dotenv()
init_db()
app = FastAPI(title="The $1 Donation")
security = HTTPBasic()

PAYPAL_MODE = os.getenv("PAYPAL_MODE", "sandbox").lower()
PAYPAL_CLIENT_ID = os.getenv("PAYPAL_CLIENT_ID", "")
PAYPAL_CLIENT_SECRET = os.getenv("PAYPAL_CLIENT_SECRET", "")
PAYPAL_WEBHOOK_ID = os.getenv("PAYPAL_WEBHOOK_ID", "")
PAYPAL_CHECKOUT_MODE = os.getenv("PAYPAL_CHECKOUT_MODE", "orders_api").strip().lower()
PAYPAL_PAYMENT_LINK = os.getenv("PAYPAL_PAYMENT_LINK", "").strip()
BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
PRICE_USD = "1.00"

if PAYPAL_MODE == "live":
    PAYPAL_API = "https://api-m.paypal.com"
else:
    PAYPAL_API = "https://api-m.sandbox.paypal.com"


def paypal_access_token() -> str:
    if not PAYPAL_CLIENT_ID or not PAYPAL_CLIENT_SECRET:
        raise RuntimeError("PayPal API credentials are missing from .env")
    response = requests.post(
        f"{PAYPAL_API}/v1/oauth2/token",
        auth=(PAYPAL_CLIENT_ID, PAYPAL_CLIENT_SECRET),
        headers={"Accept": "application/json", "Accept-Language": "en_US"},
        data={"grant_type": "client_credentials"},
        timeout=20,
    )
    response.raise_for_status()
    return response.json()["access_token"]


def paypal_request(method: str, path: str, *, json_body: dict[str, Any] | None = None,
                   request_id: str | None = None) -> dict[str, Any]:
    token = paypal_access_token()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if request_id:
        headers["PayPal-Request-Id"] = request_id
    response = requests.request(
        method,
        f"{PAYPAL_API}{path}",
        headers=headers,
        json=json_body,
        timeout=30,
    )
    response.raise_for_status()
    return response.json() if response.content else {}


def page(title: str, message: str) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html><head><meta name='viewport' content='width=device-width'>
        <title>{escape(title)}</title></head><body style='font-family:Arial,sans-serif;max-width:560px;margin:12vh auto;padding:24px;line-height:1.5'>
        <h1>{escape(title)}</h1><p>{escape(message)}</p></body></html>"""
    )


def require_admin(credentials: HTTPBasicCredentials = Depends(security)) -> str:
    correct_user = secrets.compare_digest(credentials.username, ADMIN_USERNAME)
    correct_password = bool(ADMIN_PASSWORD) and secrets.compare_digest(
        credentials.password, ADMIN_PASSWORD
    )
    if not (correct_user and correct_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/pay/{payment_token}")
def start_payment(payment_token: str):
    recipient = get_recipient_by_token(payment_token)
    if not recipient:
        raise HTTPException(status_code=404, detail="This payment link is not valid.")

    # Count a click when the unique YES link is opened.
    mark_click(recipient["id"])

    if PAYPAL_CHECKOUT_MODE == "hosted_link":
        if not PAYPAL_PAYMENT_LINK:
            raise HTTPException(
                status_code=503,
                detail="PayPal hosted Payment Link is not configured.",
            )
        parsed_link = urlparse(PAYPAL_PAYMENT_LINK)
        if (
            parsed_link.scheme != "https"
            or parsed_link.hostname not in {"paypal.com", "www.paypal.com"}
            or not parsed_link.path.startswith("/ncp/payment/")
        ):
            raise HTTPException(
                status_code=500,
                detail="PAYPAL_PAYMENT_LINK must be a PayPal hosted Payment Link URL.",
            )
        return RedirectResponse(PAYPAL_PAYMENT_LINK, status_code=303)

    if PAYPAL_CHECKOUT_MODE != "orders_api":
        raise HTTPException(status_code=500, detail="Invalid PAYPAL_CHECKOUT_MODE setting.")

    if recipient_has_paid(recipient["id"]):
        return page("Thank you!", "Your contribution has already been recorded. No second payment is needed.")

    try:
        body = {
            "intent": "CAPTURE",
            "purchase_units": [{
                "reference_id": f"recipient-{recipient['id']}",
                "custom_id": str(recipient["id"]),
                "invoice_id": f"DOLLAR-{recipient['id']}-{secrets.token_hex(5)}",
                "description": "One-time voluntary contribution to the $1 donation",
                "amount": {"currency_code": "USD", "value": PRICE_USD},
            }],
            "application_context": {
                "brand_name": "$1 Donation",
                "user_action": "PAY_NOW",
                "shipping_preference": "NO_SHIPPING",
                "return_url": f"{BASE_URL}/paypal/return",
                "cancel_url": f"{BASE_URL}/paypal/cancel",
            },
        }
        order = paypal_request("POST", "/v2/checkout/orders", json_body=body,
                               request_id=secrets.token_urlsafe(20))
        save_order(order["id"], recipient["id"])
        approval = next(
            (link["href"] for link in order.get("links", [])
             if link.get("rel") in {"approve", "payer-action"}),
            None,
        )
        if not approval:
            raise RuntimeError("PayPal did not return an approval URL.")
        return RedirectResponse(approval, status_code=303)
    except requests.RequestException:
        return page("Payment unavailable", "PayPal could not start checkout. Please try again later.")
    except (KeyError, RuntimeError):
        return page("Payment unavailable", "The payment page could not be created. Please try again later.")


@app.get("/paypal/no-code-return")
def paypal_no_code_return():
    """Display a neutral return page; only a verified webhook confirms payment."""
    return page(
        "Thanks for visiting PayPal",
        "PayPal will securely notify the campaign when a payment is confirmed. "
        "This return page alone is not proof that a payment was completed.",
    )


@app.get("/paypal/return")
def paypal_return(token: str = Query(...)):
    """Capture the approved PayPal order and only count a COMPLETED capture."""
    try:
        result = paypal_request(
            "POST", f"/v2/checkout/orders/{token}/capture",
            json_body={}, request_id=f"capture-{token}",
        )
    except requests.RequestException:
        return page("Payment not confirmed", "We could not confirm the payment with PayPal. Please contact the sender before trying again.")

    order_status = result.get("status", "UNKNOWN")
    purchase_units = result.get("purchase_units", [])
    captures = []
    for unit in purchase_units:
        captures.extend(unit.get("payments", {}).get("captures", []))

    completed = next((item for item in captures if item.get("status") == "COMPLETED"), None)
    if order_status == "COMPLETED" and completed:
        amount = completed.get("amount", {})
        fee = completed.get("seller_receivable_breakdown", {}).get("paypal_fee", {}).get("value")
        save_payment(
            order_id=token,
            capture_id=completed["id"],
            amount=str(amount.get("value", PRICE_USD)),
            currency=str(amount.get("currency_code", "USD")),
            paypal_fee=str(fee) if fee is not None else None,
        )
        return page("Thank you!", "PayPal confirmed your $1 contribution. Thanks for donating.")

    update_order_status(token, order_status)
    return page("Payment not completed", "PayPal has not confirmed a completed payment. No contribution has been counted.")


@app.get("/paypal/cancel")
def paypal_cancel(token: str | None = None):
    if token:
        update_order_status(token, "CANCELLED")
    return page("Payment cancelled", "No payment was recorded. Thanks for considering to donate.")


@app.post("/paypal/webhook")
async def paypal_webhook(request: Request):
    """Verify the webhook with PayPal before recording a capture event."""
    if not PAYPAL_WEBHOOK_ID:
        raise HTTPException(status_code=503, detail="Webhook is not configured.")

    event = await request.json()
    headers = request.headers
    verification = {
        "auth_algo": headers.get("paypal-auth-algo"),
        "cert_url": headers.get("paypal-cert-url"),
        "transmission_id": headers.get("paypal-transmission-id"),
        "transmission_sig": headers.get("paypal-transmission-sig"),
        "transmission_time": headers.get("paypal-transmission-time"),
        "webhook_id": PAYPAL_WEBHOOK_ID,
        "webhook_event": event,
    }
    try:
        result = paypal_request(
            "POST", "/v1/notifications/verify-webhook-signature", json_body=verification
        )
    except requests.RequestException:
        raise HTTPException(status_code=502, detail="Could not verify webhook with PayPal.")

    if result.get("verification_status") != "SUCCESS":
        raise HTTPException(status_code=400, detail="Invalid PayPal webhook signature.")

    event_type = event.get("event_type")
    event_id = event.get("id")
    if event_type == "PAYMENT.CAPTURE.COMPLETED" and event_id:
        from campaign_db import connect
        with connect() as db:
            inserted = db.execute(
                "INSERT INTO webhook_events(event_id) VALUES (%s) "
                "ON CONFLICT (event_id) DO NOTHING RETURNING event_id",
                (event_id,),
            ).fetchone()
        if inserted:
            resource = event.get("resource", {})
            related_ids = resource.get("supplementary_data", {}).get("related_ids", {})
            order_id = related_ids.get("order_id")
            amount = resource.get("amount", {})
            amount_value = str(amount.get("value", ""))
            currency = str(amount.get("currency_code", ""))
            fee = resource.get("seller_receivable_breakdown", {}).get("paypal_fee", {}).get("value")
            capture_id = resource.get("id")

            # This campaign link is configured for exactly USD 1.00. Ignore
            # unrelated captures that may be sent to the same REST app webhook.
            try:
                is_campaign_amount = currency == "USD" and Decimal(amount_value) == Decimal(PRICE_USD)
            except Exception:
                is_campaign_amount = False

            if capture_id and is_campaign_amount:
                if order_id and payment_order_exists(order_id):
                    save_payment(
                        order_id=order_id,
                        capture_id=capture_id,
                        amount=amount_value,
                        currency=currency,
                        paypal_fee=str(fee) if fee is not None else None,
                    )
                else:
                    # PayPal Payment Links use a shared checkout URL; the
                    # capture is verifiable but cannot be attributed to one
                    # of this campaign's recipient tokens.
                    save_hosted_link_payment(
                        capture_id=capture_id,
                        order_id=order_id,
                        invoice_id=resource.get("invoice_id"),
                        amount=amount_value,
                        currency=currency,
                        paypal_fee=str(fee) if fee is not None else None,
                    )
    return {"received": True}


@app.get("/stats", response_class=HTMLResponse)
def dashboard(_: str = Depends(require_admin)):
    data = get_stats()
    rate = (data["payments"] / data["unique_clickers"] * 100) if data["unique_clickers"] else 0
    money_rows = "".join(
        f"<tr><td>{escape(str(row.get('currency') or ''))}</td><td>{Decimal(str(row['gross'])):.2f}</td><td>{Decimal(str(row['fees'])):.2f}</td><td>{Decimal(str(row['gross'])) - Decimal(str(row['fees'])):.2f}</td></tr>"
        for row in data["totals"]
    ) or "<tr><td colspan='4'>No confirmed payments yet</td></tr>"
    return HTMLResponse(f"""<!doctype html><html><head><meta name='viewport' content='width=device-width'>
    <title>Campaign statistics</title></head><body style='font-family:Arial,sans-serif;max-width:760px;margin:40px auto;padding:20px'>
    <h1>$1 donation — campaign statistics</h1>
    <p><b>Messages accepted by Gmail:</b> {data['sent']}</p>
    <p><b>Email send status:</b> pending {data['email_status_counts']['pending']} · sending {data['email_status_counts']['sending']} · accepted by Gmail {data['email_status_counts']['sent']} · failed {data['email_status_counts']['failed']} · uncertain {data['email_status_counts']['unknown']} · bounced {data['email_status_counts']['bounced']} · deferred {data['email_status_counts']['deferred']} · simulated {data['email_status_counts']['simulated']}</p>
    <p><b>Bounce mailbox events:</b> permanent bounces {data['bounce_event_counts']['bounced']} · temporary deferrals {data['bounce_event_counts']['deferred']} · other failures {data['bounce_event_counts']['failed']} · unmatched reports {data['bounce_event_counts']['unmatched']} · ignored {data['bounce_event_counts']['ignored']}</p>
    <p><b>YES-link visits:</b> {data['clicks']} ({data['unique_clickers']} unique recipients)</p>
    <p><b>Verified payments (total):</b> {data['total_verified_payments']}</p>
    <p><b>Recipient-linked payments (Orders API):</b> {data['payments']}</p>
    <p><b>Hosted Payment Link payments (not attributable to an individual recipient):</b> {data['hosted_link_payments']}</p>
    <p><b>Click-to-payment conversion (recipient-linked only):</b> {rate:.1f}%</p>
    <h2>Confirmed payments</h2>
    <table border='1' cellpadding='8' cellspacing='0'><tr><th>Currency</th><th>Gross</th><th>PayPal fees reported</th><th>Net before FX</th></tr>{money_rows}</table>
    <p style='color:#666'>Clicks are link visits, not proof that a human read the email. PayPal fees may not be available on every capture record.</p>
    </body></html>""")

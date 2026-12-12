# The $1 social donation — Gmail + PayPal

This project sends individual one-time emails through Gmail, records visits to each recipient's unique YES button, and records completed PayPal checkout payments.

## Important before sending

- Use only addresses for which you have a valid, documented permission/consent basis.
- The CSV must include `email`, `consent`, `consent_date`, and `consent_source`. Only `consent=yes` rows with a real date in `YYYY-MM-DD` format and a source are eligible.
- A personal Gmail account is limited to 500 messages in a rolling 24-hour period. The default project cap is 400 to leave room for normal email. Do not use extra accounts or other workarounds to evade provider limits.
- A real campaign requires this FastAPI app to be available at a public HTTPS address with persistent storage. `127.0.0.1` works only on your computer and cannot receive button clicks or PayPal callbacks from other people.
- `send_campaign.py` and `app.py` both use the same Neon PostgreSQL database through `DATABASE_URL`. Configure the exact same database connection string locally and in Render. Never commit that secret to GitHub.
- PayPal production API access requires a PayPal Business account. Start with Sandbox credentials; do not put Live credentials in the app until the whole flow has been tested.
- The dashboard reports clicks as visits to the tracked link. Email security scanners may pre-open links, so clicks are not proof that a human read the message.
- There is no unsubscribe link in this one-time email. The copy says no follow-up emails will be sent and includes a reply-to contact. Review the rules that apply to the countries of your recipients before sending.

## 1. Install

Python 3.10 or newer is recommended.

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS/Linux:
source .venv/bin/activate
pip install -r requirements.txt
```

## 2. Configure the shared Neon database

1. Copy `.env.example` to `.env` in your local project folder.
2. Create a PostgreSQL project in Neon and copy its connection string from **Connect**. Use the pooled connection string.
3. In your local `.env` file, set `DATABASE_URL` to that connection string.
4. In Render, add an environment variable named `DATABASE_URL` with the exact same value.
5. Do not commit `.env` or the connection string to GitHub. The application creates its tables automatically when it starts.
6. The local sender and deployed web app now share recipient tokens and payment records through Neon. The previous SQLite database is not automatically imported; do not rely on old local SQLite records.

## 3. Configure Gmail

1. Enable 2-Step Verification on your Google account.
2. Create an App Password in your Google Account security settings. Google says App Passwords require 2-Step Verification and may not be available for some account types.
3. In the `.env` file you created above, fill in `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`, `SENDER_NAME`, and `REPLY_TO`.
4. Never share `.env`, your app password, or PayPal secret. Do not commit `.env` to Git.

## 4. Configure PayPal Sandbox

1. Sign in to the PayPal Developer Dashboard.
2. Create/select a Sandbox REST app and copy its Client ID and Secret into `.env`.
3. Keep `PAYPAL_MODE=sandbox` for tests.
4. After deploying the app on HTTPS, create a webhook for `PAYMENT.CAPTURE.COMPLETED` pointing to `https://YOUR-DOMAIN/paypal/webhook` and put its webhook ID in `PAYPAL_WEBHOOK_ID`.
5. The app also confirms payments by capturing the order after PayPal redirects back. The webhook is a second confirmation path.
6. PayPal says a Business account is needed to go live and to test integrations outside the United States. Check your South African account's eligibility before planning a live launch.

## 5. Prepare the CSV

Copy `recipients.example.csv` to `recipients.csv`. Replace the sample rows with your real contacts and truthful consent records. `consent_source` should say how permission was obtained (for example, an opt-in form or a direct request). Do not invent dates or sources.

## 6. Run the web app

```bash
uvicorn app:app --reload
```

Open `http://127.0.0.1:8000/health`; it should return `{"status":"ok"}`. The payment route needs working PayPal Sandbox credentials. To test it, first deploy to a public HTTPS host or use a secure temporary HTTPS tunnel and configure the same public URL as `BASE_URL`.

## 7. Test Gmail and preview the campaign

Send a test email only to your own address:

```bash
python send_campaign.py --test-to you@example.com
```

The preview's button points to an intentionally non-functional `TEST-LINK-DO-NOT-PAY` route. It is only for checking the email layout and Gmail delivery.

Check the actual recipient list without sending:

```bash
python send_campaign.py --csv recipients.csv
```

Before sending to real recipients, deploy the app on HTTPS, set `BASE_URL` to that public URL, configure PayPal Live API credentials, verify the account can accept live payments, and test the full flow. The sender deliberately refuses a real send if the URL is localhost, PayPal credentials are missing, or PayPal is still in Sandbox mode.

Send the campaign only after those checks:

```bash
python send_campaign.py --csv recipients.csv --send
```

For a test-only CSV containing only your own test address, Sandbox sending can be enabled explicitly:

```bash
python send_campaign.py --csv sandbox-test-recipients.csv --limit 1 --send --allow-sandbox
```

Optional per-run cap:

```bash
python send_campaign.py --csv recipients.csv --limit 25 --send
```

The sender checks Neon PostgreSQL before processing each address and compares addresses case-insensitively. A dry run reads the existing history but does not import or update recipient records from the CSV. The first run may apply a schema migration to add send-status fields and backfill them from existing send timestamps/errors. The sender also removes duplicate addresses within the CSV.

To test duplicate protection **without sending an email**, you can mark exactly one valid address from the selected CSV as mock-sent:

```bash
python send_campaign.py --csv recipients.csv --simulate-sent jhossie.medina@gmail.com
```

This simulation requires the address to be present as a valid `consent=yes` row in that CSV. It writes `email_send_status='simulated'` and a separate simulation timestamp to Neon. It does not open an SMTP connection, send a message, set `email_sent_at`, or count against the rolling 24-hour send cap. It will not overwrite an address already sent, sending, failed, or uncertain. Re-running the command for the same address is safe and makes no additional change.

Then run a normal dry run:

```bash
python send_campaign.py --csv recipients.csv
```

The simulated address should appear under `Previously simulated (will skip)`, and the eligible count should be one lower. The other addresses remain unchanged. Simulations are separate from real sends and appear separately in the admin dashboard. There is intentionally no automatic reset command; do not manually change production send statuses just to repeat this test.

The database stores an `email_send_status` for each recipient:

- `pending`: not yet sent; eligible for processing when the CSV contains valid consent records.
- `sending`: claimed by a running sender process; a second process cannot claim the same record.
- `sent`: Gmail accepted the message and the database recorded its send time; future runs skip it.
- `failed`: a definite refusal or delivery failure that is not confidently classified as an invalid mailbox; future runs skip it pending review.
- `bounced`: a mailbox-specific permanent rejection; future runs skip it.
- `deferred`: a temporary recipient or delivery rejection; future runs skip it pending manual review.
- `unknown`: the connection failed at a point where delivery may already have happened; future runs skip it until Gmail Sent is checked manually.
- `simulated`: a developer/test-only mock marker; no email was sent, it is excluded from real-send totals and daily caps, and future runs skip it.

Every actual send attempt is recorded in `email_send_attempts`. If the computer or script stops while a recipient is marked `sending`, the record remains blocked rather than risking an accidental duplicate. Check Gmail Sent and the attempt record before making any manual database correction. A connection failure after Gmail accepts a message cannot be made exactly-once by SMTP and PostgreSQL alone, so the script deliberately treats uncertain results conservatively.

The first run after the send-history update automatically adds the new columns and `email_send_attempts` table to the PostgreSQL database. The bounce update adds the `bounce_events` table automatically. This is a schema migration; it does not send emails. Existing `email_sent_at` values are migrated to `sent`, and older rows with an error but no sent timestamp are marked `unknown` for manual review.


## 7A. Bounce and delivery-failure tracking

The sender records explicit SMTP recipient refusals separately:

- Common mailbox-specific `550`, `551`, and `553` recipient refusals are marked `bounced` and skipped by future runs.
- Other `5xx` refusals are marked `failed` for manual review because they may indicate policy/content rejection rather than an invalid mailbox.
- `4xx` recipient refusals are marked `deferred` (temporary rejection) and held for manual review; they are not automatically retried.
- Other definite SMTP refusals remain `failed`.
- A connection drop after message submission remains `unknown`, because the server may already have accepted the email.

Gmail can also send a later Delivery Status Notification (DSN) to the sending mailbox after SMTP initially accepted the message. To process these reports, keep the same Gmail account configured in `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD`, make sure IMAP access is available for that account, then run:

```bash
python send_campaign.py --check-bounces
```

This command scans new Gmail mailbox UIDs in the configured folder, including messages already marked read; it does not send campaign messages or change inbox read/unread flags. It stores a scan cursor and processed report UIDs in Neon so the same report is not applied twice. Recognized `5.1.x` address failures mark the matching known recipient as `bounced`; other permanent `5.x.x` failures are marked `failed` for review. Temporary `4.x.x` reports mark it `deferred`. Ordinary emails are left untouched. Unparseable or unmatched reports are counted for manual review and do not change a recipient's send state.

Optional settings in `.env`:

```dotenv
BOUNCE_IMAP_USER=your-sending-address@gmail.com
BOUNCE_IMAP_PASSWORD=your-google-app-password
BOUNCE_IMAP_FOLDER=INBOX
```

If the optional variables are omitted, the checker uses `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD`. Use a Google App Password, never your normal Google account password. If Google blocks IMAP sign-in, check the account's available IMAP settings/security options rather than trying to bypass them.

After checking bounces, run a dry run to see the new counts:

```bash
python send_campaign.py --csv recipients.csv
```

A `bounced` address is permanently suppressed unless you independently confirm the address was corrected and deliberately update its record. A `deferred` address is not automatically retried; review the diagnostic and provider status first. A `sent` status means Gmail accepted the message for processing, not that the recipient's inbox received it. Gmail SMTP does not provide a reliable per-message delivered/read confirmation. The mailbox checker only handles standard RFC 3464 DSNs; some providers send non-standard notices that may require manual review.

## 8. Dashboard

Open `https://YOUR-DOMAIN/stats` and sign in using `ADMIN_USERNAME` and `ADMIN_PASSWORD` from `.env`.

The dashboard shows messages accepted by Gmail, pending/sending/failed/uncertain/bounced/deferred/simulated counts, processed bounce-report counts, YES-link visits, unique clickers, verified completed payments, conversion, gross amount, and PayPal fees when returned by PayPal. The displayed net is before exchange-rate conversion or any bank withdrawal fees.

## 9. Privacy and data

The PostgreSQL database contains email addresses, consent metadata, unique payment tokens, click events, and payment records. Keep it private, restrict server access, and delete records when you no longer need them. Do not publish the database or dashboard credentials.

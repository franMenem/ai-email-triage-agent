"""
HTTP endpoints.

- POST /emails: receives an email as JSON and returns Claude's draft and
  classification. Used for the store demo and the tests. Idempotent: an email
  whose message_id was already processed is not sent to Claude again
  ("duplicate"); if the Claude call fails, it's not marked as seen.

- POST /gmail-webhook: Gmail -> Pub/Sub -> here, when an email gets the agent
  label. Answers right away (Pub/Sub only needs a 2xx) and processes the inbox
  in the background, the same way process_inbox.py does.

- POST /outlook-webhook: the same for Outlook / Microsoft 365 (Graph subscriptions).

- POST /process: checks the mailbox now. For IMAP, which has no push: a scheduler
  calls it every few minutes.

- GET /pending: how many emails still wait for a draft, and how many of them arrived
  over 24 hours ago. A scheduled GitHub Actions job calls it.

- POST /renew-watch: renews the Gmail watch or the Outlook subscription, which
  expire after 7 days. A daily GitHub Actions cron calls it.

- GET /demo and POST /demo/draft: a public web page to try the agent with pasted
  business information and no mailbox (see agent/demo.py). Needs an access code from
  DEMO_ACCESS_CODES; without that variable the demo is off.

/gmail-webhook, /process, /pending and /renew-watch require ?token=<WEBHOOK_TOKEN>;
/outlook-webhook checks the same secret in the clientState Graph sends back.
The mailbox is chosen with MAIL_PROVIDER (see inboxes.py).

Run it with: uv run --env-file .env fastapi dev main.py
and open http://127.0.0.1:8000/docs
"""

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import time

import anthropic
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel, ValidationError

from agent import clients, demo, tracing
from agent.drafter import DraftError, draft_reply
from agent.mail.inboxes import open_inbox
from agent.models import Email
from process_inbox import process_new_emails

# On only if the Langfuse keys are set; never sends the text of an email
tracing.setup()
# Client profiles (see agent/clients.py): read now, so a broken CLIENTS_JSON stops the
# server at startup instead of failing email by email
clients.get_clients()
app = FastAPI()


class HideTokenInAccessLogs(logging.Filter):
    """The token travels in the URL (?token=...), so uvicorn would print it in every
    access log line. This replaces it with *** before the line is written."""

    def filter(self, record):
        # uvicorn access records: args = (client, method, path, http_version, status)
        if isinstance(record.args, tuple) and len(record.args) >= 3:
            args = list(record.args)
            args[2] = re.sub(r"token=[^&\s]*", "token=***", str(args[2]))
            record.args = tuple(args)
        return True


logging.getLogger("uvicorn.access").addFilter(HideTokenInAccessLogs())

# Same logger uvicorn uses for its own messages, so the lines show up with the others
log = logging.getLogger("uvicorn.error")
# A set, because the only question is "have I seen this ID?"
seen_ids = set()


@app.post("/emails")
async def receive(email: Email):
    try:
        if email.message_id not in seen_ids:
            # Only an inbox can vouch for these: what the caller sends is dropped
            unknown = {"owner_replied": None, "since_owner_reply": 0}
            draft = await draft_reply(email.model_copy(update=unknown))
            seen_ids.add(email.message_id)
            return {
                "status": "received",
                "message_id": email.message_id,
                "needs_reply": draft.needs_reply,
                "draft": draft.draft,
                "internal_notes": draft.internal_notes,
                "intent": draft.intent,
                "urgency": draft.urgency,
            }
        else:
            return {
                "status": "duplicate",
                "message_id": email.message_id,
            }
    except anthropic.APIConnectionError:
        raise HTTPException(
            status_code=503, detail="Claude API is unreachable, try again later"
        )
    except anthropic.APIStatusError as e:
        # 429 and 5xx are temporary: worth retrying later. The rest needs a fix.
        if e.status_code == 429 or e.status_code >= 500:
            raise HTTPException(
                status_code=503, detail="Claude API is busy, try again later"
            )
        else:
            raise HTTPException(
                status_code=500, detail="The service is not available right now"
            )
    except DraftError:
        # Claude answered, but without a usable draft: retrying right away won't fix it
        raise HTTPException(
            status_code=500, detail="The service is not available right now"
        )


def same_token(given, expected: str) -> bool:
    """True if `given` is the expected secret.

    compare_digest takes the same time whether the token is right or wrong, so it
    can't be guessed character by character from the response time. It only takes
    ASCII strings, so the bytes are compared: a token with an "é" is just wrong,
    not an error. (surrogatepass: text that isn't valid Unicode still encodes.)
    """
    if not isinstance(given, str):
        return False
    return secrets.compare_digest(
        given.encode("utf-8", "surrogatepass"),
        expected.encode("utf-8", "surrogatepass"),
    )


def require_token(token: str = ""):
    """Only callers that know WEBHOOK_TOKEN (Pub/Sub and the daily renewal) get in.

    Used as a route dependency, so it runs before anything else: a request with a
    wrong token never reaches Gmail."""
    expected = os.environ.get("WEBHOOK_TOKEN")
    if not expected:
        # Fail closed: without a configured token, nobody gets in
        raise HTTPException(status_code=503, detail="WEBHOOK_TOKEN is not configured")
    if not same_token(token, expected):
        raise HTTPException(status_code=403, detail="Invalid token")


class PubSubMessage(BaseModel):
    data: str = ""  # base64 JSON from Gmail: {"emailAddress": ..., "historyId": ...}
    messageId: str = ""


class PubSubPush(BaseModel):
    """What a Pub/Sub push subscription POSTs to the endpoint."""

    message: PubSubMessage
    subscription: str = ""


# One processing round at a time: if two notifications arrive together, the second
# waits, and then finds that the first one already left the drafts (so it skips them).
processing_lock = asyncio.Lock()

# An email still pending this long after it arrived is reported by GET /pending
STALE_AFTER_SECONDS = 24 * 60 * 60


def get_inbox_factory():
    """How to open the configured mailbox (MAIL_PROVIDER), as a FastAPI dependency. It's a factory (not the
    inbox itself) so the login happens only when it's needed, and the tests swap it
    for a fake one with app.dependency_overrides."""
    return open_inbox


async def process_in_background(inbox_factory):
    profile = os.environ.get("AGENT_PROFILE", "freelance")
    async with processing_lock:
        try:
            inbox = await asyncio.to_thread(inbox_factory)
            await process_new_emails(profile, inbox)
        except Exception as e:
            # Pub/Sub already got its 2xx, so it won't retry: the email stays pending
            # (labeled, not answered, no draft) and the next notification picks it up.
            print(f"Error processing the inbox: {e!r}")


@app.post("/gmail-webhook", status_code=204, dependencies=[Depends(require_token)])
async def gmail_webhook(
    push: PubSubPush,
    background_tasks: BackgroundTasks,
    inbox_factory=Depends(get_inbox_factory),
):
    # The notification doesn't include the email, only "something changed".
    # It's logged, and the inbox is checked the usual way: labeled, not answered, no draft.
    try:
        notification = json.loads(base64.b64decode(push.message.data))
        if not isinstance(notification, dict):
            # Valid JSON, but not the object Gmail sends ([1], 123, null...)
            raise ValueError("the notification is not a JSON object")
        print(f"Gmail notification: historyId={notification.get('historyId')}")
    except (ValueError, TypeError):
        print(f"Pub/Sub message {push.message.messageId} without readable data")
    # Pub/Sub expects an answer within seconds; Claude can take longer, so the
    # work runs after the response is sent. It connects to Gmail there too, so
    # the 204 doesn't wait for the login.
    background_tasks.add_task(process_in_background, inbox_factory)


@app.post("/outlook-webhook")
async def outlook_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    validationToken: str | None = None,
    inbox_factory=Depends(get_inbox_factory),
):
    """Microsoft Graph -> here, when an email arrives in Outlook.

    Graph can't send a token in the URL like Pub/Sub, so the check is different:
    - when the subscription is created, Graph calls with ?validationToken=... and
      expects it back as plain text within 10 seconds;
    - every notification carries clientState, which must be our WEBHOOK_TOKEN.
    """
    if validationToken:
        return PlainTextResponse(validationToken)
    expected = os.environ.get("WEBHOOK_TOKEN")
    if not expected:
        raise HTTPException(status_code=503, detail="WEBHOOK_TOKEN is not configured")
    # Anyone can POST here, so the body can be anything: whatever isn't the shape
    # Graph sends ({"value": [{...}, ...]}) is a 400, never an unhandled error.
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="The body is not JSON")
    notifications = body.get("value", []) if isinstance(body, dict) else None
    if not isinstance(notifications, list) or not all(
        isinstance(n, dict) for n in notifications
    ):
        raise HTTPException(status_code=400, detail="Malformed notification")
    if not notifications or not all(
        same_token(n.get("clientState"), expected) for n in notifications
    ):
        raise HTTPException(status_code=403, detail="Invalid clientState")
    background_tasks.add_task(process_in_background, inbox_factory)
    return Response(status_code=202)


@app.post("/process", status_code=202, dependencies=[Depends(require_token)])
async def process_now(
    background_tasks: BackgroundTasks, inbox_factory=Depends(get_inbox_factory)
):
    """Checks the mailbox now. For providers without push notifications (IMAP):
    any scheduler can call it every few minutes (see the README)."""
    background_tasks.add_task(process_in_background, inbox_factory)


@app.get("/pending", dependencies=[Depends(require_token)])
async def pending_counts(inbox_factory=Depends(get_inbox_factory)):
    """How many emails still wait for a draft, and how many arrived over 24 hours ago.
    Only numbers: the workflow that calls it has public logs."""
    # After the round in progress, if any: what it is drafting isn't stuck
    async with processing_lock:
        try:
            inbox = await asyncio.to_thread(inbox_factory)
            ids = await asyncio.to_thread(inbox.list_pending)
            received = [inbox.received_at(message_id) for message_id in ids]
        except Exception as e:
            # Only the type: the text of a provider's error can carry addresses or IDs
            print(f"Could not check the pending emails: {type(e).__name__}")
            raise HTTPException(status_code=503, detail="Could not check the mailbox")
    limit = time.time() - STALE_AFTER_SECONDS
    return {"pending": len(received), "stale": sum(at < limit for at in received)}


@app.post("/renew-watch", dependencies=[Depends(require_token)])
def renew_watch(inbox_factory=Depends(get_inbox_factory)):
    inbox = inbox_factory()
    if not hasattr(inbox, "start_watch"):
        raise HTTPException(
            status_code=400,
            detail="This mail provider has no push notifications: use POST /process",
        )
    expires = inbox.start_watch()
    return {"status": "watch renewed", "expires": expires.isoformat(timespec="minutes")}


# ------------------------------------------------------------------ public demo
# The page loads nothing from outside and talks only to this server
DEMO_PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


@app.get("/demo", response_class=HTMLResponse)
def demo_page():
    if not demo.access_codes():
        return HTMLResponse(
            demo.NOT_AVAILABLE_PAGE, status_code=503, headers=DEMO_PAGE_HEADERS
        )
    return HTMLResponse(demo.PAGE.read_text(encoding="utf-8"), headers=DEMO_PAGE_HEADERS)


DEMO_MISCONFIGURED = "The service is misconfigured"


@app.post("/demo/draft")
async def demo_draft(request: demo.DemoRequest):
    # Everything that can be refused is refused before Claude is called (and paid for)
    codes = demo.access_codes()
    if not codes:
        raise HTTPException(status_code=503, detail="The demo is not available")
    code = demo.find_code(request.code, codes)
    if code is None:
        raise HTTPException(status_code=401, detail="Invalid access code")
    left = demo.reserve(code, codes[code])
    if left is None:
        raise HTTPException(
            status_code=429, detail="This code has no drafts left today (UTC day)"
        )
    # Logging here is limited to the kind of error (the exception class and, for the
    # API, its HTTP status). Never str(e), the response body, the text of the email,
    # the business information or the access code: any of them could carry that text.
    email = Email(
        message_id="demo",
        sender=request.sender,
        subject=request.subject,
        body=request.body,
    )
    try:
        draft = await draft_reply(
            email,
            request.business_type,
            demo.demo_model(),
            business_info=request.business_info,
        )
    except anthropic.APIConnectionError as e:
        log.error("demo draft failed: %s", type(e).__name__)
        demo.release(code)
        raise HTTPException(
            status_code=503, detail="Claude API is unreachable, try again later"
        )
    except anthropic.APIStatusError as e:
        log.error("demo draft failed: %s status=%s", type(e).__name__, e.status_code)
        demo.release(code)
        if e.status_code == 429 or e.status_code >= 500:
            raise HTTPException(
                status_code=503, detail="Claude API is busy, try again later"
            )
        # 400/401/403/404: the API refused the call because of the server's setup
        # (key, model, request), not because of anything the visitor did
        raise HTTPException(status_code=500, detail=DEMO_MISCONFIGURED)
    except (DraftError, ValidationError) as e:
        # Claude answered, but without a usable draft (for example, it ran out of tokens)
        log.error("demo draft failed: %s", type(e).__name__)
        demo.release(code)
        raise HTTPException(
            status_code=500, detail="The model didn't produce a usable draft"
        )
    except Exception as e:
        log.error("demo draft failed: %s", type(e).__name__)
        demo.release(code)
        raise HTTPException(status_code=500, detail=DEMO_MISCONFIGURED)
    return {
        "needs_reply": draft.needs_reply,
        "draft": draft.draft,
        "internal_notes": draft.internal_notes,
        "intent": draft.intent,
        "urgency": draft.urgency,
        "remaining_today": left,
        "daily_limit": codes[code],
    }

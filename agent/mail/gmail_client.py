"""
Gmail client: the only file that talks to the Gmail API.

`connect()` is Google's standard login (OAuth). The first time it opens the
browser to grant access; then it saves token.json and doesn't ask again.
credentials.json and token.json are in .gitignore. On a server, the token
comes from the GMAIL_TOKEN_JSON environment variable instead.

`GmailInbox` wraps the API with the few operations the agent needs. The parsing
of what the API returns lives in gmail_parsing.py.

Permissions (SCOPES): read emails and create drafts. This file NEVER has a
method that sends email: a person reviews every draft and sends it.

Run it with: uv run python -m agent.mail.gmail_client           (lists pending emails)
             uv run python -m agent.mail.gmail_client --watch   (starts or renews the Gmail watch)
"""

import json
import os
import sys
from datetime import datetime
from email.utils import parseaddr
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import HttpRequest

from agent.mail.core import ALL_MAIL, PENDING_MAX_DAYS, looks_automated, strip_quoted
from agent.mail.gmail_parsing import (
    build_reply,
    email_to_answer,
    extract_text,
    format_thread,
    get_headers,
    owner_reply_facts,
)
from agent.models import Email

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
]
# Gmail label that a filter puts on the emails the agent should handle, or "*" for
# every incoming email of the Primary tab (newsletters and notifications skipped)
AGENT_LABEL = os.environ.get("AGENT_FILTER", "agente")
# Pub/Sub topic where Gmail publishes a notification when a labeled email arrives
PUBSUB_TOPIC = os.environ.get(
    "GMAIL_PUBSUB_TOPIC", "projects/ai-email-triage-agent-513617/topics/gmail-agent"
)

# Extra attempts of a read after a transient error (429, 5xx, rate-limit 403, network),
# waiting up to 2, 4 and 8 seconds
GMAIL_RETRIES = 3

# What email_to_answer reads of each message: who sent it and which one a draft answers
THREAD_HEADERS = ["From", "Message-ID", "In-Reply-To"]

BASE_DIR = Path(__file__).parents[2]  # the repo root
CREDENTIALS_PATH = BASE_DIR / "credentials.json"
TOKEN_PATH = BASE_DIR / "token.json"


class RetryingRequest(HttpRequest):
    """Every Gmail call goes through here. Reads (GET) are retried by the library; writes
    are not: if the answer to drafts.create gets lost, trying again could leave two drafts
    (a failed email stays pending, so a later round handles it). httplib2, underneath, may
    still resend a request once after a dropped connection."""

    def execute(self, http=None, num_retries=None):
        if num_retries is None:
            num_retries = GMAIL_RETRIES if self.method == "GET" else 0
        return super().execute(http=http, num_retries=num_retries)


def _service(creds):
    return build("gmail", "v1", credentials=creds, requestBuilder=RetryingRequest)


def connect():
    """Returns a Gmail API client authenticated with your account."""
    # On a server there is no browser and no token.json: the token comes from the
    # GMAIL_TOKEN_JSON environment variable (the contents of your local token.json).
    # The refresh token inside it renews the access token in memory.
    if token_json := os.environ.get("GMAIL_TOKEN_JSON"):
        creds = Credentials.from_authorized_user_info(json.loads(token_json), SCOPES)
        if not creds.valid:
            creds.refresh(Request())
        return _service(creds)

    creds = None
    if TOKEN_PATH.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(
                str(CREDENTIALS_PATH), SCOPES
            )
            creds = flow.run_local_server(port=0)
        TOKEN_PATH.write_text(creds.to_json())
    return _service(creds)


class GmailInbox:
    """The inbox operations the agent needs, on top of a Gmail API client."""

    # create_draft can answer the From and ignore the Reply-To, which the client
    # history requires (see process_inbox.py)
    supports_reply_to_sender = True

    def __init__(self, service):
        self._messages = service.users().messages()
        self._threads = service.users().threads()
        self._service = service
        self._received = {}  # pending id -> when it arrived, from list_pending

    @classmethod
    def connect(cls):
        return cls(connect())

    def list_pending(self):
        """IDs of the emails the agent handles that still need a reply.

        For each recent thread, the latest message counts if it's from the client
        (not from you) and no draft covers it (see mail/core.py, email_to_answer).
        Read or unread doesn't matter. This is also what makes the agent idempotent
        without keeping any state: once the draft exists, or once you reply, the
        thread is skipped. Delete the draft and the next run writes a new one.
        """
        if AGENT_LABEL == ALL_MAIL:
            query = f"in:inbox category:primary newer_than:{PENDING_MAX_DAYS}d"
        else:
            query = f"label:{AGENT_LABEL} newer_than:{PENDING_MAX_DAYS}d"
        # threads.list answers one page at a time: while there are more threads it
        # gives a nextPageToken, which is sent back as pageToken to get the next page
        threads = []
        page = self._threads.list(userId="me", q=query).execute()
        threads += page.get("threads", [])
        while token := page.get("nextPageToken"):
            page = self._threads.list(userId="me", q=query, pageToken=token).execute()
            threads += page.get("threads", [])
        pending = []
        self._received = {}
        for t in threads:
            thread = self._threads.get(
                userId="me",
                id=t["id"],
                format="metadata",
                metadataHeaders=[
                    *THREAD_HEADERS,
                    "List-Unsubscribe",
                    "Precedence",
                    "Auto-Submitted",
                ],
            ).execute()
            message_id = email_to_answer(thread["messages"])
            if not message_id:
                continue
            last = next(m for m in thread["messages"] if m["id"] == message_id)
            if AGENT_LABEL == ALL_MAIL and looks_automated(get_headers(last)):
                continue
            pending.append(message_id)
            self._received[message_id] = int(last["internalDate"]) / 1000
        return pending

    def received_at(self, message_id):
        """When an email of the last list_pending arrived (seconds since 1970)."""
        return self._received[message_id]

    def still_pending(self, message_id):
        """Looks at the thread as it is now: True if `message_id` is still the email to
        answer (see mail/core.py, email_to_answer)."""
        message = self._messages.get(
            userId="me", id=message_id, format="minimal"
        ).execute()
        thread = self._threads.get(
            userId="me",
            id=message["threadId"],
            format="metadata",
            metadataHeaders=THREAD_HEADERS,
        ).execute()
        return email_to_answer(thread["messages"]) == message_id

    def read_email(self, message_id):
        """Fetches a Gmail message, with its thread, as the `Email` the agent uses."""
        message = self._messages.get(
            userId="me", id=message_id, format="full"
        ).execute()
        thread = self._threads.get(
            userId="me", id=message["threadId"], format="full"
        ).execute()
        h = get_headers(message)
        _, address = parseaddr(h.get("from", ""))  # "Mark <k@x.com>" -> "k@x.com"
        replied, since = owner_reply_facts(thread["messages"], message_id)
        return Email(
            message_id=message_id,
            sender=address,
            subject=h.get("subject", ""),
            body=strip_quoted(extract_text(message["payload"])),
            thread=format_thread(thread["messages"], message_id),
            owner_replied=replied,
            since_owner_reply=since,
        )

    def reply_headers(self, message_id):
        """The raw From and Reply-To headers of a message ("" if missing)."""
        message = self._messages.get(
            userId="me",
            id=message_id,
            format="metadata",
            metadataHeaders=["From", "Reply-To"],
        ).execute()
        h = get_headers(message)
        return h.get("from", ""), h.get("reply-to", "")

    def create_draft(self, message_id, text, *, reply_to_sender=False):
        """Saves `text` as a draft reply, inside the original email's thread."""
        original = self._messages.get(
            userId="me", id=message_id, format="metadata"
        ).execute()
        raw = build_reply(
            get_headers(original), text, reply_to_sender=reply_to_sender
        )
        body = {"message": {"raw": raw, "threadId": original["threadId"]}}
        return self._service.users().drafts().create(userId="me", body=body).execute()

    def label_id(self, name):
        """Gmail APIs take label IDs (e.g. "Label_12"), not names: finds the ID of `name`."""
        labels = self._service.users().labels().list(userId="me").execute()["labels"]
        for label in labels:
            if label["name"] == name:
                return label["id"]
        raise ValueError(f"There is no Gmail label called {name!r}")

    def start_watch(self):
        """Asks Gmail to publish to PUBSUB_TOPIC whenever an email gets the agent label.

        A watch lasts 7 days: it must be renewed before it expires (calling this
        again renews it). Returns the expiry.
        """
        label = "INBOX" if AGENT_LABEL == ALL_MAIL else self.label_id(AGENT_LABEL)
        body = {
            "topicName": PUBSUB_TOPIC,
            "labelIds": [label],
            "labelFilterBehavior": "include",
        }
        response = self._service.users().watch(userId="me", body=body).execute()
        return datetime.fromtimestamp(int(response["expiration"]) / 1000)


if __name__ == "__main__":
    inbox = GmailInbox.connect()
    if "--watch" in sys.argv:
        print(f"Watch active until {inbox.start_watch():%Y-%m-%d %H:%M}")
        sys.exit()

    ids = inbox.list_pending()
    print(f"Emails with the '{AGENT_LABEL}' label that still need a reply:", ids)
    for message_id in ids:
        mail = inbox.read_email(message_id)
        print(f"- From: {mail.sender} | Subject: {mail.subject} | {mail.body[:80]!r}")
        if mail.thread:
            print(f"  Thread: {mail.thread[:200]!r}")

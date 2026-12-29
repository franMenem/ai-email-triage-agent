"""
Outlook inbox: Outlook.com, Hotmail and Microsoft 365, through Microsoft Graph.

Permissions: Mail.ReadWrite (read emails, create drafts) and User.Read. Mail.Send
is NOT requested, so this app can't send email even if someone wanted it to:
in Microsoft Graph, sending is a separate permission.

Setup (one time):
1. In https://entra.microsoft.com -> App registrations -> New registration.
   Supported account types: "Accounts in any organizational directory and personal
   Microsoft accounts". No redirect URI needed.
2. Authentication -> "Allow public client flows" -> Yes.
3. API permissions -> Microsoft Graph -> Delegated: Mail.ReadWrite, User.Read.
4. Put the "Application (client) ID" in MS_CLIENT_ID and run:
       uv run python -m agent.mail.outlook_client --login
   It shows a code to enter at microsoft.com/devicelogin and saves ms_token.json.
   On a server, put the contents of that file in MS_TOKEN_CACHE.
5. In Outlook, create a rule that adds the category "agente" to your clients'
   emails (or set AGENT_FILTER="*" for every email of the Focused inbox).

Push notifications: Graph "subscriptions" call POST /outlook-webhook when an email
arrives. They last at most 7 days and are renewed by POST /renew-watch, like Gmail.
"""

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import msal

from agent.mail.core import (
    ALL_MAIL,
    PENDING_MAX_DAYS,
    ThreadMessage,
    email_to_answer,
    format_thread,
    looks_automated,
    owner_reply_facts,
    strip_quoted,
)
from agent.models import Email

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = ["Mail.ReadWrite", "User.Read"]
AUTHORITY = "https://login.microsoftonline.com/common"  # personal and work accounts
TOKEN_PATH = Path(__file__).parents[2] / "ms_token.json"
# Graph allows up to 10,080 minutes for mail subscriptions; renewed every day anyway
SUBSCRIPTION_DAYS = 6
# Bodies as plain text, so Claude doesn't get HTML
TEXT_BODY = {"Prefer": 'outlook.body-content-type="text"'}


def _msal_app():
    cache = msal.SerializableTokenCache()
    if saved := os.environ.get("MS_TOKEN_CACHE"):
        cache.deserialize(saved)
    elif TOKEN_PATH.exists():
        cache.deserialize(TOKEN_PATH.read_text())
    app = msal.PublicClientApplication(
        os.environ["MS_CLIENT_ID"], authority=AUTHORITY, token_cache=cache
    )
    return app, cache


def login():
    """Device-code login: works without a browser redirect, also over SSH."""
    app, cache = _msal_app()
    flow = app.initiate_device_flow(scopes=SCOPES)
    print(flow["message"])
    result = app.acquire_token_by_device_flow(flow)
    if "access_token" not in result:
        raise RuntimeError(result.get("error_description", "Login failed"))
    TOKEN_PATH.write_text(cache.serialize())
    print(
        f"Logged in. Saved {TOKEN_PATH.name} (on a server: its contents go in MS_TOKEN_CACHE)"
    )


def access_token():
    app, _ = _msal_app()
    accounts = app.get_accounts()
    result = app.acquire_token_silent(SCOPES, account=accounts[0]) if accounts else None
    if not result or "access_token" not in result:
        raise RuntimeError(
            "No valid Microsoft login: run `python -m agent.mail.outlook_client --login`"
        )
    return result["access_token"]


def sender_of(message):
    """(name, address) of who sent a Graph message, "" for what it doesn't have.

    Graph sends null (not a missing key) for what a message lacks, e.g. "from": null
    or "subject": null, so .get(key, default) is not enough: it returns the None.
    """
    address = (message.get("from") or {}).get("emailAddress") or {}
    return address.get("name") or "", address.get("address") or ""


def text_of(message):
    """The text of a Graph message: only its new part (uniqueBody), or the whole body."""
    body = message.get("uniqueBody") or message.get("body") or {}
    return body.get("content") or ""


def to_thread_messages(messages, me):
    """Graph messages of one conversation -> ThreadMessage."""
    out = []
    for m in messages:
        # A draft's date is when it was last edited; a received/sent email's, when it arrived
        when = m["lastModifiedDateTime"] if m.get("isDraft") else m["receivedDateTime"]
        sender = sender_of(m)[1].lower()
        out.append(
            ThreadMessage(
                id=m["id"],
                date=datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp(),
                from_me=sender == me,
                is_draft=bool(m.get("isDraft")),
            )
        )
    return out


def graph_headers(message):
    """Graph's internetMessageHeaders -> dict with lowercase names (for looks_automated)."""
    headers = {
        h["name"].lower(): h["value"]
        for h in message.get("internetMessageHeaders") or []
    }
    name, address = sender_of(message)
    headers.setdefault("from", f"{name} <{address}>")
    return headers


class OutlookInbox:
    def __init__(self, http: httpx.Client, filter_value: str):
        self._http = http
        self._filter = filter_value
        self._me = self._get("/me")
        self._me_address = (
            self._me.get("mail") or self._me.get("userPrincipalName", "")
        ).lower()
        self._conversations = {}  # message id -> its conversation (a cache)
        self._received = {}  # pending id -> when it arrived, from list_pending

    @classmethod
    def connect(cls):
        http = httpx.Client(
            base_url=GRAPH,
            headers={"Authorization": f"Bearer {access_token()}"},
            timeout=30,
        )
        return cls(http, os.environ.get("AGENT_FILTER", "agente"))

    def _get(self, path, params=None, headers=None):
        response = self._http.get(path, params=params, headers=headers)
        response.raise_for_status()
        return response.json()

    def _get_all(self, path, params):
        """Every item of a Graph list. Graph answers one page at a time and, while
        there are more, gives the URL of the next one in @odata.nextLink (a full
        URL that already carries the query, so it's requested as it comes)."""
        data = self._get(path, params=params)
        items = list(data.get("value", []))
        while next_link := data.get("@odata.nextLink"):
            data = self._get(next_link)
            items += data.get("value", [])
        return items

    def _recent_ids(self):
        """Conversation IDs of the recent emails the agent handles, without repeats."""
        since = (
            datetime.now(timezone.utc) - timedelta(days=PENDING_MAX_DAYS)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        if self._filter == ALL_MAIL:
            path = "/me/mailFolders/inbox/messages"
            query = (
                f"receivedDateTime ge {since} and inferenceClassification eq 'focused'"
            )
        else:
            path = "/me/messages"
            query = f"receivedDateTime ge {since} and categories/any(c:c eq '{self._filter}')"
        recent = self._get_all(
            path, params={"$filter": query, "$select": "conversationId", "$top": "100"}
        )
        # Each conversation once, in the order Graph listed them (dict.fromkeys keeps
        # it; a set would give a different order on every run)
        return list(dict.fromkeys(m["conversationId"] for m in recent))

    def _conversation(self, conversation_id):
        """The messages of a conversation, remembered for read_email."""
        messages = self._get_all(
            "/me/messages",
            params={
                "$filter": f"conversationId eq '{conversation_id}'",
                "$select": "id,receivedDateTime,lastModifiedDateTime,isDraft,from,subject",
            },
        )
        for m in messages:
            self._conversations[m["id"]] = messages
        return messages

    def list_pending(self):
        """IDs of the emails that still need a reply (see mail/core.py, email_to_answer)."""
        pending = []
        self._received = {}
        for conversation_id in self._recent_ids():
            messages = self._conversation(conversation_id)
            converted = to_thread_messages(messages, self._me_address)
            message_id = email_to_answer(converted)
            if not message_id:
                continue
            if self._filter == ALL_MAIL:
                full = self._get(
                    f"/me/messages/{message_id}",
                    params={"$select": "from,internetMessageHeaders"},
                )
                if looks_automated(graph_headers(full)):
                    continue
            pending.append(message_id)
            self._received[message_id] = next(
                m.date for m in converted if m.id == message_id
            )
        return pending

    def received_at(self, message_id):
        """When an email of the last list_pending arrived (seconds since 1970)."""
        return self._received[message_id]

    def still_pending(self, message_id):
        """Asks for the conversation again: True if `message_id` is still the email to
        answer (see mail/core.py, email_to_answer)."""
        message = self._get(
            f"/me/messages/{message_id}", params={"$select": "conversationId"}
        )
        if not (conversation_id := message.get("conversationId")):
            return True  # nothing to compare with
        messages = self._conversation(conversation_id)
        return (
            email_to_answer(to_thread_messages(messages, self._me_address))
            == message_id
        )

    def _message(self, message_id):
        return self._get(
            f"/me/messages/{message_id}",
            params={
                "$select": "subject,from,receivedDateTime,uniqueBody,body,conversationId"
            },
            headers=TEXT_BODY,
        )

    def read_email(self, message_id):
        """The email and its conversation. uniqueBody is only the new text of each
        message (Outlook already removes the quoted part); body is the fallback."""
        message = self._message(message_id)
        conversation = self._conversations.get(message_id)
        if conversation is None:
            # list_pending wasn't called on this inbox (or didn't see this email):
            # the conversation is fetched now, so the thread is never silently empty
            conversation_id = message.get("conversationId")
            conversation = (
                self._conversation(conversation_id) if conversation_id else []
            )
        earlier = sorted(
            (m for m in conversation if not m.get("isDraft") and m["id"] != message_id),
            key=lambda m: m["receivedDateTime"],
        )
        thread = []
        for m in earlier:
            full = self._message(m["id"])
            name, address = sender_of(full)
            thread.append(
                (f"{name} <{address}>", full["receivedDateTime"], text_of(full))
            )
        replied, since = owner_reply_facts(
            to_thread_messages(conversation, self._me_address), message_id
        )
        return Email(
            message_id=message_id,
            sender=sender_of(message)[1],
            subject=message.get("subject") or "",
            body=strip_quoted(text_of(message)),
            thread=format_thread(thread),
            owner_replied=replied,
            since_owner_reply=since,
        )

    def create_draft(self, message_id, text):
        """createReply leaves the draft in the same conversation, quoting the original."""
        response = self._http.post(
            f"/me/messages/{message_id}/createReply", json={"comment": text}
        )
        response.raise_for_status()
        return response.json()

    def start_watch(self):
        """Creates or renews the Graph subscription that calls /outlook-webhook.

        Needs PUBLIC_URL (the server's https address) and WEBHOOK_TOKEN, which Graph
        sends back as clientState in every notification. Returns the expiry.
        """
        url = os.environ["PUBLIC_URL"].rstrip("/") + "/outlook-webhook"
        expires = (
            datetime.now(timezone.utc) + timedelta(days=SUBSCRIPTION_DAYS)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        existing = [
            s
            for s in self._get("/subscriptions").get("value", [])
            if s["notificationUrl"] == url
        ]
        if existing:
            response = self._http.patch(
                f"/subscriptions/{existing[0]['id']}",
                json={"expirationDateTime": expires},
            )
        else:
            response = self._http.post(
                "/subscriptions",
                json={
                    "changeType": "created",
                    "notificationUrl": url,
                    "resource": "me/mailFolders('inbox')/messages",
                    "expirationDateTime": expires,
                    "clientState": os.environ["WEBHOOK_TOKEN"],
                },
            )
        response.raise_for_status()
        return datetime.fromisoformat(
            response.json()["expirationDateTime"].replace("Z", "+00:00")
        )


if __name__ == "__main__":
    if "--login" in sys.argv:
        login()
        sys.exit()
    inbox = OutlookInbox.connect()
    print("Connected as:", inbox._me_address)
    ids = inbox.list_pending()
    print("Emails that still need a reply:", ids)
    for message_id in ids:
        mail = inbox.read_email(message_id)
        print(f"- From: {mail.sender} | Subject: {mail.subject} | {mail.body[:80]!r}")

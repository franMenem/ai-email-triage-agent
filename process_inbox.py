"""
Processes the inbox: for each email the agent handles that still needs a reply,
Claude writes it and it is saved as a DRAFT in the same conversation.
It never sends anything: you review the draft and send it.

With Gmail and CLIENT_HISTORY_DATABASE_URL set, the draft for a known client with a task
history (freelance profile) can use that history, and then it answers the From address,
never the Reply-To.

Run it with: uv run --env-file .env python process_inbox.py
(uses the Claude API: each new email is a paid call; the mailbox is MAIL_PROVIDER, see inboxes.py)

The profile (prompt + tools) is chosen with --profile; "freelance" by default:
    uv run --env-file .env python process_inbox.py --profile store

To keep it running and check the inbox every N minutes (Ctrl+C stops it):
    uv run --env-file .env python process_inbox.py --every 5
"""

import argparse
import asyncio
import os
from email.utils import getaddresses
from typing import Protocol

import anthropic

from agent import clients, tracing
from agent.clients import find_client, sender_address, single_sender_address
from agent.drafter import draft_reply, has_alert
from agent.mail.inboxes import open_inbox
from agent.models import Email
from agent.profiles import PROFILES


class Inbox(Protocol):
    """What the processing needs from an inbox. GmailInbox, OutlookInbox and
    ImapInbox fulfill it (see inboxes.py), and the tests pass a fake one: this
    file doesn't depend on any mail provider."""

    def list_pending(self) -> list[str]: ...
    def read_email(self, message_id: str) -> Email: ...
    def create_draft(self, message_id: str, text: str): ...


# Added on top of the draft when the email asked to answer somewhere else. For Fran to
# read and delete: internal notes don't reach the draft in the mailbox
REPLY_TO_NOTE = (
    "[nota para Fran: el mail pedía responder a {addresses}; se respondió al "
    "remitente. Borrá esta línea antes de enviar]"
)

# Added on top of the draft when the notes carry an alert. Fixed text: the model's
# reason can quote the attack or the client's history, and a draft can end up sent
ALERT_NOTE = (
    "[ALERTA: revisá este mail con cuidado antes de responder y borrá esta línea "
    "antes de enviar.]"
)


def with_notes(text: str, alert: bool, reply_to: list[str] | None) -> str:
    """The draft with the lines for the owner on top, the alert first. With no alert
    and no other Reply-To, the text is returned as it is."""
    notes = []
    if alert:
        notes.append(ALERT_NOTE)
    if reply_to:
        notes.append(REPLY_TO_NOTE.format(addresses=", ".join(reply_to)))
    return "\n\n".join([*notes, text])


async def other_reply_addresses(profile, inbox, message_id, mail) -> list[str] | None:
    """Decides whether this email may use the client history, which needs a draft that
    answers the sender. None: no, handle it as usual. A list: yes, and these are the
    Reply-To addresses to tell Fran about (empty when none differs from the sender).

    Only with CLIENT_HISTORY_DATABASE_URL set, for the freelance profile, an inbox that
    can answer the From (optional `supports_reply_to_sender` and `reply_headers`), and a
    known client with an orbit_workspace. Anything doubtful means no."""
    if not os.environ.get("CLIENT_HISTORY_DATABASE_URL"):
        return None  # the feature is off: nothing changes
    if profile != "freelance" or not getattr(inbox, "supports_reply_to_sender", False):
        return None
    client = find_client(mail.sender, clients.get_clients())
    if client is None or not client.orbit_workspace:
        return None
    try:
        from_header, reply_to = await asyncio.to_thread(inbox.reply_headers, message_id)
        sender = single_sender_address(from_header)
        if sender is None or sender != sender_address(mail.sender):
            print("  Client history off: the From header has no single, matching address")
            return None
        asked = [a.strip().lower() for _, a in getaddresses([reply_to]) if a.strip()]
    except Exception as e:
        print(f"  Client history off: reply headers unavailable ({type(e).__name__})")
        return None
    asked = list(dict.fromkeys(asked))
    return asked if any(a != sender for a in asked) else []


async def process_new_emails(profile, inbox: Inbox, draft_fn=draft_reply):
    # The mail clients are blocking: asyncio.to_thread runs each call in a worker
    # thread, so the server keeps answering other requests while it waits.
    # Only emails without a newer draft come back: no state file needed.
    new_ids = await asyncio.to_thread(inbox.list_pending)
    print(f"Profile: {profile} | New emails to process: {len(new_ids)}")

    for message_id in new_ids:
        # Whatever fails for one email (reading it, Claude, an answer that isn't a
        # valid Draft, saving the draft) skips only that email: the rest of the round
        # goes on. No draft is created for it, so the next run retries it.
        history = False  # may this draft use the client's history?
        try:
            mail = await asyncio.to_thread(inbox.read_email, message_id)
            print(f"\n— From: {mail.sender} | Subject: {mail.subject}")
            others = await other_reply_addresses(profile, inbox, message_id, mail)
            history = others is not None  # set before drafting: errors depend on it
            options = {"allow_history": True} if history else {}
            draft = await draft_fn(mail, profile, **options)
            alert = has_alert(draft.internal_notes)
            text = with_notes(draft.draft, alert, others)
            if history:
                await asyncio.to_thread(
                    inbox.create_draft, message_id, text, reply_to_sender=True
                )
            else:
                await asyncio.to_thread(inbox.create_draft, message_id, text)
        except anthropic.APIError as e:
            # With the history, an error can quote it: only its type is printed
            detail = type(e).__name__ if history else e
            print(f"  Claude API error, will retry: {detail}")
            continue
        except Exception as e:
            detail = type(e).__name__ if history else repr(e)
            print(f"  Error on email {message_id}, skipped, will retry: {detail}")
            continue

        flag = " | alert=True" if alert else ""
        print(f"  Intent: {draft.intent} | Urgency: {draft.urgency}{flag}")
        # The notes can quote the client's history: they don't go to the server's log
        if not history:
            print(f"  Internal notes: {draft.internal_notes}")
        if draft.needs_reply:
            print("  ✅ Draft created")
        else:
            print("  ⏭️  No reply needed: a note was saved instead of a draft")


async def watch(profile, minutes):
    """Processes the inbox forever, pausing `minutes` between rounds."""
    while True:
        try:
            inbox = await asyncio.to_thread(open_inbox)
            await process_new_emails(profile, inbox)
        except Exception as e:
            # Here any error is caught (e.g. the internet went down and the mailbox failed):
            # the process must stay alive and retry on the next round.
            print(f"Error in this round, retrying in {minutes} min: {e!r}")
        print(f"\nNext check in {minutes} min (Ctrl+C to stop)")
        await asyncio.sleep(minutes * 60)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", choices=PROFILES, default="freelance")
    parser.add_argument(
        "--every", type=int, help="minutes between checks; without it, runs once"
    )
    args = parser.parse_args()
    # On only if the Langfuse keys are set; never sends the text of an email
    tracing.setup()
    # Client profiles: a broken configuration stops here, not on every email
    clients.get_clients()
    try:
        if args.every:
            asyncio.run(watch(args.profile, args.every))
        else:
            asyncio.run(process_new_emails(args.profile, open_inbox()))
    finally:
        tracing.flush()

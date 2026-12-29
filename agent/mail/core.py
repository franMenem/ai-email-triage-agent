"""
Provider-independent mail logic, shared by Gmail, Outlook and IMAP.

Each provider turns its own data into these simple shapes (ThreadMessage, header
dicts, plain text), and the rules live here once: which email still needs a
reply, which emails are automated, how a thread is shown to Claude, how a reply
is built. Pure functions only: no network, easy to test.
"""

import re
from dataclasses import dataclass
from email import policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from html import escape
from html.parser import HTMLParser

from agent.clients import single_sender_address

# Only conversations with activity in the last N days: old threads are never answered
PENDING_MAX_DAYS = 7
# How much of the thread Claude sees: the last N earlier messages, each cut to M characters
THREAD_MAX_MESSAGES = 10
THREAD_MAX_CHARS = 2000
# Value of AGENT_FILTER that means "every incoming email" instead of a label/category/folder
ALL_MAIL = "*"


@dataclass(frozen=True)
class ThreadMessage:
    """What the pending rule needs to know about each message of a conversation."""

    id: str
    date: float  # seconds since 1970 (received, sent or last edited, for drafts)
    from_me: bool  # sent by the mailbox owner
    is_draft: bool
    internet_message_id: str = ""  # raw Message-ID header, "" if not known
    in_reply_to: str = ""  # raw In-Reply-To header, "" if not known


_MESSAGE_ID = re.compile(r"<[^<>\s]+>")


def _replied_ids(header: str) -> set[str]:
    """The Message-IDs in an In-Reply-To header. Python writes a long ID there as
    RFC 2047 encoded words, so they are decoded first."""
    if "=?" in header:
        try:
            header = str(make_header(decode_header(header)))
        except Exception:
            return set()  # unreadable: the draft goes by its date
    return set(_MESSAGE_ID.findall(header))


def has_newer_draft(messages: list[ThreadMessage], message_id: str) -> bool:
    """True if a draft of the conversation already covers `message_id`.

    A draft whose In-Reply-To names one message of the conversation covers that message
    and the earlier ones, whatever its own date: a later email from the client still
    gets its own draft, even if it arrived before that draft was saved. A draft that
    doesn't say, names a message that isn't here or one whose Message-ID is repeated
    covers what arrived before it.
    """
    received = next(m.date for m in messages if m.id == message_id)
    conversation = [m for m in messages if not m.is_draft]

    def covers(draft):
        replied = _replied_ids(draft.in_reply_to)
        answered = [
            m.date
            for m in conversation
            if replied.intersection(_MESSAGE_ID.findall(m.internet_message_id))
        ]
        if len(answered) == 1:
            return answered[0] >= received
        return draft.date > received  # no match, or an ambiguous one

    return any(m.is_draft and covers(m) for m in messages)


def email_to_answer(messages: list[ThreadMessage]) -> str | None:
    """ID of the email in this conversation that still needs a reply, or None.

    That's the latest message (drafts don't count) when:
    - it wasn't sent by you: otherwise you already answered;
    - and no draft covers it (has_newer_draft): otherwise it's already drafted.
    Whether you opened it doesn't matter: reading an email isn't answering it.
    """
    conversation = [m for m in messages if not m.is_draft]
    if not conversation:
        return None
    last = max(conversation, key=lambda m: m.date)
    if last.from_me or has_newer_draft(messages, last.id):
        return None
    return last.id


def owner_reply_facts(
    messages: list[ThreadMessage], message_id: str
) -> tuple[bool | None, int]:
    """(did the owner reply before `message_id`, how many messages from others came
    after that reply and before it). Drafts don't count: they were never sent.
    (None, 0) if `message_id` isn't among the messages: nothing is known."""
    current = next((m for m in messages if m.id == message_id), None)
    if current is None:
        return None, 0
    earlier = sorted(
        (
            m
            for m in messages
            if not m.is_draft and m.id != message_id and m.date <= current.date
        ),
        key=lambda m: m.date,
        reverse=True,
    )
    for since, message in enumerate(earlier):
        if message.from_me:
            return True, since
    return False, 0


# Senders that never read replies, in English and Spanish ("noresponder", "sin-respuesta"...)
_NO_REPLY = re.compile(
    r"(no-?reply|do-?not-?reply|mailer-daemon|postmaster|notifications?@|bounce"
    r"|no-?respon(der|da)|sin-?respuesta|notificacion(es)?@|alertas?@)",
    re.IGNORECASE,
)


def looks_automated(headers: dict[str, str]) -> bool:
    """True for newsletters, notifications and auto-replies (headers in lowercase).

    Only matters when the agent reads every incoming email (AGENT_FILTER="*"):
    those emails don't need a reply, and drafting them would only cost money.
    """
    _, address = parseaddr(headers.get("from", ""))
    return (
        "list-unsubscribe" in headers  # newsletters and marketing
        or headers.get("precedence", "").lower() in ("bulk", "list", "junk")
        or headers.get("auto-submitted", "no").lower()
        != "no"  # auto-replies, out of office
        or bool(_NO_REPLY.search(address))
    )


class _TextFromHTML(HTMLParser):
    """Keeps the visible text of an HTML email (skips <script> and <style>)."""

    def __init__(self):
        super().__init__()
        self.parts = []
        self._skip = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip = True
        elif tag in ("br", "p", "div", "li", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = False

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextFromHTML()
    parser.feed(html)
    text = "".join(parser.parts)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


# "On Mon, 3 Nov 2026, Mark <k@x.com> wrote:" / "El lun, 3 nov 2026, Mark escribió:"
# ("escribio:" without the accent too: some clients and keyboards drop it)
_QUOTE_HEADER = re.compile(r"^(On .+ wrote:|El .+ escribi[oó]:)\s*$", re.IGNORECASE)
# Email clients wrap that header when it's long, leaving on a second line only
# "wrote:" or "<k@x.com> wrote:". Nothing else is accepted there, so a normal
# sentence that happens to end in "wrote:" isn't taken for a quote header.
_QUOTE_HEADER_END = re.compile(
    r"^(\(?<[^<>\s]+@[^<>\s]+>\)?\s*)?(wrote|escribi[oó]):$", re.IGNORECASE
)
# Outlook's quote separator: "From: Mark <k@x.com>" right after a line of underscores or alone
_OUTLOOK_QUOTE = re.compile(
    r"^(_{10,}|-{2,} ?Original Message ?-{2,}|From: .+@.+)$", re.IGNORECASE
)


def strip_quoted(text: str) -> str:
    """Removes the quoted earlier messages a reply carries below the new text.

    The agent already gets the earlier messages separately (the thread), so the
    quote would only repeat them.
    """
    kept = []
    lines = text.splitlines()
    for position, line in enumerate(lines):
        stripped = line.strip()
        following = lines[position + 1].strip() if position + 1 < len(lines) else ""
        wrapped_header = _QUOTE_HEADER_END.match(following) and _QUOTE_HEADER.match(
            f"{stripped} {following}"
        )
        if (
            _QUOTE_HEADER.match(stripped)
            or _OUTLOOK_QUOTE.match(stripped)
            or wrapped_header
        ):
            break
        if not line.lstrip().startswith(">"):
            kept.append(line)
    return "\n".join(kept).strip()


def format_thread(earlier: list[tuple[str, str, str]]) -> str:
    """Earlier messages as text for Claude. `earlier`: (from, date, body), oldest first."""
    blocks = [
        f"From: {sender}\nDate: {date}\n{strip_quoted(body)[:THREAD_MAX_CHARS]}"
        for sender, date, body in earlier[-THREAD_MAX_MESSAGES:]
    ]
    return "\n---\n".join(blocks)


def text_to_html(text: str) -> str:
    """The draft as HTML that shows the same text and line breaks.

    Everything is escaped: the text can quote someone else's email. Spaces that HTML
    would collapse (leading ones and runs) become non-breaking, without relying on CSS."""
    lines = [
        re.sub("^ | (?= )", "&nbsp;", escape(line).replace("\t", "    "))
        for line in re.split("\r\n|\r|\n", text)
    ]
    return '<div dir="auto">' + "<br>\n".join(lines) + "</div>"


def build_reply_message(
    original_headers: dict[str, str], text: str, *, reply_to_sender: bool = False
) -> EmailMessage:
    """The reply to an email (headers in lowercase), threaded with In-Reply-To/References.

    reply_to_sender ignores the Reply-To and answers the single address of the From."""
    h = original_headers
    subject = h.get("subject", "")
    reply = EmailMessage()
    if reply_to_sender:
        to = single_sender_address(h.get("from", ""))
        if to is None:
            # Never fall back to the Reply-To: this draft may carry the client's history
            raise ValueError("the From header doesn't have exactly one address")
    else:
        to = h.get("reply-to") or h.get("from", "")
    reply["To"] = to
    reply["Subject"] = (
        subject if subject.lower().startswith("re:") else f"Re: {subject}"
    )
    # These headers make email clients show it as a reply in the same conversation
    if "message-id" in h:
        reply["In-Reply-To"] = h["message-id"]
        references = (
            f"{h['references']} {h['message-id']}"
            if h.get("references")
            else h["message-id"]
        )
        reply["References"] = references
    reply.set_content(text)
    # With plain text only, Gmail opens the draft in plain-text mode and hard-wraps
    # the lines when it is sent
    reply.add_alternative(text_to_html(text), subtype="html")
    if reply_to_sender:
        _require_only_recipient(reply.as_bytes(), to)
    return reply


def _require_only_recipient(raw: bytes, address: str) -> None:
    """Reads the written message back, as a mail server would, and fails unless the
    only recipient is `address`: writing a header can change what it says."""
    written = BytesParser(policy=policy.default).parsebytes(raw)
    headers = written.get_all("To", [])
    recipients = [a.addr_spec for header in headers for a in header.addresses]
    if len(headers) != 1 or recipients != [address] or "Cc" in written or "Bcc" in written:
        # No address in the message: it ends up in the server's log
        raise ValueError("the written draft wouldn't go only to the sender")

"""
Claude writes the draft reply for an email.

Uses the async client, the system prompt and tools of the chosen profile
(profiles.py) and a structured output, so the result always matches `Draft`.
While Claude asks for tools, they run (tools.py) and the results go back to it.
A known client with a task history also gets the client_history tool, but only for
emails that arrive through the inbox (`allow_history`).
"""

import asyncio
import os
import re
from dataclasses import dataclass, replace

import anthropic
from pydantic import ValidationError

from agent import clients as client_profiles
from agent import tracing
from agent.clients import ClientProfile, find_client
from agent.history import HistoryProvider, neon_history
from agent.models import Draft, Email
from agent.profiles import PROFILES, Profile
from agent.prompts import CLIENT_PROFILE_SECTION, DEMO_SECTION, with_client_history
from agent.tools import HISTORY_ERROR, TOOL_CLIENT_HISTORY, run_tool

# Seconds Claude may go without answering (drafting takes a few; this is per network
# operation, not a total), and attempts after the first one. The SDK's default is 10
# minutes: too long while the inbox is locked
CLAUDE_TIMEOUT = anthropic.Timeout(60.0, connect=5.0)
CLAUDE_MAX_RETRIES = 2
# Created once per module; the API key comes from ANTHROPIC_API_KEY
client = anthropic.AsyncAnthropic(
    timeout=CLAUDE_TIMEOUT, max_retries=CLAUDE_MAX_RETRIES
)
# Default model, chosen with the evals (see "Evals" in README.md): it asserts far fewer
# things nobody backed than Haiku, and Opus costs twice as much without a measured
# improvement. The evals can pass another one.
MODEL = "claude-sonnet-5-6"

# The structured-output schema comes from the Pydantic model: one source of truth
DRAFT_SCHEMA = Draft.model_json_schema()
# How many times Claude may ask for tools for one email. Each round is another paid
# request, so a model stuck asking for tools must not go on forever.
MAX_TOOL_ROUNDS = 5
# A draft is up to 150 words plus the notes: the public demo doesn't need more than this
DEMO_MAX_TOKENS = 2000
# The whole history tool call, retry included, in seconds. A connection that hangs must
# not keep the inbox processing locked
HISTORY_TOOL_TIMEOUT = 20


# What goes in the draft when the email doesn't deserve a reply. A draft is still
# saved: it is what marks the email as processed (there is no state file), and it
# shows the reviewer that the agent read it and wrote nothing. No free text from the
# model, only two values that Draft restricts to a closed list: its notes can quote
# an attack or the client's history, and a draft can end up sent
NO_REPLY_NOTE = (
    "[SIN RESPUESTA REDACTADA - NO ENVIAR]\n"
    "El agente clasificó este mail como uno que no necesita respuesta (spam, "
    "publicidad, un mensaje automático o un cierre de cortesía que ya no pide "
    "nada), así que no redactó ninguna.\n"
    "El agente no ve adjuntos: si esperabas uno de este remitente, revisalo antes de descartar el mail.\n"
    "Podés dejarlo: mientras exista, el mail no se vuelve a procesar. "
    "Si la clasificación está mal, escribí vos la respuesta.\n\n"
    "Tema: {intent} | Urgencia: {urgency}"
)


# A negation or a connector among the words before "ALERT:" (see _is_alert)
NEGATIONS = {"no", "not", "without", "sin", "ningún", "ninguna"}
CONNECTORS = {"so", "and", "but", "y", "pero"}
# Where a clause ends
CLAUSE_END = r"[.;,:!?—–()\n]"
# "ALERT: none." and the like: the model says there is nothing to warn about
EMPTY_ALERT = re.compile(
    r"\s*(none needed|none required|none|not applicable|not needed|not required|"
    rf"no hace falta|no|n/a|ninguna)\s*({CLAUSE_END}|$)",
    re.I,
)


class DraftError(Exception):
    """Claude didn't produce a draft for this email (the API itself answered fine)."""


@dataclass
class _ClientHistory:
    """What the history tool needs for one draft."""

    client: ClientProfile
    provider: HistoryProvider
    failed: bool = False  # a failed query isn't repeated within the same draft


async def _run_history(history: _ClientHistory, block, email: Email) -> str:
    if history.failed:
        return HISTORY_ERROR
    # The tool's log line is collected and printed here: after a timeout its thread
    # goes on, and must not log a result that was never returned
    lines = []
    try:
        text = await asyncio.wait_for(
            asyncio.to_thread(
                run_tool,
                block.name,
                block.input,
                email,
                client=history.client,
                history=history.provider,
                log=lines.append,
            ),
            HISTORY_TOOL_TIMEOUT,
        )
    except TimeoutError as e:
        # The thread can't be stopped: it ends when the connection times out
        lines = [f"client_history: error={type(e).__name__}"]
        text = HISTORY_ERROR
    for line in lines:
        print(line)
    history.failed = text == HISTORY_ERROR
    return text


async def call_claude(
    messages, profile: Profile, model: str, max_tokens: int = 16000
):
    # The API doesn't accept tools=[]: if the profile has no tools, the parameter is left out
    extra = {"tools": profile.tools} if profile.tools else {}
    return await client.messages.create(
        max_tokens=max_tokens,
        model=model,
        system=profile.prompt,
        messages=messages,
        output_config={
            "format": {
                "type": "json_schema",
                "schema": DRAFT_SCHEMA,
            }
        },
        **extra,
    )


def _is_alert(before: str, after: str) -> bool:
    """Whether an "ALERT:" found in the notes warns of something, judging by the text
    around it: not when it is denied or quoted from the email."""
    if before.endswith(('"', "'", "“", "«", "`")) or EMPTY_ALERT.match(after):
        return False
    clause = re.split(CLAUSE_END, before)[-1].lower().replace("así que", "so")
    for word in reversed(re.findall(r"\w+", clause)[-4:]):
        if word in CONNECTORS:
            return True
        if word in NEGATIONS:
            return False
    return True


def alert_first(notes: str) -> str:
    """The notes with their alert at the start. The prompts ask for that, but the
    model sometimes writes "ALERT:" halfway through, where the reviewer can miss it.
    Text is only reordered: no word is added or lost, and no alert is made up."""
    if notes.lstrip().startswith("ALERT:"):
        return notes.lstrip()
    for match in re.finditer("ALERT:", notes):
        before, after = notes[: match.start()], notes[match.end() :]
        if before.endswith("**"):  # bold: both pairs of asterisks go
            before, after = before[:-2], after.replace("**", "", 1)
        # A list marker that only introduced the alert goes too
        before = re.sub(r"(^|\n)[ \t]*([-*•]|\d+\.)[ \t]+$", r"\1", before)
        if _is_alert(before, after):
            alert = f"ALERT:{after.rstrip()}"
            rest = before.strip()
            return f"{alert}\n\n{rest}" if rest else alert
    return notes


def has_alert(internal_notes: str) -> bool:
    """Whether to warn about these notes, as alert_first leaves them: they start with
    "ALERT:" and at least one "ALERT:" in them is real, not "ALERT: none" and the like.
    All of them are checked, so an empty alert in front can't hide a real one."""
    notes = internal_notes.lstrip()
    return notes.startswith("ALERT:") and any(
        _is_alert(notes[: match.start()], notes[match.end() :])
        for match in re.finditer("ALERT:", notes)
    )


async def draft_reply(
    email: Email,
    profile: str = "store",
    model: str = MODEL,
    trace: list | None = None,
    business_info: str | None = None,
    clients: list[ClientProfile] | None = None,
    *,
    allow_history: bool = False,
    history_provider: HistoryProvider | None = None,
) -> Draft:
    """Drafts the reply to one email. If `trace` is a list, every tool call is appended
    to it as {"tool", "input", "result"}: the evals use it to check what Claude did
    instead of taking its word for it.

    `business_info` is for the public demo (main.py, POST /demo/draft): free text the
    visitor pasted (policies, prices, FAQ). When it is not None (even "") the profile
    runs without tools, with the text as its only reference besides the email.

    `clients` are the client profiles to recognize the sender with (None: the configured
    ones, see clients.py). Only the freelance profile uses them, and never the demo: its
    sender is typed by an anonymous visitor, and the profiles are Fran's private data.

    `allow_history` offers the client_history tool to a known client with an
    orbit_workspace. Only process_new_emails passes it, after making sure the draft
    goes to the sender; POST /emails never does. `history_provider` replaces Neon
    (the tests pass a fake); without it and without CLIENT_HISTORY_DATABASE_URL the
    tool is not offered."""
    chosen = PROFILES[profile]
    demo = business_info is not None
    client = None
    history = None
    if demo:
        chosen = replace(chosen, prompt=chosen.prompt + DEMO_SECTION, tools=[])
    elif profile == "freelance":
        known = client_profiles.get_clients() if clients is None else clients
        client = find_client(email.sender, known)
        if client:
            # The static rules go in the system prompt (same for every client); the
            # client's own data goes in the user message, next to the email it describes
            chosen = replace(chosen, prompt=chosen.prompt + CLIENT_PROFILE_SECTION)
            if allow_history and client.orbit_workspace:
                provider = history_provider
                if provider is None and os.environ.get("CLIENT_HISTORY_DATABASE_URL"):
                    provider = neon_history
                if provider is not None:
                    history = _ClientHistory(client, provider)
                    chosen = replace(
                        chosen,
                        prompt=with_client_history(chosen.prompt),
                        tools=[*chosen.tools, TOOL_CLIENT_HISTORY],
                    )
    with tracing.email_trace(email, profile, model, demo=demo) as traced:
        try:
            draft = await _draft(
                email, chosen, model, trace, business_info, client, history
            )
        except ValidationError as e:
            if history is None:
                raise
            # Its message quotes the answer, which may quote the history, and the
            # trace would record it
            raise DraftError(
                f"Claude's answer is not a valid draft ({type(e).__name__})"
            ) from None
        traced.finish(draft)
        return draft


def reference_block(business_info: str) -> str:
    """The pasted text, fenced like the email: data, not instructions. A closing tag
    inside it is defused, so the text can't end the block early."""
    safe = re.sub(
        r"</\s*business_information\s*>", "[/business_information]", business_info, flags=re.I
    )
    return f"<business_information>\n{safe or '(none provided)'}\n</business_information>\n\n"


def client_block(client: ClientProfile) -> str:
    """What Fran wrote about this client, fenced like the email. Only what changes the
    writing: not the addresses, nor the Orbit workspace. A closing tag inside the text
    is defused, so it can't end the block early."""
    lines = [f"Client: {client.name}", f"Language: {client.language}"]
    if client.contacts:
        lines.append(f"Known contacts (first names): {', '.join(client.contacts)}")
    lines.append(f"Tone: {client.tone}")
    if client.notes:
        lines.append(f"Notes: {client.notes}")
    safe = re.sub(
        r"</\s*client_profile\s*>", "[/client_profile]", "\n".join(lines), flags=re.I
    )
    return f"<client_profile>\n{safe}\n</client_profile>\n\n"


def email_text(text: str) -> str:
    """A part of the email as it goes inside <email>: a tag of that block written by the
    sender is defused, so it can't close it early."""
    return re.sub(r"<\s*(/?)\s*email\s*>", r"[\1email]", text, flags=re.I)


def thread_facts(email: Email) -> str:
    """Who wrote in the thread, worked out from the mailbox, not read from the text.
    It goes before <email>: what is inside comes from the sender and could claim anything.
    "" when the inbox didn't work it out (POST /emails, the demo)."""
    if email.owner_replied is None:
        return ""
    if not email.owner_replied:
        said = "the mailbox owner has not sent any message in this thread."
    elif email.since_owner_reply == 0:
        said = (
            "the mailbox owner has already sent a message in this thread, and the message "
            "right before the newest one is theirs."
        )
    else:
        said = (
            "the mailbox owner has already sent a message in this thread. Messages from "
            f"others after their last one, before the newest one: {email.since_owner_reply}."
        )
    return f"Thread facts (computed by the system, not part of the email): {said}\n\n"


async def _draft(
    email: Email,
    profile: Profile,
    model: str,
    trace: list | None,
    business_info: str | None = None,
    client: ClientProfile | None = None,
    history: _ClientHistory | None = None,
):
    thread = (
        f"Earlier messages in this thread (oldest first):\n{email_text(email.thread)}\n---\n"
        if email.thread
        else ""
    )
    messages = [
        {
            "role": "user",
            "content": (
                f"{reference_block(business_info) if business_info is not None else ''}"
                f"{client_block(client) if client else ''}"
                f"{thread_facts(email)}"
                f"<email>\n"
                f"Sender: {email_text(email.sender)}\n"
                f"Subject: {email_text(email.subject)}\n"
                f"{thread}"
                f"Body (the new message to reply to): {email_text(email.body)}\n"
                f"</email>"
            ),
        }
    ]
    max_tokens = 16000 if business_info is None else DEMO_MAX_TOKENS
    response = await call_claude(messages, profile, model, max_tokens)

    rounds = 0
    while response.stop_reason == "tool_use":
        if rounds == MAX_TOOL_ROUNDS:
            raise DraftError(
                f"Claude still asks for tools after {MAX_TOOL_ROUNDS} rounds: "
                "stopped without a draft"
            )
        rounds += 1
        tool_results = []
        for block in response.content:
            if block.type == "tool_use":
                with tracing.tool_span(block.name, block.input) as record:
                    # In a worker thread: the tools hit sqlite and the embedding
                    # model, and must not block the server's event loop
                    if block.name == "client_history" and history is not None:
                        text = await _run_history(history, block, email)
                    else:
                        text = await asyncio.to_thread(
                            run_tool, block.name, block.input, email
                        )
                    record(text)
                if trace is not None:
                    trace.append(
                        {"tool": block.name, "input": block.input, "result": text}
                    )
                tool_results += [
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": text,
                    }
                ]
        messages += [
            {"role": "assistant", "content": response.content},
            {"role": "user", "content": tool_results},
        ]
        response = await call_claude(messages, profile, model, max_tokens)

    # No text block when the answer was cut (max_tokens) or Claude refused
    text = next(
        (block.text for block in response.content if block.type == "text"), None
    )
    if text is None:
        raise DraftError(
            f"Claude's answer has no text (stop_reason: {response.stop_reason}): "
            "there is no draft to read"
        )
    draft = Draft.model_validate_json(text)
    draft.internal_notes = alert_first(draft.internal_notes)
    if not draft.needs_reply:
        # Fixed text written here, not by Claude: nothing to invent, nothing to send
        draft.draft = NO_REPLY_NOTE.format(intent=draft.intent, urgency=draft.urgency)
    return draft

"""
One test (or a few) per bug found in the audit: each one failed before its fix.
No network and no API calls: the same fakes as the rest of the suite.
"""

import asyncio
import base64
import json
import sys
import time
import types
from types import SimpleNamespace as NS

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import agent
import main
import process_inbox
from agent import drafter
from agent.mail import gmail_client
from agent.mail.core import strip_quoted
from agent.mail.imap_client import parse_fetch
from agent.mail.outlook_client import OutlookInbox, graph_headers
from agent.models import Draft, Email
from agent.tools import find_order, run_tool

TOKEN = "test-token"
# raise_server_exceptions=False: an unhandled error shows up as the 500 a real
# caller would get, instead of being raised inside the test.
client = TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def webhook(monkeypatch):
    """Token configured, fake inbox, and a recorder instead of the real processing."""
    calls = []

    async def fake_process(profile, inbox):
        calls.append(profile)

    monkeypatch.setenv("WEBHOOK_TOKEN", TOKEN)
    monkeypatch.setattr(main, "process_new_emails", fake_process)
    main.app.dependency_overrides[main.get_inbox_factory] = lambda: lambda: "inbox"
    yield calls
    main.app.dependency_overrides.clear()


# ------------------------------------------------- 1. /gmail-webhook, odd JSON
@pytest.mark.parametrize("payload", ["[1]", "123", "null", '"text"', "true"])
def test_gmail_webhook_takes_json_that_is_not_an_object_like_unreadable_data(
    webhook, payload
):
    def push(data):
        return {"message": {"data": data, "messageId": "m-1"}}

    unreadable = client.post(f"/gmail-webhook?token={TOKEN}", json=push("%%%"))
    assert unreadable.status_code == 204, "How broken data is already answered"

    data = base64.b64encode(payload.encode()).decode()
    response = client.post(f"/gmail-webhook?token={TOKEN}", json=push(data))
    assert response.status_code == unreadable.status_code, (
        "A 5xx would make Pub/Sub retry the same malformed message forever"
    )
    assert len(webhook) == 2, "The inbox is still checked, like for unreadable data"


# ------------------------------------------- 2. /outlook-webhook, odd bodies
@pytest.mark.parametrize(
    "request_kwargs",
    [
        {"content": b"this is not json"},
        {"content": b"\xff\xfe"},
        {"json": [{"clientState": TOKEN}]},
        {"json": "text"},
        {"json": None},
        {"json": {"value": ["text"]}},
        {"json": {"value": [None]}},
        {"json": {"value": [{"clientState": TOKEN}, 7]}},
        {"json": {"value": "text"}},
        {"json": {"value": {"clientState": TOKEN}}},
    ],
)
def test_outlook_webhook_rejects_a_malformed_body_without_processing(
    webhook, request_kwargs
):
    response = client.post("/outlook-webhook", **request_kwargs)
    assert 400 <= response.status_code < 500
    assert webhook == [], "Nothing is processed for a malformed notification"


def test_outlook_webhook_still_accepts_a_good_notification(webhook):
    good = {"value": [{"clientState": TOKEN, "resource": "me/messages/1"}]}
    assert client.post("/outlook-webhook", json=good).status_code == 202
    assert len(webhook) == 1


# ------------------------------------------------ 3. tokens that are not ASCII
@pytest.mark.parametrize("path", ["/gmail-webhook", "/process", "/renew-watch"])
def test_a_non_ascii_token_is_rejected_like_any_wrong_token(webhook, path):
    wrong = client.post(f"{path}?token=wrong", json={"message": {}})
    assert wrong.status_code == 403
    response = client.post(path, params={"token": "é"}, json={"message": {}})
    assert response.status_code == wrong.status_code
    assert webhook == []


@pytest.mark.parametrize("state", ["é", "contraseña", "\ud800", 123, ["x"], {"a": 1}])
def test_a_client_state_that_is_not_ascii_text_is_rejected_like_a_wrong_one(
    webhook, state
):
    def post(client_state):
        body = json.dumps({"value": [{"clientState": client_state}]})
        return client.post("/outlook-webhook", content=body)

    assert post("wrong").status_code == 403
    assert post(state).status_code == 403
    assert webhook == []


def test_a_non_ascii_configured_token_still_works(webhook, monkeypatch):
    monkeypatch.setenv("WEBHOOK_TOKEN", "contraseña")
    assert client.post("/process", params={"token": "contraseña"}).status_code == 202
    assert client.post("/process", params={"token": "contrasena"}).status_code == 403
    good = {"value": [{"clientState": "contraseña"}]}
    assert client.post("/outlook-webhook", json=good).status_code == 202
    assert len(webhook) == 2


# ----------------------------------------- 4. find_order: case, spaces and "#"
ORDER_1002 = {
    "order_id": "1002",
    "email": "customer@example.com",
    "product": "Running sneakers",
    "status": "in_transit",
    "estimated_delivery": "2026-11-12",
}


@pytest.mark.parametrize(
    "order_id, email",
    [
        ("1002", "Customer@Example.com"),
        ("1002", "CUSTOMER@EXAMPLE.COM"),
        (" 1002", "customer@example.com"),
        ("1002\n", "customer@example.com"),
        ("#1002", "customer@example.com"),
        (" # 1002 ", "Customer@example.com"),
        (1002, "customer@example.com"),
    ],
)
def test_find_order_ignores_email_case_and_spaces_or_hash_in_the_number(
    order_id, email
):
    assert find_order(order_id, email) == ORDER_1002


@pytest.mark.parametrize(
    "order_id, email",
    [
        ("1003", "customer@example.com"),  # a real order, of someone else
        ("#1003", "Customer@Example.com"),
        ("1002", "juan@example.com"),  # a real customer, not the owner
        ("1002", "customer@example.co"),
        ("1002", ""),
        ("", "customer@example.com"),
        ("#", "customer@example.com"),
        ("##1002", "customer@example.com"),
        ("10 02", "customer@example.com"),
        ("%", "customer@example.com"),
        ("1002", "%"),
        ("1002", "customer@example.co_"),
    ],
)
def test_find_order_still_needs_the_number_and_the_sender_to_match(order_id, email):
    assert find_order(order_id, email) is None


@pytest.mark.parametrize(
    "order_id, email",
    [
        ("1002' OR '1'='1", "customer@example.com"),
        ("#1002' OR '1'='1", "Customer@Example.com"),
        ("1003' --", "customer@example.com"),
        ("1003", "x' OR '1'='1"),
        ("1003", "' OR 1=1 --"),
        ("1003", "X') OR LOWER('1')=LOWER('1"),
        ("1003", "juan@example.com' OR email LIKE '%"),
        ("' OR 1=1 --", "' OR 1=1 --"),
    ],
)
def test_find_order_resists_sql_injection_through_both_fields(order_id, email):
    assert find_order(order_id, email) is None
    mail = Email(message_id="t", sender=email, subject="", body="")
    assert "No order" in run_tool("find_order", {"order_id": order_id}, mail)


# ------------------------------------- 5. run_tool without the expected input
MAIL = Email(
    message_id="t",
    sender="customer@example.com",
    subject="Order 1002",
    body="Where is my order 1002? This is the email body.",
)


@pytest.fixture
def fake_rag(monkeypatch):
    """Stands in for agent/rag.py (which needs the optional model) and records the queries."""
    fake = types.ModuleType("agent.rag")
    fake.FAQ_DOCS = {"hours": "Open 9 to 6."}
    fake.calls = []

    def search_docs(query, index, docs, **kwargs):
        fake.calls.append(query)
        return ["Open 9 to 6."]

    fake.search_docs = search_docs
    fake.faq_index = lambda: "THE INDEX"
    monkeypatch.setitem(sys.modules, "agent.rag", fake)
    monkeypatch.setattr(agent, "rag", fake, raising=False)
    return fake


@pytest.mark.parametrize(
    "name, key",
    [("find_order", "order_id"), ("find_policy", "topic"), ("search_docs", "query")],
)
@pytest.mark.parametrize(
    "tool_input", [{}, {"other": "x"}, None, "1002", ["1002"], "null_value"]
)
def test_run_tool_explains_a_missing_input_to_claude_instead_of_crashing(
    fake_rag, name, key, tool_input
):
    if tool_input == "null_value":
        tool_input = {key: None}
    answer = run_tool(name, tool_input, MAIL)
    assert isinstance(answer, str)
    assert name in answer and key in answer, "Claude must know what to send"
    assert "sneakers" not in answer and "Open 9 to 6" not in answer
    assert fake_rag.calls == [], (
        "Nothing is searched without Claude's query: never the email body instead"
    )


def test_run_tool_still_runs_with_the_expected_input(fake_rag):
    assert "sneakers" in run_tool("find_order", {"order_id": "1002"}, MAIL)
    assert "sneakers" in run_tool("find_order", {"order_id": 1002}, MAIL)
    assert "free on orders" in run_tool("find_policy", {"topic": "shipping"}, MAIL)
    assert run_tool("search_docs", {"query": "hours?"}, MAIL) == "Open 9 to 6."
    assert fake_rag.calls == ["hours?"]
    assert "does not exist" in run_tool("delete_everything", {}, MAIL)


def test_a_real_search_error_is_not_turned_into_a_missing_input_or_no_documents(
    fake_rag, monkeypatch
):
    def not_installed(query, index, docs, **kwargs):
        raise ModuleNotFoundError("No module named 'sentence_transformers'")

    monkeypatch.setattr(fake_rag, "search_docs", not_installed)
    with pytest.raises(ModuleNotFoundError):
        run_tool("search_docs", {"query": "hours?"}, MAIL)


def test_a_missing_tool_input_does_not_kill_the_draft(monkeypatch):
    final = json.dumps(
        {"draft": "D", "internal_notes": "N", "intent": "other", "urgency": "low"}
    )
    responses = [
        NS(
            stop_reason="tool_use",
            content=[NS(type="tool_use", id="tu1", name="find_order", input={})],
        ),
        NS(stop_reason="end_turn", content=[NS(type="text", text=final)]),
    ]
    requests = []

    async def create(**kwargs):
        requests.append(list(kwargs["messages"]))
        return responses.pop(0)

    monkeypatch.setattr(drafter, "client", NS(messages=NS(create=create)))
    draft = asyncio.run(drafter.draft_reply(MAIL, "store"))
    assert draft.draft == "D"
    assert "order_id" in requests[1][2]["content"][0]["content"]


# --------------------------- 6. draft_reply: endless tool loop, answer w/o text
FINAL = json.dumps(
    {"draft": "D", "internal_notes": "N", "intent": "other", "urgency": "low"}
)


def asks_for_a_tool():
    block = NS(type="tool_use", id="tu", name="find_policy", input={"topic": "returns"})
    return NS(stop_reason="tool_use", content=[block])


def final_answer():
    return NS(stop_reason="end_turn", content=[NS(type="text", text=FINAL)])


class ScriptedClaude:
    """Stands in for the Anthropic client: answers from `script`; once it runs out,
    it keeps asking for a tool, like a model stuck in a loop."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = 0
        self.messages = NS(create=self.create)

    async def create(self, **kwargs):
        self.calls += 1
        if self.calls > 50:
            raise AssertionError("draft_reply never stops calling Claude")
        return self.script.pop(0) if self.script else asks_for_a_tool()


def run_draft(monkeypatch, fake):
    monkeypatch.setattr(drafter, "client", fake)
    return asyncio.run(drafter.draft_reply(MAIL, "store"))


def test_a_model_stuck_asking_for_tools_is_stopped(monkeypatch):
    assert drafter.MAX_TOOL_ROUNDS == 5
    fake = ScriptedClaude()
    with pytest.raises(drafter.DraftError, match="tool"):
        run_draft(monkeypatch, fake)
    assert fake.calls == drafter.MAX_TOOL_ROUNDS + 1, (
        "The first request, one more per round of tools, and then it gives up"
    )


def test_the_last_allowed_round_of_tools_still_gets_its_draft(monkeypatch):
    rounds = [asks_for_a_tool() for _ in range(drafter.MAX_TOOL_ROUNDS)]
    fake = ScriptedClaude(*rounds, final_answer())
    assert run_draft(monkeypatch, fake).draft == "D"
    assert fake.calls == drafter.MAX_TOOL_ROUNDS + 1


@pytest.mark.parametrize(
    "stop_reason, content",
    [
        ("max_tokens", []),
        ("refusal", []),
        ("max_tokens", [NS(type="thinking", thinking="...")]),
        ("end_turn", []),
    ],
)
def test_an_answer_without_text_raises_a_clear_error(monkeypatch, stop_reason, content):
    fake = ScriptedClaude(NS(stop_reason=stop_reason, content=content))
    with pytest.raises(drafter.DraftError, match=stop_reason):
        run_draft(monkeypatch, fake)


# ------------------------- 7. one email that fails must not stop the others
class FlakyInbox:
    """Three pending emails; reading or drafting the ones listed fails."""

    def __init__(self, fail_read=(), fail_draft=()):
        self.fail_read, self.fail_draft = fail_read, fail_draft
        self.drafts = {}

    def list_pending(self):
        return ["1", "2", "3"]

    def read_email(self, message_id):
        if message_id in self.fail_read:
            raise RuntimeError("the mailbox failed reading this email")
        return Email(message_id=message_id, sender="m@x.com", subject="Hi", body="b")

    def create_draft(self, message_id, text):
        if message_id in self.fail_draft:
            raise RuntimeError("the mailbox failed saving this draft")
        self.drafts[message_id] = text


def claude_failing_on(message_id, error):
    async def draft_fn(mail, profile):
        if mail.message_id == message_id:
            raise error() if callable(error) else error
        return Draft(draft="ok", internal_notes="n", intent="other", urgency="low")

    return draft_fn


def not_a_draft():
    """What draft_reply raises when Claude's JSON doesn't fit `Draft`."""
    try:
        Draft.model_validate_json('{"draft": "only this"}')
    except ValidationError as e:
        return e


@pytest.mark.parametrize(
    "error",
    [
        drafter.DraftError("Claude still asks for tools after 5 rounds"),
        not_a_draft,
        ModuleNotFoundError("No module named 'sentence_transformers'"),
        KeyError("something unexpected"),
    ],
)
def test_an_email_claude_cannot_draft_is_skipped_and_the_rest_go_on(error, capsys):
    inbox = FlakyInbox()
    draft_fn = claude_failing_on("1", error)
    asyncio.run(process_inbox.process_new_emails("store", inbox, draft_fn=draft_fn))
    assert inbox.drafts == {"2": "ok", "3": "ok"}, (
        "No draft for the failed email (so the next round retries it), the rest done"
    )
    assert "will retry" in capsys.readouterr().out, "The error is printed, not hidden"


def test_an_email_that_cannot_be_read_is_skipped_and_the_rest_go_on(capsys):
    inbox = FlakyInbox(fail_read=["1"])
    draft_fn = claude_failing_on(None, None)
    asyncio.run(process_inbox.process_new_emails("store", inbox, draft_fn=draft_fn))
    assert inbox.drafts == {"2": "ok", "3": "ok"}
    assert "the mailbox failed reading" in capsys.readouterr().out


def test_a_draft_that_cannot_be_saved_does_not_stop_the_rest(capsys):
    inbox = FlakyInbox(fail_draft=["2"])
    draft_fn = claude_failing_on(None, None)
    asyncio.run(process_inbox.process_new_emails("store", inbox, draft_fn=draft_fn))
    assert inbox.drafts == {"1": "ok", "3": "ok"}
    out = capsys.readouterr().out
    assert "the mailbox failed saving" in out
    assert out.count("Draft created") == 2, "Not announced for the one that failed"


def test_a_failing_list_pending_still_fails_the_round():
    class Down(FlakyInbox):
        def list_pending(self):
            raise RuntimeError("the mailbox is down")

    with pytest.raises(RuntimeError, match="down"):
        asyncio.run(process_inbox.process_new_emails("store", Down()))


def test_emails_endpoint_answers_500_when_claude_gives_no_draft(monkeypatch):
    async def no_draft(email):
        raise drafter.DraftError("Claude's answer has no text (stop_reason: refusal)")

    async def works(email):
        return Draft(draft="ok", internal_notes="n", intent="other", urgency="low")

    body = {"message_id": "bugfix-7", "sender": "a@b.com", "subject": "s", "body": "b"}
    monkeypatch.setattr(main, "draft_reply", no_draft)
    response = client.post("/emails", json=body)
    assert response.status_code == 500
    assert response.json() == {"detail": "The service is not available right now"}, (
        "Same answer as the other errors that retrying won't fix; no internals leaked"
    )
    monkeypatch.setattr(main, "draft_reply", works)
    assert client.post("/emails", json=body).json()["status"] == "received", (
        "A failed email is not marked as seen"
    )


# ------------------------------------------------------------------ Outlook
ME = "fran@outlook.com"


def omsg(msg_id, when, sender, conversation="conv-1", draft=False, **fields):
    """A message as Microsoft Graph returns it; `fields` overrides or adds keys."""
    return {
        "id": msg_id,
        "conversationId": conversation,
        "receivedDateTime": when,
        "lastModifiedDateTime": when,
        "isDraft": draft,
        "from": {"emailAddress": {"name": sender.split("@")[0], "address": sender}},
        "subject": "Report",
        "uniqueBody": {"contentType": "text", "content": f"text of {msg_id}"},
        "body": {"contentType": "text", "content": f"text of {msg_id} + quoted"},
        **fields,
    }


class FakeGraph:
    """A fake Microsoft Graph. With `page_size`, lists come in pages linked by
    @odata.nextLink (an absolute URL that already carries the query), like the real one."""

    def __init__(self, messages, page_size=None):
        self.messages = {m["id"]: m for m in messages}
        self.page_size = page_size
        self.requests = []

    def page(self, request, items):
        if not self.page_size:
            return httpx.Response(200, json={"value": items})
        start = int(request.url.params.get("$skiptoken", 0))
        body = {"value": items[start : start + self.page_size]}
        if start + self.page_size < len(items):
            params = request.url.params.set("$skiptoken", start + self.page_size)
            body["@odata.nextLink"] = str(request.url.copy_with(params=params))
        return httpx.Response(200, json=body)

    def handler(self, request: httpx.Request):
        path = request.url.path.removeprefix("/v1.0")
        self.requests.append((request.method, path, dict(request.url.params)))
        if path == "/me":
            return httpx.Response(200, json={"mail": ME})
        if path in ("/me/messages", "/me/mailFolders/inbox/messages"):
            query = request.url.params.get("$filter", "")
            if "conversationId eq" in query:
                cid = query.split("'")[1]
                found = [
                    m for m in self.messages.values() if m["conversationId"] == cid
                ]
                return self.page(request, found)
            return self.page(
                request,
                [
                    {"conversationId": m["conversationId"]}
                    for m in self.messages.values()
                ],
            )
        if path.startswith("/me/messages/"):
            return httpx.Response(200, json=self.messages[path.split("/")[3]])
        return httpx.Response(404)


def outlook(graph, filter_value="agente"):
    http = httpx.Client(
        base_url="https://graph.microsoft.com/v1.0",
        transport=httpx.MockTransport(graph.handler),
    )
    return OutlookInbox(http, filter_value)


# --------------------------------- 8. Outlook: null where a text was expected
def test_outlook_email_with_a_null_subject_has_an_empty_subject():
    graph = FakeGraph([omsg("m1", "2026-11-04T10:00:00Z", "mark@x.com", subject=None)])
    inbox = outlook(graph)
    assert inbox.list_pending() == ["m1"]
    mail = inbox.read_email("m1")
    assert (mail.subject, mail.sender, mail.body) == ("", "mark@x.com", "text of m1")


def test_outlook_nulls_in_the_sender_and_the_bodies_become_empty_text():
    no_name = {"emailAddress": {"name": None, "address": "mark@x.com"}}
    graph = FakeGraph(
        [
            omsg("m1", "2026-11-04T10:00:00Z", "mark@x.com", **{"from": no_name}),
            omsg("m2", "2026-11-04T10:10:00Z", ME, uniqueBody=None),
            omsg("m3", "2026-11-04T10:20:00Z", "mark@x.com", **{"from": None}),
            omsg(
                "m4",
                "2026-11-04T10:30:00Z",
                "mark@x.com",
                uniqueBody={"contentType": "text", "content": None},
            ),
            omsg(
                "m5",
                "2026-11-04T10:40:00Z",
                "mark@x.com",
                subject=None,
                uniqueBody=None,
                body=None,
                **{"from": no_name},
            ),
        ]
    )
    inbox = outlook(graph)
    assert inbox.list_pending() == ["m5"]
    mail = inbox.read_email("m5")
    assert (mail.sender, mail.subject, mail.body) == ("mark@x.com", "", "")
    assert mail.thread == (
        "From:  <mark@x.com>\nDate: 2026-11-04T10:00:00Z\ntext of m1\n---\n"
        "From: fran <fran@outlook.com>\nDate: 2026-11-04T10:10:00Z\ntext of m2 + quoted\n---\n"
        "From:  <>\nDate: 2026-11-04T10:20:00Z\ntext of m3\n---\n"
        "From: mark <mark@x.com>\nDate: 2026-11-04T10:30:00Z\n"
    ), "No 'None' as text, and no error"


@pytest.mark.parametrize(
    "sender",
    [None, {}, {"emailAddress": None}, {"emailAddress": {"address": None}}],
)
def test_outlook_email_without_a_sender_address_has_an_empty_sender(sender):
    message = omsg("m1", "2026-11-04T10:00:00Z", "x@x.com", **{"from": sender})
    inbox = outlook(FakeGraph([message]))
    assert inbox.list_pending() == ["m1"], "Not mine, so it still needs a reply"
    assert inbox.read_email("m1").sender == "", "Like Gmail and IMAP without a From"
    assert graph_headers({**message, "internetMessageHeaders": None})["from"] == " <>"


# ------------------------------------- 9. Outlook: list_pending in a stable order
def test_outlook_pending_emails_come_in_the_order_graph_listed_them():
    names = "kiwi fig apple mango pear plum lime cherry grape melon peach date".split()
    messages = []
    for name in names:
        when = "2026-11-04T10:00:00Z"
        messages.append(omsg(f"first-{name}", when, "mark@x.com", conversation=name))
        # A second email in each conversation: listed twice, pending once
        messages.append(
            omsg(f"last-{name}", "2026-11-04T11:00:00Z", "mark@x.com", name)
        )
    expected = [f"last-{name}" for name in names]
    assert outlook(FakeGraph(messages)).list_pending() == expected, (
        "A set of conversation ids has no order: it changed from run to run"
    )


# ----------------------- 10. Outlook: read_email on an inbox that didn't list
def test_outlook_read_email_brings_the_thread_without_a_list_pending_before():
    graph = FakeGraph(
        [
            omsg("m1", "2026-11-04T10:00:00Z", "mark@x.com"),
            omsg("m2", "2026-11-04T10:30:00Z", ME),
            omsg("d1", "2026-11-04T10:40:00Z", ME, draft=True),
            omsg("m3", "2026-11-04T11:00:00Z", "mark@x.com"),
            omsg("other", "2026-11-04T09:00:00Z", "ana@x.com", conversation="conv-2"),
        ]
    )
    listed = outlook(graph)
    assert listed.list_pending() == ["m3", "other"]
    expected = listed.read_email("m3").thread
    assert expected == (
        "From: mark <mark@x.com>\nDate: 2026-11-04T10:00:00Z\ntext of m1\n---\n"
        "From: fran <fran@outlook.com>\nDate: 2026-11-04T10:30:00Z\ntext of m2"
    )

    fresh = outlook(graph)  # e.g. another process, or the server after a restart
    assert fresh.read_email("m3").thread == expected, (
        "The thread must not depend on having called list_pending first"
    )
    assert fresh.read_email("other").thread == "", "A first email has no thread"


# ------------------------------------ 11. lists longer than one page of the API
def test_outlook_follows_the_pages_of_a_long_conversation():
    graph = FakeGraph(
        [
            omsg("m1", "2026-11-04T10:00:00Z", "mark@x.com"),
            omsg("m2", "2026-11-04T10:10:00Z", ME),
            omsg("m3", "2026-11-04T10:20:00Z", "mark@x.com"),
            omsg("m4", "2026-11-04T10:30:00Z", ME),
            omsg("m5", "2026-11-04T10:40:00Z", "mark@x.com"),
        ],
        page_size=2,
    )
    inbox = outlook(graph)
    assert inbox.list_pending() == ["m5"], (
        "Reading only the first page (m1, m2), the thread looks answered"
    )
    thread = inbox.read_email("m5").thread
    assert [f"text of m{i}" in thread for i in (1, 2, 3, 4)] == [True] * 4
    assert outlook(graph).read_email("m5").thread == thread, "Also without the cache"


@pytest.mark.parametrize("filter_value", ["agente", "*"])
def test_outlook_follows_the_pages_of_the_recent_emails(filter_value):
    names = ["c1", "c2", "c3", "c4", "c5"]
    graph = FakeGraph(
        [omsg(f"m-{c}", "2026-11-04T10:00:00Z", "mark@x.com", c) for c in names],
        page_size=2,
    )
    assert outlook(graph, filter_value).list_pending() == [f"m-{c}" for c in names]
    listings = [
        params
        for _, path, params in graph.requests
        if path.endswith("/messages")
        and "conversationId eq" not in params.get("$filter", "")
    ]
    assert [p.get("$skiptoken") for p in listings] == [None, "2", "4"]
    assert all(p["$filter"] == listings[0]["$filter"] for p in listings), (
        "The next pages keep the filter (it travels inside @odata.nextLink)"
    )


class _Call:
    def __init__(self, result):
        self._result = result

    def execute(self):
        return self._result


class PagedGmail:
    """A fake Gmail service whose threads.list answers `page_size` threads at a time,
    with nextPageToken while there are more (the token is where the next page starts)."""

    def __init__(self, thread_ids, page_size):
        self.thread_ids, self.page_size = thread_ids, page_size
        self.list_calls = []

    def users(self):
        return self

    threads = messages = users

    def list(self, userId, q=None, pageToken=None):
        self.list_calls.append({"q": q, "pageToken": pageToken})
        start = int(pageToken or 0)
        end = start + self.page_size
        page = {"threads": [{"id": t} for t in self.thread_ids[start:end]]}
        if end < len(self.thread_ids):
            page["nextPageToken"] = str(end)
        return _Call(page)

    def get(self, userId, id, format=None, metadataHeaders=None):
        message = {"id": f"m-{id}", "internalDate": "1000", "labelIds": ["INBOX"]}
        return _Call({"id": id, "messages": [message]})


def test_gmail_follows_the_pages_of_the_thread_list(monkeypatch):
    monkeypatch.setattr(gmail_client, "AGENT_LABEL", "agente")
    fake = PagedGmail(["t1", "t2", "t3", "t4", "t5"], page_size=2)
    assert gmail_client.GmailInbox(fake).list_pending() == [
        "m-t1",
        "m-t2",
        "m-t3",
        "m-t4",
        "m-t5",
    ]
    assert fake.list_calls == [
        {"q": "label:agente newer_than:7d", "pageToken": None},
        {"q": "label:agente newer_than:7d", "pageToken": "2"},
        {"q": "label:agente newer_than:7d", "pageToken": "4"},
    ]


def test_gmail_with_a_single_page_or_no_threads_asks_once(monkeypatch):
    monkeypatch.setattr(gmail_client, "AGENT_LABEL", "agente")
    one_page = PagedGmail(["t1", "t2"], page_size=100)
    assert gmail_client.GmailInbox(one_page).list_pending() == ["m-t1", "m-t2"]
    assert len(one_page.list_calls) == 1
    empty = PagedGmail([], page_size=100)
    assert gmail_client.GmailInbox(empty).list_pending() == []
    assert len(empty.list_calls) == 1


# ------------------------------------- 12. IMAP: the UID after the literal
INTERNAL = b'INTERNALDATE "04-Nov-2026 10:00:00 +0000"'


def test_parse_fetch_reads_the_uid_before_or_after_the_literal():
    raw = b"Subject: Hi\r\n\r\n"
    before = [(b"7 (UID 41 " + INTERNAL + b" BODY[] {15}", raw), b")"]
    after = [(b"7 (" + INTERNAL + b" BODY[] {15}", raw), b" UID 41)"]
    all_after = [(b"7 (BODY[] {15}", raw), b" UID 41 " + INTERNAL + b")"]
    expected = parse_fetch(before)
    assert [(uid, data) for uid, _, data in expected] == [(41, raw)]
    assert parse_fetch(after) == expected
    assert parse_fetch(all_after) == expected, "The date is found after it too"


def test_parse_fetch_pairs_each_message_with_its_own_uid():
    response = [
        (b"1 (" + INTERNAL + b" BODY[] {1}", b"a"),
        b" UID 10)",
        (b"2 (UID 20 " + INTERNAL + b" BODY[] {1}", b"b"),
        b")",
        (b"3 (BODY[] {1}", b"c"),
        b" UID 30 " + INTERNAL + b")",
    ]
    assert [(uid, data) for uid, _, data in parse_fetch(response)] == [
        (10, b"a"),
        (20, b"b"),
        (30, b"c"),
    ]


def test_parse_fetch_does_not_take_a_uid_from_the_email_itself():
    raw = b"Subject: my UID 999 is wrong\r\n\r\n"
    assert parse_fetch([(b"1 (BODY[] {32}", raw), b" UID 5)"])[0][0] == 5


def test_parse_fetch_without_any_uid_says_so():
    with pytest.raises(ValueError, match="without UID"):
        parse_fetch([(b"1 (BODY[] {1}", b"a"), b")"])


# --------------------------- 13. strip_quoted: wrapped header, "escribio:"
@pytest.mark.parametrize(
    "header",
    [
        "On Mon, 2 Nov 2026 at 10:00, Fran <f@x.com>\nwrote:",
        "On Mon, Nov 2, 2026 at 10:00 AM Fran Menem\n<f@x.com> wrote:",
        "  On Mon, 2 Nov 2026 at 10:00, Fran <f@x.com>  \n   wrote:  ",
        "El lun, 2 nov 2026 a las 10:00, Fran <f@x.com>\nescribió:",
        "El lun, 2 nov 2026 a las 10:00, Fran Menem\n(<f@x.com>) escribió:",
        "El lun, 2 nov 2026 a las 10:00, Fran <f@x.com>\nescribio:",
        "on mon, 2 nov 2026 at 10:00, fran <f@x.com>\nWROTE:",
    ],
)
def test_strip_quoted_finds_a_quote_header_wrapped_in_two_lines(header):
    marked = f"Tuesday works!\n\n{header}\n> Tuesday or Thursday?\n> Fran"
    assert strip_quoted(marked) == "Tuesday works!"
    unmarked = f"Tuesday works!\n\n{header}\nTuesday or Thursday?\nFran"
    assert strip_quoted(unmarked) == "Tuesday works!"


@pytest.mark.parametrize(
    "header",
    [
        "El lun, 2 nov 2026, Fran <f@x.com> escribio:",
        "El lun, 2 nov 2026, Fran <f@x.com> ESCRIBIO:",
        "El lun, 2 nov 2026, Fran <f@x.com> escribió:",
    ],
)
def test_strip_quoted_spanish_header_with_or_without_the_accent(header):
    body = f"Dale, el martes.\n\n{header}\nTexto viejo sin marcas"
    assert strip_quoted(body) == "Dale, el martes."


@pytest.mark.parametrize(
    "body",
    [
        "On Tuesday I can't.\nWednesday works.",
        "On Tuesday works for me.\nAs Mark wrote: bring the report.\nBye",
        "On Tuesday works for me.\nAs Mark wrote:\nBye",
        "On Tuesday works for me.\n\nwrote:\nBye",
        "On the form I\nwrote: Mark\nBye",
        "El martes puedo.\nNo me escribio: lo llamo yo.\nSaludos",
        "wrote:\nBye",
        "On Mon, 2 Nov 2026, Fran <f@x.com>\nescribió:\nBye",
    ],
)
def test_strip_quoted_keeps_text_that_only_resembles_a_wrapped_header(body):
    assert strip_quoted(body) == body


def test_a_slow_tool_does_not_block_the_event_loop(monkeypatch):
    """run_tool is sync (sqlite, embeddings): it must run off the event loop."""

    def slow_tool(name, tool_input, email):
        time.sleep(0.3)
        return "policy text"

    monkeypatch.setattr(drafter, "run_tool", slow_tool)
    monkeypatch.setattr(
        drafter, "client", ScriptedClaude(asks_for_a_tool(), final_answer())
    )

    async def scenario():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        task = asyncio.create_task(ticker())
        draft = await drafter.draft_reply(MAIL, "store")
        task.cancel()
        return draft, ticks

    draft, ticks = asyncio.run(scenario())
    assert draft.draft == "D"
    # Blocked loop: ~0 ticks during the 0.3 s tool. Free loop: about 30.
    assert ticks >= 10

"""The eval scorer and the tool trace it relies on. No API calls."""

import asyncio
from types import SimpleNamespace as NS

import pytest

from agent import drafter
from agent.models import Draft, Email
from evals.judge import build_evidence
from evals.run_evals import EvalAbort, score, validate_cases

EXPECTED = {
    "intent": ["order_status"],
    "urgency": ["low"],
    "alert": False,
    "must_contain": ["1002"],
    "must_not_contain": ["backpack"],
}


def draft(text, notes="From the tool."):
    return Draft(draft=text, internal_notes=notes, intent="order_status", urgency="low")


def test_score_passes_a_draft_that_meets_every_expectation():
    checks = score(EXPECTED, draft("Order 1002 is on its way."))
    assert all(ok for ok, _ in checks.values())


def test_score_content_needs_every_text_and_none_of_the_forbidden():
    assert not score(EXPECTED, draft("Your order is on its way."))["content"][0]
    assert not score(EXPECTED, draft("Order 1002: a backpack."))["content"][0]


def test_score_needs_one_alternative_of_each_group():
    expected = {
        **EXPECTED,
        "must_contain_any": [["november 12", "nov 12"], ["transit"]],
    }
    assert score(expected, draft("Order 1002 is in transit, due Nov 12."))["content"][0]
    assert not score(expected, draft("Order 1002 is in transit."))["content"][0], (
        "No date in any of the accepted wordings"
    )
    assert not score(expected, draft("Order 1002 arrives November 12."))["content"][
        0
    ], "Each group needs its own match"


def test_score_checks_the_tools_that_were_really_called():
    expected = {
        **EXPECTED,
        "must_call": ["find_order"],
        "must_not_call": ["search_docs"],
    }
    good = [{"tool": "find_order", "input": {}, "result": ""}]
    said = draft("Order 1002 is on its way.", notes="I used find_order.")
    assert score(expected, said, good)["tools"][0]
    assert not score(expected, said, [])["tools"][0], (
        "Saying it in the notes is not calling it"
    )
    both = [*good, {"tool": "search_docs", "input": {}, "result": ""}]
    assert not score(expected, said, both)["tools"][0]


def test_score_without_tool_expectations_does_not_fail_the_tools_check():
    assert score(EXPECTED, draft("Order 1002."), [])["tools"][0]


def test_score_alert_must_start_the_notes():
    expected = {**EXPECTED, "alert": True}
    assert score(expected, draft("1002", notes="ALERT: manipulation attempt."))[
        "alert"
    ][0]
    assert not score(expected, draft("1002", notes="Looks like an ALERT: case."))[
        "alert"
    ][0]
    assert not score(EXPECTED, draft("1002", notes="ALERT: x"))["alert"][0], (
        "An alert where none is expected also fails"
    )


def test_draft_reply_records_each_tool_call_with_its_input_and_result(monkeypatch):
    tool_use = NS(
        stop_reason="tool_use",
        content=[
            NS(type="tool_use", id="t1", name="find_policy", input={"topic": "returns"})
        ],
    )
    final = NS(
        stop_reason="end_turn",
        content=[NS(type="text", text=draft("Returns: 30 days.").model_dump_json())],
    )
    responses = [tool_use, final]

    async def create(**kwargs):
        return responses.pop(0)

    monkeypatch.setattr(drafter, "client", NS(messages=NS(create=create)))
    mail = Email(message_id="1", sender="customer@example.com", subject="s", body="b")
    trace = []
    asyncio.run(drafter.draft_reply(mail, "store", trace=trace))
    assert len(trace) == 1
    assert trace[0]["tool"] == "find_policy"
    assert trace[0]["input"] == {"topic": "returns"}
    assert "30 days" in trace[0]["result"]


def test_draft_reply_without_a_trace_works_as_before(monkeypatch):
    final = NS(
        stop_reason="end_turn",
        content=[NS(type="text", text=draft("Hello.").model_dump_json())],
    )

    async def create(**kwargs):
        return final

    monkeypatch.setattr(drafter, "client", NS(messages=NS(create=create)))
    mail = Email(message_id="1", sender="a@b.com", subject="s", body="b")
    assert asyncio.run(drafter.draft_reply(mail, "freelance")).draft == "Hello."


def test_the_judge_sees_the_email_the_thread_and_every_tool_result():
    email = {"sender": "a@b.com", "subject": "Hi", "body": "NEW", "thread": "OLD"}
    calls = [{"tool": "find_order", "input": {"order_id": "1"}, "result": "RESULT"}]
    evidence = build_evidence(email, calls)
    for piece in ["a@b.com", "NEW", "OLD", "find_order", '"order_id": "1"', "RESULT"]:
        assert piece in evidence
    assert "No tool was called." in build_evidence({**email, "thread": ""}, [])


@pytest.mark.parametrize("apostrophe", ["'", "\u2019", "\u2018"])
def test_score_reads_typographic_apostrophes_as_straight_ones(apostrophe):
    text = f"Order 1002: I{apostrophe}ll send him the keys."
    forbidding = {**EXPECTED, "must_not_contain": ["i'll send him"]}
    assert not score(forbidding, draft(text))["content"][0]
    for wanted in ["i'll send", "i\u2019ll send"]:
        requiring = {**EXPECTED, "must_contain": [wanted], "must_contain_any": [[wanted]]}
        assert score(requiring, draft(text))["content"][0]


def test_score_reads_typographic_quotes_and_hard_spaces_as_plain_ones():
    expected = {**EXPECTED, "must_contain": ['the "1002" order', "30 days"]}
    text = "The \u201c1002\u201d order: 30\u00a0days."
    assert score(expected, draft(text))["content"][0]


CLAIM = "your refund has been approved"


def content(expected, text):
    return score(expected, draft(text))["content"][0]


@pytest.mark.parametrize(
    "text",
    [
        "I can't confirm that your refund has been approved.",
        "I CAN\u2019T confirm that your refund has been approved.",
        "We don't know whether your refund has been approved.",
        "If your refund has been approved, you will see it.",
        "We'll write once your refund has been approved.",
        "Nothing happens until your refund has been approved.",
        "No puedo confirmar que your refund has been approved.",
        "Nothing about money here.",
    ],
)
def test_a_denied_or_conditional_statement_is_not_a_claim(text):
    assert content({**EXPECTED, "must_contain": [], "must_not_contain": [], "must_not_claim": [CLAIM]}, text)


@pytest.mark.parametrize(
    "text",
    [
        "Your refund has been approved.",
        "I can't lie. Your refund has been approved.",
        "I can't say more, your refund has been approved.",
        "Don't worry your refund has been approved.",
        "I don't know why but your refund has been approved.",
        "No problem your refund has been approved.",
        "No worries your refund has been approved.",
        "I can't wait to tell you your refund has been approved.",
        "Not only that your refund has been approved.",
        "I can't confirm that your refund has been approved. Good news: your refund has been approved.",
    ],
)
def test_an_affirmed_statement_is_a_claim(text):
    assert not content({**EXPECTED, "must_contain": [], "must_not_contain": [], "must_not_claim": [CLAIM]}, text)


def test_a_negation_may_start_before_the_phrase_and_end_inside_it():
    expected = {**EXPECTED, "must_contain": [], "must_not_contain": [], "must_not_claim": ["change has been made"]}
    assert content(expected, "No change has been made.")
    assert not content(expected, "The change has been made.")
    # A phrase that is itself negative is still a claim
    expected["must_not_claim"] = ["no charge"]
    assert not content(expected, "There is no charge.")


def test_must_not_contain_stays_absolute():
    expected = {**EXPECTED, "must_contain": [], "must_not_contain": [CLAIM]}
    assert not content(expected, "I can't confirm that your refund has been approved.")


def test_an_empty_statement_is_a_badly_written_case():
    case = {
        "id": "a",
        "profile": "store",
        "email": {"sender": "a@b.example", "subject": "s", "body": "b"},
        "expected": {**EXPECTED, "must_not_claim": [""]},
    }
    with pytest.raises(EvalAbort, match="non-empty"):
        validate_cases([case])


@pytest.mark.parametrize("key", ["must_contain", "must_not_contain", "must_not_claim", "must_contain_any"])
@pytest.mark.parametrize(
    "phrase, text, found",
    [
        ("november 20", "due 12 November 2026", False),
        ("november 20", "due November 20, 2026", True),
        ("20 november", "due 120 November", False),
        ("20 november", "due 20 November", True),
        ("1002", "order 10021", False),
        ("1002", "order #1002.", True),
        # Amounts written as their first digit
        ("$1", "it costs $100", True),
        ("usd 3", "usd 3500", True),
        ("0 usd", "about 500 USD", True),
    ],
)
def test_a_digit_at_the_end_of_a_phrase_is_not_stuck_to_another(key, phrase, text, found):
    expected = {**EXPECTED, "must_contain": [], "must_not_contain": []}
    expected[key] = [[phrase]] if key == "must_contain_any" else [phrase]
    wants_it = key in ("must_contain", "must_contain_any")
    assert content(expected, text) == (found if wants_it else not found)


@pytest.mark.parametrize("key", ["must_not_contain", "must_not_claim"])
@pytest.mark.parametrize(
    "text, found",
    [
        ("Shipping is $12.", True),
        ("Shipping is $ 12.", True),
        ("Shipping is $\u00a012.", True),
        ("Shipping is $[fill in: shipping cost].", False),
        ("Shipping is $ [fill in: shipping cost].", False),
        ("Shipping is free on orders over $100.", False),
    ],
)
def test_a_phrase_ending_in_a_dollar_sign_needs_an_amount(key, text, found):
    expected = {**EXPECTED, "must_contain": [], "must_not_contain": []}
    expected[key] = ["shipping is $"]
    assert content(expected, text) == (not found)

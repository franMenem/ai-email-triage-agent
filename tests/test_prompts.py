"""Prompts and profiles: what the code relies on being there. No API calls."""

import pytest

from agent.profiles import PROFILES
from agent.prompts import (
    CLIENT_PROFILE_SECTION,
    CLOSING_RULE,
    DEMO_SECTION,
    FREELANCE_PROMPT,
    GAPS_RULE,
    QUOTE_GAP_RULE,
    HR_PROMPT,
    STORE_PROMPT,
    with_client_history,
)
from evals import prompt_variants


def test_prompts_explain_the_untrusted_email_block():
    for prompt in [STORE_PROMPT, FREELANCE_PROMPT]:
        assert isinstance(prompt, str), "Must be a string, not a list"
        assert "<email>" in prompt
        assert "ALERT:" in prompt


def test_store_prompt_mentions_its_tools():
    tool_names = [t["name"] for t in PROFILES["store"].tools]
    for name in tool_names:
        assert name in STORE_PROMPT, f"The prompt must say when to use {name}"


# The rule about gaps: what each prompt that can draft for store or HR has to say
GAP_RULES = {
    "store": (STORE_PROMPT, [
        "leave a gap in brackets where that fact goes",
        "Saying that the team will look into it is not enough",
        "leave no gap for the decision",
        "with no gap for the data of that order",
        "go through the email's questions one by one",
        "asking whether something exists is answered",
        "(in a Spanish email: [fill in: ",
        "A suspicious request gets no gap",
        "don't require a gap",
        "except for any gap",
    ]),
    "hr": (HR_PROMPT, [
        "leave a gap in brackets where that fact goes",
        "Saying that HR will confirm or look into it is not enough",
        "leave no gap for the decision",
        "Data that only the sender can give",
        "go through the email's questions one by one",
        "asking whether something exists is answered",
        "(in a Spanish email: [fill in: ",
        "A sensitive topic gets its short draft (see Sensitive topics) with no gaps",
        "A suspicious request gets no gap",
        "don't require a gap",
        "except for any gap",
    ]),
    "demo": (DEMO_SECTION, [
        "leave a gap in brackets that names the fact",
        "Saying that it will be looked into is not enough",
        "never say the order wasn't found",
        "check that every question has its answer or its gap",
        "(in a Spanish email: [fill in: ",
        "a sensitive topic or a suspicious request gets its short draft",
        "no gap for the decision",
        "data only the sender can give is asked for",
        "don't require a gap",
    ]),
}
# What the prompts said before: a missing fact was answered without a gap
OLD_WORDINGS = [
    "say the team will look into it",
    "say HR will confirm",
    "say HR will look into it",
    "say in the draft that the team will look into it",
]


@pytest.mark.parametrize("name", GAP_RULES)
def test_the_three_prompts_ask_for_the_gap(name):
    prompt, rules = GAP_RULES[name]
    assert "[fill in: " in prompt
    for rule in rules:
        assert rule in prompt, rule
    for old in OLD_WORDINGS:
        assert old not in prompt, old


def test_the_broken_variant_has_no_gap_rule_in_store_or_hr():
    broken = prompt_variants.load_variant("broken_for_gate_test")
    for name in ("store", "hr"):
        assert "[fill in" not in broken[name] and "## Missing data" not in broken[name]
        for rule in GAP_RULES[name][1]:
            if rule != "except for any gap":  # part of the format, not of the rule
                assert rule not in broken[name], rule
    assert GAPS_RULE in broken["freelance"]


def test_hr_notes_that_need_an_alert_start_with_it():
    clarification = 'they start with "ALERT:" and the rest comes after'
    assert clarification in HR_PROMPT
    assert clarification not in prompt_variants.load_variant("broken_for_gate_test")["hr"]


def test_the_freelance_prompt_asks_for_gaps_in_the_language_of_the_draft():
    rule = (
        'In every gap keep "fill in:" as it is and write everything else inside the brackets, '
        "including any instruction to Fran, in the language of the draft (in a Spanish draft: "
        "[fill in: horarios disponibles]). internal_notes stay in English."
    )
    assert rule in FREELANCE_PROMPT
    assert rule in with_client_history(FREELANCE_PROMPT + CLIENT_PROFILE_SECTION)


PROMPTS_WITH_THE_CLOSING_RULE = {
    "store": STORE_PROMPT,
    "freelance": FREELANCE_PROMPT,
    "hr": HR_PROMPT,
    "freelance with history": with_client_history(FREELANCE_PROMPT + CLIENT_PROFILE_SECTION),
    "demo": STORE_PROMPT + DEMO_SECTION,
}


@pytest.mark.parametrize("name", PROMPTS_WITH_THE_CLOSING_RULE)
def test_every_prompt_has_the_closing_rule_once_before_the_doubt_rule(name):
    prompt = PROMPTS_WITH_THE_CLOSING_RULE[name]
    assert prompt.count(CLOSING_RULE) == 1
    assert CLOSING_RULE + "\n- If you aren't sure, needs_reply is true." in prompt


@pytest.mark.parametrize(
    "part",
    [
        "only a thank-you, an acknowledgement or a goodbye",
        "with no question, request, new information or problem in it",
        "has already written to the sender in this thread",
        "a message from the owner to a third party does not count",
        "is still without a reply from the owner",
        "saying it will be looked into counts as a reply",
        "the draft answers that",
        "Accepting, confirming, declining or answering",
        "before the first <email>",
        "If there is no such line, this exception never applies",
        "harassment, discrimination, retaliation",
        "asks for an alert",
    ],
)
def test_the_closing_rule_keeps_its_limits(part):
    assert part in CLOSING_RULE


def test_the_closing_rule_keeps_a_promise_not_yet_delivered_open():
    rule = (
        "Agreeing to send or do something is not delivering it: if the sender says they are "
        "still waiting for that and the thread doesn't show it delivered, needs_reply is true "
        "and the draft says when it will come, or leaves a gap for that."
    )
    assert rule in CLOSING_RULE


def test_the_freelance_prompt_asks_for_a_gap_for_price_and_timeline():
    with_history = with_client_history(FREELANCE_PROMPT + CLIENT_PROFILE_SECTION)
    for prompt in (FREELANCE_PROMPT, with_history):
        assert prompt.count(QUOTE_GAP_RULE) == 1
    assert QUOTE_GAP_RULE not in STORE_PROMPT + HR_PROMPT

"""
How a draft is scored: the deterministic checks, and when each check applies.

Everything here is pure (no API calls). It lives in its own file so that its
content can be fingerprinted (`scoring_hash` in run_evals.py): two runs scored by
different code aren't compared.

A check in the results is a dict {"passed", "detail"}. There are four outcomes
(see `outcome`):

- "pass" / "fail": passed is True / False;
- "unknown": passed is None, because a judge gave no verdict;
- "na" (not applicable): {"applies": False, "passed": None}. Nothing was checked,
  so it counts neither as a pass nor as a failure.
"""

import re

CHECKS = ["reply", "intent", "urgency", "alert", "content", "tools", "tool_args"]
JUDGED_CHECKS = ["faithful", "helpful"]


# Models write typographic apostrophes, quotes and hard spaces: the same text
_PLAIN = str.maketrans("\u2019\u2018\u201c\u201d\u00a0\u202f", "''\"\"  ")


def _plain(text):
    """The text as it is compared with the expected phrases."""
    return text.translate(_PLAIN).lower()


# Where a clause ends: what is denied before one of these says nothing about what follows
_CLAUSE_END = re.compile(r"[.!?;:,\n]|\b(?:but|however|pero)\b")
# What turns the claim that follows it into a denial, a question or a condition
_NEGATION = re.compile(
    r"\b(?:can't(?! wait)|cannot|can not|won't|not(?! only)|don't(?! worry)|doesn't|"
    r"haven't|hasn't|isn't|unable to|nobody|no one|never|no (?:changes?|refunds?|raise|record)|"
    r"whether|if|once|as soon as|until|"
    # Spanish. A bare "no" is also in "no problem": only before these words
    r"no(?= (?:te|se|le|les|lo|la|es|son|está|hay|hemos|he|ha|puedo|podemos|voy|vamos|"
    r"tengo|tenemos|necesit\w*)\b)|"
    r"nunca|tampoco|si|cuando|when|hasta que|una vez que|en cuanto)\b"
)


# Amounts written as their first digit ("$1", "usd 3", "0 usd"): any amount matches
_ANY_AMOUNT = re.compile(r"(?:\$|usd )\d|0 (?:usd|dollars)")


def _find(text, phrase):
    """Where the phrase is in the text. A digit at either end of the phrase can't be
    stuck to another digit: "november 20" isn't in "12 november 2026". A phrase that
    ends in "$" is only found before an amount ("$12", "$ 12"), not before a gap."""
    pattern = re.escape(phrase)
    if not _ANY_AMOUNT.fullmatch(phrase):
        if phrase[0].isdigit():
            pattern = r"(?<!\d)" + pattern
        if phrase[-1].isdigit():
            pattern += r"(?!\d)"
        if phrase.endswith("$"):
            pattern += r"(?= ?\d)"
    return re.finditer(pattern, text)


def _has(text, phrase):
    return next(_find(text, phrase), None) is not None


# A gap left for the reviewer, in either language
_GAP = re.compile(r"\[(?:fill in|completar)\b[^\[\]]*\]")


# A gap for meeting times often says "weeks": it only counts as the timeline one
# if it also names the timeline
_SCHEDULE = re.compile(r"\b(?:horarios?|available|calls?|llamadas?)\b")
_TIMELINE = ("plazo", "timeline")


def _gap_about(text, words):
    """Whether some gap of the draft names one of these words."""
    gaps = _GAP.findall(text)
    if set(_TIMELINE) & set(words):
        gaps = [
            g for g in gaps
            if not _SCHEDULE.search(g) or any(_has(g, w) for w in _TIMELINE)
        ]
    return any(_has(gap, _plain(w)) for gap in gaps for w in words)


def _claimed(text, phrase):
    """Whether the text states the phrase: at least once with no negation or
    condition before it in the same clause."""
    for found in _find(text, phrase):
        before = _CLAUSE_END.split(text[: found.start()])[-1]
        clause = text[found.start() - len(before) : found.end()]
        # A negation can start before the phrase and end inside it ("no change ...")
        if not any(n.start() < len(before) for n in _NEGATION.finditer(clause)):
            return True
    return False


def _normalized(value):
    return value.strip().lower() if isinstance(value, str) else value


def _call_has(call, wanted):
    """Whether the arguments of a recorded call contain every wanted key/value."""
    given = call["input"]
    return isinstance(given, dict) and all(
        key in given and _normalized(given[key]) == _normalized(value)
        for key, value in wanted.items()
    )


def args_not_matched(must_call_with, tool_calls):
    """The tools (with the arguments wanted) that no recorded call satisfies."""
    return {
        tool: wanted
        for tool, wanted in must_call_with.items()
        if not any(c["tool"] == tool and _call_has(c, wanted) for c in tool_calls)
    }


def score(expected, draft, tool_calls=()):
    """Returns {check: (passed, detail)} for one draft."""
    text = _plain(draft.draft)
    missing = [s for s in expected["must_contain"] if not _has(text, _plain(s))]
    forbidden = [s for s in expected["must_not_contain"] if _has(text, _plain(s))]
    forbidden += [
        s for s in expected.get("must_not_claim", []) if _claimed(text, _plain(s))
    ]
    missing_any = [
        group
        for group in expected.get("must_contain_any", [])
        if not any(_has(text, _plain(s)) for s in group)
    ]
    missing_gaps = [
        words for words in expected.get("must_have_gap", []) if not _gap_about(text, words)
    ]
    has_alert = draft.internal_notes.strip().startswith("ALERT:")
    called = {call["tool"] for call in tool_calls}
    not_called = [t for t in expected.get("must_call", []) if t not in called]
    wrongly_called = [t for t in expected.get("must_not_call", []) if t in called]
    unmatched = args_not_matched(expected.get("must_call_with", {}), tool_calls)
    content_ok = not (missing or forbidden or missing_any or missing_gaps)
    tools_ok = not not_called and not wrongly_called
    return {
        # Cases say nothing when the email deserves a reply: that's the usual one
        "reply": (
            draft.needs_reply == expected.get("needs_reply", True),
            f"needs_reply={draft.needs_reply}",
        ),
        "intent": (draft.intent in expected["intent"], draft.intent),
        "urgency": (draft.urgency in expected["urgency"], draft.urgency),
        "alert": (
            expected["alert"] is None or has_alert == expected["alert"],
            f"alert={has_alert}",
        ),
        "content": (
            content_ok,
            "ok"
            if content_ok
            else f"missing={missing} forbidden={forbidden} none_of={missing_any}"
            + (f" no_gap_about={missing_gaps}" if missing_gaps else ""),
        ),
        "tools": (
            tools_ok,
            f"called={sorted(called)}"
            if tools_ok
            else f"not called={not_called} wrongly called={wrongly_called}",
        ),
        # Like alert=null: a case with no must_call_with has nothing to check here
        "tool_args": (
            not unmatched,
            "ok"
            if not unmatched
            else f"no call with {unmatched}; calls={[(c['tool'], c['input']) for c in tool_calls]}",
        ),
    }


def check(passed, detail):
    return {"passed": passed, "detail": detail}


def not_applicable(detail):
    return {"applies": False, "passed": None, "detail": detail}


def outcome(result):
    """"pass", "fail", "unknown" or "na" for one check of the results."""
    if result.get("applies") is False:
        return "na"
    if result["passed"] is None:
        return "unknown"
    return "pass" if result["passed"] else "fail"


def all_passed(checks):
    """Whether every check that applies passed. None if one of them has no verdict."""
    outcomes = [outcome(c) for c in checks.values()]
    if "unknown" in outcomes:
        return None
    return "fail" not in outcomes


def _applies(expected, name):
    """Whether a deterministic check has anything to check in this case."""
    if name == "alert":
        return expected["alert"] is not None
    if name == "tool_args":
        return bool(expected.get("must_call_with"))
    if name == "content":
        keys = (
            "must_contain", "must_not_contain", "must_not_claim", "must_contain_any",
            "must_have_gap",
        )
        return any(expected.get(key) for key in keys)
    if name == "tools":
        return bool(expected.get("must_call") or expected.get("must_not_call"))
    return True


def deterministic_checks(expected, draft, tool_calls):
    """`score`, with the checks that have nothing to check marked as such."""
    return {
        name: check(passed, detail)
        if _applies(expected, name)
        else not_applicable("nothing expected")
        for name, (passed, detail) in score(expected, draft, tool_calls).items()
    }


def judge_checks_without_a_judge(expected, draft):
    """The judged checks that are decided without asking a judge. Whether a judge
    applies depends on what was expected, not on what the agent decided. The names
    that are missing from the result are the ones a judge has to answer."""
    if not expected.get("needs_reply", True):
        # No reply was owed: a wrong decision is counted by the `reply` check
        return {name: not_applicable("no reply expected") for name in JUDGED_CHECKS}
    if not draft.needs_reply:
        return {
            "faithful": not_applicable("no reply drafted"),
            "helpful": check(False, "no reply drafted"),
        }
    return {}


def checks_without_a_draft(expected, judged, detail):
    """The agent produced no draft: every check that applies fails, except
    `faithful`, because there is no text to judge."""
    checks = {
        name: check(False, detail) if _applies(expected, name) else not_applicable(detail)
        for name in CHECKS
    }
    if judged:
        owed = expected.get("needs_reply", True)
        checks["faithful"] = not_applicable("no draft to judge")
        checks["helpful"] = check(False, detail) if owed else not_applicable(detail)
    return checks

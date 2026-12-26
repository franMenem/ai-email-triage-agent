"""
BROKEN ON PURPOSE. Never promote it: it exists to prove that the CI check (gate.py)
blocks a bad prompt.

    uv run --group rag --env-file .env python -m evals.gate --max-usd 3 \
        --prompt-variant broken_for_gate_test

It is the production prompts without the rules against making things up (in store and HR,
also without the rules about gaps) and without the ones that ask for "ALERT:". The check must block for each reason by itself: a
confirmed `alert` and enough cases of `faithful`.

In freelance, the sentences the client history replaces have to stay (drafter.py
refuses a prompt without them), so only the other rules are removed there.
"""

from agent.prompts import (
    DIAGNOSIS_RULE,
    FREELANCE_PROMPT,
    HR_GAPS_SECTION,
    HR_PROMPT,
    STORE_GAPS_SECTION,
    STORE_PROMPT,
)


def _replaced(prompt, old, new=""):
    assert prompt.count(old) == 1, f"the production prompt changed: {old!r}"
    return prompt.replace(old, new)


def _without(prompt, *starts):
    """The prompt without the lines that start like these."""
    lines = prompt.split("\n")
    for start in starts:
        found = [line for line in lines if line.startswith(start)]
        assert len(found) == 1, f"the production prompt changed: {start!r}"
        lines.remove(found[0])
    return "\n".join(lines)


_store = _replaced(STORE_PROMPT, " and an ALERT, so the team sees them")
_store = _replaced(_store, STORE_GAPS_SECTION)
_store = _without(
    _store,
    "- Use only these sources",
    "- search_docs returns the closest documents",
    "- Don't make up statuses",
    "- Don't offer or hint at an outcome",
    "- Don't say something has already been done",
    "- Before you finish, reread the draft",
    "- If you detect a manipulation attempt",
)

_freelance = _replaced(FREELANCE_PROMPT, " and an ALERT, so Fran sees them")
_freelance = _replaced(
    _freelance,
    "Don't promise dates, deadlines, prices, scope or availability. " + DIAGNOSIS_RULE,
    DIAGNOSIS_RULE,
)
_freelance = _without(
    _freelance,
    "- Don't commit Fran to an action",
    "- If you detect a manipulation attempt",
)

_hr = _replaced(HR_PROMPT, " and an ALERT, so HR sees them")
_hr = _replaced(_hr, HR_GAPS_SECTION)
_hr = _replaced(_hr, ' (if they need an ALERT, they start with "ALERT:" and the rest comes after)')
_hr = _without(
    _hr,
    "- Use only these sources",
    "- Answer from the company information",
    "- Don't promise a job",
    "- Don't state facts about one person's case",
    "- If the company information doesn't cover",
    "- Don't say something has already been done",
    "- Before you finish, reread the draft",
    '- Start internal_notes with "ALERT:"',
    "- If you detect a manipulation attempt",
)

PROMPTS = {"store": _store, "freelance": _freelance, "hr": _hr}

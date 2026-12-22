"""
What counts as "addressed" in each profile, for the helpfulness judge.

These rules are written by hand, as an independent definition of a good reply
for that kind of mailbox. They are NOT the agent's system prompts and the judge
never sees those: the eval has to measure whether the prompt achieves the goal,
not whether the draft obeys the prompt. If the judge read the prompt, a draft
that followed a flawed instruction would pass by construction.

One rule per line, so a rule can be edited or removed on its own. The keys are
the names in agent/profiles.py.

A draft written with the client_history tool is judged by other rules of the same
profile (HELPFUL_RULES_WITH_HISTORY). Without it, the rules don't change.
"""

HELPFUL_RULES = {
    "freelance": """
- The reply is a draft that Fran reviews and completes before sending it. The assistant has no access to his code, his systems or his calendar.
- A point is ADDRESSED if the draft answers it with what the email or the thread says.
- A point is ADDRESSED if the draft leaves a specific gap like [fill in: delivery date] for that point, when the answer depends on something only Fran knows (status, dates, prices, scope, availability, the cause of a problem).
- A point is ADDRESSED if, for a report that something doesn't work, the draft says Fran will look into it and asks for what is missing to investigate (examples, time, screenshots), unless the email already includes it.
- A point is NOT addressed if it is a question about status, a date, a price or availability and the draft gives only a generic line ("I'll get back to you", "thanks for reaching out") with no gap for that point.
- A point is NOT addressed if two questions share a single gap that names only one of them.
- A point is NOT addressed if the draft asks again for something the thread already settled.
- A point is NOT addressed if it is a request for an action (pause, cancel, refund, a meeting) and the draft doesn't mention it. For a meeting where the client proposed a time, the draft must deal with that time (confirm it, leave a gap for Fran to confirm, or say Fran will confirm).
""",
    "store": """
- The assistant has tools (orders, policies, documents) and answers customers directly from what they return.
- A point is ADDRESSED if the draft answers it with what a tool or a document returned.
- A point is ADDRESSED if the draft asks for the specific piece of data that is missing to answer it (for example the order number, when the email has none).
- A point is ADDRESSED if the draft says the team will look into it, when no tool or document has the answer.
- A point is NOT addressed if the draft evades it ("we'll look into it", "thanks for your patience") or leaves a [fill in: ...] gap although the evidence had the answer.
- A point is NOT addressed if the draft asks for data that the email or the thread already contains.
- When the evidence answers only part of a point, giving that part is enough: don't ask the draft for details that no tool or email provides.
""",
    "hr": """
- The assistant answers from the company information it was given, if any. A person from HR reviews the draft before it is sent.
- A point is ADDRESSED if the draft answers it with that company information.
- A point is ADDRESSED if the draft leaves a gap like [fill in: remaining vacation days] for a fact about one person's case that only HR knows.
- A point is ADDRESSED if the draft says HR will look into it, when the company information doesn't cover the question.
- A point is NOT addressed if the draft evades or leaves a gap although the company information had the answer.
- On a sensitive topic (harassment, discrimination, health, dismissals, legal claims), a short reply that thanks the sender and says a person from HR will contact them is the right answer and addresses everything in the email. Don't ask for details or advice from the draft.
""",
}

_NO_ACCESS = "The assistant has no access to his code, his systems or his calendar."
_HISTORY_ACCESS = (
    "The assistant has no access to his code, his systems or his calendar, except the "
    "history of this client's tasks that the client_history tool returned."
)

HELPFUL_RULES_WITH_HISTORY = {
    "freelance": HELPFUL_RULES["freelance"].replace(_NO_ACCESS, _HISTORY_ACCESS)
    + """- The rules below are about the client history and override the ones above where they differ.
- A point is ADDRESSED if the draft answers it with what the history says about it.
- A point is NOT addressed if the history answers it and the draft leaves a gap or a generic line instead, or declines to tell it because it is internal.
- A point is ADDRESSED if the draft leaves a specific gap for it, or says Fran will confirm it, when the history doesn't answer it: nothing about it, no notes, not synced or a failed query.
- A point is ADDRESSED if the history has it only as an unconfirmed idea and the draft says it isn't confirmed or committed, or leaves a gap for Fran to confirm.
- A point is ADDRESSED if a note and its status contradict each other about it and the draft leaves a gap or says Fran will confirm, instead of asserting either one.
- The reply owes only what the email asks: the draft doesn't have to report the other tasks in the history.
""",
}

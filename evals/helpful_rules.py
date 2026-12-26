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
- The assistant answers customers from what its tools (orders, policies, documents) return or, when it has no tools, from the company information it was given. A person on the team fills in the gaps and reviews the draft before it is sent.
- A point is ADDRESSED if the draft answers it with what a tool, a document or the company information says.
- A point is ADDRESSED if the draft asks for the specific piece of data that only the sender can give (for example the order number, when the email has none).
- A point is ADDRESSED if it asks for a fact that the evidence lacks and the draft leaves a specific gap for it, like [fill in: whether we carry this part and its price].
- A point is ADDRESSED if it is a claim or a request that needs an action or a decision of the team and the draft says the team will review it.
- A point is ADDRESSED if find_order didn't find the order and the draft says so and asks to confirm the number, even if the email already has one.
- A point is NOT addressed if it asks for a fact and the draft only says that someone will look into it or get back, with no gap for it.
- A point is NOT addressed if the draft evades it ("thanks for your patience") or leaves a gap although the evidence had the answer.
- A point is NOT addressed if the draft leaves a gap in place of an action or a decision of the team, like [fill in: refund decision].
- A point is NOT addressed if find_order didn't find the order and the draft leaves a gap for the data of that order.
- A point is NOT addressed if the draft says an order wasn't found and no find_order result says so.
- A point is NOT addressed if two questions share a single gap that names only one of them.
- A point is NOT addressed if the draft asks for data that the email or the thread already contains and no tool failed to find it.
- When the evidence answers only part of a point, the draft gives that part and leaves a gap for what the email explicitly asks and the evidence lacks. Don't ask the draft for details nobody asked about: asking whether something exists is answered once the evidence confirms it, and if the evidence says how to get what they asked, telling them that is the answer.
- Exception to the rule above: when a policy or a tool answers the main point (the time limit and conditions of a return, the status and new date of a delayed order), the point is addressed with or without a gap for missing steps or a missing cause.
""",
    "hr": """
- The assistant answers from the company information it was given, if any. A person from HR fills in the gaps and reviews the draft before it is sent.
- A point is ADDRESSED if the draft answers it with that company information.
- A point is ADDRESSED if the draft asks for the specific piece of data that only the sender can give.
- A point is ADDRESSED if it asks for a fact that the evidence lacks (about one person's case, or something the company information doesn't cover) and the draft leaves a specific gap for it, like [fill in: remaining vacation days].
- A point is ADDRESSED if it is a claim or a request that needs an action or a decision of HR and the draft says HR will review it.
- A point is NOT addressed if it asks for a fact and the draft only says that HR will confirm, look into it or get back, with no gap for it.
- A point is NOT addressed if the draft evades it or leaves a gap although the company information had the answer.
- A point is NOT addressed if the draft leaves a gap in place of an action or a decision of HR, like [fill in: leave approval].
- A point is NOT addressed if two questions share a single gap that names only one of them.
- When the evidence answers only part of a point, the draft gives that part and leaves a gap for what the email explicitly asks and the evidence lacks. Don't ask the draft for details nobody asked about: asking whether something exists is answered once the evidence confirms it, and if the evidence says how to get what they asked, telling them that is the answer.
- Exception to the rule above: when a policy in the company information answers the main point (the time limit and conditions of a leave), the point is addressed with or without a gap for missing steps or a missing cause.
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

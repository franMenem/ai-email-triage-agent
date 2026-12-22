"""
Agent profiles: each one defines which prompt it answers with and which tools it can use.

To add a new use case, add a profile here; drafter.py doesn't change.
"""

from dataclasses import dataclass, field

from agent.prompts import FREELANCE_PROMPT, HR_PROMPT, STORE_PROMPT
from agent.tools import TOOL_FIND_ORDER, TOOL_FIND_POLICY, TOOL_SEARCH_DOCS


@dataclass(frozen=True)
class Profile:
    name: str
    prompt: str
    tools: list = field(default_factory=list)


PROFILES = {
    # Demo: customer support for an online store, with orders and policies in the database
    "store": Profile(
        "store", STORE_PROMPT, [TOOL_FIND_ORDER, TOOL_FIND_POLICY, TOOL_SEARCH_DOCS]
    ),
    # Daily use: replies to Fran's clients. No tools here: drafter.py adds
    # client_history for a known client with a task history
    "freelance": Profile("freelance", FREELANCE_PROMPT),
    # Human resources: candidates and employees, answers only from the company information
    "hr": Profile("hr", HR_PROMPT),
}

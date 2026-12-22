"""
Tokens and stop reasons of the Claude calls of one eval case.

A ContextVar holds the tally of the case that is running: each case runs in its own
asyncio task, so cases that run at the same time don't mix. The agent's calls are
seen by wrapping drafter.call_claude during the run (`tracked`), so agent/ doesn't
change; the judges record their own in judge._ask.
"""

from contextlib import contextmanager
from contextvars import ContextVar

from agent import drafter
from evals import pricing

ROLES = ("agent", "judge")
_current = ContextVar("eval_tally", default=None)


class Tally:
    def __init__(self):
        self.tokens = {role: {"input_tokens": 0, "output_tokens": 0} for role in ROLES}
        self.costs = dict.fromkeys(ROLES, 0.0)
        self.stop_reason = None  # of the agent's last answer

    def add(self, role, response, model):
        used = getattr(response, "usage", None)
        input_tokens = getattr(used, "input_tokens", 0) or 0
        output_tokens = getattr(used, "output_tokens", 0) or 0
        self.tokens[role]["input_tokens"] += input_tokens
        self.tokens[role]["output_tokens"] += output_tokens
        self.costs[role] += pricing.cost(model, input_tokens, output_tokens) or 0.0
        if role == "agent":
            self.stop_reason = getattr(response, "stop_reason", None)

    @property
    def total_cost(self):
        return sum(self.costs.values())


@contextmanager
def collect():
    """The calls made inside the `with` (by this task) are added to the Tally."""
    tally = Tally()
    token = _current.set(tally)
    try:
        yield tally
    finally:
        _current.reset(token)


def record(role, response, model):
    tally = _current.get()
    if tally is not None:
        tally.add(role, response, model)


@contextmanager
def tracked():
    """Records every call the drafter makes while inside the `with`."""
    original = drafter.call_claude

    async def call_claude(messages, profile, model, *args, **kwargs):
        response = await original(messages, profile, model, *args, **kwargs)
        record("agent", response, model)
        return response

    drafter.call_claude = call_claude
    try:
        yield
    finally:
        drafter.call_claude = original

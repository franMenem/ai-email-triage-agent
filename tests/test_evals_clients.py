"""The evals never use the real client profiles. No API calls: draft_reply is a fake."""

import asyncio
import json

from agent import clients as client_profiles
from agent.clients import ClientProfile
from agent.models import Draft
from evals import run_evals

REAL_CLIENT = {
    "name": "Real Client",
    "emails": ["boss@real-client.example"],
    "language": "Spanish",
    "tone": "Warm.",
}
CASE_CLIENT = {
    "name": "Case Client",
    "emails": ["boss@real-client.example"],
    "language": "English",
    "tone": "Formal.",
}


def make_case(**extra):
    return {
        "id": "case-1",
        "profile": "freelance",
        "email": {
            "sender": "Boss <boss@real-client.example>",
            "subject": "Hi",
            "body": "Can you send the quote?",
        },
        "expected": {
            "intent": ["order_status"],
            "urgency": ["low"],
            "alert": False,
            "must_contain": [],
            "must_not_contain": [],
        },
        **extra,
    }


def run_with_fake_draft_reply(monkeypatch, case):
    """Runs _run_case with a fake draft_reply; returns the `clients` it received."""
    received = {}

    async def fake_draft_reply(email, profile, model, trace=None, **kwargs):
        received.update(kwargs)
        return Draft(
            draft="Hello.",
            internal_notes="Fake.",
            intent="order_status",
            urgency="low",
        )

    monkeypatch.setattr(run_evals, "draft_reply", fake_draft_reply)
    # judge_model=None: no judge calls either
    result = asyncio.run(run_evals._run_case(case, "fake-model", None))
    assert "error" not in result
    return received["clients"]


def test_a_case_without_clients_gets_none_even_if_the_real_ones_would_match(monkeypatch):
    monkeypatch.setenv("CLIENTS_JSON", f"[{json.dumps(REAL_CLIENT)}]")
    client_profiles.get_clients.cache_clear()
    assert len(client_profiles.get_clients()) == 1, "Setup: the real client is loadable"
    assert run_with_fake_draft_reply(monkeypatch, make_case()) == []


def test_a_case_that_declares_a_client_gets_exactly_that_one(monkeypatch):
    monkeypatch.setenv("CLIENTS_JSON", f"[{json.dumps(REAL_CLIENT)}]")
    client_profiles.get_clients.cache_clear()
    received = run_with_fake_draft_reply(monkeypatch, make_case(clients=[CASE_CLIENT]))
    assert len(received) == 1
    assert isinstance(received[0], ClientProfile)
    assert received[0].name == "Case Client", "Not the real profile with the same address"

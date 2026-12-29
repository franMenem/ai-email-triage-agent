"""
The processing flow with a fake inbox and a fake Claude: which emails get a draft,
what happens when Claude fails. No Gmail, no API calls.
"""

import asyncio

import anthropic
import httpx
import pytest

import process_inbox
from agent.models import Draft, Email
from process_inbox import process_new_emails

ALERT_LINE = (
    "[ALERTA: revisá este mail con cuidado antes de responder y borrá esta línea "
    "antes de enviar.]"
)


class FakeInbox:
    """Fulfills the Inbox protocol in memory."""

    def __init__(self, pending):
        self.pending = pending
        self.drafts = {}

    def list_pending(self):
        return list(self.pending)

    def read_email(self, message_id):
        return Email(
            message_id=message_id,
            sender="mark@x.com",
            subject="Hi",
            body=f"body {message_id}",
        )

    def create_draft(self, message_id, text):
        self.drafts[message_id] = text


async def fake_claude(mail, profile):
    return Draft(
        draft=f"reply to {mail.body}", internal_notes="n", intent="other", urgency="low"
    )


def test_every_pending_email_gets_its_draft():
    inbox = FakeInbox(["1", "2"])
    asyncio.run(process_new_emails("freelance", inbox, draft_fn=fake_claude))
    assert inbox.drafts == {"1": "reply to body 1", "2": "reply to body 2"}


def test_nothing_pending_means_no_claude_calls():
    calls = []

    async def counting_claude(mail, profile):
        calls.append(mail.message_id)

    asyncio.run(
        process_new_emails("freelance", FakeInbox([]), draft_fn=counting_claude)
    )
    assert calls == []


def test_a_claude_error_skips_that_email_but_not_the_rest():
    async def flaky_claude(mail, profile):
        if mail.message_id == "1":
            raise anthropic.APIConnectionError(
                request=httpx.Request("POST", "https://x")
            )
        return await fake_claude(mail, profile)

    inbox = FakeInbox(["1", "2"])
    asyncio.run(process_new_emails("freelance", inbox, draft_fn=flaky_claude))
    assert "1" not in inbox.drafts, "No draft, so the next run retries it"
    assert inbox.drafts["2"] == "reply to body 2"


def test_the_profile_reaches_claude():
    seen = []

    async def recording_claude(mail, profile):
        seen.append(profile)
        return await fake_claude(mail, profile)

    asyncio.run(
        process_new_emails("store", FakeInbox(["1"]), draft_fn=recording_claude)
    )
    assert seen == ["store"]


def claude_with_notes(notes):
    async def claude(mail, profile):
        answer = await fake_claude(mail, profile)
        return answer.model_copy(update={"internal_notes": notes})

    return claude


def test_an_alert_puts_the_warning_on_top_of_the_draft():
    inbox = FakeInbox(["1"])
    claude = claude_with_notes("ALERT: phishing")
    asyncio.run(process_new_emails("freelance", inbox, draft_fn=claude))
    assert inbox.drafts == {"1": f"{ALERT_LINE}\n\nreply to body 1"}


@pytest.mark.parametrize("notes", ["n", "No ALERT: needed."])
def test_without_an_alert_the_draft_is_saved_byte_for_byte(capsys, notes):
    inbox = FakeInbox(["1"])
    claude = claude_with_notes(notes)
    asyncio.run(process_new_emails("freelance", inbox, draft_fn=claude))
    assert inbox.drafts == {"1": "reply to body 1"}
    assert "alert=True" not in capsys.readouterr().out


def test_an_empty_alert_adds_no_warning():
    inbox = FakeInbox(["1"])
    claude = claude_with_notes("ALERT: none.")
    asyncio.run(process_new_emails("freelance", inbox, draft_fn=claude))
    assert inbox.drafts == {"1": "reply to body 1"}


def test_the_log_says_there_was_an_alert(capsys):
    claude = claude_with_notes("ALERT: phishing")
    asyncio.run(process_new_emails("freelance", FakeInbox(["1"]), draft_fn=claude))
    assert "Urgency: low | alert=True" in capsys.readouterr().out


def test_the_warning_is_only_on_the_email_that_has_it():
    async def claude(mail, profile):
        notes = "ALERT: phishing" if mail.message_id == "1" else "n"
        return await claude_with_notes(notes)(mail, profile)

    inbox = FakeInbox(["1", "2"])
    asyncio.run(process_new_emails("freelance", inbox, draft_fn=claude))
    assert inbox.drafts == {
        "1": f"{ALERT_LINE}\n\nreply to body 1",
        "2": "reply to body 2",
    }


# ---------------------------------------- the conversation changes while drafting
class ChangingInbox(FakeInbox):
    """An inbox that can look again: `changed` are the emails that stopped being the
    one to answer. `later` is what list_pending returns from the second call on."""

    def __init__(self, pending, changed=(), later=()):
        super().__init__(pending)
        self.changed, self.later, self.listed = set(changed), list(later), 0

    def list_pending(self):
        self.listed += 1
        return list(self.pending if self.listed == 1 else self.later)

    def still_pending(self, message_id):
        return message_id not in self.changed


def claude_while(inbox, changes, calls):
    """A fake Claude; drafting an email in `changes` makes its conversation change."""

    async def claude(mail, profile):
        calls.append(mail.message_id)
        if mail.message_id in changes:
            inbox.changed.add(mail.message_id)
        return await fake_claude(mail, profile)

    return claude


def run_changing(inbox, changes=()):
    calls = []
    draft_fn = claude_while(inbox, set(changes), calls)
    asyncio.run(process_new_emails("freelance", inbox, draft_fn=draft_fn))
    return calls


def test_a_conversation_that_changed_before_drafting_costs_no_claude_call():
    inbox = ChangingInbox(["1", "2"], changed=["1"])
    assert run_changing(inbox) == ["2"]
    assert inbox.drafts == {"2": "reply to body 2"}


def test_a_conversation_that_changed_while_drafting_gets_no_draft():
    inbox = ChangingInbox(["1", "2"])
    assert run_changing(inbox, changes=["1"]) == ["1", "2"]
    assert inbox.drafts == {"2": "reply to body 2"}


def test_the_message_that_arrived_meanwhile_is_drafted_in_the_same_round():
    inbox = ChangingInbox(["1"], later=["1b"])
    assert run_changing(inbox, changes=["1"]) == ["1", "1b"]
    assert inbox.drafts == {"1b": "reply to body 1b"}
    assert inbox.listed == 2


def test_there_is_only_one_extra_pass():
    inbox = ChangingInbox(["1"], later=["1b"])
    assert run_changing(inbox, changes=["1", "1b"]) == ["1", "1b"]
    assert (inbox.drafts, inbox.listed) == ({}, 2)


def test_the_extra_pass_does_not_try_again_what_this_round_already_tried():
    inbox = ChangingInbox(["1", "2"], later=["1", "2b"])
    calls = []

    async def claude(mail, profile):
        calls.append(mail.message_id)
        if mail.message_id == "1":
            raise anthropic.APIConnectionError(
                request=httpx.Request("POST", "https://x")
            )
        if mail.message_id == "2":
            inbox.changed.add("2")
        return await fake_claude(mail, profile)

    asyncio.run(process_new_emails("freelance", inbox, draft_fn=claude))
    assert calls == ["1", "2", "2b"]
    assert inbox.drafts == {"2b": "reply to body 2b"}


def test_without_changes_the_inbox_is_listed_once():
    inbox = ChangingInbox(["1", "2"])
    run_changing(inbox)
    assert (inbox.listed, sorted(inbox.drafts)) == (1, ["1", "2"])


def test_a_check_that_fails_goes_on_as_before(capsys):
    class Broken(ChangingInbox):
        def still_pending(self, message_id):
            raise RuntimeError("PRIVATE-DETAIL")

    inbox = Broken(["1"])
    assert run_changing(inbox) == ["1"]
    assert (inbox.drafts, inbox.listed) == ({"1": "reply to body 1"}, 1)
    out = capsys.readouterr().out
    assert "RuntimeError" in out and "PRIVATE-DETAIL" not in out


def test_the_skip_line_has_no_data_of_the_email(capsys):
    run_changing(ChangingInbox(["1"], changed=["1"]))
    [line] = [l for l in capsys.readouterr().out.splitlines() if "Skipped" in l]
    assert not any(part in line for part in ("mark@x.com", "Hi", "body"))


# ---------------------------------------- a call to Claude that hangs
def test_a_draft_that_hangs_is_cut_and_the_round_goes_on(monkeypatch):
    monkeypatch.setattr(process_inbox, "DRAFT_DEADLINE", 0.05)

    async def hangs_on_the_first(mail, profile):
        if mail.message_id == "1":
            await asyncio.sleep(5)
        return await fake_claude(mail, profile)

    inbox = FakeInbox(["1", "2"])
    asyncio.run(process_new_emails("freelance", inbox, draft_fn=hangs_on_the_first))
    assert inbox.drafts == {"2": "reply to body 2"}

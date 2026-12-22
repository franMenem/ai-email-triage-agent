"""
scripts/sync_orbit.py: the pure part (export parsing, the [client] note, sensitive
patterns, the plan) and the I/O part against a fake connection. No network, no real
files (everything invented, in tmp_path).
"""

import copy
import json
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from scripts import sync_orbit as so
from scripts.sync_orbit import (
    Comment,
    ExportError,
    PlanError,
    Row,
    SyncError,
    client_note,
    find_sensitive,
    parse_export,
    plan_sync,
)

H = "ep-cool-123.us-east-2.aws.neon.tech"  # host used by the hash tests
URL = "postgresql://owner:SUPER-SECRET-PW@ep-cool-123.us-east-2.aws.neon.tech/neondb?sslmode=require"


def at(day=1, hour=9, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


def iso(day=1, hour=9, minute=0):
    return f"2026-12-{day:02d}T{hour:02d}:{minute:02d}:00Z"


def issue(code="AAA-1", title="A task", project="Proj", workspace="Acme", status="done",
          priority=2, comments=None, created=iso(1), updated=iso(2), **extra):
    # Only tasks with a client note are copied, so by default a task has one (the one
    # row() has). comments=() is a task with no comments.
    if comments is None:
        comments = [comment("[client] A note")]
    return {
        "code": code, "title": title, "project": project, "workspace": workspace,
        "details": "PRIVATE DETAILS", "solution": "PRIVATE SOLUTION", "status": status,
        "priority": priority, "due_date": None, "labels": [], "created_at": created,
        "updated_at": updated, "comments": list(comments), **extra,
    }


def comment(text, when=iso(3), cid="c"):
    return {"id": cid, "text": text, "created_at": when}


def structure(*names):
    return {"workspaces": [{"id": f"id-{i}", "name": n, "projects": []} for i, n in enumerate(names)]}


def make_export(issues, *names):
    return parse_export(issues, structure(*names))


def row(workspace="Acme", project="Proj", code="AAA-1", title="A task", status="done",
        priority=2, note="A note", note_at=None, created=None, updated=None):
    return Row(workspace, project, code, title, status, priority, note, note_at or at(3),
               created or at(1), updated or at(2))


def plan_for(issues, current=(), names=("Acme",), profiles=("Acme",), sync=None, **kwargs):
    current_tasks = {}
    for r in current:
        current_tasks.setdefault(r.workspace, []).append(r)
    if sync is None:
        sync = {w: at(5) for w in current_tasks}
    return plan_sync(make_export(issues, *names), profiles, current_tasks, sync, **kwargs)


def ws(plan, name="Acme"):
    return next(w for w in plan.workspaces if w.workspace == name)


# ------------------------------------------------------------------ parse_export
def test_parse_export_reads_tasks_comments_and_workspaces():
    export = make_export([issue(comments=[comment("[client] hi")])], "Acme")
    (task,) = export.tasks
    assert task.code == "AAA-1" and task.priority == 2
    assert task.created_at == at(1) and task.comments[0].created_at == at(3)
    assert export.workspaces[0].name == "Acme"


def test_a_task_without_comments_key_stops_everything():
    bad = issue()
    del bad["comments"]
    with pytest.raises(ExportError, match="without comments"):
        parse_export([issue(), bad], structure("Acme"))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda i: i.update(priority=True),
        lambda i: i.update(priority="2"),
        lambda i: i.update(title=None),
        lambda i: i.update(created_at="yesterday"),
        lambda i: i.update(updated_at="2026-12-01T09:00:00"),  # no time zone
        lambda i: i.update(comments="none"),
        lambda i: i.update(comments=[{"text": "x"}]),
        lambda i: i.pop("code"),
    ],
)
def test_parse_export_rejects_bad_shapes_without_echoing_content(mutate):
    item = issue(title="PRIVATE-TITLE")
    mutate(item)
    with pytest.raises(ExportError) as error:
        parse_export([item], structure("Acme"))
    assert "PRIVATE-TITLE" not in str(error.value)


def test_parse_export_rejects_non_lists_and_bad_structure():
    with pytest.raises(ExportError):
        parse_export({"not": "a list"}, structure("A"))
    with pytest.raises(ExportError):
        parse_export([], [])
    with pytest.raises(ExportError):
        parse_export([], {"workspaces": [{"name": "x"}]})


# ------------------------------------------------------------------ client_note
def cm(text, when=at(3)):
    return Comment("id", text, when)


def test_no_marked_comment_means_no_note():
    assert client_note([]) == so.NoteResult(None, None)
    assert client_note([cm("just a comment"), cm("see [client] later")]).note is None


def test_the_note_is_the_text_after_the_mark():
    result = client_note([cm("  [client] Fixed the login.  ", at(4))])
    assert result.note == "Fixed the login." and result.at == at(4) and result.warnings == ()


@pytest.mark.parametrize(
    "text, expected",
    [
        ("[client]: text", "text"),
        ("[client] - text", "text"),
        ("[CLIENT]:text", "text"),
        ("[Client]\n\ntext\nmore", "text\nmore"),
        ("[client]   : - text ", "- text"),  # only the separator right after the mark goes
        ("[client]-15% discount", "15% discount"),
        ("[client]: - x", "- x"),
        ("[client] -- x", "- x"),
        ("[client]::x", ":x"),
    ],
)
def test_the_mark_is_case_insensitive_and_leading_separators_go(text, expected):
    assert client_note([cm(text)]).note == expected


def test_an_empty_mark_withdraws_the_note_and_warns():
    for text in ("[client]", "[client]:", "[client] - "):
        result = client_note([cm(text)])
        assert (result.note, result.at) == (None, None)
        assert "no text" in result.warnings[0]


def test_the_most_recent_marked_comment_wins_and_the_summary_says_so():
    result = client_note(
        [cm("[client] new", at(5)), cm("unrelated", at(9)), cm("[client] old", at(2))]
    )
    assert (result.note, result.at) == ("new", at(5))
    assert "2 [client] comments" in result.warnings[0] and iso(5) in result.warnings[0]


def test_a_tie_goes_to_the_last_of_the_list_and_warns():
    result = client_note([cm("[client] first", at(5)), cm("[client] second", at(5))])
    assert result.note == "second"
    assert "same created_at" in result.warnings[0]


def test_an_empty_latest_mark_retires_the_note_even_if_older_ones_exist():
    result = client_note([cm("[client] old note", at(2)), cm("[client]", at(6))])
    assert (result.note, result.at) == (None, None)
    assert len(result.warnings) == 2  # several comments + empty


# ------------------------------------------------------------------ find_sensitive
@pytest.mark.parametrize(
    "text",
    [
        "access_token", "API_TOKEN", "Contraseña:", "passwords", "api-key", "API keys",
        "secrets", "accessToken", "apiKey", "password123", "token1", "APIToken",
        "DBPassword", "AWSSecret", "the pwd is", "credenciales", "passwd", "apikey",
        "max tokens", "write to someone@example.com please",
        "contrasen\u0303a",  # decomposed ñ
        "CONTRASEÑA", "reset the Password",
        "credentials", "Rotated the credentials", "passcode", "Bearer abc", "private key",
        "the PrivateKey file", "private keys", "passphrase", "Credential",
    ],
)
def test_sensitive_texts_match(text):
    assert find_sensitive(text)


@pytest.mark.parametrize(
    "text",
    ["tokenizar", "tokenización", "secretaría", "secretario", "secretos",
     "Fixed the checkout page", "api and key apart", "email me", "a@b",
     "private", "key", "private keynote"],
)
def test_normal_texts_do_not_match(text):
    assert find_sensitive(text) == []


def test_decomposed_and_composed_forms_give_the_same_answer():
    composed = unicodedata.normalize("NFC", "la contraseña")
    decomposed = unicodedata.normalize("NFD", composed)
    assert composed != decomposed
    assert find_sensitive(composed) == find_sensitive(decomposed) != []


def test_find_sensitive_never_returns_the_value():
    kinds = find_sensitive("mail someone@example.com the password is hunter2")
    assert kinds == ["email", "password"]


# ------------------------------------------------------------------ plan_sync: basics
def test_the_first_sync_inserts_everything_with_the_schema_mapping():
    plan = plan_for(
        [
            issue(comments=[comment("[client] Done and deployed.", iso(4))]),
            issue(code="AAA-2", status="todo", priority=0),
            issue(code="AAA-3", comments=()),
        ]
    )
    w = ws(plan)
    assert [r.code for r in w.inserts] == ["AAA-1", "AAA-2"]
    first = w.inserts[0]
    assert first == row(note="Done and deployed.", note_at=at(4), updated=at(2))
    assert w.updates == [] and w.deletes == [] and not w.blocked
    assert [r.code for r in w.no_note] == ["AAA-3"]
    assert w.inserts[1].priority == 0 and w.inserts[1].status == "todo"


def test_details_and_solution_never_reach_a_row():
    plan = plan_for([issue(comments=[comment("[client] ok")])])
    text = repr(ws(plan).inserts)
    assert "PRIVATE" not in text


def test_a_second_run_over_the_same_state_changes_nothing():
    issues = [issue(comments=[comment("[client] ok", iso(4))]), issue(code="AAA-2")]
    first = plan_for(issues)
    again = plan_for(issues, current=ws(first).inserts)
    w = ws(again)
    assert (w.inserts, w.updates, w.deletes, w.unchanged) == ([], [], [], 2)


def test_postgres_datetimes_in_another_zone_compare_equal():
    issues = [issue()]
    argentina = timezone(timedelta(hours=-3))
    stored = row(created=at(1).astimezone(argentina), updated=at(2).astimezone(argentina))
    again = plan_for(issues, current=[stored])
    assert ws(again).unchanged == 1 and not ws(again).updates


def test_a_new_note_updates_even_if_updated_at_did_not_move():
    old = row(note="old", note_at=at(3))
    plan = plan_for([issue(comments=[comment("[client] old", iso(3)), comment("[client] new", iso(6))])],
                    current=[old])
    (updated,) = ws(plan).updates
    assert updated.client_note == "new" and updated.client_note_at == at(6)


def test_each_changed_field_updates_the_row():
    for field, value in [("title", "other"), ("status", "todo"), ("priority", 4), ("updated", at(9))]:
        stale = row(**{field: value})
        plan = plan_for([issue()], current=[stale])
        assert len(ws(plan).updates) == 1, field


def test_cancelled_tasks_are_not_copied_and_are_deleted_from_neon():
    plan = plan_for([issue(status="cancelled"), issue(code="AAA-2")], current=[row(), row(code="AAA-2")])
    w = ws(plan)
    assert [r.code for r in w.deletes] == ["AAA-1"] and w.unchanged == 1 and not w.blocked


def test_tasks_from_other_workspaces_or_without_workspace_never_enter():
    plan = plan_for(
        [issue(), issue(code="X-1", workspace="Other"), issue(code="Y-1", workspace="", project="")],
        names=("Acme", "Other"),
    )
    assert [r.code for r in ws(plan).inserts] == ["AAA-1"]
    assert [w.workspace for w in plan.workspaces] == ["Acme"]


def test_a_workspace_is_matched_after_strip_and_nfc_respecting_case():
    decomposed = "Cafe\u0301 Norte"
    plan = plan_for(
        [issue(workspace=f" {decomposed} ")], names=(f"{decomposed}  ",), profiles=("Caf\u00e9 Norte",)
    )
    w = ws(plan, "Caf\u00e9 Norte")
    assert len(w.inserts) == 1 and not w.blocked
    assert w.inserts[0].workspace == "Caf\u00e9 Norte"


def test_a_profile_that_matches_only_ignoring_case_is_blocked_with_a_typo_warning():
    plan = plan_for([issue(workspace="acme")], names=("acme",), profiles=("Acme",))
    w = ws(plan)
    assert w.blocked and w.inserts == [] and any("ignoring case" in x for x in w.warnings)


# ------------------------------------------------------------------ plan_sync: blocks
def test_repeated_project_and_code_blocks_that_workspace_only():
    plan = plan_for(
        [issue(), issue(title="twin"), issue(workspace="Beta", code="B-1")],
        names=("Acme", "Beta"), profiles=("Acme", "Beta"),
    )
    assert ws(plan).blocked and ws(plan).inserts == []
    assert "AAA-1" in ws(plan).reasons[0]
    assert not ws(plan, "Beta").blocked and len(ws(plan, "Beta").inserts) == 1


def test_the_same_code_in_different_projects_is_fine():
    plan = plan_for([issue(project="P1"), issue(project="P2")])
    assert not ws(plan).blocked and len(ws(plan).inserts) == 2


def test_an_empty_code_blocks():
    plan = plan_for([issue(code=" ")])
    assert ws(plan).blocked


def test_a_cancelled_duplicate_does_not_count():
    plan = plan_for([issue(), issue(title="twin", status="cancelled")])
    assert not ws(plan).blocked and len(ws(plan).inserts) == 1


def test_an_unknown_status_blocks():
    plan = plan_for([issue(status="paused")])
    assert ws(plan).blocked and "unknown task status" in ws(plan).reasons[0]


def test_a_workspace_missing_from_structure_is_blocked_and_deletes_nothing():
    plan = plan_for([], current=[row()], names=("Other",))
    w = ws(plan)
    assert w.blocked and w.deletes == [] and w.last_synced_at == at(5)
    assert "not in structure.json" in w.reasons[0]


def test_two_orbit_workspaces_with_the_same_name_are_blocked():
    plan = plan_for([issue()], names=("Acme", " Acme "))
    assert ws(plan).blocked and "2 workspaces" in ws(plan).reasons[0]


def test_a_blocked_workspace_does_not_stop_the_others():
    plan = plan_for(
        [issue(workspace="Beta", code="B-1")], names=("Beta",), profiles=("Acme", "Beta")
    )
    assert ws(plan, "Acme").blocked and not ws(plan, "Beta").blocked
    assert len(ws(plan, "Beta").inserts) == 1


# ------------------------------------------------------------------ plan_sync: sensitive
def test_a_sensitive_title_or_note_leaves_that_task_out_and_deletes_it_from_neon():
    issues = [
        issue(code="A-1", title="Rotate the API token"),
        issue(code="A-2", comments=[comment("[client] sent to boss@acme.com")]),
        issue(code="A-3", title="Fine"),
    ]
    plan = plan_for(issues, current=[row(code="A-1", title="Rotate the API token")])
    w = ws(plan)
    assert [r.code for r in w.inserts] == ["A-3"] and not w.blocked
    assert [r.code for r in w.deletes] == ["A-1"]
    hits = {h.code: h for h in w.sensitive}
    assert hits["A-1"].fields == ["title"] and hits["A-2"].fields == ["client_note"]
    assert not hits["A-1"].allowed
    assert "Rotate" not in json.dumps([h.__dict__ for h in w.sensitive])  # no values


def test_allow_sensitive_copies_only_that_task_in_that_workspace():
    issues = [issue(code="A-1", title="token refresh"), issue(code="A-2", title="token again")]
    plan = plan_for(issues, allow_sensitive=[("Acme", "Proj", "A-1")])
    w = ws(plan)
    assert [r.code for r in w.inserts] == ["A-1"]
    assert {h.code: h.allowed for h in w.sensitive} == {"A-1": True, "A-2": False}


def test_allow_sensitive_that_matches_nothing_warns():
    plan = plan_for([issue()], allow_sensitive=[("Acme", "Proj", "NOPE-1")])
    assert any("matched no sensitive task" in w for w in plan.warnings)


# ------------------------------------------------------------------ plan_sync: empty, shrink, purge
def test_an_empty_workspace_in_structure_with_rows_needs_allow_empty():
    plan = plan_for([], current=[row(), row(code="AAA-2")])
    assert ws(plan).blocked and "--allow-empty" in ws(plan).reasons[0]
    ok = plan_for([], current=[row(), row(code="AAA-2")], allow_empty=["Acme"])
    w = ws(ok)
    assert not w.blocked and len(w.deletes) == 2


def test_a_workspace_with_everything_cancelled_counts_as_empty():
    plan = plan_for([issue(status="cancelled")], current=[row()])
    assert ws(plan).blocked
    assert not ws(plan_for([issue(status="cancelled")], current=[row()], allow_empty=["Acme"])).blocked


def test_an_empty_workspace_with_no_rows_in_neon_needs_no_flag():
    plan = plan_for([], current=[])
    assert not ws(plan).blocked


def test_allow_empty_covers_the_big_shrink_when_the_result_is_empty():
    current = [row(code=f"A-{i}") for i in range(10)]
    plan = plan_for([], current=current, allow_empty=["Acme"])
    assert not ws(plan).blocked and len(ws(plan).deletes) == 10


def test_deleting_more_than_half_and_more_than_three_is_blocked_without_allow_shrink():
    current = [row(code=f"A-{i}") for i in range(10)]
    keep = [issue(code="A-0"), issue(code="A-1")]
    plan = plan_for(keep, current=current)
    assert ws(plan).blocked and "--allow-shrink" in ws(plan).reasons[0]
    assert len(ws(plan).deletes) == 8  # shown, not applied
    assert not ws(plan_for(keep, current=current, allow_shrink=["Acme"])).blocked


def test_the_shrink_guard_needs_both_conditions():
    # 3 deletes of 4: more than half but not more than 3
    small = [row(code=f"A-{i}") for i in range(4)]
    assert not ws(plan_for([issue(code="A-0")], current=small)).blocked
    # 4 deletes of 10: more than 3 but not more than half
    big = [row(code=f"A-{i}") for i in range(10)]
    assert not ws(plan_for([issue(code=f"A-{i}") for i in range(6)], current=big)).blocked


def test_purge_of_a_workspace_in_a_profile_is_an_error():
    with pytest.raises(PlanError):
        plan_for([], purge=["Acme"])
    with pytest.raises(PlanError):
        plan_for([], purge=["  Acme "])


def test_purge_plans_the_removal_of_a_workspace_outside_the_profiles():
    plan = plan_for(
        [], current=[row(workspace="Old"), row(workspace="Old", code="A-2")],
        profiles=("Acme",), purge=["Old"],
    )
    assert [(p.workspace, p.rows, p.in_neon) for p in plan.purges] == [("Old", 2, True)]
    assert not any("Neon has rows" in w for w in plan.warnings)


def test_neon_rows_of_workspaces_without_a_profile_are_reported():
    plan = plan_for([], current=[row(workspace="Old")], profiles=("Acme",), names=("Acme",))
    assert any("'Old'" in w and "--purge" in w for w in plan.warnings)


def test_snapshot_latest_is_the_latest_update_or_comment():
    plan = plan_for([issue(updated=iso(2), comments=[comment("hello", iso(8))])])
    assert plan.snapshot_latest == at(8) == ws(plan).snapshot_latest


def test_a_nul_in_a_title_or_note_blocks_that_workspace_only():
    for bad in (
        issue(title="bad\x00title"),
        issue(comments=[comment("[client] bad\x00note")]),
    ):
        plan = plan_for([bad, issue(workspace="Beta", code="B-1")],
                        names=("Acme", "Beta"), profiles=("Acme", "Beta"))
        assert ws(plan).blocked and ws(plan).reasons == ["NUL in a title or note"]
        assert not ws(plan, "Beta").blocked and ws(plan).inserts == []


def test_a_nul_in_a_note_that_is_not_the_winner_does_not_block():
    old_and_new = [comment("[client] bad\x00", iso(3), "a"), comment("[client] fine", iso(5), "b")]
    assert not ws(plan_for([issue(comments=old_and_new)])).blocked


def test_no_profile_with_orbit_workspace_warns_unless_purging():
    plan = plan_for([issue()], profiles=())
    assert "no profile has orbit_workspace: nothing to sync" in plan.warnings
    purge_plan = plan_for([issue()], profiles=(), purge=["Old"])
    assert not any("nothing to sync" in w for w in purge_plan.warnings)
    assert not any("nothing to sync" in w for w in plan_for([issue()]).warnings)


# ------------------------------------------------------------------ plan_sync: only noted tasks
NOT_NOTED = {
    "no comments": [],
    "unmarked comments": [comment("internal"), comment("see [client] later")],
    "withdrawn note": [comment("[client] old", iso(3)), comment("[client]", iso(5))],
}


@pytest.mark.parametrize("comments", NOT_NOTED.values(), ids=NOT_NOTED.keys())
def test_a_task_without_a_note_in_force_is_not_copied(comments):
    plan = plan_for([issue(comments=comments), issue(code="AAA-2")])
    w = ws(plan)
    assert [r.code for r in w.inserts] == ["AAA-2"] and not w.blocked
    assert [(r.code, r.client_note) for r in w.no_note] == [("AAA-1", None)]


@pytest.mark.parametrize("comments", NOT_NOTED.values(), ids=NOT_NOTED.keys())
def test_a_row_in_neon_whose_task_lost_the_note_is_deleted(comments):
    plan = plan_for(
        [issue(comments=comments), issue(code="AAA-2")], current=[row(), row(code="AAA-2")]
    )
    w = ws(plan)
    assert [r.code for r in w.deletes] == ["AAA-1"] and w.unchanged == 1 and not w.blocked


def test_a_withdrawn_note_is_still_warned_about():
    plan = plan_for([issue(comments=NOT_NOTED["withdrawn note"])])
    assert any("AAA-1" in x and "note withdrawn" in x for x in ws(plan).warnings)


def test_tasks_that_lose_their_note_count_for_the_shrink_guard():
    current = [row(code=f"A-{i}") for i in range(6)]
    issues = [issue(code="A-0")] + [issue(code=f"A-{i}", comments=()) for i in range(1, 6)]
    w = ws(plan_for(issues, current=current))
    assert w.blocked and len(w.deletes) == 5 and "--allow-shrink" in w.reasons[0]


@pytest.mark.parametrize(
    "bad",
    [
        [issue(code="B-1", comments=()), issue(code="B-1", comments=())],
        [issue(code="AAA-1", comments=())],  # same key as the noted task
        [issue(code=" ", comments=())],
        [issue(code="B-1", title="Rotate the API token", comments=())],
        [issue(code="B-1", title="bad\x00title", comments=())],
        [issue(code="B-1", status="paused", comments=())],
    ],
    ids=["repeated code", "code of a noted task", "empty code", "sensitive", "NUL", "status"],
)
def test_a_task_without_a_note_never_blocks_or_warns(bad):
    w = ws(plan_for([issue(), *bad]))
    assert not w.blocked and w.reasons == [] and w.warnings == [] and w.sensitive == []
    assert [r.code for r in w.inserts] == ["AAA-1"] and len(w.no_note) == len(bad)


def test_a_workspace_with_no_notes_and_no_rows_has_no_changes_and_is_not_blocked():
    w = ws(plan_for([issue(comments=()), issue(code="AAA-2", comments=())]))
    assert not w.blocked and (w.inserts, w.updates, w.deletes, w.unchanged) == ([], [], [], 0)
    assert len(w.no_note) == 2


def test_a_workspace_with_no_notes_and_rows_needs_allow_empty():
    issues, current = [issue(comments=())], [row()]
    w = ws(plan_for(issues, current=current))
    assert w.blocked and "no task has a [client] note" in w.reasons[0]
    assert "--allow-empty" in w.reasons[0] and "sensitive" not in w.reasons[0]
    allowed = ws(plan_for(issues, current=current, allow_empty=["Acme"]))
    assert not allowed.blocked and len(allowed.deletes) == 1


def test_all_notes_sensitive_blocks_with_its_own_reason_and_writes_nothing():
    issues = [issue(comments=[comment("[client] the password is x")])]
    w = ws(plan_for(issues, current=[row()]))
    assert w.blocked and "1 task(s) with a [client] note" in w.reasons[0]
    assert "sensitive text" in w.reasons[0] and "--allow-sensitive" in w.reasons[0]
    assert "--allow-empty" not in w.reasons[0] and "lost their note" not in w.reasons[0]


def test_the_sensitive_reason_counts_the_rows_of_tasks_that_lost_the_note():
    issues = [
        issue(code="A-1", title="token refresh"),
        issue(code="A-2", comments=()),
        issue(code="A-3", comments=()),
        issue(code="A-4", comments=()),  # never was in Neon
    ]
    w = ws(plan_for(issues, current=[row(code=f"A-{i}") for i in (1, 2, 3)]))
    assert w.blocked and "2 row(s) in Neon are of tasks that lost their note" in w.reasons[0]
    assert "stay published" in w.reasons[0]


def test_a_cancelled_task_without_a_note_is_not_listed_as_not_copied():
    w = ws(plan_for([issue(status="cancelled", comments=())]))
    assert w.no_note == []


def test_tasks_that_are_not_copied_are_outside_the_hash():
    alone = plan_for([issue()])
    with_more = plan_for([issue(), issue(code="AAA-2", comments=())])
    assert so.plan_hash(alone, H) == so.plan_hash(with_more, H)
    data = json.loads(so.render_json(with_more, H))
    assert [r["code"] for r in data["workspaces"][0]["no_note"]] == ["AAA-2"]


# ------------------------------------------------------------------ hash
def test_the_hash_is_stable_and_changes_with_the_plan():
    issues = [issue(comments=[comment("[client] a")])]
    a, b = plan_for(issues), plan_for(copy.deepcopy(issues))
    assert so.plan_hash(a, H) == so.plan_hash(b, H) and len(so.plan_hash(a, H)) == 16
    other = plan_for([issue(comments=[comment("[client] b")])])
    assert so.plan_hash(other, H) != so.plan_hash(a, H)


def test_the_hash_covers_the_flags_that_change_the_plan():
    current = [row(code=f"A-{i}") for i in range(10)]
    keep = [issue(code="A-0")]
    assert so.plan_hash(plan_for(keep, current=current), H) != so.plan_hash(
        plan_for(keep, current=current, allow_shrink=["Acme"]), H
    )


def test_the_hash_includes_the_destination_host():
    plan = plan_for([issue()])
    assert so.plan_hash(plan, "ep-a.neon.tech") != so.plan_hash(plan, "ep-b.neon.tech")


@pytest.mark.parametrize(
    "variant",
    [
        {"title": "Other title"},
        {"status": "todo"},
        {"priority": 4},
        {"note": "other note"},
        {"note_at": at(9)},
        {"updated": at(9)},
    ],
)
def test_changing_one_field_of_a_row_to_update_changes_the_hash(variant):
    def plan_with(**changes):
        fields = {"title": "T", "status": "done", "priority": 1, "note": "n",
                  "note_at": at(3), "updated": at(2), **changes}
        mine = issue(
            title=fields["title"], status=fields["status"], priority=fields["priority"],
            updated=fields["updated"].strftime("%Y-%m-%dT%H:%M:%SZ"),
            comments=[comment(f"[client] {fields['note']}",
                              fields["note_at"].strftime("%Y-%m-%dT%H:%M:%SZ"))],
        )
        # Neon has an older version of the same task, so it is an update
        plan = plan_for([mine], current=[row(title="OLD", note="old", priority=0)])
        assert len(ws(plan).updates) == 1
        return so.plan_hash(plan, H)

    assert plan_with(**variant) != plan_with()


@pytest.mark.parametrize(
    "variant",
    [
        {"title": "Other title"},
        {"status": "todo"},
        {"priority": 4},
        {"note": "other note"},
        {"note_at": at(9)},
        {"updated": at(9)},
    ],
)
def test_changing_one_field_of_a_row_to_delete_changes_the_hash(variant):
    def plan_with(**changes):
        fields = {"title": "T", "status": "done", "priority": 1, "note": "n",
                  "note_at": at(3), "updated": at(2), **changes}
        gone = row(code="GONE-1", title=fields["title"], status=fields["status"],
                   priority=fields["priority"], note=fields["note"],
                   note_at=fields["note_at"], updated=fields["updated"])
        plan = plan_for([issue()], current=[row(), gone])
        assert len(ws(plan).deletes) == 1
        return so.plan_hash(plan, H)

    assert plan_with(**variant) != plan_with()


def test_the_hash_ignores_the_dates_that_are_only_for_display():
    a = plan_for([issue()], sync={"Acme": at(5)})
    b = plan_for([issue()], sync={"Acme": at(20)})
    assert so.plan_hash(a, H) == so.plan_hash(b, H)


# ------------------------------------------------------------------ render
def test_the_text_summary_has_the_key_notes_hash_and_no_secrets():
    plan = plan_for(
        [issue(title="Fix login", comments=[comment("[client] Login fixed on Monday.")]),
         issue(code="AAA-2", title="Without note", comments=())],
    )
    text = so.render_text(plan, "ep-cool-123.us-east-2.aws.neon.tech", pending_inbox=2)
    assert 'Workspace "Acme"' in text and "Login fixed on Monday." in text
    assert "Not copied: no [client] note\n  - Without note  (done)" in text
    assert "Inserted 1, updated 0, deleted 0" in text
    assert "ep-cool-123" in text and so.plan_hash(plan, "ep-cool-123.us-east-2.aws.neon.tech") in text
    assert "Inbox has 2 file" in text and "Orbit has to be open" in text
    assert "PRIVATE" not in text and "SUPER-SECRET" not in text


def test_the_text_summary_shows_each_workspace_hash_under_its_header():
    plan = plan_for([issue(), issue(workspace="Beta", code="B-1")],
                    names=("Acme", "Beta"), profiles=("Acme", "Beta"))
    lines = so.render_text(plan, "h.neon.tech").splitlines()
    for name, digest in so.workspace_hashes(plan).items():
        header = lines.index(f'== Workspace "{name}" ==')
        assert lines[header + 1] == f"Workspace hash: {digest}"


def test_the_text_summary_lists_blocked_workspaces_with_their_last_sync():
    plan = plan_for([], current=[row()], names=("Other",))
    text = so.render_text(plan, "h.neon.tech")
    assert "BLOCKED" in text and iso(5) in text


def test_the_json_summary_has_the_documented_shape():
    plan = plan_for([issue(comments=[comment("[client] ok")])], current=[row(code="OLD-1")])
    data = json.loads(so.render_json(plan, "h.neon.tech", pending_inbox=1))
    assert data["hash"] == so.plan_hash(plan, "h.neon.tech") and data["pending_inbox"] == 1
    (w,) = data["workspaces"]
    assert w["workspace"] == "Acme" and w["counts"] == {"insert": 1, "update": 0, "delete": 1, "unchanged": 0}
    assert w["inserts"][0]["client_note"] == "ok" and w["deletes"][0]["code"] == "OLD-1"
    assert w["hash"] == so.workspace_hashes(plan)["Acme"]
    assert set(data) == {"host", "hash", "pending_inbox", "snapshot_latest", "warnings", "purges", "workspaces"}


# ------------------------------------------------------------------ hosts
@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:PW-LEAK@db.example.com/x",
        "postgresql://u:PW-LEAK@ep-a-pooler.us-east-2.aws.neon.tech/x",
        "postgresql://u:PW-LEAK@evil.neon.tech.evil.io/x",
        "postgresql://u:PW-LEAK@ep-a.neon.tech/x?host=evil.com",
        "postgresql://u:PW-LEAK@ep-a.neon.tech/x?hostaddr=10.0.0.1",
        "postgresql://u:PW-LEAK@ep-a.neon.tech,evil.com/x",
        "postgresql://u:PW-LEAK@/x",
        "not a url PW-LEAK",
    ],
)
def test_hosts_that_are_not_direct_neon_are_rejected_without_echoing_the_url(url):
    with pytest.raises(SyncError) as error:
        so.neon_host(url)
    assert "PW-LEAK" not in str(error.value)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:pa@ss@ep-a.us-east-2.aws.neon.tech/db?sslmode=require",
        "postgresql://u:PW-LEAK@ep_a.neon.tech/db?sslmode=require",
    ],
)
def test_an_invalid_host_is_rejected_after_parsing_without_repeating_it(url):
    with pytest.raises(SyncError) as error:
        so.neon_host(url)
    message = str(error.value)
    assert "invalid host" in message
    assert "ss@" not in message and "PW-LEAK" not in message and "neon.tech" not in message


def test_rejection_messages_do_not_repeat_the_host():
    for url in ("postgresql://u:p@evil.example.com/x?sslmode=require",
                "postgresql://u:p@ep-a-pooler.neon.tech/x?sslmode=require"):
        with pytest.raises(SyncError) as error:
            so.neon_host(url)
        assert "evil" not in str(error.value) and "pooler" not in str(error.value).replace(
            "pooled", ""
        )


@pytest.mark.parametrize(
    "query", ["", "?sslmode=disable", "?sslmode=prefer", "?sslmode=allow", "?sslmode="]
)
def test_sslmode_is_required(query):
    with pytest.raises(SyncError, match="needs sslmode=require"):
        so.neon_host(f"postgresql://u:PW-LEAK@ep-a.neon.tech/db{query}")


@pytest.mark.parametrize("mode", ["require", "verify-ca", "verify-full"])
def test_the_strong_sslmodes_are_accepted(mode):
    assert so.neon_host(f"postgresql://u:p@ep-a.neon.tech/db?sslmode={mode}") == "ep-a.neon.tech"


def test_pghostaddr_in_the_environment_is_rejected(monkeypatch):
    monkeypatch.setenv("PGHOSTADDR", "10.0.0.1")
    with pytest.raises(SyncError, match="PGHOSTADDR"):
        so.neon_host(URL)


def test_a_direct_neon_host_is_accepted_and_only_the_host_comes_back():
    assert so.neon_host(URL) == "ep-cool-123.us-east-2.aws.neon.tech"


# ------------------------------------------------------------------ the fake database
class FakeDB:
    """A tiny in-memory stand-in for the two tables, driven through the same SQL strings."""

    def __init__(self, tasks=(), sync=None):
        self.tasks = {(r.workspace, r.project, r.code): r for r in tasks}
        self.sync = dict(sync if sync is not None else {r.workspace: at(5) for r in tasks})
        self.log = []  # (event, ...)
        self.urls = []
        self.fail_on_workspace = set()
        self.connections = []

    def connect(self, url, read_only):
        self.urls.append(url)
        conn = FakeConnection(self, read_only)
        self.connections.append(conn)
        return conn

    def written(self, kind=None):
        return [e for e in self.log if e[0] in ("sync", "upsert", "delete", "purge")
                and (kind is None or e[0] == kind)]


class FakeConnection:
    def __init__(self, db, read_only):
        self.db, self.read_only, self.closed = db, read_only, False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True

    def cursor(self):
        return FakeCursor(self.db, self)

    @contextmanager
    def transaction(self):
        before = (dict(self.db.tasks), dict(self.db.sync))
        self.db.log.append(("begin",))
        try:
            yield
        except BaseException:
            self.db.tasks, self.db.sync = before
            self.db.log.append(("rollback",))
            raise
        self.db.log.append(("commit",))


class FakeCursor:
    def __init__(self, db, conn):
        self.db, self.conn, self.result = db, conn, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def fetchall(self):
        return self.result

    def execute(self, sql, params=None):
        db = self.db
        if sql == so.READ_TASKS_SQL:
            wanted = set(params[0])
            self.result = [
                (r.workspace, r.project, r.code, r.title, r.status, r.priority, r.client_note,
                 r.client_note_at, r.created_at, r.updated_at)
                for r in db.tasks.values() if r.workspace in wanted
            ]
        elif sql == so.READ_SYNC_SQL:
            self.result = list(db.sync.items())
        elif sql == so.UPSERT_SYNC_SQL:
            assert not self.conn.read_only
            if params[0] in db.fail_on_workspace:
                raise RuntimeError("boom with postgresql://u:PW-LEAK@host/db")
            db.log.append(("sync", params[0]))
            db.sync[params[0]] = at(20)
        elif sql == so.PURGE_SQL:
            db.log.append(("purge", params[0]))
            db.sync.pop(params[0], None)
            db.tasks = {k: v for k, v in db.tasks.items() if k[0] != params[0]}
        else:  # pragma: no cover
            raise AssertionError(f"unexpected SQL: {sql}")

    def executemany(self, sql, seq):
        db = self.db
        assert not self.conn.read_only
        for params in seq:
            if sql == so.UPSERT_TASK_SQL:
                assert params[0] in db.sync, "client_sync row must exist first (foreign key)"
                db.log.append(("upsert", params[0], params[1], params[2]))
                db.tasks[(params[0], params[1], params[2])] = Row(*params)
            elif sql == so.DELETE_TASK_SQL:
                db.log.append(("delete", *params))
                db.tasks.pop(tuple(params), None)
            else:  # pragma: no cover
                raise AssertionError(f"unexpected SQL: {sql}")


# ------------------------------------------------------------------ files and environment
def write_export(base, issues, *names):
    export = base / "Export"
    export.mkdir(parents=True, exist_ok=True)
    (export / "issues.json").write_text(json.dumps(issues), encoding="utf-8")
    (export / "structure.json").write_text(json.dumps(structure(*names)), encoding="utf-8")
    return export


@pytest.fixture
def env(monkeypatch, tmp_path):
    def setup(issues, names=("Acme",), profiles=("Acme",)):
        export = write_export(tmp_path, issues, *names)
        monkeypatch.setenv("CLIENT_HISTORY_OWNER_URL", URL)
        monkeypatch.setenv("ORBIT_EXPORT_PATH", str(export))
        monkeypatch.setenv(
            "CLIENTS_JSON",
            json.dumps([{"name": f"C{i}", "language": "English", "tone": "t", "orbit_workspace": p}
                        for i, p in enumerate(profiles)]),
        )
        return export

    return setup


def run(db, *args, capsys):
    code = so.main(list(args), connect=db.connect)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def digest_of(db, *args, capsys):
    code, out, _ = run(db, "--json", *args, capsys=capsys)
    return json.loads(out)["hash"]


ISSUES = [
    issue(code="AAA-1", comments=[comment("[client] Login fixed.", iso(4))]),
    issue(code="AAA-2", title="Second"),
]


# ------------------------------------------------------------------ main: dry run and --yes
def test_without_yes_it_reads_but_never_writes(env, capsys):
    env(ISSUES)
    db = FakeDB()
    code, out, err = run(db, capsys=capsys)
    assert code == 0 and "Inserted 2" in out and "Plan hash:" in out
    assert db.written() == [] and len(db.connections) == 1 and db.connections[0].read_only
    assert db.tasks == {}


def test_dry_run_with_a_hash_is_an_error_and_touches_nothing(env, capsys):
    env(ISSUES)
    db = FakeDB()
    code, out, err = run(db, "--dry-run", "--yes", "abc", capsys=capsys)
    assert code == 1 and "can't go together" in err and db.connections == []


def test_the_url_and_password_are_never_printed(env, capsys):
    env(ISSUES)
    db = FakeDB()
    digest = digest_of(db, capsys=capsys)
    for args in ([], ["--json"], ["--yes", digest], ["--yes", "wrong"]):
        _, out, err = run(db, *args, capsys=capsys)
        assert "SUPER-SECRET-PW" not in out + err and "owner:" not in out + err
        assert "postgresql://" not in out + err


def test_yes_with_the_reviewed_hash_writes_in_the_right_order_one_transaction_per_workspace(env, capsys):
    env(ISSUES)
    db = FakeDB(tasks=[row(code="OLD-9")])
    digest = digest_of(db, capsys=capsys)
    db.log.clear()
    code, out, err = run(db, "--yes", digest, capsys=capsys)
    assert code == 0
    assert db.log == [
        ("begin",), ("sync", "Acme"),
        ("upsert", "Acme", "Proj", "AAA-1"), ("upsert", "Acme", "Proj", "AAA-2"),
        ("delete", "Acme", "Proj", "OLD-9"), ("commit",),
    ]
    assert not db.connections[-1].read_only
    assert {k[2] for k in db.tasks} == {"AAA-1", "AAA-2"}
    assert db.tasks[("Acme", "Proj", "AAA-1")].client_note == "Login fixed."
    assert db.sync["Acme"] == at(20)


def test_a_second_run_writes_no_tasks_and_still_refreshes_synced_at(env, capsys):
    env(ISSUES)
    db = FakeDB()
    run(db, "--yes", digest_of(db, capsys=capsys), capsys=capsys)
    db.log.clear()
    digest = digest_of(db, capsys=capsys)
    code, out, _ = run(db, "--yes", digest, capsys=capsys)
    assert code == 0 and "Inserted 0, updated 0, deleted 0, unchanged 2" in out
    assert db.written() == [("sync", "Acme")]


def test_a_stale_hash_aborts_without_writing_and_says_what_changed(env, capsys):
    env(ISSUES)
    db = FakeDB()
    code, out, err = run(db, "--yes", "0123456789abcdef", capsys=capsys)
    assert code == 1 and "Aborted, nothing written" in err and '"Acme"' in err
    assert db.written() == [] and len(db.connections) == 1  # never opened a write connection


def test_the_flags_change_the_hash_so_they_must_be_repeated(env, capsys):
    env([issue(code="A-0")])
    db = FakeDB(tasks=[row(code=f"A-{i}") for i in range(10)])
    plain = digest_of(db, capsys=capsys)
    flagged = digest_of(db, "--allow-shrink", "Acme", capsys=capsys)
    assert plain != flagged
    code, _, err = run(db, "--yes", plain, "--allow-shrink", "Acme", capsys=capsys)
    assert code == 1 and db.written() == []


def test_pending_inbox_files_block_the_write_unless_allowed(env, capsys, tmp_path):
    env(ISSUES)
    inbox = tmp_path / "Inbox"
    (inbox / "Failed").mkdir(parents=True)
    (inbox / "order.json").write_text("{}")
    db = FakeDB()
    digest = digest_of(db, capsys=capsys)
    code, out, err = run(db, "--yes", digest, capsys=capsys)
    assert code == 1 and "Inbox" in err and db.written() == []
    code, out, err = run(db, "--yes", digest, "--allow-pending-inbox", capsys=capsys)
    assert code == 0 and db.written()


def test_files_in_inbox_failed_also_count(tmp_path):
    export = write_export(tmp_path, [], "Acme")
    assert so.count_pending_inbox(str(export)) == 0
    (tmp_path / "Inbox" / "Failed").mkdir(parents=True)
    (tmp_path / "Inbox" / "Failed" / "bad.json").write_text("{}")
    (tmp_path / "Inbox" / ".DS_Store").write_text("x")
    assert so.count_pending_inbox(str(export)) == 1


def test_inbox_counts_json_files_like_orbits_importer(tmp_path):
    export = write_export(tmp_path, [], "Acme")
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / ".x.json").write_text("{}")  # hidden: doesn't count
    (inbox / "note.txt").write_text("x")  # not .json: doesn't count
    (inbox / "sub.json").mkdir()  # not a regular file: doesn't count
    assert so.count_pending_inbox(str(export)) == 0
    (inbox / "X.JSON").write_text("{}")  # extension in any case counts
    (inbox / "a.json").write_text("{}")
    assert so.count_pending_inbox(str(export)) == 2
    failed = inbox / "Failed"
    failed.mkdir()
    (failed / "whatever.txt").write_text("x")  # Failed: any visible file
    (failed / ".hidden").write_text("x")
    assert so.count_pending_inbox(str(export)) == 3


def test_a_blocked_workspace_gives_exit_2_and_the_rest_is_applied(env, capsys):
    env([issue(), issue(title="twin"), issue(workspace="Beta", code="B-1")],
        names=("Acme", "Beta"), profiles=("Acme", "Beta"))
    db = FakeDB()
    code, out, _ = run(db, capsys=capsys)
    assert code == 2 and "BLOCKED" in out
    digest = digest_of(db, capsys=capsys)
    code, _, _ = run(db, "--yes", digest, capsys=capsys)
    assert code == 2
    assert set(db.sync) == {"Beta"} and {k[2] for k in db.tasks} == {"B-1"}


def test_a_failing_workspace_is_rolled_back_the_others_go_on_and_exit_is_1(env, capsys):
    env([issue(), issue(workspace="Beta", code="B-1")], names=("Acme", "Beta"), profiles=("Acme", "Beta"))
    db = FakeDB()
    digest = digest_of(db, capsys=capsys)
    db.fail_on_workspace = {"Acme"}
    code, out, err = run(db, "--yes", digest, capsys=capsys)
    assert code == 1
    assert ("rollback",) in db.log
    assert set(db.sync) == {"Beta"} and {k[0] for k in db.tasks} == {"Beta"}
    assert "RuntimeError" in err and "PW-LEAK" not in err + out and "boom" not in err + out


def test_a_workspace_with_no_notes_only_writes_its_sync_row(env, capsys):
    env([issue(comments=())])
    db = FakeDB()
    code, _, _ = run(db, "--yes", digest_of(db, capsys=capsys), capsys=capsys)
    assert code == 0 and db.written() == [("sync", "Acme")] and db.tasks == {}


def test_withdrawing_a_note_deletes_the_task_from_neon(env, capsys):
    env([issue(comments=NOT_NOTED["withdrawn note"]), issue(code="AAA-2")])
    db = FakeDB(tasks=[row(code="AAA-1"), row(code="AAA-2")])
    run(db, "--yes", digest_of(db, capsys=capsys), capsys=capsys)
    assert {k[2] for k in db.tasks} == {"AAA-2"}


def test_cancelling_a_task_in_orbit_deletes_it_from_neon(env, capsys):
    env([issue(code="AAA-1", status="cancelled"), issue(code="AAA-2")])
    db = FakeDB(tasks=[row(code="AAA-1"), row(code="AAA-2", title="A task")])
    run(db, "--yes", digest_of(db, capsys=capsys), capsys=capsys)
    assert {k[2] for k in db.tasks} == {"AAA-2"}


def test_a_shrinking_workspace_is_blocked_without_allow_shrink(env, capsys):
    env([issue(code="A-0")])
    db = FakeDB(tasks=[row(code=f"A-{i}") for i in range(10)])
    code, out, _ = run(db, capsys=capsys)
    assert code == 2 and "--allow-shrink" in out
    run(db, "--yes", digest_of(db, capsys=capsys), capsys=capsys)
    assert len(db.tasks) == 10  # nothing applied
    flags = ["--allow-shrink", "Acme"]
    run(db, "--yes", digest_of(db, *flags, capsys=capsys), *flags, capsys=capsys)
    assert len(db.tasks) == 1


def test_allow_empty_empties_the_workspace_and_refreshes_its_sync_row(env, capsys):
    env([], names=("Acme",))
    db = FakeDB(tasks=[row(code="A-1"), row(code="A-2")])
    code, _, _ = run(db, capsys=capsys)
    assert code == 2
    flags = ["--allow-empty", "Acme"]
    code, _, _ = run(db, "--yes", digest_of(db, *flags, capsys=capsys), *flags, capsys=capsys)
    assert code == 0 and db.tasks == {} and db.sync["Acme"] == at(20)


def test_purge_deletes_the_workspace_and_its_sync_row(env, capsys):
    env([issue()], profiles=("Acme",))
    db = FakeDB(tasks=[row(workspace="Old", code="X-1"), row(workspace="Old", code="X-2")])
    flags = ["--purge", "Old"]
    code, out, _ = run(db, *flags, capsys=capsys)
    assert code == 0 and "Purge" in out and "deletes 2 row" in out
    run(db, "--yes", digest_of(db, *flags, capsys=capsys), *flags, capsys=capsys)
    assert "Old" not in db.sync and all(k[0] != "Old" for k in db.tasks)
    assert ("purge", "Old") in db.log


def test_purging_a_workspace_that_is_still_in_a_profile_is_an_error(env, capsys):
    env([issue()])
    db = FakeDB()
    code, out, err = run(db, "--purge", "Acme", capsys=capsys)
    assert code == 1 and "profile" in err and db.written() == []


def test_allow_sensitive_flag_takes_three_separate_arguments(env, capsys):
    env([issue(code="A-1", title="token refresh")])
    db = FakeDB()
    _, out, _ = run(db, capsys=capsys)
    assert "LEFT OUT" in out and "Inserted 0" in out
    flags = ["--allow-sensitive", "Acme", "Proj", "A-1"]
    run(db, "--yes", digest_of(db, *flags, capsys=capsys), *flags, capsys=capsys)
    assert {k[2] for k in db.tasks} == {"A-1"}


def test_the_json_flag_prints_only_json(env, capsys):
    env(ISSUES)
    db = FakeDB()
    code, out, _ = run(db, "--json", capsys=capsys)
    assert code == 0 and json.loads(out)["workspaces"][0]["workspace"] == "Acme"


# ------------------------------------------------------------------ main: configuration errors
def test_missing_or_empty_variables_are_clear_errors(env, monkeypatch, capsys):
    env(ISSUES)
    db = FakeDB()
    monkeypatch.setenv("ORBIT_EXPORT_PATH", "")
    code, _, err = run(db, capsys=capsys)
    assert code == 1 and "ORBIT_EXPORT_PATH" in err
    monkeypatch.delenv("ORBIT_EXPORT_PATH")
    assert run(db, capsys=capsys)[0] == 1
    monkeypatch.setenv("CLIENT_HISTORY_OWNER_URL", "  ")
    code, _, err = run(db, capsys=capsys)
    assert code == 1 and "CLIENT_HISTORY_OWNER_URL" in err
    monkeypatch.delenv("CLIENT_HISTORY_OWNER_URL")
    assert run(db, capsys=capsys)[0] == 1
    assert db.connections == []


def test_a_non_neon_host_is_refused_before_any_connection(env, monkeypatch, capsys):
    env(ISSUES)
    monkeypatch.setenv("CLIENT_HISTORY_OWNER_URL", "postgresql://u:PW-LEAK@db.example.com/x")
    db = FakeDB()
    code, out, err = run(db, capsys=capsys)
    assert code == 1 and "not a Neon host" in err and "PW-LEAK" not in out + err
    assert db.connections == []


def test_missing_export_files_are_a_clear_error(env, capsys, tmp_path):
    export = env(ISSUES)
    (export / "structure.json").unlink()
    code, _, err = run(FakeDB(), capsys=capsys)
    assert code == 1 and "structure.json not found" in err


def test_an_export_without_comments_stops_the_whole_run(env, capsys):
    bad = issue()
    del bad["comments"]
    env([bad])
    db = FakeDB()
    code, _, err = run(db, capsys=capsys)
    assert code == 1 and "without comments" in err and db.connections == []


def test_a_tilde_in_the_export_path_is_expanded(env, monkeypatch, capsys, tmp_path):
    export = env(ISSUES)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ORBIT_EXPORT_PATH", "~/Export")
    code, out, _ = run(FakeDB(), capsys=capsys)
    assert code == 0 and "Inserted 2" in out


def test_invalid_profiles_are_a_clear_error_without_values(env, monkeypatch, capsys):
    env(ISSUES)
    monkeypatch.setenv("CLIENTS_JSON", json.dumps([{"name": "SECRET-NAME"}]))
    code, _, err = run(FakeDB(), capsys=capsys)
    assert code == 1 and "invalid client profiles" in err and "SECRET-NAME" not in err


def test_a_read_failure_names_the_host_and_the_exception_type_only(env, capsys):
    env(ISSUES)

    def broken(url, read_only):
        raise ConnectionError(f"could not connect to {URL}")

    code = so.main([], connect=broken)
    err = capsys.readouterr().err
    assert code == 1 and "ConnectionError" in err and "ep-cool-123" in err
    assert "SUPER-SECRET-PW" not in err


def test_a_hash_from_another_host_aborts_without_writing(env, monkeypatch, capsys):
    env(ISSUES)
    db = FakeDB()
    digest = digest_of(db, capsys=capsys)  # reviewed against the host of URL
    monkeypatch.setenv(
        "CLIENT_HISTORY_OWNER_URL",
        "postgresql://owner:SUPER-SECRET-PW@ep-other-456.us-east-2.aws.neon.tech/neondb?sslmode=require",
    )
    code, out, err = run(db, "--yes", digest, capsys=capsys)
    assert code == 1 and "Aborted, nothing written" in err
    assert db.written() == [] and all(c.read_only for c in db.connections)


@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_an_empty_yes_aborts_as_a_wrong_hash_instead_of_a_silent_dry_run(env, capsys, extra):
    env(ISSUES)
    db = FakeDB()
    code, out, err = run(db, "--yes", "", *extra, capsys=capsys)
    assert code == 1 and "Aborted, nothing written" in err
    assert db.written() == [] and all(c.read_only for c in db.connections)


def test_dry_run_with_an_empty_yes_is_still_the_contradiction_error(env, capsys):
    env(ISSUES)
    db = FakeDB()
    code, _, err = run(db, "--dry-run", "--yes", "", capsys=capsys)
    assert code == 1 and "can't go together" in err and db.connections == []


def test_abbreviated_options_are_not_accepted(env, capsys):
    env(ISSUES)
    db = FakeDB()
    with pytest.raises(SystemExit) as stop:
        so.main(["--dry"], connect=db.connect)
    assert stop.value.code == 2 and db.connections == []
    with pytest.raises(SystemExit):
        so.main(["--purg", "X"], connect=db.connect)


def test_the_read_connection_is_repeatable_read_and_read_only(monkeypatch):
    import psycopg

    class Fake:
        def __init__(self):
            self.order = []

        def __setattr__(self, name, value):
            if name != "order":
                self.order.append((name, value))
            object.__setattr__(self, name, value)

    fake = Fake()
    monkeypatch.setattr(psycopg, "connect", lambda url, **kw: fake)
    conn = so.open_connection(URL, read_only=True)
    assert conn.isolation_level == psycopg.IsolationLevel.REPEATABLE_READ and conn.read_only is True
    assert [n for n, _ in fake.order] == ["isolation_level", "read_only"]


def test_a_write_connection_failure_with_the_url_in_the_message_prints_no_url(env, capsys):
    env(ISSUES)
    db = FakeDB()
    digest = digest_of(db, capsys=capsys)

    def connect(url, read_only):
        if read_only:
            return db.connect(url, read_only)
        raise ConnectionError(f"could not connect to {URL}")

    code = so.main(["--yes", digest], connect=connect)
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert code == 1 and "ConnectionError" in captured.err and "ep-cool-123" in captured.err
    assert "SUPER-SECRET-PW" not in text and "postgresql://" not in text and "owner:" not in text
    assert db.written() == []


def test_json_together_with_yes_prints_only_json_and_writes(env, capsys):
    env(ISSUES)
    db = FakeDB()
    digest = digest_of(db, capsys=capsys)
    code, out, err = run(db, "--json", "--yes", digest, capsys=capsys)
    assert code == 0 and json.loads(out)["hash"] == digest
    assert {k[2] for k in db.tasks} == {"AAA-1", "AAA-2"} and db.sync["Acme"] == at(20)


def test_purging_an_absent_workspace_warns_and_changes_nothing_else(env, capsys):
    env(ISSUES)
    db = FakeDB(tasks=[row(code="AAA-1", title="A task")])
    flags = ["--purge", "Ghost"]
    code, out, _ = run(db, *flags, capsys=capsys)
    assert code == 0 and "nothing in Neon for that workspace" in out
    assert "Purge \"Ghost\": deletes 0 row(s)" in out
    code, _, _ = run(db, "--yes", digest_of(db, *flags, capsys=capsys), *flags, capsys=capsys)
    assert code == 0 and "Acme" in db.sync and ("AAA-1" in {k[2] for k in db.tasks})
    assert "Ghost" not in db.sync


def test_allow_empty_for_a_workspace_missing_from_structure_still_blocks_and_deletes_nothing(env, capsys):
    env([], names=("Other",))  # structure.json has no "Acme"
    db = FakeDB(tasks=[row(code="A-1"), row(code="A-2")])
    flags = ["--allow-empty", "Acme"]
    code, out, _ = run(db, *flags, capsys=capsys)
    assert code == 2 and "not in structure.json" in out
    code, _, _ = run(db, "--yes", digest_of(db, *flags, capsys=capsys), *flags, capsys=capsys)
    assert code == 2 and len(db.tasks) == 2 and db.written() == []


def test_no_profile_with_orbit_workspace_warns_in_the_summary(env, capsys):
    env(ISSUES, profiles=())
    code, out, _ = run(FakeDB(), capsys=capsys)
    assert code == 0 and "no profile has orbit_workspace: nothing to sync" in out


def test_whitespace_around_the_export_path_is_ignored(env, monkeypatch, capsys):
    export = env(ISSUES)
    monkeypatch.setenv("ORBIT_EXPORT_PATH", f"  {export} \n")
    code, out, _ = run(FakeDB(), capsys=capsys)
    assert code == 0 and "Inserted 2" in out


def test_a_nul_in_a_title_blocks_the_workspace_end_to_end(env, capsys):
    env([issue(title="bad\x00")])
    db = FakeDB()
    code, out, _ = run(db, capsys=capsys)
    assert code == 2 and "NUL in a title or note" in out


def test_help_works(capsys):
    with pytest.raises(SystemExit) as stop:
        so.main(["--help"])
    assert stop.value.code == 0
    assert "--allow-sensitive" in capsys.readouterr().out

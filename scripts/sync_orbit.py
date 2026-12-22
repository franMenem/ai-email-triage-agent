"""
Copies the task history of the real clients from Orbit to Neon (the table the history
tool of the agent will read).

    uv run --env-file .env python -m scripts.sync_orbit              # dry run: shows the summary
    uv run --env-file .env python -m scripts.sync_orbit --yes HASH   # writes what the summary showed

What it needs (environment):
- CLIENT_HISTORY_OWNER_URL: direct (not pooled) connection of the owner role of the
  Neon database. Only the host is ever printed, never the URL.
- ORBIT_EXPORT_PATH: Orbit's `Export` folder (it holds issues.json and structure.json).
  `~` is expanded here, because `uv run --env-file` doesn't.
- The client profiles (CLIENTS_JSON / CLIENTS_FILE / clients.json): only the workspaces
  named in `orbit_workspace` are copied.

Orbit has to be open and with its Inbox imported: the export is only rewritten while the
app runs, so its file date says nothing. If the Inbox folder has files, the export is
behind and nothing is written (unless --allow-pending-inbox).

Only tasks with a client note are copied. The note is the latest comment that starts with
`[client]`; with none, or with an empty latest one, the task is not copied, and it is
deleted from Neon if it was there. From a copied task: title, status, priority, dates and
that note. Never `details`, `solution`, labels or the other comments. Tasks that are
`cancelled`, or have no workspace, are not copied either.

Two steps, tied together by a hash: the dry run prints the plan and its hash; `--yes HASH`
recomputes the plan and writes only if the hash is the same. The `--allow-*` flags change
the plan, so pass them identically in both runs.

Options:
  --dry-run                  never writes (the default when --yes is missing)
  --yes HASH                 write, if the plan still has this hash
  --json                     print the summary as JSON (shape: see render_json)
  --allow-pending-inbox      write even if Orbit's Inbox has files not imported yet
  --allow-shrink WS          let WS lose more than half of its rows (and more than 3)
  --allow-empty WS           let WS be left with no rows (it also allows that shrink)
  --allow-sensitive WS PROJECT CODE
                             copy that task even if its title or note looks sensitive
  --purge WS                 delete everything of WS in Neon, including its client_sync
                             row. WS must not be in a profile (set orbit_workspace to
                             null first). May be repeated, like the --allow-* flags.

Exit code: 0 everything applied (or a clean dry run), 2 some workspaces were blocked
(the rest was applied), 1 any error.

The pure part (parse_export, client_note, find_sensitive, plan_sync, render_*) does no
I/O and is tested without a network; the I/O part is at the end of the file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- model

CLIENT_MARK = "[client]"
# What the `client_tasks.status` check accepts. `cancelled` is filtered out before.
SYNCED_STATUSES = ("backlog", "todo", "inProgress", "done")
SHRINK_MIN_DELETES = 3  # "more than 3" rows ...
SHRINK_FRACTION = 0.5  # ... and more than half of the current ones


class ExportError(ValueError):
    """issues.json / structure.json can't be used."""


class PlanError(ValueError):
    """The options contradict each other or the profiles."""


@dataclass(frozen=True)
class Comment:
    id: str | None
    text: str
    created_at: datetime


@dataclass(frozen=True)
class Task:
    """One task of issues.json."""

    code: str
    title: str
    project: str
    workspace: str
    status: str
    priority: int
    created_at: datetime
    updated_at: datetime
    comments: tuple[Comment, ...]


@dataclass(frozen=True)
class OrbitWorkspace:
    id: str
    name: str


@dataclass(frozen=True)
class Export:
    tasks: tuple[Task, ...]
    workspaces: tuple[OrbitWorkspace, ...]


@dataclass(frozen=True)
class Row:
    """A row of client_tasks (what is written, and what is read back from Neon)."""

    workspace: str
    project: str
    code: str
    title: str
    status: str
    priority: int | None
    client_note: str | None
    client_note_at: datetime | None
    created_at: datetime | None
    updated_at: datetime | None

    @property
    def key(self) -> tuple[str, str]:
        return (self.project, self.code)


@dataclass(frozen=True)
class NoteResult:
    note: str | None
    at: datetime | None
    warnings: tuple[str, ...] = ()


@dataclass
class SensitiveHit:
    project: str
    code: str
    fields: list[str]
    kinds: list[str]
    allowed: bool


@dataclass
class WorkspacePlan:
    workspace: str
    blocked: bool = False
    reasons: list[str] = field(default_factory=list)
    inserts: list[Row] = field(default_factory=list)
    updates: list[Row] = field(default_factory=list)
    deletes: list[Row] = field(default_factory=list)  # the rows currently in Neon
    unchanged: int = 0
    no_note: list[Row] = field(default_factory=list)  # not copied: no client note
    sensitive: list[SensitiveHit] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    snapshot_latest: datetime | None = None  # display only, not part of the hash
    last_synced_at: datetime | None = None  # display only, not part of the hash


@dataclass
class PurgePlan:
    workspace: str
    rows: int
    in_neon: bool


@dataclass
class Plan:
    workspaces: list[WorkspacePlan] = field(default_factory=list)
    purges: list[PurgePlan] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    snapshot_latest: datetime | None = None

    @property
    def blocked(self) -> list[WorkspacePlan]:
        return [w for w in self.workspaces if w.blocked]


# --------------------------------------------------------------------------- helpers


def normalize_workspace(name: str) -> str:
    """strip() and Unicode NFC: the canonical form of a workspace name (same as
    ClientProfile.orbit_workspace)."""
    return unicodedata.normalize("NFC", name.strip())


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc(value: datetime | None) -> datetime | None:
    return None if value is None else value.astimezone(timezone.utc)


def _parse_date(value: Any, where: str) -> datetime:
    if not isinstance(value, str):
        raise ExportError(f"{where}: expected an ISO date string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ExportError(f"{where}: not an ISO date") from None
    if parsed.tzinfo is None:
        raise ExportError(f"{where}: the date has no time zone")
    return parsed.astimezone(timezone.utc)


def _field(data: Mapping[str, Any], key: str, kind: type, where: str) -> Any:
    if key not in data:
        raise ExportError(f"{where}: missing key {key!r}")
    value = data[key]
    # bool is an int subclass: a priority of `true` is not a priority
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ExportError(f"{where}: {key!r} should be {kind.__name__}")
    return value


# --------------------------------------------------------------------------- parse_export


def parse_export(issues: Any, structure: Any) -> Export:
    """issues.json + structure.json (already loaded) -> Export. Validates shape and types.

    Raises ExportError, with a message that never repeats task content. A task without
    `comments` stops everything: the issues.json comes from a version of Orbit that
    doesn't export them, and every task would look as if it had no client note.
    """
    if not isinstance(issues, list):
        raise ExportError("issues.json should be a list of tasks")
    tasks = []
    for position, item in enumerate(issues, start=1):
        where = f"issues.json task #{position}"
        if not isinstance(item, dict):
            raise ExportError(f"{where}: expected an object")
        if "comments" not in item:
            raise ExportError(
                "export from a version of Orbit without comments: "
                f"{where} has no 'comments' key. Update Orbit and let it export again."
            )
        comments_raw = _field(item, "comments", list, where)
        comments = []
        for c_position, comment in enumerate(comments_raw, start=1):
            c_where = f"{where} comment #{c_position}"
            if not isinstance(comment, dict):
                raise ExportError(f"{c_where}: expected an object")
            comment_id = comment.get("id")
            if comment_id is not None and not isinstance(comment_id, str):
                raise ExportError(f"{c_where}: 'id' should be str")
            comments.append(
                Comment(
                    id=comment_id,
                    text=_field(comment, "text", str, c_where),
                    created_at=_parse_date(
                        _field(comment, "created_at", str, c_where), f"{c_where} created_at"
                    ),
                )
            )
        tasks.append(
            Task(
                code=_field(item, "code", str, where),
                title=_field(item, "title", str, where),
                project=_field(item, "project", str, where),
                workspace=_field(item, "workspace", str, where),
                status=_field(item, "status", str, where),
                priority=_field(item, "priority", int, where),
                created_at=_parse_date(_field(item, "created_at", str, where), f"{where} created_at"),
                updated_at=_parse_date(_field(item, "updated_at", str, where), f"{where} updated_at"),
                comments=tuple(comments),
            )
        )

    if not isinstance(structure, dict) or not isinstance(structure.get("workspaces"), list):
        raise ExportError("structure.json should be an object with a 'workspaces' list")
    workspaces = []
    for position, item in enumerate(structure["workspaces"], start=1):
        where = f"structure.json workspace #{position}"
        if not isinstance(item, dict):
            raise ExportError(f"{where}: expected an object")
        workspaces.append(
            OrbitWorkspace(
                id=_field(item, "id", str, where),
                name=_field(item, "name", str, where),
            )
        )
    return Export(tasks=tuple(tasks), workspaces=tuple(workspaces))


# --------------------------------------------------------------------------- client_note


def client_note(comments: Sequence[Comment]) -> NoteResult:
    """The note for the client of one task, from its comments.

    - A comment is marked if its text, after strip(), starts with `[client]` (any case).
    - The note is the text after the mark, stripped, without ONE leading separator (`:` or
      `-`, with the spaces around it): `[client]-15% discount` -> `15% discount`,
      `[client]: - x` -> `- x`.
    - Several marked comments: the most recent by created_at wins; on a tie, the last
      one of the list. A warning says so.
    - If the winner has no text after the mark, the note is withdrawn (None, None) and
      a warning says so: that is how a note is retired without deleting the older ones.
    - With a note, `at` is the created_at of that comment; otherwise both are None.
    """
    marked = [
        (index, comment)
        for index, comment in enumerate(comments)
        if comment.text.strip()[: len(CLIENT_MARK)].lower() == CLIENT_MARK
    ]
    if not marked:
        return NoteResult(None, None)
    index, winner = max(marked, key=lambda pair: (pair[1].created_at, pair[0]))
    warnings = []
    if len(marked) > 1:
        message = f"{len(marked)} [client] comments, used the one from {_iso(winner.created_at)}"
        ties = [c for _, c in marked if c.created_at == winner.created_at]
        if len(ties) > 1:
            message += " (same created_at on several: used the last of the list)"
        warnings.append(message)
    rest = winner.text.strip()[len(CLIENT_MARK) :]
    body = re.sub(r"^\s*[:\-]\s*", "", rest, count=1).strip()
    if not body:
        warnings.append(
            f"the [client] comment from {_iso(winner.created_at)} has no text: note withdrawn"
        )
        return NoteResult(None, None, tuple(warnings))
    return NoteResult(body, winner.created_at, tuple(warnings))


# --------------------------------------------------------------------------- find_sensitive

SENSITIVE_TERMS = (
    "password",
    "passwd",
    "pwd",
    "contrasena",  # contraseña, already without the tilde
    "token",
    "secret",
    "apikey",
    "credencial",
    "credential",
    "passcode",
    "passphrase",
    "bearer",
)
# Two-word terms: (first, second, what is reported). The second may be plural.
SENSITIVE_PHRASES = (
    ("api", "key", "apikey"),
    ("private", "key", "private key"),
)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Pieces of a word: ACRONYM (not followed by a lowercase letter, so APIToken -> API, Token),
# Word / word, digits. Anything else (spaces, punctuation, _, -) only separates.
_SEGMENT = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")


def _strip_accents(text: str) -> str:
    """NFC, then NFD without the combining marks: contraseña -> contrasena (also
    when the input came decomposed)."""
    decomposed = unicodedata.normalize("NFD", unicodedata.normalize("NFC", text))
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn")


def find_sensitive(text: str) -> list[str]:
    """What looks sensitive in a text: "email" and/or the terms found. Empty if nothing.

    Text and terms go through the same normalization (no accents, ñ -> n). The text is
    split into segments at spaces, punctuation, `_`, `-`, lower->Upper changes, an
    acronym followed by a word (APIToken -> API, Token) and letter/digit boundaries
    (password123 -> password, 123). A term matches if a segment is exactly the term,
    the term + s or es, or if two consecutive segments are `api` and `key`/`keys` (same
    for `private key`).
    Known and accepted false positive: "max tokens". Never returns the matched value.
    """
    found = set()
    if _EMAIL.search(unicodedata.normalize("NFC", text)):
        found.add("email")
    segments = [s.lower() for s in _SEGMENT.findall(_strip_accents(text))]
    for segment in segments:
        for term in SENSITIVE_TERMS:
            if segment in (term, term + "s", term + "es"):
                found.add("contraseña" if term == "contrasena" else term)
    for first, second in zip(segments, segments[1:]):
        for word_1, word_2, label in SENSITIVE_PHRASES:
            if first == word_1 and second in (word_2, word_2 + "s"):
                found.add(label)
    return sorted(found)


# --------------------------------------------------------------------------- plan_sync


def _snapshot_latest(tasks: Iterable[Task]) -> datetime | None:
    dates = []
    for task in tasks:
        dates.append(task.updated_at)
        dates.extend(c.created_at for c in task.comments)
    return max(dates) if dates else None


def _row_for(workspace: str, task: Task, note: NoteResult) -> Row:
    return Row(
        workspace=workspace,
        project=task.project,
        code=task.code,
        title=task.title,
        status=task.status,
        priority=task.priority,
        client_note=note.note,
        client_note_at=note.at,
        created_at=task.created_at,
        updated_at=task.updated_at,
    )


def _normalized(row: Row) -> Row:
    """The row with its datetimes in UTC, to compare what Neon returns with what we
    would write."""
    return Row(
        row.workspace,
        row.project,
        row.code,
        row.title,
        row.status,
        row.priority,
        row.client_note,
        _utc(row.client_note_at),
        _utc(row.created_at),
        _utc(row.updated_at),
    )


def plan_sync(
    export: Export,
    client_workspaces: Iterable[str],
    current_tasks: Mapping[str, Sequence[Row]],
    current_sync: Mapping[str, datetime],
    allow_sensitive: Iterable[tuple[str, str, str]] = (),
    allow_empty: Iterable[str] = (),
    purge: Iterable[str] = (),
    allow_shrink: Iterable[str] = (),
) -> Plan:
    """What to insert, update, delete and block, per workspace. Pure: no I/O.

    - export: the parsed Orbit snapshot.
    - client_workspaces: the `orbit_workspace` of the profiles (normalized again here).
    - current_tasks: workspace -> rows now in Neon (at least for those workspaces and
      the ones to purge).
    - current_sync: workspace -> synced_at of EVERY row of client_sync in Neon (its
      keys are also "the workspaces present in Neon").
    - allow_sensitive: (workspace, project, code) triples copied despite sensitive text.
    - allow_empty / allow_shrink / purge: workspaces. purge of a workspace that is in
      a profile is a PlanError.

    Only tasks that are not cancelled and have a client note in force (see client_note)
    are copied. The others go to `no_note`: they are not validated (they can't block or
    warn about anything, except the warning of a withdrawn note) and their rows in Neon,
    if any, are deletes, which count for the empty and shrink guards. A workspace with no
    notes and no rows in Neon is not blocked: only its client_sync row is written.

    A workspace is blocked (nothing written, last copy stays) when: it isn't in
    structure.json, two Orbit workspaces share its name, a task to copy has an unknown
    status, a NUL, a repeated (project, code) or an empty code, it would be left empty without
    allow_empty, or it would lose more than half of its rows (and more than 3) without
    allow_shrink. Tasks with sensitive text are left out (and deleted from Neon) instead
    of blocking the workspace.
    """
    profiles = list(dict.fromkeys(normalize_workspace(w) for w in client_workspaces))
    purges = list(dict.fromkeys(normalize_workspace(w) for w in purge))
    empty_ok = {normalize_workspace(w) for w in allow_empty}
    shrink_ok = {normalize_workspace(w) for w in allow_shrink}
    sensitive_ok = {(normalize_workspace(w), p, c) for w, p, c in allow_sensitive}

    for name in purges:
        if name in profiles:
            raise PlanError(
                "--purge names a workspace that is still in a profile: "
                "set its orbit_workspace to null first"
            )

    plan = Plan(snapshot_latest=_snapshot_latest(export.tasks))
    if not profiles and not purges:
        plan.warnings.append("no profile has orbit_workspace: nothing to sync")
    used_sensitive: set[tuple[str, str, str]] = set()

    structure_names: dict[str, int] = {}
    for orbit_ws in export.workspaces:
        key = normalize_workspace(orbit_ws.name)
        structure_names[key] = structure_names.get(key, 0) + 1

    for name in profiles:
        ws = WorkspacePlan(workspace=name, last_synced_at=current_sync.get(name))
        plan.workspaces.append(ws)
        matched = [t for t in export.tasks if normalize_workspace(t.workspace) == name]
        ws.snapshot_latest = _snapshot_latest(matched)
        current = {r.key: _normalized(r) for r in current_tasks.get(name, ())}

        count = structure_names.get(name, 0)
        if count == 0:
            ws.blocked = True
            ws.reasons.append("the workspace is not in structure.json (nothing is deleted)")
            near = [n for n in structure_names if n.casefold() == name.casefold()]
            if near:
                ws.warnings.append(
                    "a workspace in Orbit matches this one only ignoring case: "
                    "possible typo in orbit_workspace"
                )
            continue
        if count > 1:
            ws.blocked = True
            ws.reasons.append(
                f"{count} workspaces in Orbit have this name: issues.json has no workspace id, "
                "so their tasks would be mixed. Rename one of them"
            )
            continue

        # Filter: cancelled tasks and tasks with no client note never go (a workspace ""
        # can't match a profile). The validations below only look at what goes.
        noted: list[tuple[Task, NoteResult]] = []
        for task in sorted(matched, key=lambda t: (t.project, t.code)):
            if task.status == "cancelled":
                continue
            note = client_note(task.comments)
            for message in note.warnings:
                ws.warnings.append(f"{task.project} {task.code}: {message}")
            if note.note is None:
                ws.no_note.append(_normalized(_row_for(name, task, note)))
            else:
                noted.append((task, note))
        candidates = [task for task, _ in noted]

        unknown = sorted({t.status for t in candidates if t.status not in SYNCED_STATUSES})
        if unknown:
            ws.blocked = True
            ws.reasons.append(
                f"unknown task status in Orbit: {', '.join(repr(s) for s in unknown)}"
            )
            continue

        # Postgres text can't hold a NUL: the write would fail halfway, so say it now
        if any("\x00" in t.title or "\x00" in n.note for t, n in noted):
            ws.blocked = True
            ws.reasons.append("NUL in a title or note")
            continue

        seen: dict[tuple[str, str], int] = {}
        for task in candidates:
            seen[(task.project, task.code)] = seen.get((task.project, task.code), 0) + 1
        conflicts = [
            (t.project, t.code)
            for t in candidates
            if not t.code.strip() or seen[(t.project, t.code)] > 1
        ]
        if conflicts:
            ws.blocked = True
            listing = "; ".join(
                f"project {project!r} code {code!r}" for project, code in dict.fromkeys(conflicts)
            )
            ws.reasons.append(
                "repeated (project, code) or empty code: "
                f"{listing}. Recreate the task in Orbit (the code can't be edited) or, if two "
                "projects of the workspace share a name, rename one"
            )
            continue

        desired: dict[tuple[str, str], Row] = {}
        for task, note in noted:
            row = _row_for(name, task, note)
            hits = {
                "title": find_sensitive(row.title),
                "client_note": find_sensitive(row.client_note or ""),
            }
            hits = {f: k for f, k in hits.items() if k}
            if hits:
                triple = (name, task.project, task.code)
                allowed = triple in sensitive_ok
                if allowed:
                    used_sensitive.add(triple)
                ws.sensitive.append(
                    SensitiveHit(
                        task.project,
                        task.code,
                        sorted(hits),
                        sorted({k for kinds in hits.values() for k in kinds}),
                        allowed,
                    )
                )
                if not allowed:
                    continue
            desired[row.key] = _normalized(row)

        for key, row in desired.items():
            before = current.get(key)
            if before is None:
                ws.inserts.append(row)
            elif before != row:
                ws.updates.append(row)
            else:
                ws.unchanged += 1
        ws.deletes = [current[key] for key in sorted(current) if key not in desired]

        if not desired and current:
            if name not in empty_ok:
                ws.blocked = True
                reason = f"it would be left with no rows (it has {len(current)} in Neon): "
                if not noted:
                    reason += "no task has a [client] note. If that's right, pass --allow-empty"
                else:
                    reason += (
                        f"the {len(noted)} task(s) with a [client] note were left out for "
                        "sensitive text. Don't empty it: review their title and note, or pass "
                        "--allow-sensitive"
                    )
                    lost = current.keys() & {row.key for row in ws.no_note}
                    if lost:
                        reason += (
                            f". {len(lost)} row(s) in Neon are of tasks that lost their note: "
                            "they stay published until this is unblocked"
                        )
                ws.reasons.append(reason)
        elif (
            len(ws.deletes) > SHRINK_MIN_DELETES
            and len(ws.deletes) > len(current) * SHRINK_FRACTION
            and name not in shrink_ok
        ):
            ws.blocked = True
            ws.reasons.append(
                f"it would delete {len(ws.deletes)} of its {len(current)} rows "
                "(is the snapshot incomplete?): if that's right, pass --allow-shrink"
            )

    for triple in sorted(sensitive_ok - used_sensitive):
        plan.warnings.append(
            "--allow-sensitive matched no sensitive task "
            f"(workspace {triple[0]!r}, project {triple[1]!r}, code {triple[2]!r})"
        )
    for flag, names in (("--allow-empty", empty_ok), ("--allow-shrink", shrink_ok)):
        for name in sorted(names - set(profiles)):
            plan.warnings.append(f"{flag} names {name!r}, which is not in any profile: ignored")

    in_neon = set(current_sync) | {w for w, rows in current_tasks.items() if rows}
    for name in purges:
        rows = len(current_tasks.get(name, ()))
        plan.purges.append(PurgePlan(name, rows, name in in_neon))
        if name not in in_neon:
            plan.warnings.append(f"--purge {name!r}: nothing in Neon for that workspace")
    for name in sorted(in_neon - set(profiles) - set(purges)):
        plan.warnings.append(
            f"Neon has rows of workspace {name!r}, which is in no profile "
            f"(--purge {name!r} deletes them)"
        )
    return plan


# --------------------------------------------------------------------------- hash


def _row_dict(row: Row) -> dict[str, Any]:
    return {
        "project": row.project,
        "code": row.code,
        "title": row.title,
        "status": row.status,
        "priority": row.priority,
        "client_note": row.client_note,
        "client_note_at": _iso(row.client_note_at),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _workspace_hash_data(ws: WorkspacePlan) -> dict[str, Any]:
    """Everything that decides what is written for a workspace (synced_at aside). Also the
    blocks and warnings, so that reviewing the plan covers them. Not the display-only dates."""
    return {
        "workspace": ws.workspace,
        "blocked": ws.blocked,
        "reasons": ws.reasons,
        "inserts": [_row_dict(r) for r in ws.inserts],
        "updates": [_row_dict(r) for r in ws.updates],
        "deletes": [_row_dict(r) for r in ws.deletes],
        "sensitive": [
            [h.project, h.code, h.fields, h.kinds, h.allowed] for h in ws.sensitive
        ],
        "warnings": ws.warnings,
    }


def _digest(data: Any) -> str:
    text = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def workspace_hashes(plan: Plan) -> dict[str, str]:
    return {w.workspace: _digest(_workspace_hash_data(w)) for w in plan.workspaces}


def plan_hash(plan: Plan, host: str) -> str:
    """16 hex characters that identify the plan: every row to insert, update and delete
    with all the fields that are written, the blocked workspaces, the purges, the
    warnings and the destination host (a dry run against one database can't confirm a
    write to another). `--yes` must carry this value."""
    return _digest(
        {
            "host": host,
            "workspaces": [_workspace_hash_data(w) for w in plan.workspaces],
            "purges": [[p.workspace, p.rows, p.in_neon] for p in plan.purges],
            "warnings": plan.warnings,
        }
    )


# --------------------------------------------------------------------------- render


def render_text(plan: Plan, host: str, pending_inbox: int = 0) -> str:
    """The summary for Fran to read before anything is written."""
    out = [
        f"Destination host: {host}",
        "Orbit has to be open, with its Inbox imported: the export file is only rewritten "
        "while the app runs and its date says nothing.",
    ]
    if plan.snapshot_latest:
        out.append(f"Most recent activity in the snapshot: {_iso(plan.snapshot_latest)}")
    if pending_inbox:
        out.append(
            f"WARNING: Orbit's Inbox has {pending_inbox} file(s) not imported (or failed): "
            "the export is behind. Nothing is written unless --allow-pending-inbox."
        )
    ws_hashes = workspace_hashes(plan)
    for ws in plan.workspaces:
        out += ["", f'== Workspace "{ws.workspace}" ==']
        out.append(f"Workspace hash: {ws_hashes[ws.workspace]}")
        out.append("(this exact key must match orbit_workspace in the production CLIENTS_JSON)")
        if ws.blocked:
            out.append("BLOCKED: not synced; Neon keeps its last copy.")
            out += [f"  - {reason}" for reason in ws.reasons]
            out.append(f"  last synced_at: {_iso(ws.last_synced_at) or 'never'}")
        if ws.snapshot_latest:
            out.append(f"Most recent activity of this workspace: {_iso(ws.snapshot_latest)}")
        out.append(
            f"Inserted {len(ws.inserts)}, updated {len(ws.updates)}, "
            f"deleted {len(ws.deletes)}, unchanged {ws.unchanged}"
        )
        for label, rows in (("NEW", ws.inserts), ("CHANGED", ws.updates)):
            for row in rows:
                out.append(f"  [{label}] {row.title}  ({row.status})")
                out.append(f"      note: {row.client_note}")
        for row in ws.deletes:
            out.append(f"  [DELETE] {row.title}  ({row.status})")
        if ws.no_note:
            out.append("Not copied: no [client] note")
            out += [f"  - {row.title}  ({row.status})" for row in ws.no_note]
        for hit in ws.sensitive:
            verdict = "copied (--allow-sensitive)" if hit.allowed else "LEFT OUT"
            out.append(
                f"  [SENSITIVE] project {hit.project!r} code {hit.code!r}: "
                f"{' and '.join(hit.fields)} looks like {', '.join(hit.kinds)}: {verdict}"
            )
        out += [f"  warning: {w}" for w in ws.warnings]
    if plan.blocked:
        out += ["", "Blocked workspaces (they keep serving their old copy):"]
        out += [
            f'  - "{w.workspace}", last synced_at {_iso(w.last_synced_at) or "never"}'
            for w in plan.blocked
        ]
    for purge in plan.purges:
        out += ["", f'== Purge "{purge.workspace}": deletes {purge.rows} row(s) and its client_sync row ==']
    if plan.warnings:
        out.append("")
        out += [f"warning: {w}" for w in plan.warnings]
    digest = plan_hash(plan, host)
    out += [
        "",
        f"Plan hash: {digest}",
        f"To write exactly this, run the same command (same --allow-* flags) with --yes {digest}",
    ]
    return "\n".join(out)


def render_json(plan: Plan, host: str, pending_inbox: int = 0) -> str:
    """The same summary as JSON, for the future Orbit button. Stable shape:

    {
      "host": str,
      "hash": str,                       # what --yes needs
      "pending_inbox": int,              # files in Orbit's Inbox (and Inbox/Failed)
      "snapshot_latest": iso | null,
      "warnings": [str],
      "purges": [{"workspace": str, "rows": int, "in_neon": bool}],
      "workspaces": [{
        "workspace": str,                # the exact key
        "blocked": bool, "reasons": [str], "warnings": [str],
        "last_synced_at": iso | null, "snapshot_latest": iso | null,
        "hash": str,
        "counts": {"insert": int, "update": int, "delete": int, "unchanged": int},
        "inserts" | "updates" | "deletes": [{"project","code","title","status","priority",
                                            "client_note","client_note_at",
                                            "created_at","updated_at"}],
        "no_note": [same row shape],     # tasks NOT copied: no [client] note in force
        "sensitive": [{"project","code","fields":[str],"kinds":[str],"allowed":bool}]
      }]
    }
    """
    hashes = workspace_hashes(plan)
    data = {
        "host": host,
        "hash": plan_hash(plan, host),
        "pending_inbox": pending_inbox,
        "snapshot_latest": _iso(plan.snapshot_latest),
        "warnings": plan.warnings,
        "purges": [{"workspace": p.workspace, "rows": p.rows, "in_neon": p.in_neon} for p in plan.purges],
        "workspaces": [
            {
                "workspace": w.workspace,
                "blocked": w.blocked,
                "reasons": w.reasons,
                "warnings": w.warnings,
                "last_synced_at": _iso(w.last_synced_at),
                "snapshot_latest": _iso(w.snapshot_latest),
                "hash": hashes[w.workspace],
                "counts": {
                    "insert": len(w.inserts),
                    "update": len(w.updates),
                    "delete": len(w.deletes),
                    "unchanged": w.unchanged,
                },
                "inserts": [_row_dict(r) for r in w.inserts],
                "updates": [_row_dict(r) for r in w.updates],
                "deletes": [_row_dict(r) for r in w.deletes],
                "no_note": [_row_dict(r) for r in w.no_note],
                "sensitive": [
                    {
                        "project": h.project,
                        "code": h.code,
                        "fields": h.fields,
                        "kinds": h.kinds,
                        "allowed": h.allowed,
                    }
                    for h in w.sensitive
                ],
            }
            for w in plan.workspaces
        ],
    }
    return json.dumps(data, indent=2, ensure_ascii=False)


# =========================================================================== I/O

CONNECT_TIMEOUT = 10
NEON_SUFFIX = ".neon.tech"
SSL_MODES = ("require", "verify-ca", "verify-full")
_HOST = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")

READ_TASKS_SQL = (
    "select workspace, project, code, title, status, priority, client_note, "
    "client_note_at, created_at, updated_at from client_tasks where workspace = any(%s)"
)
READ_SYNC_SQL = "select workspace, synced_at from client_sync"
UPSERT_SYNC_SQL = (
    "insert into client_sync (workspace, synced_at) values (%s, now()) "
    "on conflict (workspace) do update set synced_at = excluded.synced_at"
)
UPSERT_TASK_SQL = (
    "insert into client_tasks (workspace, project, code, title, status, priority, "
    "client_note, client_note_at, created_at, updated_at) "
    "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "on conflict (workspace, project, code) do update set "
    "title = excluded.title, status = excluded.status, priority = excluded.priority, "
    "client_note = excluded.client_note, client_note_at = excluded.client_note_at, "
    "created_at = excluded.created_at, updated_at = excluded.updated_at"
)
DELETE_TASK_SQL = "delete from client_tasks where workspace = %s and project = %s and code = %s"
PURGE_SQL = "delete from client_sync where workspace = %s"  # cascades to client_tasks


class SyncError(RuntimeError):
    """Something stopped the sync; the message is safe to print (no URL, no secrets)."""


def neon_host(url: str) -> str:
    """The host of the connection URL, after checking it is a direct Neon host.

    Rejects: hosts that don't end in .neon.tech, pooled hosts (-pooler: the sync does
    transactions and DDL-like work that must not go through the pooler), a `hostaddr`
    a host that isn't a plain dotted name, a missing or weak `sslmode`, a PGHOSTADDR in
    the environment (libpq would connect to that address) and anything libpq wouldn't
    read as a plain URL. Looks at what libpq will really
    use (a `?host=` in the query overrides the URL's host). The message never has the URL.
    """
    from psycopg.conninfo import conninfo_to_dict

    try:
        info = conninfo_to_dict(url)
    except Exception:
        raise SyncError("CLIENT_HISTORY_OWNER_URL is not a valid connection URL") from None
    hosts = [h.strip().lower() for h in str(info.get("host") or "").split(",") if h.strip()]
    if len(hosts) != 1 or info.get("hostaddr"):
        raise SyncError("CLIENT_HISTORY_OWNER_URL must name exactly one host (and no hostaddr)")
    host = hosts[0]
    # Checked on what was parsed: a password with an `@` in it can leave pieces of the
    # credentials in the "host". The messages never repeat the host for that reason.
    if not _HOST.fullmatch(host):
        raise SyncError("CLIENT_HISTORY_OWNER_URL has an invalid host")
    if not host.endswith(NEON_SUFFIX):
        raise SyncError(f"the host is not a Neon host (*{NEON_SUFFIX}): refusing to connect")
    if "-pooler" in host:
        raise SyncError("the host is the pooled connection: use the direct one")
    if os.environ.get("PGHOSTADDR"):
        raise SyncError("PGHOSTADDR is set in the environment: it would override the host")
    if info.get("sslmode") not in SSL_MODES:
        raise SyncError("CLIENT_HISTORY_OWNER_URL needs sslmode=require")
    return host


def read_export(export_path: str) -> Export:
    """issues.json + structure.json from the Export folder -> Export."""
    if not export_path.strip():
        raise SyncError("ORBIT_EXPORT_PATH is missing or empty")
    folder = Path(export_path).expanduser()
    loaded = []
    for name in ("issues.json", "structure.json"):
        path = folder / name
        if not path.is_file():
            raise SyncError(f"{name} not found in ORBIT_EXPORT_PATH ({folder})")
        try:
            loaded.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            raise SyncError(f"{name} can't be read as JSON") from None
    return parse_export(*loaded)


def count_pending_inbox(export_path: str) -> int:
    """Files waiting in Orbit's Inbox (sibling of Export): changes made through the API
    or the MCP that the app has not imported, so the export is behind. Failed imports
    (Inbox/Failed) count too: they didn't land either."""
    inbox = Path(export_path).expanduser().parent / "Inbox"
    if not inbox.is_dir():
        return 0
    # Same filter as Orbit's importer: regular files, not hidden, extension .json (any case)
    pending = [
        p
        for p in inbox.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() == ".json"
    ]
    failed = inbox / "Failed"
    if failed.is_dir():
        pending += [p for p in failed.iterdir() if p.is_file() and not p.name.startswith(".")]
    return len(pending)


def open_connection(url: str, *, read_only: bool) -> Any:
    """A psycopg connection. Read connection: read-only, REPEATABLE READ transactions (set
    before any transaction starts, psycopg doesn't allow it afterwards). Write connection:
    autocommit, so each workspace is exactly one `conn.transaction()` block."""
    import psycopg

    if read_only:
        conn = psycopg.connect(url, connect_timeout=CONNECT_TIMEOUT)
        # Both set before any statement: one snapshot for the two reads, and read-only
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        return conn
    return psycopg.connect(url, connect_timeout=CONNECT_TIMEOUT, autocommit=True)


def read_state(conn: Any, workspaces: Sequence[str]) -> tuple[dict[str, list[Row]], dict[str, datetime]]:
    """(rows of client_tasks of `workspaces`, synced_at of every client_sync row)."""
    tasks: dict[str, list[Row]] = {}
    with conn.cursor() as cur:
        cur.execute(READ_TASKS_SQL, (list(workspaces),))
        for values in cur.fetchall():
            row = Row(*values)
            tasks.setdefault(row.workspace, []).append(row)
        cur.execute(READ_SYNC_SQL)
        sync = {workspace: synced_at for workspace, synced_at in cur.fetchall()}
    return tasks, sync


def _task_params(row: Row) -> tuple[Any, ...]:
    return (
        row.workspace,
        row.project,
        row.code,
        row.title,
        row.status,
        row.priority,
        row.client_note,
        row.client_note_at,
        row.created_at,
        row.updated_at,
    )


def apply_workspace(conn: Any, ws: WorkspacePlan) -> None:
    """One workspace, one transaction, in the order the foreign key needs: its client_sync
    row first, then the tasks to insert/update, then the ones to delete."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(UPSERT_SYNC_SQL, (ws.workspace,))
            rows = [*ws.inserts, *ws.updates]
            if rows:
                cur.executemany(UPSERT_TASK_SQL, [_task_params(r) for r in rows])
            if ws.deletes:
                cur.executemany(
                    DELETE_TASK_SQL, [(ws.workspace, r.project, r.code) for r in ws.deletes]
                )


def apply_purge(conn: Any, purge: PurgePlan) -> None:
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(PURGE_SQL, (purge.workspace,))


def apply_plan(conn: Any, plan: Plan) -> list[str]:
    """Applies every non-blocked workspace and every purge, each in its own transaction.
    A failure rolls back that one, is recorded (type only: a driver message could carry
    connection details) and the next one goes on. Returns the failed names."""
    failed = []
    for ws in plan.workspaces:
        if ws.blocked:
            continue
        try:
            apply_workspace(conn, ws)
        except Exception as e:
            print(f'Workspace "{ws.workspace}" failed ({type(e).__name__}); rolled back.', file=sys.stderr)
            failed.append(ws.workspace)
    for purge in plan.purges:
        try:
            apply_purge(conn, purge)
        except Exception as e:
            print(f'Purge "{purge.workspace}" failed ({type(e).__name__}); rolled back.', file=sys.stderr)
            failed.append(purge.workspace)
    return failed


# --------------------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.sync_orbit",
        allow_abbrev=False,
        description="Copies the task history of the clients from Orbit to Neon. "
        "Without --yes it only shows the summary (dry run).",
    )
    parser.add_argument("--dry-run", action="store_true", help="never write")
    parser.add_argument("--yes", metavar="HASH", help="write, if the plan still has this hash")
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    parser.add_argument(
        "--allow-pending-inbox",
        action="store_true",
        help="write even if Orbit's Inbox has files not imported yet",
    )
    parser.add_argument(
        "--allow-shrink", action="append", default=[], metavar="WORKSPACE",
        help="let a workspace lose more than half of its rows (repeatable)",
    )
    parser.add_argument(
        "--allow-sensitive", action="append", default=[], nargs=3,
        metavar=("WORKSPACE", "PROJECT", "CODE"),
        help="copy this task even if its title or note looks sensitive (repeatable)",
    )
    parser.add_argument(
        "--allow-empty", action="append", default=[], metavar="WORKSPACE",
        help="let a workspace be left with no rows (repeatable)",
    )
    parser.add_argument(
        "--purge", action="append", default=[], metavar="WORKSPACE",
        help="delete everything of this workspace in Neon (repeatable)",
    )
    return parser


def main(argv: Sequence[str] | None = None, *, connect: Callable[..., Any] | None = None) -> int:
    """Runs the sync. `connect(url, read_only=bool)` is injectable for the tests."""
    args = build_parser().parse_args(argv)
    connect = connect or open_connection

    def fail(message: str) -> int:
        print(f"Error: {message}", file=sys.stderr)
        return 1

    if args.dry_run and args.yes is not None:
        return fail("--dry-run and --yes can't go together")
    # `--yes ""` is a write request with a wrong (empty) hash, not a silent dry run
    writing = args.yes is not None and not args.dry_run

    url = os.environ.get("CLIENT_HISTORY_OWNER_URL", "").strip()
    if not url:
        return fail("CLIENT_HISTORY_OWNER_URL is missing or empty")
    export_path = os.environ.get("ORBIT_EXPORT_PATH", "").strip()
    try:
        host = neon_host(url)
        from agent.clients import ClientsConfigError, get_clients

        try:
            clients = get_clients()
        except ClientsConfigError as e:
            raise SyncError(f"invalid client profiles: {e}") from None
        profiles = [c.orbit_workspace for c in clients if c.orbit_workspace is not None]
        export = read_export(export_path)
        pending = count_pending_inbox(export_path)

        wanted = list(dict.fromkeys([*profiles, *(normalize_workspace(p) for p in args.purge)]))
        try:
            conn = connect(url, read_only=True)
            with conn:
                current_tasks, current_sync = read_state(conn, wanted)
        except Exception as e:
            raise SyncError(f"could not read the current state from {host} ({type(e).__name__})") from None

        plan = plan_sync(
            export,
            profiles,
            current_tasks,
            current_sync,
            allow_sensitive=[tuple(t) for t in args.allow_sensitive],
            allow_empty=args.allow_empty,
            purge=args.purge,
            allow_shrink=args.allow_shrink,
        )
    except (SyncError, ExportError, PlanError) as e:
        return fail(str(e))

    print(render_json(plan, host, pending) if args.json else render_text(plan, host, pending))
    blocked_code = 2 if plan.blocked else 0
    if not writing:
        return blocked_code

    digest = plan_hash(plan, host)
    if args.yes != digest:
        print(
            "Aborted, nothing written: the plan is not the one you reviewed "
            f"(hash now {digest}, --yes carried {args.yes}). Per-workspace hashes now: "
            + ", ".join(f'"{w}" {h}' for w, h in workspace_hashes(plan).items())
            + ". Run the dry run again.",
            file=sys.stderr,
        )
        return 1
    if pending and not args.allow_pending_inbox:
        return fail(
            f"Orbit's Inbox has {pending} file(s) not imported: open Orbit and let it import, "
            "or pass --allow-pending-inbox. Nothing written."
        )
    try:
        conn = connect(url, read_only=False)
    except Exception as e:
        return fail(f"could not connect to {host} to write ({type(e).__name__})")
    with conn:
        failed = apply_plan(conn, plan)
    if failed:
        return 1
    return blocked_code


if __name__ == "__main__":
    sys.exit(main())

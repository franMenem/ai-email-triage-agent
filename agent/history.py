"""
A client's task history: the read-only copy that scripts/sync_orbit.py keeps in Neon.

The `client_history` tool (tools.py) asks a "history provider" for it: a function that
takes a workspace and returns a HistoryResult, or None if that workspace was never
synced. `neon_history` is the real one; the tests pass fakes.

The query reads only what the model may see (status, dates and the note written for the
client): never a task's title, project or code.

psycopg is imported inside the function, not at the top: if it is missing or broken on
the server, only this tool fails, not the startup.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

# The tool shows the most recently changed ones
MAX_TASKS = 30

# Connection settings (libpq). Neon suspends an idle database, so the first connection
# may take a while. tcp_user_timeout (milliseconds; ignored where the system lacks it)
# and short keepalives end a connection that stopped answering.
CONNECT_OPTIONS = {
    "connect_timeout": 10,
    "tcp_user_timeout": 10_000,
    "keepalives": 1,
    "keepalives_idle": 5,
    "keepalives_interval": 2,
    "keepalives_count": 3,
}

# One statement, so a sync running at the same time can't give mixed data. It starts
# from client_sync: no row means "never synced", one row with a null task means "synced,
# no notes". count(t.workspace) is 0 in that case (count(*) would say 1).
HISTORY_SQL = f"""
select s.synced_at, t.status, t.client_note, t.client_note_at, t.updated_at,
       count(t.workspace) over () as total
from client_sync s
left join client_tasks t on t.workspace = s.workspace and t.client_note is not null
where s.workspace = %s
order by greatest(t.updated_at, t.client_note_at) desc nulls last
limit {MAX_TASKS}
"""


@dataclass(frozen=True)
class HistoryTask:
    status: str  # backlog | todo | inProgress | done
    client_note: str
    client_note_at: datetime | None
    updated_at: datetime | None


@dataclass(frozen=True)
class HistoryResult:
    tasks: list[HistoryTask]
    total: int  # tasks in the workspace, which may be more than `tasks`
    synced_at: datetime


# workspace -> its history, or None if it was never synced
HistoryProvider = Callable[[str], HistoryResult | None]


def neon_history(workspace: str) -> HistoryResult | None:
    """The history of `workspace` in Neon (CLIENT_HISTORY_DATABASE_URL, read-only role).

    One retry if the connection fails. The errors of libpq may quote parts of the
    connection string: whoever catches them must record only their type."""
    import psycopg

    url = os.environ["CLIENT_HISTORY_DATABASE_URL"]

    def connect():
        return psycopg.connect(url, autocommit=True, **CONNECT_OPTIONS)

    try:
        connection = connect()
    except psycopg.OperationalError:
        connection = connect()
    with connection:
        rows = connection.execute(HISTORY_SQL, (workspace,)).fetchall()
    if not rows:
        return None
    synced_at, *_, total = rows[0]
    tasks = [HistoryTask(*row[1:5]) for row in rows if row[1] is not None]
    return HistoryResult(tasks=tasks, total=total, synced_at=synced_at)

-- 001_client_tasks.sql
-- Client history: a read-only copy of Orbit tasks, plus the read-only role the agent uses.
-- Idempotent: safe to run more than once. Run it as the owner role:
--   psql -f db/001_client_tasks.sql   (connection settings come from the environment)
\set ON_ERROR_STOP on

begin;

-- One row per synced workspace, so the copy date exists even if the workspace has no tasks.
create table if not exists client_sync (
    workspace text primary key,
    synced_at timestamptz not null
);

-- Deleting a workspace row from client_sync also deletes its tasks.
create table if not exists client_tasks (
    workspace text not null references client_sync (workspace) on delete cascade,
    project text not null,
    code text not null,
    title text not null,
    status text not null check (status in ('backlog', 'todo', 'inProgress', 'done')),
    priority int,
    client_note text,          -- the [client] comment, or null
    client_note_at timestamptz, -- when that comment was written, or null
    created_at timestamptz,
    updated_at timestamptz,
    primary key (workspace, project, code)
);

-- Read-only role for the agent. Created without a password: it is set later by a local
-- command that runs ALTER ROLE over TLS and prints nothing secret (it never goes in this
-- file). Not psql's password command: it sends the password already hashed, which Neon
-- reportedly rejects (not verified).
do $$
begin
    if not exists (select 1 from pg_roles where rolname = 'agent_reader') then
        create role agent_reader login;
    end if;
end
$$;

grant usage on schema public to agent_reader;
grant select on client_sync, client_tasks to agent_reader;

alter role agent_reader set default_transaction_read_only = on;
alter role agent_reader set statement_timeout = '5s';

commit;

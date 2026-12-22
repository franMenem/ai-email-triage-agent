"""Shared test setup."""

import os

import pytest


@pytest.fixture(autouse=True)
def no_langfuse_in_the_environment(monkeypatch):
    """The tests never see Langfuse variables from the shell or a .env file, so
    they can't trace to (or authenticate against) a real server by accident."""
    for name in list(os.environ):
        if name.startswith("LANGFUSE_"):
            monkeypatch.delenv(name)
    monkeypatch.delenv("TRACELOOP_TRACE_CONTENT", raising=False)


@pytest.fixture(autouse=True)
def no_real_clients(monkeypatch, tmp_path):
    """The tests never read the owner's real clients.json or CLIENTS_* variables,
    and each test starts with the profiles unread."""
    from agent import clients

    monkeypatch.delenv("CLIENTS_JSON", raising=False)
    monkeypatch.delenv("CLIENTS_FILE", raising=False)
    monkeypatch.setattr(clients, "DEFAULT_PATH", tmp_path / "no-clients.json")
    clients.get_clients.cache_clear()
    yield
    clients.get_clients.cache_clear()


@pytest.fixture(autouse=True)
def no_client_history_in_the_environment(monkeypatch):
    """The tests never see the owner's Neon connections or Orbit's export folder
    (the sync and the history tool read them from the environment)."""
    monkeypatch.delenv("CLIENT_HISTORY_DATABASE_URL", raising=False)
    monkeypatch.delenv("CLIENT_HISTORY_OWNER_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("ORBIT_EXPORT_PATH", raising=False)

"""Validates the client profiles with the same code and sources the service uses.

    uv run --env-file .env python -m scripts.check_clients
    CLIENTS_FILE=/path/outside/the/repo/prod-clients.json uv run python -m scripts.check_clients

Prints only counts and the source it used, never names, addresses or workspaces:
the profiles are private. To check the production secret, save it to a file outside
the repo and point CLIENTS_FILE at it (CLIENTS_JSON would win over the file, so the
command refuses to run with both defined). Exit code 1 if it loads 0 profiles.
"""

import os
import sys

from agent.clients import DEFAULT_PATH, ClientsConfigError, load_clients


def describe_source() -> str:
    """Which source load_clients() will read, without its contents."""
    has_json = bool(os.environ.get("CLIENTS_JSON"))
    file_path = os.environ.get("CLIENTS_FILE")
    if has_json and file_path:
        raise ClientsConfigError(
            "CLIENTS_JSON and CLIENTS_FILE are both set: CLIENTS_JSON wins, so the "
            "file would not be the one validated. Unset one of them."
        )
    if has_json:
        return "CLIENTS_JSON"
    if file_path:
        return "CLIENTS_FILE"
    return f"{DEFAULT_PATH.name} (default)"


def main() -> int:
    try:
        source = describe_source()
        clients = load_clients()
    except ClientsConfigError as e:
        print(f"Invalid client profiles: {e}", file=sys.stderr)
        return 1
    if not clients:
        # A check that "passes" with nothing loaded hides a wrong path or an empty file
        print(f"Source: {source}", file=sys.stderr)
        print("No client profiles loaded (0): nothing was validated", file=sys.stderr)
        return 1
    with_workspace = sum(1 for c in clients if c.orbit_workspace is not None)
    print(f"Source: {source}")
    print(f"{len(clients)} valid profiles ({with_workspace} with orbit_workspace)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

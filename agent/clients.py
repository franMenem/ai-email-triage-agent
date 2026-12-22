"""
Client profiles: what the agent knows about the people Fran writes with.

A profile (ClientProfile) says how to write to one client: language, tone, the first
names of the people there. When an email comes from a known client, the freelance
profile adds the profile to the prompt (drafter.py) and the draft comes out in that
client's voice.

SECURITY: the sender of an email can be forged, so recognizing a client is NOT
authentication. A profile changes tone, language and greeting, and one with an
orbit_workspace also lets the draft use that client's task history, and nothing else.
That is acceptable only because such a draft always goes to the From address (the real
client), never to the Reply-To, and Fran always reviews it before sending. Don't make
any other decision about access depend on find_client().

Where the profiles live (they have real clients' names, so never in git):
- CLIENTS_JSON: the whole JSON in an environment variable. For the deploy, the same
  way GMAIL_TOKEN_JSON carries the Gmail login. It wins over the file.
- CLIENTS_FILE: path of a JSON file. Without it, `clients.json` next to main.py
  (ignored by git; see clients.example.json for the format).
- Neither: no clients, and the agent behaves as if this feature didn't exist.

An invalid JSON or profile is an error (ClientsConfigError), never an empty list:
a typo must not make the agent silently forget its clients.
"""

import json
import os
import re
import unicodedata
from email.utils import getaddresses, parseaddr
from functools import lru_cache
from pathlib import Path

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
)

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "clients.json"

# Free mail providers: anyone can have an address there, so as a client's `domains`
# they would match strangers. Their addresses can still go in `emails` (exact match).
# Not exhaustive (country variants like yahoo.com.ar aren't listed): it is a safety
# net for the common mistake, not a guarantee.
WEBMAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "yahoo.com",
        "ymail.com",
        "icloud.com",
        "me.com",
        "mac.com",
        "aol.com",
        "proton.me",
        "protonmail.com",
        "pm.me",
        "gmx.com",
        "gmx.net",
        "zoho.com",
        "mail.com",
        "yandex.com",
        "hey.com",
    }
)


class ClientsConfigError(ValueError):
    """The client profiles are configured but can't be used."""


def _is_webmail(domain: str) -> bool:
    return any(domain == w or domain.endswith("." + w) for w in WEBMAIL_DOMAINS)


class ClientProfile(BaseModel):
    # A misspelled key ("domain" instead of "domains") must fail, not be ignored
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    # Exact addresses and mail domains that identify this client. Both may be empty:
    # then the profile matches nobody (a profile waiting for its addresses).
    emails: list[str] = []
    domains: list[str] = []
    language: str = Field(min_length=1)
    # First names of the people known there (greeting)
    contacts: list[str] = []
    # Free text written by the owner: how to write to this client
    tone: str = Field(min_length=1)
    notes: str = ""
    # The exact name of this client's workspace in Orbit (their task history lives
    # there), or None if this profile doesn't use the history. Stripped and in
    # Unicode NFC: it is the canonical key the sync writes to Neon and the history
    # tool queries by. Never empty.
    orbit_workspace: str | None = None

    @field_validator("orbit_workspace")
    @classmethod
    def _clean_orbit_workspace(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = unicodedata.normalize("NFC", value.strip())
        if not cleaned:
            raise ValueError("orbit_workspace can't be empty (use null for no history)")
        return cleaned

    @field_validator("emails")
    @classmethod
    def _clean_emails(cls, values: list[str]) -> list[str]:
        cleaned = []
        for position, value in enumerate(values, start=1):
            address = value.strip().lower()
            local, at, domain = address.rpartition("@")
            if not (local and at and "." in domain) or any(c.isspace() for c in address):
                # Never echo the value: it is private and these messages end up in logs
                raise ValueError(f"entry #{position} is not an email address")
            cleaned.append(address)
        return cleaned

    @field_validator("domains")
    @classmethod
    def _clean_domains(cls, values: list[str]) -> list[str]:
        cleaned = []
        for position, value in enumerate(values, start=1):
            domain = value.strip().lower().lstrip("@").rstrip(".")
            if (
                "." not in domain
                or any(c in domain for c in "@/ \t")
                or domain.startswith(".")
            ):
                raise ValueError(
                    f"entry #{position} is not a mail domain (expected something like acme.com)"
                )
            if _is_webmail(domain):
                raise ValueError(
                    f"entry #{position} is a free mail provider: it would match anyone. "
                    "Put the client's exact address in `emails` instead."
                )
            cleaned.append(domain)
        return cleaned


_PROFILES = TypeAdapter(list[ClientProfile])


def parse_clients(raw: str, source: str = "the client profiles") -> list[ClientProfile]:
    """JSON text -> validated profiles. Raises ClientsConfigError with a clear message."""
    try:
        clients = _PROFILES.validate_json(raw)
    except ValidationError as e:
        # Don't echo the input: the profiles are private and these messages end up in logs
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()
        )
        raise ClientsConfigError(f"{source} is invalid: {problems}") from None
    _reject_duplicates(clients, source)
    return clients


def _reject_duplicates(clients: list[ClientProfile], source: str) -> None:
    """The same address, domain or Orbit workspace in two profiles would make the
    match depend on order. Compared by the position of the profile, not by its name
    (two profiles may share a name; one profile may repeat its own value). The
    messages name the position and the field, never the value: it's private."""
    for field in ("emails", "domains", "orbit_workspace"):
        seen: dict[str, int] = {}
        for position, client in enumerate(clients, start=1):
            value = getattr(client, field)
            values = [] if value is None else [value] if isinstance(value, str) else value
            for item in values:
                if item in seen and seen[item] != position:
                    raise ClientsConfigError(
                        f"{source}: profiles #{seen[item]} and #{position} "
                        f"have the same value in {field}"
                    )
                seen[item] = position


def load_clients() -> list[ClientProfile]:
    """Reads the profiles from CLIENTS_JSON, else from the file, else none."""
    if raw := os.environ.get("CLIENTS_JSON"):
        return parse_clients(raw, "CLIENTS_JSON")
    explicit = os.environ.get("CLIENTS_FILE")
    path = Path(explicit) if explicit else DEFAULT_PATH
    if not path.exists():
        if explicit:
            # Asked for a file that isn't there: that's a mistake, not "no clients"
            raise ClientsConfigError(f"CLIENTS_FILE points to {path}, which doesn't exist")
        return []
    return parse_clients(path.read_text(encoding="utf-8"), str(path.name))


@lru_cache(maxsize=1)
def get_clients() -> tuple[ClientProfile, ...]:
    """The configured profiles, read once. Call it at startup so a broken
    configuration stops the process there. (Tests: get_clients.cache_clear().)"""
    return tuple(load_clients())


def sender_address(sender: str) -> str | None:
    """The address of a From header ('Name <a@b.com>' or 'a@b.com'), lowercase,
    or None if there isn't a usable one."""
    _, address = parseaddr(sender or "")
    address = address.strip().lower()
    local, at, domain = address.rpartition("@")
    if not (local and at and domain.strip(".")):
        return None
    return address


# A plain address and nothing else: dot-separated atoms, "@", a domain with a dot and no
# trailing one. No quotes, brackets, commas, colons, spaces, control or non-ASCII
# characters. An allowlist, so what isn't foreseen is rejected.
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_PLAIN_ADDRESS = re.compile(
    rf"{_ATOM}(\.{_ATOM})*@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+"
)


def single_sender_address(header: str) -> str | None:
    """The address of a From header that has exactly one, written plainly; else None.

    Stricter than sender_address on purpose: the history draft is addressed to this
    value. With "=?" (an encoded word) inside the address, writing the header again
    can turn it into another recipient."""
    found = getaddresses([header or ""])
    if len(found) != 1:
        return None
    address = found[0][1]
    # "in header": the parser drops comments, as in a(b)@x.com; only an address written
    # in one piece counts
    if "=?" in address or address not in header or not _PLAIN_ADDRESS.fullmatch(address):
        return None
    return address.lower()


def find_client(sender: str, clients) -> ClientProfile | None:
    """The profile of the client who sent this email, or None.

    1. An exact address beats a domain.
    2. A domain matches itself and its real subdomains: acme.com matches
       a@acme.com and a@mail.acme.com, but not a@notacme.com or a@acme.com.evil.io.
    3. If several domains match, the longest (most specific) wins.
    4. Still tied (only possible with a list that skipped load-time validation):
       the first one in the list.
    Case never matters. Pure function: no I/O, no environment.
    """
    address = sender_address(sender)
    if address is None:
        return None
    for client in clients:
        if address in client.emails:
            return client
    host = address.rpartition("@")[2].rstrip(".")
    best, best_length = None, 0
    for client in clients:
        for domain in client.domains:
            if (host == domain or host.endswith("." + domain)) and len(domain) > best_length:
                best, best_length = client, len(domain)
    return best

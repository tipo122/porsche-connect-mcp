"""Session / connection handling for Porsche Connect.

We never deal with passwords, S-PIN or CAPTCHA here. Logging in is done once by
the user with `porschecli` (from pyporscheconnectapi), which writes a session
file containing OAuth tokens. We only read that file and let the library refresh
the access token when needed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from pyporscheconnectapi.account import PorscheConnectAccount
from pyporscheconnectapi.connection import Connection

# Where to look for the token file, in order. Override with PORSCHE_SESSION.
_DEFAULT_CANDIDATES = (
    "./porsche.session",
    "~/.config/porsche-connect-mcp/porsche.session",
    "~/.porsche.session",
)


def session_path() -> Path:
    """Resolve the session file path.

    PORSCHE_SESSION wins; otherwise the first existing default candidate;
    otherwise the first candidate (so the error message points somewhere sane).
    """
    env = os.environ.get("PORSCHE_SESSION")
    if env:
        return Path(env).expanduser()
    for cand in _DEFAULT_CANDIDATES:
        p = Path(cand).expanduser()
        if p.exists():
            return p
    return Path(_DEFAULT_CANDIDATES[0]).expanduser()


def load_token() -> dict:
    p = session_path()
    if not p.exists():
        raise FileNotFoundError(
            f"Porsche session file not found at {p}. Log in once with "
            "`porschecli` (writes the token file), or set PORSCHE_SESSION to its path."
        )
    with p.open(encoding="utf-8") as f:
        return json.load(f)


def connect() -> tuple[Connection, PorscheConnectAccount]:
    """Build an authenticated Connection + Account from the cached token."""
    token = load_token()
    conn = Connection(token=token)
    account = PorscheConnectAccount(connection=conn)
    return conn, account


def mask_vin(vin: str | None) -> str:
    """Mask a VIN for logs/output: keep only the last 4 characters."""
    if not vin:
        return "<none>"
    vin = str(vin)
    if len(vin) <= 4:
        return "*" * len(vin)
    return "*" * (len(vin) - 4) + vin[-4:]

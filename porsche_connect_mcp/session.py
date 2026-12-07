"""Session / token handling for Porsche Connect.

We never deal with passwords, S-PIN or CAPTCHA here. Logging in is done once by
the user with `porschecli`, which writes a session file containing OAuth tokens.

Token lifecycle
---------------
The access token is short-lived; pyporscheconnectapi refreshes it from the
refresh token when it expires. Porsche's identity service may *rotate* the
refresh token on each refresh (the library's own `porschecli` writes the token
back after every run). If we kept refreshing from a stale refresh token, the
second refresh would fail, and reuse detection could revoke the whole token
family (logging out `porschecli` too). So:

  * One Connection per process, kept in memory: the token is refreshed once and
    reused; the library's token_lock serialises concurrent refreshes.
  * After each tool call, if the token changed, it is written back to its store
    (a local file, or Google Secret Manager on Cloud Run).
  * A token without an access token (refresh failed) is never saved; the cached
    connection is dropped so the next call reloads from the store.

Store selection
---------------
  * PORSCHE_SECRET set  -> Secret Manager. Either a full resource name
    "projects/<p>/secrets/<s>" or a bare secret name plus GOOGLE_CLOUD_PROJECT.
  * otherwise           -> file at session_path() (PORSCHE_SESSION or defaults).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Protocol

import httpx
from pyporscheconnectapi.account import PorscheConnectAccount
from pyporscheconnectapi.connection import Connection

_LOG = logging.getLogger(__name__)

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


def mask_vin(vin: str | None) -> str:
    """Mask a VIN for logs/output: keep only the last 4 characters."""
    if not vin:
        return "<none>"
    vin = str(vin)
    if len(vin) <= 4:
        return "*" * len(vin)
    return "*" * (len(vin) - 4) + vin[-4:]


# --------------------------------------------------------------------------- #
# Token stores
# --------------------------------------------------------------------------- #
class TokenStore(Protocol):
    async def load(self) -> dict: ...
    async def save(self, token: dict) -> None: ...
    def describe(self) -> str: ...


class FileTokenStore:
    """Token kept in a JSON file (local / Docker)."""

    def __init__(self, path: Path):
        self.path = path

    def describe(self) -> str:
        return f"file:{self.path}"

    async def load(self) -> dict:
        if not self.path.exists():
            raise FileNotFoundError(
                f"Porsche session file not found at {self.path}. Log in once with "
                "`porschecli` (writes the token file), or set PORSCHE_SESSION to its path."
            )
        return json.loads(self.path.read_text(encoding="utf-8"))

    async def save(self, token: dict) -> None:
        data = json.dumps(token, ensure_ascii=False, indent=2)
        try:
            # Atomic replace within the same directory (works for a directory mount).
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".porsche.session.")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(data)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        except OSError:
            # A single bind-mounted file cannot be replaced (EBUSY/EXDEV);
            # fall back to rewriting it in place.
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(data)


class SecretManagerTokenStore:
    """Token kept in Google Secret Manager (Cloud Run).

    Talks to the REST API with the runtime service account's token from the
    metadata server, so no extra dependency is needed. Each save adds a new
    version and destroys enabled versions older than the newest `keep`, so old
    (possibly rotated-out) refresh tokens don't pile up.
    """

    _API = "https://secretmanager.googleapis.com/v1"
    _METADATA_TOKEN = (
        "http://metadata.google.internal/computeMetadata/v1/"
        "instance/service-accounts/default/token"
    )

    def __init__(self, resource: str, *, keep: int = 2, client: httpx.AsyncClient | None = None):
        self.resource = resource  # projects/<p>/secrets/<s>
        self.keep = keep
        self._client = client or httpx.AsyncClient(timeout=20.0)
        self._gtoken: str | None = None
        self._gtoken_exp = 0.0

    def describe(self) -> str:
        return f"secretmanager:{self.resource}"

    async def _auth(self) -> dict[str, str]:
        if not self._gtoken or time.time() > self._gtoken_exp - 60:
            r = await self._client.get(self._METADATA_TOKEN, headers={"Metadata-Flavor": "Google"})
            r.raise_for_status()
            body = r.json()
            self._gtoken = body["access_token"]
            self._gtoken_exp = time.time() + int(body.get("expires_in", 300))
        return {"Authorization": f"Bearer {self._gtoken}"}

    async def load(self) -> dict:
        r = await self._client.get(
            f"{self._API}/{self.resource}/versions/latest:access", headers=await self._auth()
        )
        r.raise_for_status()
        raw = base64.b64decode(r.json()["payload"]["data"])
        return json.loads(raw)

    async def save(self, token: dict) -> None:
        data = base64.b64encode(json.dumps(token, ensure_ascii=False).encode()).decode()
        r = await self._client.post(
            f"{self._API}/{self.resource}:addVersion",
            headers=await self._auth(),
            json={"payload": {"data": data}},
        )
        r.raise_for_status()
        await self._prune()

    async def _prune(self) -> None:
        """Destroy enabled versions older than the newest `keep` (best effort)."""
        try:
            r = await self._client.get(
                f"{self._API}/{self.resource}/versions",
                headers=await self._auth(),
                params={"filter": "state:ENABLED"},
            )
            r.raise_for_status()
            versions = r.json().get("versions", [])
            versions.sort(key=lambda v: int(v["name"].rsplit("/", 1)[1]), reverse=True)
            for v in versions[self.keep:]:
                await self._client.post(f"{self._API}/{v['name']}:destroy", headers=await self._auth())
        except Exception as exc:  # noqa: BLE001 - pruning must never break a call
            _LOG.warning("secret version pruning failed: %r", exc)


def make_store() -> TokenStore:
    secret = os.environ.get("PORSCHE_SECRET")
    if secret:
        if not secret.startswith("projects/"):
            project = os.environ.get("GOOGLE_CLOUD_PROJECT")
            if not project:
                raise ValueError("PORSCHE_SECRET is a bare name; set GOOGLE_CLOUD_PROJECT too")
            secret = f"projects/{project}/secrets/{secret}"
        return SecretManagerTokenStore(secret)
    return FileTokenStore(session_path())


# --------------------------------------------------------------------------- #
# Process-wide session
# --------------------------------------------------------------------------- #
def _fingerprint(token: dict) -> tuple:
    return (token.get("access_token"), token.get("refresh_token"))


class PorscheSession:
    """One authenticated Connection per process, with token write-back."""

    def __init__(self, store: TokenStore):
        self.store = store
        self._conn: Connection | None = None
        self._saved: tuple | None = None
        self._lock = asyncio.Lock()

    async def connection(self) -> Connection:
        async with self._lock:
            if self._conn is None:
                token = await self.store.load()
                # Own HTTP client: the library's default client is shared across
                # all Connections and closed by Connection.close().
                self._conn = Connection(token=token, async_client=httpx.AsyncClient())
                self._saved = _fingerprint(self._conn.token)
            return self._conn

    async def persist_if_changed(self) -> None:
        async with self._lock:
            conn = self._conn
            if conn is None:
                return
            token = dict(conn.token)
            if not token.get("access_token") or not token.get("refresh_token"):
                # Refresh failed: never overwrite the stored token with a broken
                # one. Drop the cache so the next call reloads from the store
                # (e.g. after the user re-logs in and re-uploads).
                _LOG.warning("token unusable after call; dropping cached connection")
                self._conn = None
                self._saved = None
                return
            fp = _fingerprint(token)
            if fp == self._saved:
                return
            try:
                await self.store.save(token)
                self._saved = fp
                _LOG.info("token updated -> saved to %s", self.store.describe())
            except Exception as exc:  # noqa: BLE001
                # Keep serving from memory; retry the save after the next call.
                _LOG.error("failed to save refreshed token to %s: %r", self.store.describe(), exc)


_session: PorscheSession | None = None


def get_session() -> PorscheSession:
    global _session
    if _session is None:
        _session = PorscheSession(make_store())
    return _session


async def acquire() -> tuple[Connection, PorscheConnectAccount]:
    """Get the shared authenticated Connection + a fresh Account for one tool call."""
    conn = await get_session().connection()
    return conn, PorscheConnectAccount(connection=conn)


async def release() -> None:
    """Call after each tool call (in `finally`): persists a refreshed token."""
    await get_session().persist_if_changed()

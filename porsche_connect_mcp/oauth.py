"""OAuth 2.1 authorization server for the remote (Cloud Run) deployment.

claude.ai custom connectors authenticate with OAuth: they discover this server
through RFC 9728 / RFC 8414 metadata, register with Dynamic Client Registration
(RFC 7591), and run the authorization-code flow with PKCE S256. The MCP SDK
supplies the endpoints (metadata, /register, /authorize, /token, the bearer
middleware and the 401 + WWW-Authenticate challenge); this module supplies the
provider behind them.

Who may connect: only the owner. /authorize does not issue a code by itself; it
sends the browser to /oauth/login, which asks for the owner passphrase
(OWNER_PASSPHRASE, kept in Secret Manager). Registration is limited to the
allowed redirect URIs (claude.ai's callback by default), so a code can only ever
be delivered there.

Stateless by design: Cloud Run scales to zero and loses memory, so clients,
authorization codes, access tokens and refresh tokens are all HMAC-signed blobs
(key: OAUTH_SIGNING_KEY). Nothing needs to be stored. Consequences:
  - Rotating OAUTH_SIGNING_KEY revokes every client and token at once (the
    connector then has to be reconnected).
  - Authorization codes are single-use only within one process (an in-memory
    set; the service runs with --max-instances 1 and codes live 5 minutes).
  - Refreshing issues a new refresh token, but an older one stays valid until
    it expires (no server-side store to invalidate it).

Environment:
  PUBLIC_URL          https://<service>.run.app (no path). Enables OAuth.
  OAUTH_SIGNING_KEY   >= 32 random bytes (any string). Required with PUBLIC_URL.
  OWNER_PASSPHRASE    the passphrase typed on the login page. Required.
  OAUTH_ALLOWED_REDIRECT_URIS  optional, comma separated; replaces the default
                      claude.ai callback list.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time
from typing import Any

from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

log = logging.getLogger(__name__)

DEFAULT_REDIRECT_URIS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)
ACCESS_TTL = 3600  # 1 h; claude.ai refreshes proactively
REFRESH_TTL = 90 * 24 * 3600  # 90 days between uses
CODE_TTL = 300
LOGIN_TTL = 600
SUBJECT = "owner"

# Brute-force guard for the passphrase (single instance, so in-memory is enough).
MAX_FAILURES = 5
LOCKOUT_S = 15 * 60


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Signer:
    """Compact HMAC-SHA256 signed JSON: '<kind>.<payload>.<sig>'."""

    def __init__(self, key: str | bytes):
        raw = key.encode() if isinstance(key, str) else key
        if len(raw) < 32:
            raise ValueError("OAUTH_SIGNING_KEY must be at least 32 bytes")
        self._key = raw

    def _sig(self, msg: str) -> str:
        return _b64e(hmac.new(self._key, msg.encode(), hashlib.sha256).digest())

    def derive(self, label: str, value: str) -> str:
        """A deterministic secret derived from the key (e.g. a client secret)."""
        return self._sig(f"{label}:{value}")

    def dumps(self, kind: str, data: dict[str, Any]) -> str:
        body = _b64e(json.dumps(data, separators=(",", ":"), sort_keys=True).encode())
        msg = f"{kind}.{body}"
        return f"{msg}.{self._sig(msg)}"

    def loads(self, kind: str, token: str) -> dict[str, Any] | None:
        """Verified payload, or None if malformed / wrong kind / bad sig / expired."""
        try:
            k, body, sig = token.split(".")
        except (ValueError, AttributeError):
            return None
        if k != kind or not hmac.compare_digest(sig, self._sig(f"{k}.{body}")):
            return None
        try:
            data = json.loads(_b64d(body))
        except ValueError:
            return None
        exp = data.get("exp")
        if exp is not None and exp < time.time():
            return None
        return data


class OwnerOAuthProvider:
    """OAuthAuthorizationServerProvider for a single owner (see module docstring)."""

    def __init__(
        self,
        *,
        public_url: str,
        signing_key: str,
        passphrase: str,
        allowed_redirect_uris: tuple[str, ...] = DEFAULT_REDIRECT_URIS,
    ):
        if not passphrase or len(passphrase) < 12:
            raise ValueError("OWNER_PASSPHRASE must be at least 12 characters")
        self.public_url = public_url.rstrip("/")
        self.resource = f"{self.public_url}/mcp"
        self.signer = Signer(signing_key)
        self._passphrase_digest = hashlib.sha256(passphrase.encode()).digest()
        self.allowed_redirect_uris = tuple(allowed_redirect_uris)
        self._used_codes: dict[str, float] = {}
        self._failures: list[float] = []

    # ---- clients (DCR) ---------------------------------------------------- #
    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in (client_info.redirect_uris or [])]
        if not uris or any(u not in self.allowed_redirect_uris for u in uris):
            raise RegistrationError(
                "invalid_redirect_uri", "redirect_uris must be the allowed connector callback(s)"
            )
        # Make the registration self-contained: the client_id carries the
        # metadata (signed), and the secret is derived from it. The SDK echoes
        # this same object as the registration response.
        meta = {
            "r": uris,
            "m": client_info.token_endpoint_auth_method or "client_secret_post",
            "n": (client_info.client_name or "")[:60],
            "t": int(time.time()),
        }
        client_id = self.signer.dumps("c", meta)
        client_info.client_id = client_id
        client_info.client_secret = (
            None if meta["m"] == "none" else self.signer.derive("client-secret", client_id)
        )
        log.info("registered OAuth client %r", meta["n"])

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        meta = self.signer.loads("c", client_id)
        if meta is None:
            return None
        method = meta.get("m", "client_secret_post")
        return OAuthClientInformationFull(
            client_id=client_id,
            client_secret=None if method == "none" else self.signer.derive("client-secret", client_id),
            client_secret_expires_at=None if method == "none" else 0,
            client_id_issued_at=meta.get("t"),
            redirect_uris=meta["r"],
            token_endpoint_auth_method=method,
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            client_name=meta.get("n") or None,
        )

    # ---- authorize -> owner login --------------------------------------- #
    def _check_resource(self, resource: str | None) -> str:
        if resource is None:
            return self.resource
        if resource.rstrip("/") not in (self.resource, self.public_url):
            raise AuthorizeError("invalid_target", "unknown resource")
        return self.resource

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        resource = self._check_resource(params.resource)
        pending = self.signer.dumps(
            "l",
            {
                "cid": client.client_id,
                "ru": str(params.redirect_uri),
                "rue": params.redirect_uri_provided_explicitly,
                "cc": params.code_challenge,
                "st": params.state,
                "sc": params.scopes or [],
                "res": resource,
                "cn": client.client_name or "",
                "exp": int(time.time()) + LOGIN_TTL,
            },
        )
        return construct_redirect_uri(f"{self.public_url}/oauth/login", req=pending)

    def _locked(self) -> bool:
        now = time.time()
        self._failures = [t for t in self._failures if now - t < LOCKOUT_S]
        return len(self._failures) >= MAX_FAILURES

    def check_passphrase(self, candidate: str) -> bool:
        if self._locked():
            return False
        ok = hmac.compare_digest(hashlib.sha256(candidate.encode()).digest(), self._passphrase_digest)
        if not ok:
            self._failures.append(time.time())
            log.warning("owner login failed (%d recent failures)", len(self._failures))
        return ok

    def issue_code(self, pending: dict[str, Any]) -> str:
        return self.signer.dumps(
            "code",
            {
                "cid": pending["cid"],
                "ru": pending["ru"],
                "rue": pending["rue"],
                "cc": pending["cc"],
                "sc": pending["sc"],
                "res": pending["res"],
                "jti": secrets.token_urlsafe(16),
                "exp": int(time.time()) + CODE_TTL,
            },
        )

    async def login(self, request: Request) -> Response:
        """GET: passphrase form. POST: verify, then redirect to the client with a code."""
        if request.method == "GET":
            req = request.query_params.get("req", "")
            pending = self.signer.loads("l", req)
            if pending is None:
                return _page("リンクの有効期限が切れています。コネクタの接続をやり直してください。", status=400)
            return _login_form(req, pending.get("cn") or "MCP client")

        form = await request.form()
        req = str(form.get("req", ""))
        pending = self.signer.loads("l", req)
        if pending is None:
            return _page("リンクの有効期限が切れています。コネクタの接続をやり直してください。", status=400)
        if self._locked():
            return _page("試行回数が多すぎます。しばらく待ってからやり直してください。", status=429)
        if not self.check_passphrase(str(form.get("passphrase", ""))):
            return _login_form(req, pending.get("cn") or "MCP client", error=True)
        code = self.issue_code(pending)
        log.info("owner login ok; code issued")
        return RedirectResponse(
            construct_redirect_uri(pending["ru"], code=code, state=pending.get("st")),
            status_code=302,
            headers=_NO_STORE,
        )

    # ---- codes / tokens -------------------------------------------------- #
    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        data = self.signer.loads("code", authorization_code)
        if data is None or data["cid"] != client.client_id:
            return None
        now = time.time()
        self._used_codes = {j: e for j, e in self._used_codes.items() if e > now}
        if data["jti"] in self._used_codes:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=data["sc"],
            expires_at=data["exp"],
            client_id=data["cid"],
            code_challenge=data["cc"],
            redirect_uri=data["ru"],
            redirect_uri_provided_explicitly=data["rue"],
            resource=data["res"],
            subject=SUBJECT,
        )

    def _tokens(self, client_id: str, scopes: list[str], resource: str) -> OAuthToken:
        now = int(time.time())
        base = {"cid": client_id, "sc": scopes, "res": resource, "sub": SUBJECT}
        access = self.signer.dumps("at", {**base, "exp": now + ACCESS_TTL, "jti": secrets.token_urlsafe(8)})
        refresh = self.signer.dumps("rt", {**base, "exp": now + REFRESH_TTL, "jti": secrets.token_urlsafe(8)})
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            scope=" ".join(scopes) or None,
            refresh_token=refresh,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        data = self.signer.loads("code", authorization_code.code)
        if data is None or data["jti"] in self._used_codes:
            raise TokenError("invalid_grant", "authorization code already used or invalid")
        self._used_codes[data["jti"]] = data["exp"]
        return self._tokens(client.client_id, authorization_code.scopes, authorization_code.resource or self.resource)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        data = self.signer.loads("rt", refresh_token)
        if data is None or data["cid"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=data["cid"],
            scopes=data["sc"],
            expires_at=data["exp"],
            resource=data["res"],
            subject=data.get("sub"),
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        return self._tokens(client.client_id, scopes or refresh_token.scopes, refresh_token.resource or self.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        data = self.signer.loads("at", token)
        if data is None:
            return None
        return AccessToken(
            token=token,
            client_id=data["cid"],
            scopes=data["sc"],
            expires_at=data["exp"],
            resource=data["res"],
            subject=data.get("sub"),
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        # Stateless tokens cannot be revoked individually; rotate OAUTH_SIGNING_KEY.
        return None


# --------------------------------------------------------------------------- #
# Login page
# --------------------------------------------------------------------------- #
_NO_STORE = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
}
_STYLE = (
    "body{font-family:-apple-system,system-ui,sans-serif;max-width:28rem;margin:3rem auto;padding:0 1rem;}"
    "input{font-size:1.1rem;width:100%;padding:.6rem;margin:.5rem 0;box-sizing:border-box}"
    "button{font-size:1.1rem;padding:.6rem 1.2rem}.err{color:#b00}"
)


def _page(message: str, status: int = 200) -> HTMLResponse:
    body = (
        f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>porsche-connect-mcp</title><style>{_STYLE}</style><p>{html.escape(message)}</p>"
    )
    return HTMLResponse(body, status_code=status, headers=_NO_STORE)


def _login_form(req: str, client_name: str, error: bool = False) -> HTMLResponse:
    err = "<p class=err>パスフレーズが違います。</p>" if error else ""
    body = (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>porsche-connect-mcp</title><style>{_STYLE}</style>"
        "<h1>porsche-connect-mcp</h1>"
        f"<p>{html.escape(client_name)} がこのサーバ（実車のナビ送信を含む）への接続を求めています。"
        "所有者のパスフレーズを入力してください。</p>"
        f"{err}<form method=post action='/oauth/login'>"
        f"<input type=hidden name=req value='{html.escape(req, quote=True)}'>"
        "<input type=password name=passphrase autocomplete=current-password autofocus required>"
        "<button type=submit>許可する</button></form>"
    )
    return HTMLResponse(body, status_code=401 if error else 200, headers=_NO_STORE)


# --------------------------------------------------------------------------- #
# Wiring
# --------------------------------------------------------------------------- #
def from_env() -> OwnerOAuthProvider | None:
    """Build the provider from the environment, or None when PUBLIC_URL is unset."""
    public_url = os.environ.get("PUBLIC_URL", "").strip()
    if not public_url:
        return None
    if not public_url.startswith("https://") and not public_url.startswith("http://localhost"):
        raise RuntimeError("PUBLIC_URL must be https:// (or http://localhost for testing)")
    key = os.environ.get("OAUTH_SIGNING_KEY", "")
    passphrase = os.environ.get("OWNER_PASSPHRASE", "")
    if not key or not passphrase:
        raise RuntimeError("PUBLIC_URL is set, so OAUTH_SIGNING_KEY and OWNER_PASSPHRASE are required")
    extra = os.environ.get("OAUTH_ALLOWED_REDIRECT_URIS", "").strip()
    allowed = tuple(u.strip() for u in extra.split(",") if u.strip()) if extra else DEFAULT_REDIRECT_URIS
    return OwnerOAuthProvider(
        public_url=public_url, signing_key=key, passphrase=passphrase, allowed_redirect_uris=allowed
    )


def auth_settings(provider: OwnerOAuthProvider) -> AuthSettings:
    return AuthSettings(
        issuer_url=AnyHttpUrl(provider.public_url),
        resource_server_url=AnyHttpUrl(provider.resource),
        validate_token_resource=True,
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=False),
    )

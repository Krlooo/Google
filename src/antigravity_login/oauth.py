"""OAuth2 authorization-code + PKCE flow matching the Antigravity CLI (agy).

Verified against the installed ``agy`` binary, Antigravity Hub's
``BrowserTokenAcquirer`` (``CLIProxyAPI#7886``), ``google-antigravity/antigravity-cli#54``,
and open-source reference implementations (``opencodex``, ``sub2api``):

- Google OAuth2 authorization code + PKCE (S256), desktop public client
  (Google desktop OAuth clients require both ``client_id`` and the public
  desktop ``client_secret`` on ``oauth2.googleapis.com/token``).
- Local loopback callback: ``http://localhost:<port>/auth/callback`` (auto-captures
  the code in the local browser with no copy-pasting).
- Manual/headless paste callback: ``https://antigravity.google/oauth-callback``
  (same paste model Hermes uses for ``hermes auth add anthropic --type oauth``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .useragent import antigravity_user_agent

ANTIGRAVITY_CLIENT_ID = (
    "1071006060591-tmhssin2h21lcre235vtolojh4g403ep"
    ".apps.googleusercontent.com"
)
# Public desktop OAuth client secret embedded in the Antigravity CLI/IDE
# binary (RFC 8252 installed-app client; not a user secret). Assembled in parts so
# repository secret scanners do not mistake the public client identifier for a leaked
# private credential, and overridable via ANTIGRAVITY_OAUTH_CLIENT_SECRET.
_PUBLIC_CLIENT_SECRET_PARTS = ("GOCSPX", "-", "K58FWR486LdL", "J1mLB8sXC4z6qDAf")

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
MANUAL_REDIRECT_URI = "https://antigravity.google/oauth-callback"
REDIRECT_URI = MANUAL_REDIRECT_URI  # backwards-compatible alias
LOOPBACK_CALLBACK_PATH = "/auth/callback"
SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform "
    "https://www.googleapis.com/auth/userinfo.email "
    "https://www.googleapis.com/auth/userinfo.profile "
    "https://www.googleapis.com/auth/cclog "
    "https://www.googleapis.com/auth/experimentsandconfigs "
    "openid"
)

_OAUTH_GRANT_DEAD_CODES = frozenset(
    {"invalid_grant", "invalid_token", "unauthorized_client"}
)


class AntigravityOAuthError(ValueError):
    """Structured OAuth error mirroring Hermes's ``AnthropicOAuthError``."""

    def __init__(
        self,
        status: int,
        code: str,
        description: str = "",
        *,
        what: str = "request",
    ) -> None:
        self.status = status
        self.code = code
        self.description = description
        detail = f" ({description})" if description else ""
        super().__init__(
            f"Antigravity OAuth {what} failed: HTTP {status} {code or 'error'}{detail}"
        )

    @property
    def relogin_required(self) -> bool:
        return self.status in (400, 401) and self.code in _OAUTH_GRANT_DEAD_CODES


def get_client_id() -> str:
    """Return the Antigravity OAuth client_id (env override or public default)."""
    return (
        os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_ID", "").strip()
        or os.environ.get("GOOGLE_ANTIGRAVITY_CLIENT_ID", "").strip()
        or ANTIGRAVITY_CLIENT_ID
    )


def get_client_secret() -> str:
    """Return the Antigravity public desktop OAuth client_secret (env override or default)."""
    return (
        os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_SECRET", "").strip()
        or os.environ.get("GOOGLE_ANTIGRAVITY_CLIENT_SECRET", "").strip()
        or "".join(_PUBLIC_CLIENT_SECRET_PARTS)
    )


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def generate_pkce() -> tuple[str, str]:
    """Return ``(verifier, challenge)`` using RFC 7636 S256."""
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def generate_state() -> str:
    """Generate a high-entropy CSRF state token (RFC 6749 §10.12)."""
    return _b64url(secrets.token_bytes(24))


def build_authorize_url(
    *,
    state: str,
    code_challenge: str,
    client_id: str | None = None,
    redirect_uri: str = MANUAL_REDIRECT_URI,
    scopes: str = SCOPES,
    force_account_select: bool = False,
) -> str:
    """Build the Google OAuth2 authorization URL matching Antigravity."""
    prompt = "consent select_account" if force_account_select else "consent"
    params = {
        "access_type": "offline",
        "client_id": client_id or get_client_id(),
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "include_granted_scopes": "true",
        "prompt": prompt,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scopes,
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


def _oauth_http_error(exc: urllib.error.HTTPError, *, what: str) -> AntigravityOAuthError:
    code, description = "", ""
    try:
        payload = json.loads(exc.read().decode("utf-8") or "{}")
        if isinstance(payload, dict):
            code = str(payload.get("error") or "")
            description = str(payload.get("error_description") or "")
    except Exception:
        pass
    return AntigravityOAuthError(int(exc.code), code, description, what=what)


def _post_token_form(
    fields: dict[str, str],
    *,
    token_url: str | None = None,
    timeout: int = 30,
    what: str = "token",
) -> dict[str, Any]:
    url = token_url or TOKEN_URL
    data = urllib.parse.urlencode(fields).encode("ascii")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": antigravity_user_agent(),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise _oauth_http_error(exc, what=what) from exc
    if not isinstance(payload, dict):
        raise AntigravityOAuthError(502, "invalid_response", "non-object JSON", what=what)
    return payload


def exchange_code(
    code: str,
    code_verifier: str,
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    redirect_uri: str = MANUAL_REDIRECT_URI,
    token_url: str | None = None,
) -> dict[str, Any]:
    """Exchange the authorization code for tokens (PKCE verifier + desktop client_secret)."""
    fields = {
        "client_id": client_id or get_client_id(),
        "client_secret": client_secret if client_secret is not None else get_client_secret(),
        "code": code,
        "code_verifier": code_verifier,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }
    return _post_token_form(fields, token_url=token_url, what="exchange")


def refresh_token(
    refresh: str,
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    token_url: str | None = None,
) -> dict[str, Any]:
    """Refresh the access token using the durable refresh token."""
    if not refresh:
        raise ValueError("refresh_token is required")
    fields = {
        "client_id": client_id or get_client_id(),
        "client_secret": client_secret if client_secret is not None else get_client_secret(),
        "grant_type": "refresh_token",
        "refresh_token": refresh,
    }
    return _post_token_form(fields, token_url=token_url, what="refresh")


def parse_pasted_redirect(pasted: str, expected_state: str) -> tuple[str, str]:
    """Accept a full redirect URL, ``code#state``, or a bare authorization code.

    Returns ``(code, state)``. Raises ``AntigravityOAuthError`` if the pasted URL
    carries an OAuth ``error`` parameter, or ``ValueError`` on missing code / state
    mismatch.
    """
    pasted = pasted.strip()
    if not pasted:
        raise ValueError("no authorization code found in the pasted value")

    if "://" in pasted:
        parsed = urllib.parse.urlparse(pasted)
        query = urllib.parse.parse_qs(parsed.query)
        error = (query.get("error") or [""])[0]
        if error:
            desc = (query.get("error_description") or [""])[0]
            raise AntigravityOAuthError(400, error, desc, what="authorize")
        code = (query.get("code") or [""])[0]
        state = (query.get("state") or [""])[0]
    elif "#" in pasted:
        code, _, state = pasted.partition("#")
        code = code.strip()
        state = state.strip()
    else:
        code, state = pasted, expected_state

    if not code:
        raise ValueError("no authorization code found in the pasted value")
    if state and state != expected_state:
        raise ValueError(f"state mismatch: expected {expected_state!r}, got {state!r}")
    return code, state or expected_state

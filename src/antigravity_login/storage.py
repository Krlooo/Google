"""Token persistence and auto-refresh resolution compatible with the agy CLI.

``agy`` stores its credential as JSON at ``~/.gemini/antigravity-cli/antigravity-oauth-token``::

    {
      "token": {
        "access_token": "ya29....",
        "token_type": "Bearer",
        "refresh_token": "1//04....",
        "expiry": "2026-05-20T17:19:27.000000000Z"
      },
      "auth_method": "consumer"
    }

This module preserves that exact layout (so ``agy`` and this tool share one credential),
optionally persists discovered metadata (``email``, ``project_id``, ``plan``, ``account_id``)
without clobbering it across token rotations (mirroring Hermes's ``_rotated_claude_oauth_entry``),
and provides ``resolve_token()`` + ``to_hermes_pool_entry()`` for Hermes integration.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import oauth

DEFAULT_TOKEN_PATH = Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"


def _parse_expiry(value: Any) -> Optional[datetime]:
    """Parse agy's RFC3339-with-nanos expiry (or plain RFC3339); None if absent."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if "." in text:
        head, _, tail = text.partition(".")
        digits = ""
        for ch in tail:
            if ch.isdigit():
                digits += ch
            else:
                break
        if digits:
            text = f"{head}.{digits[:6].ljust(6, '0')}" + text[len(head) + 1 + len(digits) :]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def compute_expiry_iso(tokens: dict[str, Any], *, now: Optional[datetime] = None) -> str:
    """Compute an RFC3339 UTC ``expiry`` string from a token-endpoint response."""
    if isinstance(tokens.get("expiry"), str) and tokens["expiry"].strip():
        return tokens["expiry"].strip()
    expires_in = tokens.get("expires_in")
    if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool) and expires_in > 0:
        base = now or datetime.now(timezone.utc)
        return (base + timedelta(seconds=int(expires_in))).isoformat().replace("+00:00", "Z")
    return ""


def _read_raw_payload(path: Path) -> Optional[dict[str, Any]]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def load_tokens(path: Path = DEFAULT_TOKEN_PATH) -> Optional[dict[str, Any]]:
    """Return the ``token`` dict from the agy file, or None when missing/corrupt."""
    payload = _read_raw_payload(path)
    token = payload.get("token") if payload else None
    return token if isinstance(token, dict) and token.get("access_token") else None


def load_metadata(path: Path = DEFAULT_TOKEN_PATH) -> dict[str, Any]:
    """Return any stored account metadata (email, project_id, plan, account_id)."""
    payload = _read_raw_payload(path)
    meta = payload.get("metadata") if payload else None
    return dict(meta) if isinstance(meta, dict) else {}


def save_tokens(
    token: dict[str, Any],
    path: Path = DEFAULT_TOKEN_PATH,
    *,
    auth_method: str = "consumer",
    metadata: Optional[dict[str, Any]] = None,
) -> None:
    """Atomically write the agy-compatible payload (0600, tmp+fsync+replace).

    When *metadata* is omitted, any existing ``metadata`` in *path* is preserved across
    rotations so refreshes never drop ``email`` / ``project_id`` / ``plan``.
    """
    path = Path(path)
    existing = _read_raw_payload(path) or {}
    payload: dict[str, Any] = {"token": token, "auth_method": auth_method}

    merged_meta: dict[str, Any] = {}
    if isinstance(existing.get("metadata"), dict):
        merged_meta.update(existing["metadata"])
    if metadata is not None:
        merged_meta.update({k: v for k, v in metadata.items() if v is not None})
    if merged_meta:
        payload["metadata"] = merged_meta

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".antigravity-oauth-token.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def is_expired(
    token: dict[str, Any],
    *,
    now: Optional[datetime] = None,
    buffer_s: int = 60,
) -> bool:
    """True when the access token is expired (or expires within ``buffer_s``)."""
    expiry = _parse_expiry(token.get("expiry"))
    if expiry is None:
        return False
    now = now or datetime.now(timezone.utc)
    return now.timestamp() >= (expiry.timestamp() - buffer_s)


def resolve_token(
    *,
    path: Path = DEFAULT_TOKEN_PATH,
    buffer_s: int = 60,
    refresher: Optional[Callable[[str], dict[str, Any]]] = None,
) -> Optional[str]:
    """Return a valid access token, auto-refreshing and persisting when expired.

    Mirrors Hermes's ``resolve_anthropic_token()`` behavior for the stored Antigravity login.
    """
    token = load_tokens(path)
    if token is None:
        return None
    if not is_expired(token, buffer_s=buffer_s):
        return str(token["access_token"])

    rt = str(token.get("refresh_token") or "").strip()
    if not rt:
        return None
    refresh_fn = refresher or oauth.refresh_token
    refreshed = refresh_fn(rt)
    access = str(refreshed.get("access_token") or "").strip()
    if not access:
        raise ValueError("Antigravity refresh response was missing access_token")

    updated = dict(token)
    updated["access_token"] = access
    updated["token_type"] = refreshed.get("token_type", token.get("token_type", "Bearer"))
    if refreshed.get("refresh_token"):
        updated["refresh_token"] = refreshed["refresh_token"]
    expiry = compute_expiry_iso(refreshed)
    if expiry:
        updated["expiry"] = expiry
    save_tokens(updated, path)
    return access


def to_hermes_pool_entry(path: Path = DEFAULT_TOKEN_PATH) -> Optional[dict[str, Any]]:
    """Export the stored Antigravity login in a Hermes credential-pool compatible dict."""
    token = load_tokens(path)
    if token is None:
        return None
    meta = load_metadata(path)
    expiry_dt = _parse_expiry(token.get("expiry"))
    expires_at_ms = int(expiry_dt.timestamp() * 1000) if expiry_dt else 0
    entry: dict[str, Any] = {
        "provider": "antigravity",
        "auth_type": "oauth",
        "source": "antigravity_pkce",
        "access_token": token["access_token"],
        "refresh_token": token.get("refresh_token", ""),
        "expires_at_ms": expires_at_ms,
    }
    for key in ("email", "account_id", "project_id", "plan"):
        if meta.get(key):
            entry[key] = meta[key]
    return entry

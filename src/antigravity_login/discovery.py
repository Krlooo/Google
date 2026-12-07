"""Google account identity and Cloud Code Assist project discovery for Antigravity.

After OAuth succeeds, Antigravity calls ``cloudcode-pa.googleapis.com/v1internal:loadCodeAssist``
(and falls back to polling ``v1internal:onboardUser`` on first-time accounts) to discover the
``cloudaicompanionProject`` bound to the user's account, plus ``userinfo`` for email/account ID.
"""

from __future__ import annotations

import base64
import json
import platform
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Optional

USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
PROD_API = "https://cloudcode-pa.googleapis.com"
DAILY_API = "https://daily-cloudcode-pa.googleapis.com"
API_VERSION = "v1internal"
DEFAULT_IDE_VERSION = "1.23.2"


@dataclass(frozen=True)
class AccountInfo:
    email: Optional[str] = None
    account_id: Optional[str] = None
    name: Optional[str] = None
    project_id: Optional[str] = None
    plan: Optional[str] = None

    def to_metadata(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.email:
            out["email"] = self.email
        if self.account_id:
            out["account_id"] = self.account_id
        if self.name:
            out["name"] = self.name
        if self.project_id:
            out["project_id"] = self.project_id
        if self.plan:
            out["plan"] = self.plan
        return out


def antigravity_user_agent(version: str = DEFAULT_IDE_VERSION) -> str:
    sys_name = platform.system().lower() or "linux"
    if sys_name == "darwin":
        os_label = "darwin"
    elif sys_name == "windows":
        os_label = "windows"
    else:
        os_label = "linux"
    machine = platform.machine().lower()
    arch = "arm64" if machine in {"arm64", "aarch64"} else "amd64"
    return f"antigravity/{version} {os_label}/{arch}"


def normalize_project_id(raw: Any) -> Optional[str]:
    """Extract a bare Google Cloud project ID, stripping an optional ``projects/`` prefix."""
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    if not trimmed:
        return None
    if any(ord(ch) < 32 or ch.isspace() for ch in trimmed):
        return None
    prefix = "projects/"
    if trimmed.lower().startswith(prefix):
        trimmed = trimmed[len(prefix) :]
    if not trimmed or "/" in trimmed:
        return None
    return trimmed


def _extract_project_id(data: Any) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    for key in ("cloudaicompanionProject", "projectId", "project"):
        val = data.get(key)
        if isinstance(val, str):
            norm = normalize_project_id(val)
            if norm:
                return norm
        elif isinstance(val, dict):
            norm = normalize_project_id(val.get("id"))
            if norm:
                return norm
    return None


def decode_id_token_claims(id_token: Optional[str]) -> dict[str, Any]:
    """Decode JWT payload claims without verifying signature (for display/fallback only)."""
    if not id_token or "." not in id_token:
        return {}
    parts = id_token.split(".")
    if len(parts) < 2:
        return {}
    segment = parts[1]
    padding = "=" * (-len(segment) % 4)
    try:
        raw = base64.urlsafe_b64decode(segment + padding)
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _request_json(
    url: str,
    *,
    access_token: str,
    method: str = "GET",
    body: Optional[dict[str, Any]] = None,
    timeout: int = 30,
    user_agent: Optional[str] = None,
) -> tuple[int, Optional[dict[str, Any]]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    if user_agent:
        headers["User-Agent"] = user_agent
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw else None
            return int(resp.status), parsed if isinstance(parsed, dict) else None
    except urllib.error.HTTPError as exc:
        try:
            parsed = json.loads(exc.read().decode("utf-8") or "{}")
        except Exception:
            parsed = None
        return int(exc.code), parsed if isinstance(parsed, dict) else None


def fetch_userinfo(
    access_token: str,
    *,
    userinfo_url: Optional[str] = None,
    id_token: Optional[str] = None,
    timeout: int = 15,
) -> dict[str, Optional[str]]:
    """Fetch Google user identity (email, account_id, name) with JWT fallback."""
    status, data = _request_json(
        userinfo_url or USERINFO_URL,
        access_token=access_token,
        method="GET",
        timeout=timeout,
    )
    if status == 200 and isinstance(data, dict):
        email = data.get("email")
        account_id = data.get("id") or data.get("sub")
        name = data.get("name")
        return {
            "email": email.strip().lower() if isinstance(email, str) and email.strip() else None,
            "account_id": str(account_id).strip() if account_id else None,
            "name": name.strip() if isinstance(name, str) and name.strip() else None,
        }

    claims = decode_id_token_claims(id_token)
    email = claims.get("email")
    sub = claims.get("sub")
    name = claims.get("name")
    return {
        "email": email.strip().lower() if isinstance(email, str) and email.strip() else None,
        "account_id": str(sub).strip() if sub else None,
        "name": name.strip() if isinstance(name, str) and name.strip() else None,
    }


def load_code_assist(
    access_token: str,
    *,
    prod_api: Optional[str] = None,
    timeout: int = 20,
) -> Optional[dict[str, Optional[str]]]:
    """Call ``v1internal:loadCodeAssist`` to discover project_id, plan, and default tier."""
    base = (prod_api or PROD_API).rstrip("/")
    status, payload = _request_json(
        f"{base}/{API_VERSION}:loadCodeAssist",
        access_token=access_token,
        method="POST",
        body={"metadata": {"ideType": "ANTIGRAVITY"}},
        timeout=timeout,
        user_agent=antigravity_user_agent(),
    )
    if status != 200 or not isinstance(payload, dict):
        return None

    def _tier_id(obj: Any) -> Optional[str]:
        if isinstance(obj, dict) and isinstance(obj.get("id"), str) and obj["id"].strip():
            return obj["id"].strip()
        return None

    default_tier_id: Optional[str] = None
    allowed = payload.get("allowedTiers")
    if isinstance(allowed, list):
        for entry in allowed:
            if isinstance(entry, dict) and entry.get("isDefault") is True:
                tid = _tier_id(entry)
                if tid:
                    default_tier_id = tid
                    break

    return {
        "project_id": _extract_project_id(payload),
        "plan": _tier_id(payload.get("paidTier")) or _tier_id(payload.get("currentTier")),
        "default_tier_id": default_tier_id,
    }


def onboard_user(
    access_token: str,
    *,
    tier_id: str = "free-tier",
    daily_api: Optional[str] = None,
    max_attempts: int = 5,
    poll_interval: float = 2.0,
    timeout: int = 20,
) -> Optional[str]:
    """Poll ``v1internal:onboardUser`` until a Cloud Code Assist project is provisioned."""
    base = (daily_api or DAILY_API).rstrip("/")
    url = f"{base}/{API_VERSION}:onboardUser"
    body = {
        "tier_id": tier_id or "free-tier",
        "metadata": {
            "ide_type": "ANTIGRAVITY",
            "ide_name": "antigravity",
            "ide_version": DEFAULT_IDE_VERSION,
        },
    }
    ua = antigravity_user_agent()
    for attempt in range(max_attempts):
        status, payload = _request_json(
            url,
            access_token=access_token,
            method="POST",
            body=body,
            timeout=timeout,
            user_agent=ua,
        )
        if status != 200:
            if status in (429,) or status >= 500:
                if poll_interval > 0 and attempt + 1 < max_attempts:
                    time.sleep(poll_interval)
                continue
            return None
        if isinstance(payload, dict) and payload.get("done") is True:
            return _extract_project_id(payload.get("response"))
        if poll_interval > 0 and attempt + 1 < max_attempts:
            time.sleep(poll_interval)
    return None


def discover_account(
    access_token: str,
    *,
    id_token: Optional[str] = None,
    userinfo_url: Optional[str] = None,
    prod_api: Optional[str] = None,
    daily_api: Optional[str] = None,
    poll_interval: float = 2.0,
) -> AccountInfo:
    """Discover account identity and Cloud Code Assist project/plan for ``access_token``."""
    info = fetch_userinfo(access_token, userinfo_url=userinfo_url, id_token=id_token)
    cca = load_code_assist(access_token, prod_api=prod_api)
    project_id = cca.get("project_id") if cca else None
    plan = cca.get("plan") if cca else None
    default_tier = (cca.get("default_tier_id") if cca else None) or "free-tier"

    if not project_id:
        project_id = onboard_user(
            access_token,
            tier_id=default_tier,
            daily_api=daily_api,
            poll_interval=poll_interval,
        )

    return AccountInfo(
        email=info.get("email"),
        account_id=info.get("account_id"),
        name=info.get("name"),
        project_id=project_id,
        plan=plan,
    )

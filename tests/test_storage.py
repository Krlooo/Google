import json
import os
from datetime import datetime, timedelta, timezone

from antigravity_login import storage


def _token(expiry: str | None = None) -> dict:
    return {
        "access_token": "ya29.test",
        "token_type": "Bearer",
        "refresh_token": "1//04test",
        "expiry": expiry or "",
    }


def test_save_and_load_roundtrip(tmp_path):
    path = tmp_path / "antigravity-oauth-token"
    storage.save_tokens(_token(), path)
    loaded = storage.load_tokens(path)
    assert loaded == _token()
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0  # 0600 (Windows chmod is limited)


def test_agy_payload_layout_and_optional_metadata(tmp_path):
    path = tmp_path / "antigravity-oauth-token"
    storage.save_tokens(
        _token(),
        path,
        metadata={"email": "dev@example.com", "project_id": "proj-1", "plan": "free-tier"},
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["auth_method"] == "consumer"
    assert payload["token"] == _token()
    assert payload["metadata"]["project_id"] == "proj-1"
    loaded_meta = storage.load_metadata(path)
    assert loaded_meta["email"] == "dev@example.com"


def test_save_tokens_preserves_existing_metadata_when_not_overridden(tmp_path):
    path = tmp_path / "antigravity-oauth-token"
    storage.save_tokens(
        _token(),
        path,
        metadata={"email": "dev@example.com", "project_id": "proj-1"},
    )
    rotated = dict(_token(), access_token="ya29.rotated")
    storage.save_tokens(rotated, path)
    assert storage.load_tokens(path)["access_token"] == "ya29.rotated"
    assert storage.load_metadata(path)["project_id"] == "proj-1"


def test_load_missing_returns_none(tmp_path):
    assert storage.load_tokens(tmp_path / "nope") is None


def test_expiry_parsing_and_is_expired():
    now = datetime(2026, 5, 20, 12, 0, 0, tzinfo=timezone.utc)
    future_nanos = "2026-05-20T17:19:27.123456789Z"  # agy nanosecond format
    assert not storage.is_expired(_token(future_nanos), now=now)
    past = (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    assert storage.is_expired(_token(past), now=now)
    assert not storage.is_expired(_token(""), now=now)  # no expiry -> managed


def test_resolve_token_auto_refreshes_and_persists(tmp_path):
    path = tmp_path / "antigravity-oauth-token"
    expired = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    storage.save_tokens(
        _token(expired),
        path,
        metadata={"email": "dev@example.com", "project_id": "proj-1"},
    )

    calls = []

    def fake_refresher(rt: str) -> dict:
        calls.append(rt)
        return {
            "access_token": "ya29.auto-refreshed",
            "token_type": "Bearer",
            "expires_in": 3600,
        }

    resolved = storage.resolve_token(path=path, refresher=fake_refresher)
    assert resolved == "ya29.auto-refreshed"
    assert calls == ["1//04test"]
    persisted = storage.load_tokens(path)
    assert persisted["access_token"] == "ya29.auto-refreshed"
    assert persisted["refresh_token"] == "1//04test"
    assert storage.load_metadata(path)["project_id"] == "proj-1"


def test_to_hermes_pool_entry(tmp_path):
    path = tmp_path / "antigravity-oauth-token"
    future = "2026-05-20T17:19:27Z"
    storage.save_tokens(
        _token(future),
        path,
        metadata={"email": "dev@example.com", "project_id": "proj-1", "plan": "g1-pro-tier"},
    )
    entry = storage.to_hermes_pool_entry(path)
    assert entry["provider"] == "antigravity"
    assert entry["auth_type"] == "oauth"
    assert entry["access_token"] == "ya29.test"
    assert entry["refresh_token"] == "1//04test"
    assert entry["email"] == "dev@example.com"
    assert entry["project_id"] == "proj-1"
    assert entry["expires_at_ms"] > 0

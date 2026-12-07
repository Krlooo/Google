import base64
import hashlib
import http.server
import json
import threading
import urllib.parse

import pytest

from antigravity_login import oauth


class _FakeTokenHandler(http.server.BaseHTTPRequestHandler):
    requests: list[dict[str, str]] = []
    user_agents: list[str] = []
    next_status: int = 200
    next_body: dict = {}

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        fields = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
        self.__class__.requests.append(fields)
        self.__class__.user_agents.append(self.headers.get("User-Agent", ""))
        payload = json.dumps(self.__class__.next_body).encode("utf-8")
        self.send_response(self.__class__.next_status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        return


@pytest.fixture()
def fake_token_server():
    class Handler(_FakeTokenHandler):
        requests = []
        user_agents = []
        next_status = 200
        next_body = {}

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/token", Handler
    finally:
        server.shutdown()
        server.server_close()


def test_pkce_verifier_and_challenge_are_s256():
    verifier, challenge = oauth.generate_pkce()
    assert 43 <= len(verifier) <= 128
    assert all(c.isalnum() or c in "-._~" for c in verifier)
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    assert challenge == expected


def test_public_client_credentials_present_and_overridable(monkeypatch):
    cid = oauth.get_client_id()
    csec = oauth.get_client_secret()
    assert cid == oauth.ANTIGRAVITY_CLIENT_ID
    assert cid.endswith(".apps.googleusercontent.com")
    assert csec.startswith("GOCSPX-") and len(csec) > 15

    monkeypatch.setenv("ANTIGRAVITY_OAUTH_CLIENT_ID", "custom-id")
    monkeypatch.setenv("ANTIGRAVITY_OAUTH_CLIENT_SECRET", "custom-secret")
    assert oauth.get_client_id() == "custom-id"
    assert oauth.get_client_secret() == "custom-secret"


def test_authorize_url_matches_agy_flow():
    url = oauth.build_authorize_url(state="st4te", code_challenge="ch4llenge")
    parsed = urllib.parse.urlparse(url)
    assert parsed.scheme == "https"
    assert parsed.netloc == "accounts.google.com"
    assert parsed.path == "/o/oauth2/v2/auth"
    query = urllib.parse.parse_qs(parsed.query)
    assert query["client_id"] == [oauth.ANTIGRAVITY_CLIENT_ID]
    assert query["response_type"] == ["code"]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["include_granted_scopes"] == ["true"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"] == ["ch4llenge"]
    assert query["state"] == ["st4te"]
    assert query["redirect_uri"] == [oauth.MANUAL_REDIRECT_URI]
    scopes = query["scope"][0].split()
    assert "https://www.googleapis.com/auth/cloud-platform" in scopes
    assert "https://www.googleapis.com/auth/userinfo.email" in scopes
    assert "https://www.googleapis.com/auth/userinfo.profile" in scopes
    assert "https://www.googleapis.com/auth/cclog" in scopes
    assert "https://www.googleapis.com/auth/experimentsandconfigs" in scopes
    assert "openid" in scopes


def test_authorize_url_supports_force_account_select_and_loopback():
    url = oauth.build_authorize_url(
        state="s1",
        code_challenge="c1",
        redirect_uri="http://localhost:51121/auth/callback",
        force_account_select=True,
    )
    query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert query["prompt"] == ["consent select_account"]
    assert query["redirect_uri"] == ["http://localhost:51121/auth/callback"]


def test_parse_pasted_redirect_url_extracts_code_and_state():
    pasted = "https://antigravity.google/oauth-callback?state=abc&code=4%2F0AX4"
    code, state = oauth.parse_pasted_redirect(pasted, expected_state="abc")
    assert code == "4/0AX4"
    assert state == "abc"


def test_parse_bare_code_with_state_hash():
    code, state = oauth.parse_pasted_redirect("code123#abc", expected_state="abc")
    assert code == "code123"
    assert state == "abc"


def test_parse_bare_code_without_state():
    code, state = oauth.parse_pasted_redirect("4/0A-bare-code", expected_state="abc")
    assert code == "4/0A-bare-code"
    assert state == "abc"


def test_parse_pasted_redirect_rejects_oauth_error():
    pasted = "https://antigravity.google/oauth-callback?error=access_denied&error_description=User+denied"
    with pytest.raises(oauth.AntigravityOAuthError) as exc:
        oauth.parse_pasted_redirect(pasted, expected_state="abc")
    assert exc.value.code == "access_denied"


def test_state_mismatch_raises():
    with pytest.raises(ValueError, match="state mismatch"):
        oauth.parse_pasted_redirect(
            "https://antigravity.google/oauth-callback?state=other&code=c",
            "expected",
        )


def test_exchange_code_sends_client_secret_and_pkce_verifier(fake_token_server):
    token_url, handler = fake_token_server
    handler.next_status = 200
    handler.next_body = {
        "access_token": "ya29.fresh",
        "refresh_token": "1//04fresh",
        "expires_in": 3600,
        "token_type": "Bearer",
    }

    result = oauth.exchange_code(
        "auth-code-123",
        "pkce-verifier-xyz",
        redirect_uri="http://localhost:51121/auth/callback",
        token_url=token_url,
    )

    assert result["access_token"] == "ya29.fresh"
    assert len(handler.requests) == 1
    req = handler.requests[0]
    assert req["grant_type"] == "authorization_code"
    assert req["client_id"] == oauth.get_client_id()
    assert req["client_secret"] == oauth.get_client_secret()
    assert req["code"] == "auth-code-123"
    assert req["code_verifier"] == "pkce-verifier-xyz"
    assert req["redirect_uri"] == "http://localhost:51121/auth/callback"


def test_refresh_token_sends_client_secret(fake_token_server):
    token_url, handler = fake_token_server
    handler.next_status = 200
    handler.next_body = {
        "access_token": "ya29.refreshed",
        "expires_in": 3600,
        "token_type": "Bearer",
    }

    result = oauth.refresh_token("1//04durable", token_url=token_url)
    assert result["access_token"] == "ya29.refreshed"
    req = handler.requests[0]
    assert req["grant_type"] == "refresh_token"
    assert req["client_id"] == oauth.get_client_id()
    assert req["client_secret"] == oauth.get_client_secret()
    assert req["refresh_token"] == "1//04durable"


def test_token_endpoint_invalid_grant_marks_relogin_required(fake_token_server):
    token_url, handler = fake_token_server
    handler.next_status = 400
    handler.next_body = {
        "error": "invalid_grant",
        "error_description": "Token has been expired or revoked.",
    }

    with pytest.raises(oauth.AntigravityOAuthError) as exc:
        oauth.refresh_token("1//04dead", token_url=token_url)
    assert exc.value.status == 400
    assert exc.value.code == "invalid_grant"
    assert exc.value.relogin_required is True


def test_token_endpoint_server_error_is_not_relogin_required(fake_token_server):
    token_url, handler = fake_token_server
    handler.next_status = 503
    handler.next_body = {"error": "temporarily_unavailable"}

    with pytest.raises(oauth.AntigravityOAuthError) as exc:
        oauth.refresh_token("1//04transient", token_url=token_url)
    assert exc.value.status == 503
    assert exc.value.relogin_required is False


def test_token_requests_identify_as_antigravity_client(fake_token_server, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_IDE_VERSION", "1.23.2")
    token_url, handler = fake_token_server
    handler.next_body = {
        "access_token": "ya29.fresh",
        "expires_in": 3600,
        "token_type": "Bearer",
    }

    oauth.exchange_code("auth-code-123", "pkce-verifier-xyz", token_url=token_url)
    oauth.refresh_token("1//04durable", token_url=token_url)

    assert len(handler.user_agents) == 2
    for ua in handler.user_agents:
        assert ua.startswith("antigravity/1.23.2 "), f"expected Antigravity UA, got {ua!r}"

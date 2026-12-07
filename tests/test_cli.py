import http.server
import json
import threading
import urllib.parse

import pytest

from antigravity_login import cli, discovery, oauth, storage


class _FakeAuthorityHandler(http.server.BaseHTTPRequestHandler):
    token_calls: list[dict[str, str]] = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        if self.path == "/token":
            fields = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
            self.__class__.token_calls.append(fields)
            if fields.get("grant_type") == "authorization_code":
                payload = {
                    "access_token": "ya29.cli-initial",
                    "refresh_token": "1//04cli-refresh",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                }
            else:
                payload = {
                    "access_token": "ya29.cli-refreshed",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                }
        elif self.path == "/v1internal:loadCodeAssist":
            payload = {
                "cloudaicompanionProject": "projects/cli-proj",
                "paidTier": {"id": "g1-pro-tier"},
            }
        else:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/userinfo":
            body = json.dumps({"id": "acc-1", "email": "cli@example.com"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        return


@pytest.fixture()
def fake_authority(monkeypatch):
    class Handler(_FakeAuthorityHandler):
        token_calls = []

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    monkeypatch.setattr(oauth, "TOKEN_URL", f"{base}/token")
    monkeypatch.setattr(discovery, "USERINFO_URL", f"{base}/userinfo")
    monkeypatch.setattr(discovery, "PROD_API", base)
    monkeypatch.setattr(discovery, "DAILY_API", base)
    try:
        yield Handler
    finally:
        server.shutdown()
        server.server_close()


def test_cli_add_status_verify_refresh_token_end_to_end(tmp_path, fake_authority, capsys):
    cred = tmp_path / "antigravity-oauth-token"

    rc = cli.main(
        [
            "add",
            "--manual",
            "--no-browser",
            "--path",
            str(cred),
            "--paste-url",
            "4/0A-manual-code",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    # Output prints the authorize URL followed by the saved JSON summary.
    summary = json.loads(out[out.index("{") :])
    assert summary["has_refresh_token"] is True
    assert summary["email"] == "cli@example.com"
    assert summary["project_id"] == "cli-proj"
    assert summary["plan"] == "g1-pro-tier"

    assert cli.main(["status", "--path", str(cred)]) == 0
    status_data = json.loads(capsys.readouterr().out)
    assert status_data["logged_in"] is True
    assert status_data["expired"] is False
    assert status_data["project_id"] == "cli-proj"

    assert cli.main(["verify", "--path", str(cred)]) == 0
    verify_data = json.loads(capsys.readouterr().out)
    assert verify_data["valid"] is True
    assert verify_data["email"] == "cli@example.com"
    assert verify_data["project_id"] == "cli-proj"

    assert cli.main(["refresh", "--path", str(cred)]) == 0
    refresh_data = json.loads(capsys.readouterr().out)
    assert refresh_data["refreshed"] == str(cred)
    assert storage.load_tokens(cred)["access_token"] == "ya29.cli-refreshed"

    assert cli.main(["token", "--path", str(cred)]) == 0
    assert capsys.readouterr().out.strip() == "ya29.cli-refreshed"

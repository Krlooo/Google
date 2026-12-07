import http.server
import json
import threading

import pytest

from antigravity_login import discovery


class _FakeGoogleApiHandler(http.server.BaseHTTPRequestHandler):
    routes: dict[str, list[tuple[int, dict]]] = {}
    seen: list[tuple[str, str, dict | None, str]] = []

    def _respond(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else None
        user_agent = self.headers.get("User-Agent", "")
        self.__class__.seen.append((self.command, self.path, body, user_agent))
        queue = self.__class__.routes.get(self.path, [(404, {"error": "not_found"})])
        status, payload = queue.pop(0) if len(queue) > 1 else queue[0]
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._respond()

    def do_POST(self):
        self._respond()

    def log_message(self, format, *args):
        return


@pytest.fixture()
def fake_api():
    class Handler(_FakeGoogleApiHandler):
        routes = {}
        seen = []

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", Handler
    finally:
        server.shutdown()
        server.server_close()


def test_discover_account_from_load_code_assist_and_userinfo(fake_api):
    base, handler = fake_api
    handler.routes = {
        "/userinfo": [(200, {"id": "sub-123", "email": "User@Example.com", "name": "Carlos"})],
        "/v1internal:loadCodeAssist": [
            (
                200,
                {
                    "cloudaicompanionProject": "projects/my-cca-proj",
                    "paidTier": {"id": "g1-pro-tier"},
                },
            )
        ],
    }

    account = discovery.discover_account(
        "ya29.token",
        userinfo_url=f"{base}/userinfo",
        prod_api=base,
        daily_api=base,
    )
    assert account.email == "user@example.com"
    assert account.account_id == "sub-123"
    assert account.project_id == "my-cca-proj"
    assert account.plan == "g1-pro-tier"


def test_discover_account_falls_back_to_onboard_user_polling(fake_api):
    base, handler = fake_api
    handler.routes = {
        "/userinfo": [(200, {"id": "sub-456", "email": "new@example.com"})],
        "/v1internal:loadCodeAssist": [
            (
                200,
                {
                    "currentTier": {"id": "free-tier"},
                    "allowedTiers": [{"id": "free-tier", "isDefault": True}],
                },
            )
        ],
        "/v1internal:onboardUser": [
            (200, {"done": False}),
            (200, {"done": True, "response": {"cloudaicompanionProject": {"id": "provisioned-proj"}}}),
        ],
    }

    account = discovery.discover_account(
        "ya29.token",
        userinfo_url=f"{base}/userinfo",
        prod_api=base,
        daily_api=base,
        poll_interval=0.0,
    )
    assert account.project_id == "provisioned-proj"
    assert account.plan == "free-tier"
    onboard_calls = [req for req in handler.seen if req[1] == "/v1internal:onboardUser"]
    assert len(onboard_calls) == 2
    assert onboard_calls[0][2]["tier_id"] == "free-tier"


def test_normalize_project_id_strips_prefix_and_rejects_invalid():
    assert discovery.normalize_project_id("projects/demo-123") == "demo-123"
    assert discovery.normalize_project_id("  demo-123  ") == "demo-123"
    assert discovery.normalize_project_id("") is None
    assert discovery.normalize_project_id("bad/path") is None


def _seen_user_agents(handler):
    return [req[3] for req in handler.seen]


def test_all_google_requests_send_antigravity_user_agent(fake_api, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_IDE_VERSION", "1.23.2")
    base, handler = fake_api
    handler.routes = {
        "/userinfo": [(200, {"id": "sub-789", "email": "ua@example.com"})],
        "/v1internal:loadCodeAssist": [
            (200, {"cloudaicompanionProject": "projects/ua-proj", "currentTier": {"id": "free-tier"}})
        ],
    }

    discovery.discover_account(
        "ya29.token",
        userinfo_url=f"{base}/userinfo",
        prod_api=base,
        daily_api=base,
    )

    assert len(handler.seen) == 2
    for req in handler.seen:
        assert req[3].startswith("antigravity/1.23.2 "), f"{req[1]} sent UA {req[3]!r}"

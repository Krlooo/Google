import http.server
import json
import threading
import urllib.error
import urllib.request

import pytest

from antigravity_login import proxy, storage


class _FakeGoogleHandler(http.server.BaseHTTPRequestHandler):
    """Fake cloudcode-pa.googleapis.com: records requests, replays canned responses."""

    routes: dict[str, list] = {}
    seen: list[dict] = []

    def _respond(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        body = json.loads(raw) if raw else None
        self.__class__.seen.append(
            {"command": self.command, "path": self.path, "body": body,
             "user_agent": self.headers.get("User-Agent", ""),
             "authorization": self.headers.get("Authorization", "")}
        )
        path = self.path.split("?")[0]
        queue = self.__class__.routes.get(path, [(404, {"error": {"message": "not_found", "status": "NOT_FOUND"}})])
        status, payload = queue.pop(0) if len(queue) > 1 else queue[0]
        raw_body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw_body)))
        self.end_headers()
        self.wfile.write(raw_body)

    def do_GET(self):
        self._respond()

    def do_POST(self):
        self._respond()

    def log_message(self, format, *args):
        return


@pytest.fixture()
def fake_google():
    class Handler(_FakeGoogleHandler):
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


@pytest.fixture()
def token_file(tmp_path):
    path = tmp_path / "antigravity-oauth-token"
    storage.save_tokens(
        {
            "access_token": "ya29.test-token",
            "token_type": "Bearer",
            "refresh_token": "1//0test",
            "expiry": "2999-01-01T00:00:00Z",
        },
        path,
        metadata={"project_id": "test-project-123"},
    )
    return path


@pytest.fixture()
def running_proxy(token_file, fake_google):
    base, handler = fake_google
    server = proxy.run_proxy(
        host="127.0.0.1",
        port=0,
        path=token_file,
        api_base=base,
    )
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", handler
    finally:
        server.shutdown()
        server.server_close()


def _post(url, payload):
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def test_models_lists_static_fallback_when_upstream_fails(running_proxy):
    base, handler = running_proxy
    handler.routes = {"/v1internal:fetchAvailableModels": [(403, {"error": {"message": "denied"}})]}

    status, body = _get(f"{base}/v1/models")

    assert status == 200
    assert body["object"] == "list"
    ids = [entry["id"] for entry in body["data"]]
    assert ids == list(proxy.FALLBACK_MODELS)
    assert all(entry["object"] == "model" for entry in body["data"])


def test_models_uses_fetch_available_models(running_proxy):
    base, handler = running_proxy
    handler.routes = {
        "/v1internal:fetchAvailableModels": [
            (200, {"models": [{"name": "claude-sonnet-4-6"}, {"id": "gemini-3-flash"}]})
        ]
    }

    status, body = _get(f"{base}/v1/models")

    assert status == 200
    assert [entry["id"] for entry in body["data"]] == ["claude-sonnet-4-6", "gemini-3-flash"]


def test_chat_completion_translates_openai_to_antigravity_envelope(running_proxy):
    base, handler = running_proxy
    handler.routes = {
        "/v1internal:generateContent": [
            (
                200,
                {
                    "response": {
                        "candidates": [
                            {
                                "content": {"role": "model", "parts": [{"text": "Hello!"}]},
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 7,
                            "candidatesTokenCount": 3,
                            "totalTokenCount": 10,
                        },
                        "modelVersion": "claude-sonnet-4-6",
                    }
                },
            )
        ]
    }

    status, body = _post(
        f"{base}/v1/chat/completions",
        {
            "model": "claude-sonnet-4-6",
            "messages": [
                {"role": "system", "content": "Be terse."},
                {"role": "user", "content": "Hi"},
            ],
            "max_tokens": 256,
            "temperature": 0.2,
            "top_p": 0.9,
            "stop": ["END"],
        },
    )

    assert status == 200
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "Hello!"
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"] == {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}

    request = handler.seen[0]["body"]
    assert request["model"] == "claude-sonnet-4-6"
    assert request["requestType"] == "agent"
    assert request["requestId"].startswith("agent-")
    assert request["userAgent"].startswith("antigravity/")
    assert request["request"]["systemInstruction"] == {"parts": [{"text": "Be terse."}]}
    assert request["request"]["contents"] == [
        {"role": "user", "parts": [{"text": "Hi"}]}
    ]
    assert request["request"]["generationConfig"] == {
        "maxOutputTokens": 256,
        "temperature": 0.2,
        "topP": 0.9,
        "stopSequences": ["END"],
    }
    assert handler.seen[0]["user_agent"].startswith("antigravity/")
    assert handler.seen[0]["authorization"] == "Bearer ya29.test-token"


def test_chat_completion_maps_tool_calls_and_tool_results(running_proxy):
    base, handler = running_proxy
    handler.routes = {"/v1internal:generateContent": [(200, {"response": {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}}]}})]}

    _post(
        f"{base}/v1/chat/completions",
        {
            "model": "m",
            "messages": [
                {"role": "user", "content": "weather?"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "call_1", "type": "function",
                         "function": {"name": "get_weather", "arguments": "{\"city\": \"Paris\"}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "{\"temp\": 22}"},
            ],
            "tools": [
                {"type": "function",
                 "function": {"name": "get_weather", "description": "Weather now",
                              "parameters": {"type": "object"}}}
            ],
        },
    )

    request = handler.seen[0]["body"]
    contents = request["request"]["contents"]
    assert contents[1] == {
        "role": "model",
        "parts": [{"functionCall": {"name": "get_weather", "args": {"city": "Paris"}, "id": "call_1"}}],
    }
    assert contents[2]["parts"][0]["functionResponse"] == {
        "name": "get_weather",
        "response": {"temp": 22},
    }
    assert request["request"]["tools"] == [
        {"functionDeclarations": [{"name": "get_weather", "description": "Weather now",
                                   "parameters": {"type": "object"}}]}
    ]


class _SseServer(http.server.BaseHTTPRequestHandler):
    """Replays each canned SSE chunk as a ``data:`` event, then ``data: [DONE]``."""

    routes: dict = {}

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        queue = self.__class__.routes.get(self.path.split("?")[0], [(200, {"sse": []})])
        status, payload = queue[0]
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for chunk in payload.get("sse", []):
            self.wfile.write(b"data: " + json.dumps(chunk).encode("utf-8") + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, format, *args):
        return


def test_chat_completion_streams_sse_deltas(token_file):
    class Handler(_SseServer):
        routes = {
            "/v1internal:streamGenerateContent": [
                (
                    200,
                    {
                        "sse": [
                            {"response": {"candidates": [{"content": {"role": "model", "parts": [{"text": "Hi"}]}}]}},
                            {"response": {"candidates": [{"content": {"role": "model", "parts": [{"text": " there"}]},
                                                           "finishReason": "STOP"}]}},
                        ]
                    },
                )
            ]
        }

    sse_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    sse_thread = threading.Thread(target=sse_server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    sse_thread.start()
    server = proxy.run_proxy(
        host="127.0.0.1",
        port=0,
        path=token_file,
        api_base=f"http://127.0.0.1:{sse_server.server_address[1]}",
    )
    server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    server_thread.start()
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions",
            data=json.dumps({"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True}).encode(),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            assert response.headers["Content-Type"] == "text/event-stream"
            payload = response.read().decode("utf-8")
    finally:
        server.shutdown()
        server.server_close()
        sse_server.shutdown()
        sse_server.server_close()

    assert payload.rstrip().endswith("data: [DONE]")
    chunks = [
        json.loads(line[len("data: "):])
        for line in payload.split("\n\n")
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    assert [chunk["choices"][0]["delta"]["content"] for chunk in chunks] == ["Hi", " there"]
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


def test_chat_completion_requires_model(running_proxy):
    base, _ = running_proxy
    status, body = _post(f"{base}/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]})
    assert status == 400
    assert "model" in body["error"]["message"]


def test_unknown_path_returns_openai_error(running_proxy):
    base, _ = running_proxy
    status, body = _get(f"{base}/v1/embeddings")
    assert status == 404
    assert body["error"]["type"] == "invalid_request_error"
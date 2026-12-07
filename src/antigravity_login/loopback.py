"""Local loopback HTTP callback server matching Antigravity's BrowserTokenAcquirer.

Binds ``127.0.0.1`` on an ephemeral free port (or an explicit port) at
``/auth/callback``, validates the CSRF ``state`` parameter, captures the single
authorization ``code``, and renders a clean HTML completion page.
"""

from __future__ import annotations

import html
import http.server
import threading
import urllib.parse
from typing import Optional

from .oauth import LOOPBACK_CALLBACK_PATH, AntigravityOAuthError

_SUCCESS_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Antigravity Login Complete</title>
<style>
  body { font-family: system-ui, -apple-system, sans-serif; margin: 4rem auto; max-width: 480px; text-align: center; color: #111; }
  .card { border: 1px solid #e5e7eb; border-radius: 12px; padding: 2rem; box-shadow: 0 4px 16px rgba(0,0,0,0.06); }
  h1 { font-size: 1.25rem; margin: 0 0 0.5rem; }
  p { color: #555; margin: 0; }
</style></head>
<body><div class="card"><h1>Authentication complete</h1><p>You can close this browser tab and return to your terminal.</p></div></body>
</html>
"""


def _error_html(message: str) -> bytes:
    escaped = html.escape(message)
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Antigravity Login Error</title></head>"
        f"<body style='font-family:system-ui,sans-serif;margin:4rem auto;max-width:480px;text-align:center'>"
        f"<h1>Authentication failed</h1><p>{escaped}</p></body></html>"
    ).encode("utf-8")


class LoopbackCallbackServer:
    """Context-managed ephemeral loopback HTTP server for OAuth2 authorization code capture."""

    def __init__(
        self,
        *,
        expected_state: str,
        host: str = "127.0.0.1",
        redirect_host: str = "127.0.0.1",
        port: int = 0,
        callback_path: str = LOOPBACK_CALLBACK_PATH,
    ) -> None:
        self._expected_state = expected_state
        self._host = host
        self._redirect_host = redirect_host
        self._port = port
        self._callback_path = callback_path
        self._done = threading.Event()
        self._code: Optional[str] = None
        self._error: Optional[Exception] = None
        self._server: Optional[http.server.ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("LoopbackCallbackServer is not started")
        return int(self._server.server_address[1])

    @property
    def redirect_uri(self) -> str:
        return f"http://{self._redirect_host}:{self.port}{self._callback_path}"

    def start(self) -> "LoopbackCallbackServer":
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != parent._callback_path:
                    self.send_response(404)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(b"Not Found")
                    return

                query = urllib.parse.parse_qs(parsed.query)
                oauth_error = (query.get("error") or [""])[0]
                if oauth_error:
                    desc = (query.get("error_description") or [""])[0]
                    exc = AntigravityOAuthError(400, oauth_error, desc, what="authorize")
                    body = _error_html(str(exc))
                    self.send_response(400)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                    parent._finish(error=exc)
                    return

                code = (query.get("code") or [""])[0]
                state = (query.get("state") or [""])[0]
                if state != parent._expected_state:
                    exc = ValueError(
                        f"OAuth state mismatch: expected {parent._expected_state!r}, got {state!r}"
                    )
                    body = _error_html("OAuth state mismatch.")
                    self.send_response(400)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                    parent._finish(error=exc)
                    return

                if not code:
                    exc = ValueError("OAuth callback did not include an authorization code")
                    body = _error_html("Missing authorization code.")
                    self.send_response(400)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                    parent._finish(error=exc)
                    return

                body = _SUCCESS_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                parent._finish(code=code)

            def log_message(self, format: str, *args) -> None:
                return

        self._server = http.server.ThreadingHTTPServer((self._host, self._port), _Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()
        return self

    def _finish(self, *, code: Optional[str] = None, error: Optional[Exception] = None) -> None:
        if not self._done.is_set():
            self._code = code
            self._error = error
            self._done.set()

    def wait_for_code(self, *, timeout: float = 180.0) -> str:
        """Block until the callback delivers a code or an error, or timeout elapses."""
        if not self._done.wait(timeout=timeout):
            raise TimeoutError(
                f"Timed out after {timeout:.0f}s waiting for Google OAuth callback on {self.redirect_uri}"
            )
        if self._error is not None:
            raise self._error
        if not self._code:
            raise ValueError("No authorization code captured")
        return self._code

    def close(self) -> None:
        if self._server is not None:
            try:
                self._server.shutdown()
            finally:
                self._server.server_close()
                self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self) -> "LoopbackCallbackServer":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

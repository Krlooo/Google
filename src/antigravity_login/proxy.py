"""OpenAI-compatible localhost proxy for the Antigravity Cloud Code Assist API.

Hermes Agent (or any OpenAI-compatible client) can point at this proxy with
``base_url: http://127.0.0.1:8787/v1`` and ``key_cmd: antigravity-login token``.
The proxy translates OpenAI ``chat.completions`` requests into the Antigravity
``v1internal`` Gemini-style API (``contents`` instead of ``messages``) and
relays responses back in OpenAI shape, mirroring Anthropic's server-side
translator pattern: the endpoint accepts the OpenAI schema and translates to
the native API on this side.

Zero third-party dependencies: stdlib ``http.server`` + ``urllib`` only.
"""

from __future__ import annotations

import json
import secrets
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from . import storage
from .useragent import antigravity_user_agent

DEFAULT_API_BASE = "https://cloudcode-pa.googleapis.com"
FALLBACK_MODELS = ("claude-sonnet-4-6", "gemini-3-flash", "gpt-oss-120b-medium")
_FINISH_REASON_MAP = {"STOP": "stop", "MAX_TOKENS": "length", "SAFETY": "content_filter"}


class ProxyError(Exception):
    """An error surfaced to the OpenAI-compatible client."""

    def __init__(
        self,
        status: int,
        message: str,
        error_type: str = "invalid_request_error",
        code: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.error_type = error_type
        self.code = code

    def to_openai(self) -> dict:
        return {"error": {"message": self.message, "type": self.error_type, "code": self.code}}


@dataclass
class ProxyState:
    """Shared mutable state for a running proxy instance."""

    token_path: Path
    model: Optional[str] = None
    api_base: str = DEFAULT_API_BASE
    project_id: Optional[str] = None


def _resolve_token(state: ProxyState) -> str:
    token = storage.resolve_token(path=state.token_path)
    if not token:
        raise ProxyError(
            401,
            "No Antigravity credentials stored; run 'antigravity-login add' first.",
            "authentication_error",
        )
    return token


def _resolve_project(state: ProxyState, token: str) -> str:
    if state.project_id:
        return state.project_id
    from . import discovery

    project_id = storage.load_metadata(state.token_path).get("project_id")
    if not project_id:
        assist = discovery.load_code_assist(token)
        project_id = (assist or {}).get("project_id")
    if not project_id:
        raise ProxyError(
            400,
            "Could not discover a Cloud Code Assist project; run 'antigravity-login verify'.",
        )
    state.project_id = project_id
    return project_id


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return "" if content is None else str(content)


def translate_messages(messages: list) -> tuple[Optional[list], Optional[dict]]:
    """Translate OpenAI ``messages`` into Gemini ``contents`` + ``systemInstruction``.

    Roles: ``system``/``developer`` collapse into ``systemInstruction.parts``;
    ``assistant`` becomes role ``model``; ``assistant.tool_calls`` become
    ``functionCall`` parts; ``role: "tool"`` becomes a ``functionResponse`` part.
    """
    system_parts: list[dict] = []
    contents: list[dict] = []
    tool_names: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role in ("system", "developer"):
            text = _message_text(message.get("content"))
            if text:
                system_parts.append({"text": text})
            continue
        if role == "assistant":
            parts: list[dict] = []
            text = _message_text(message.get("content"))
            if text:
                parts.append({"text": text})
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                raw_args = function.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except (json.JSONDecodeError, TypeError):
                    args = {"__raw__": raw_args}
                parts.append(
                    {
                        "functionCall": {
                            "name": function.get("name", ""),
                            "args": args if isinstance(args, (dict, list)) else {"value": args},
                            "id": call.get("id"),
                        }
                    }
                )
                if call.get("id"):
                    tool_names[call["id"]] = function.get("name", "")
            if parts:
                contents.append({"role": "model", "parts": parts})
            continue
        if role == "tool":
            name = message.get("name") or tool_names.get(message.get("tool_call_id"), "")
            payload = message.get("content")
            try:
                response = json.loads(payload) if isinstance(payload, str) else payload
            except (json.JSONDecodeError, TypeError):
                response = {"result": payload}
            if not isinstance(response, (dict, list)):
                response = {"result": response}
            contents.append(
                {"role": "user", "parts": [{"functionResponse": {"name": name, "response": response}}]}
            )
            continue
        contents.append({"role": "user", "parts": [{"text": _message_text(message.get("content"))}]})
    system_instruction = {"parts": system_parts} if system_parts else None
    return contents or None, system_instruction


def translate_tools(tools: Optional[list]) -> Optional[list]:
    """Translate OpenAI ``tools`` into Gemini ``tools[].functionDeclarations``."""
    declarations: list[dict] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = function.get("name")
        if not name:
            continue
        declaration: dict = {"name": name}
        if function.get("description"):
            declaration["description"] = function["description"]
        if function.get("parameters"):
            declaration["parameters"] = function["parameters"]
        declarations.append(declaration)
    return [{"functionDeclarations": declarations}] if declarations else None


def build_generation_config(params: dict) -> Optional[dict]:
    config: dict = {}
    if params.get("max_tokens") is not None:
        config["maxOutputTokens"] = int(params["max_tokens"])
    if params.get("temperature") is not None:
        config["temperature"] = float(params["temperature"])
    if params.get("top_p") is not None:
        config["topP"] = float(params["top_p"])
    if params.get("stop"):
        config["stopSequences"] = list(params["stop"])
    return config or None


def build_envelope(model: str, project: str, request: dict) -> dict:
    return {
        "project": project,
        "model": model,
        "request": request,
        "userAgent": antigravity_user_agent(),
        "requestType": "agent",
        "requestId": f"agent-{int(time.time() * 1000)}-{secrets.token_hex(4)}",
    }


def secrets_token() -> str:
    return secrets.token_hex(4)


def _post_upstream(
    state: ProxyState,
    token: str,
    envelope: dict,
    *,
    stream: bool = False,
    action: str = "generateContent",
):
    if stream:
        url = f"{state.api_base}/v1internal:streamGenerateContent?alt=sse"
    else:
        url = f"{state.api_base}/v1internal:{action}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "User-Agent": antigravity_user_agent(),
    }
    data = json.dumps(envelope).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        return urllib.request.urlopen(req, timeout=180)
    except urllib.error.HTTPError as exc:
        raise _map_http_error(exc) from exc
    except urllib.error.URLError as exc:
        raise ProxyError(502, f"Upstream request failed: {exc.reason}", "api_error") from exc


def _map_http_error(exc: urllib.error.HTTPError) -> ProxyError:
    message = f"Upstream returned HTTP {exc.code}"
    try:
        payload = json.loads(exc.read().decode("utf-8") or "{}")
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict) and error.get("message"):
                message = str(error["message"])
    except Exception:
        pass
    return ProxyError(int(exc.code), message, "api_error", code=str(exc.code))


def build_chat_completion(model: str, response: dict, request_id: str) -> dict:
    candidates = response.get("candidates") or [{}]
    candidate = candidates[0] if isinstance(candidates[0], dict) else {}
    content = candidate.get("content") or {}
    parts = content.get("parts") or []
    text = "".join(
        part.get("text", "") for part in parts if isinstance(part, dict) and "text" in part
    )
    tool_calls = []
    for part in parts:
        call = part.get("functionCall") if isinstance(part, dict) else None
        if isinstance(call, dict):
            tool_calls.append(
                {
                    "id": call.get("id") or f"call_{secrets_token()}",
                    "type": "function",
                    "function": {
                        "name": call.get("name", ""),
                        "arguments": json.dumps(call.get("args") or {}),
                    },
                }
            )
    finish_reason = "tool_calls" if tool_calls else _FINISH_REASON_MAP.get(
        candidate.get("finishReason"), "stop"
    )
    message: dict = {"role": "assistant", "content": text}
    if tool_calls:
        message["tool_calls"] = tool_calls
    usage: dict = {}
    metadata = response.get("usageMetadata")
    if isinstance(metadata, dict):
        usage = {
            "prompt_tokens": metadata.get("promptTokenCount", 0),
            "completion_tokens": metadata.get("candidatesTokenCount", 0),
            "total_tokens": metadata.get("totalTokenCount", 0),
        }
    return {
        "id": request_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": response.get("modelVersion") or model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": usage,
    }


def iter_sse_payloads(response) -> Iterator[dict]:
    """Yield decoded ``data:`` payloads from an upstream SSE stream."""
    for raw in response:
        line = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        line = line.strip()
        if not line or not line.startswith("data:"):
            continue
        payload = line[len("data:") :].strip()
        if not payload or payload == "[DONE]":
            break
        try:
            decoded = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(decoded, dict):
            yield decoded


def chunk_to_openai_deltas(payload: dict, model: str, request_id: str) -> list[dict]:
    """Convert one upstream Antigravity chunk into OpenAI chat.completion.chunk dicts."""
    body = payload.get("response")
    if not isinstance(body, dict):
        return []
    deltas: list[dict] = []
    for candidate in body.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        content = candidate.get("content") or {}
        parts = content.get("parts") or []
        text = "".join(
            part.get("text", "") for part in parts if isinstance(part, dict) and "text" in part
        )
        finish_reason = None
        raw_finish = candidate.get("finishReason")
        if raw_finish:
            finish_reason = _FINISH_REASON_MAP.get(raw_finish, "stop")
        if not text and not finish_reason:
            continue
        delta: dict = {}
        if text:
            delta["content"] = text
        deltas.append(
            {
                "id": request_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
            }
        )
    return deltas


class ProxyHandler(BaseHTTPRequestHandler):
    server_version = "antigravity-proxy/0.2"

    @property
    def state(self) -> ProxyState:
        return self.server.proxy_state  # type: ignore[attr-defined]

    def log_message(self, format, *args) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, error: ProxyError) -> None:
        self._send_json(error.status, error.to_openai())

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/v1/models":
            try:
                self._send_json(200, self._models_payload())
            except ProxyError as error:
                self._send_error(error)
        else:
            self._send_error(ProxyError(404, f"Unknown path: {path}"))

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/v1/chat/completions":
            self._handle_chat_completions()
        elif path == "/v1/models":
            try:
                self._send_json(200, self._models_payload())
            except ProxyError as error:
                self._send_error(error)
        else:
            self._send_error(ProxyError(404, f"Unknown path: {path}"))

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        if not raw:
            raise ProxyError(400, "Request body is required")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ProxyError(400, f"Invalid JSON body: {exc}") from exc
        if not isinstance(payload, dict):
            raise ProxyError(400, "Request body must be a JSON object")
        return payload

    def _models_payload(self) -> dict:
        token = _resolve_token(self.state)
        models: list[str] = []
        try:
            response = _post_upstream(
                self.state,
                token,
                {"project": self.state.project_id or ""},
                action="fetchAvailableModels",
            )
            data = json.loads(response.read().decode("utf-8"))
            entries = data.get("models") if isinstance(data, dict) else None
            if isinstance(entries, list):
                for entry in entries:
                    model_id = None
                    if isinstance(entry, dict):
                        model_id = entry.get("name") or entry.get("id") or entry.get("model")
                    elif isinstance(entry, str):
                        model_id = entry
                    if isinstance(model_id, str) and model_id.strip():
                        models.append(model_id.strip())
        except Exception:
            models = []
        if not models:
            models = list(FALLBACK_MODELS)
        return {
            "object": "list",
            "data": [
                {"id": model_id, "object": "model", "created": 0, "owned_by": "antigravity"}
                for model_id in models
            ],
        }

    def _handle_chat_completions(self) -> None:
        try:
            body = self._read_body()
        except ProxyError as error:
            self._send_error(error)
            return
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            self._send_error(ProxyError(400, "'messages' must be a non-empty list"))
            return
        model = body.get("model") or self.state.model
        if not model:
            self._send_error(ProxyError(400, "'model' is required"))
            return
        try:
            token = _resolve_token(self.state)
            project = _resolve_project(self.state, token)
        except ProxyError as error:
            self._send_error(error)
            return

        request: dict = {}
        contents, system_instruction = translate_messages(messages)
        if contents:
            request["contents"] = contents
        if system_instruction:
            request["systemInstruction"] = system_instruction
        generation_config = build_generation_config(body)
        if generation_config:
            request["generationConfig"] = generation_config
        tools = translate_tools(body.get("tools"))
        if tools:
            request["tools"] = tools

        envelope = build_envelope(str(model), project, request)
        stream = bool(body.get("stream"))
        try:
            upstream = _post_upstream(self.state, token, envelope, stream=stream)
        except ProxyError as error:
            self._send_error(error)
            return

        request_id = f"chatcmpl-{secrets_token()}{secrets_token()}"
        if stream:
            self._relay_stream(upstream, str(model), request_id)
        else:
            try:
                data = json.loads(upstream.read().decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                self._send_error(ProxyError(502, f"Invalid upstream response: {exc}", "api_error"))
                return
            if isinstance(data, list) and data:
                data = data[0]
            response_body = data.get("response", data) if isinstance(data, dict) else {}
            self._send_json(200, build_chat_completion(str(model), response_body, request_id))

    def _relay_stream(self, upstream, model: str, request_id: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            for payload in iter_sse_payloads(upstream):
                for chunk in chunk_to_openai_deltas(payload, model, request_id):
                    self.wfile.write(b"data: " + json.dumps(chunk).encode("utf-8") + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


def run_proxy(
    host: str = "127.0.0.1",
    port: int = 8787,
    path: Path | str = storage.DEFAULT_TOKEN_PATH,
    model: Optional[str] = None,
    api_base: str = DEFAULT_API_BASE,
) -> ThreadingHTTPServer:
    """Create (but do not serve) a proxy server bound to ``host:port``."""
    state = ProxyState(token_path=Path(path), model=model, api_base=api_base)
    server = ThreadingHTTPServer((host, port), ProxyHandler)
    server.proxy_state = state  # type: ignore[attr-defined]
    return server
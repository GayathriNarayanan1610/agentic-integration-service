"""A local OpenAI-compatible chat-completions server with a scripted model.

Answers both URL shapes the service uses: OpenAI-style /v1/chat/completions
(LLM_MODE=openai: Ollama, Groq, Gemini, ...) and Azure's
/openai/deployments/<name>/chat/completions. It plays an honest model that
follows the system prompt, so a run goes through the real SDK client, the
real request/response and tool-call encoding, and the real graph.

Set `rate_limit_first` to answer that many requests with 429 + Retry-After.
"""
from __future__ import annotations

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _call(name: str, args: dict) -> dict:
    return {
        "id": "call_" + uuid.uuid4().hex[:8],
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _decide(messages: list[dict]) -> list[dict] | None:
    first_user = next(m["content"] for m in messages if m["role"] == "user")
    request = json.loads(first_user)
    sr = request.get("support_request", request)
    results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
    if not results:
        return [_call("lookup_customer", {"customer_id": sr["customer_id"]})]
    last = results[-1]
    if last.get("status") != "ok":
        return None
    if len(results) == 1:
        return [_call("enrich_company", {"domain": last["data"]["domain"]})]
    if len(results) == 2:
        value = last["data"]["estimated_account_value"]
        priority = "urgent" if value >= 10_000 else "high" if value >= 2_500 else "normal"
        return [_call("create_ticket", {
            "customer_id": sr["customer_id"], "subject": sr["subject"],
            "description": sr["message"], "priority": priority, "estimated_value": value,
        })]
    return None


class FakeOpenAI:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.rate_limit_first = 0
        self.retry_after = "0"
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep test output quiet
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                fake.requests.append({
                    "path": self.path,
                    "authorization": self.headers.get("authorization"),
                    "api-key": self.headers.get("api-key"),
                    "model": body.get("model"),
                    "tools": [t["function"]["name"] for t in body.get("tools", [])],
                })
                if fake.rate_limit_first > 0:
                    fake.rate_limit_first -= 1
                    self._send(429, {"error": {"message": "rate limited", "type": "rate_limit"}},
                               {"retry-after": fake.retry_after})
                    return
                calls = _decide(body["messages"])
                message = {"role": "assistant", "content": None if calls else "Done."}
                if calls:
                    message["tool_calls"] = calls
                self._send(200, {
                    "id": "chatcmpl-fake", "object": "chat.completion", "created": 0,
                    "model": body.get("model") or "fake",
                    "choices": [{"index": 0, "message": message,
                                 "finish_reason": "tool_calls" if calls else "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                })

            def _send(self, status: int, payload: dict, headers: dict | None = None):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )

    def __enter__(self) -> FakeOpenAI:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()

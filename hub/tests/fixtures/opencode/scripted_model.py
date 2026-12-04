"""A scripted OpenAI-compatible model for `record_sdk.py` (spike OCFR-10).

OpenCode's free models answered `provider.free-limit` (429) on 2026-12-04 and this machine holds
no sign-in, so the SDK recording drives OpenCode with this instead: a local `/v1/chat/completions`
that streams one call to OpenCode's shell tool, then, once the tool's result comes back, replies
`DONE`. Only the model is scripted; OpenCode runs the command and publishes its events itself,
and those events are what the recording measures.
"""

from __future__ import annotations

import http.server
import json
import threading
import time
from typing import Any, Dict, List, Optional


class ScriptedModel:
    def __init__(self, command: str) -> None:
        self.command = command
        self.requests: List[Dict[str, Any]] = []
        model = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                model.requests.append({"path": self.path, "method": "GET"})
                self._json(200, {"object": "list", "data": [{"id": "scripted", "object": "model"}]})

            def do_POST(self) -> None:  # noqa: N802
                body = json.loads(
                    self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}"
                )
                tools = [((t.get("function") or {}).get("name")) for t in body.get("tools") or []]
                seen_tool = any(m.get("role") == "tool" for m in body.get("messages") or [])
                model.requests.append(
                    {"path": self.path, "t": time.time(), "tools": tools, "after_tool": seen_tool}
                )
                if not self.path.endswith("/chat/completions"):
                    self._json(404, {"error": {"message": f"unscripted path {self.path}"}})
                    return
                shell = next((n for n in tools if n in ("shell", "bash")), None)
                if seen_tool or shell is None:
                    self._stream(text="DONE")
                else:
                    self._stream(tool=shell)

            def _json(self, status: int, payload: Dict[str, Any]) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _stream(self, text: Optional[str] = None, tool: Optional[str] = None) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                base = {
                    "id": "chatcmpl-scripted",
                    "object": "chat.completion.chunk",
                    "model": "scripted",
                }

                def chunk(delta: Dict[str, Any], finish: Optional[str] = None) -> None:
                    payload = {
                        **base,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    }
                    self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
                    self.wfile.flush()

                if tool:
                    args = {
                        "command": model.command,
                        "timeout": 300000,
                        "description": "Run tick.py",
                    }
                    chunk(
                        {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_scripted_1",
                                    "type": "function",
                                    "function": {"name": tool, "arguments": json.dumps(args)},
                                }
                            ],
                        }
                    )
                    chunk({}, "tool_calls")
                else:
                    chunk({"role": "assistant", "content": text or ""})
                    chunk({}, "stop")
                usage = {
                    **base,
                    "choices": [],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
                }
                self.wfile.write(f"data: {json.dumps(usage)}\n\ndata: [DONE]\n\n".encode())
                self.wfile.flush()

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def provider_config(self) -> Dict[str, Any]:
        return {
            "scripted": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Scripted",
                "options": {"baseURL": f"http://127.0.0.1:{self.port}/v1", "apiKey": "not-a-key"},
                "models": {"scripted": {"name": "Scripted", "tool_call": True}},
            }
        }

    def close(self) -> None:
        self.server.shutdown()

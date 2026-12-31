"""A scripted Anthropic API, so tests can run the real Claude CLI without a model.

It answers each request with the next scripted tool call and records what the CLI sends,
which is exactly what a model would see.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class StubLLM:
    def __init__(self, *tool_calls):
        self.script = list(tool_calls)
        self.requests: list[dict] = []
        self._count = 0
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self._server.daemon_threads = True  # pragma: allowlist secret
        threading.Thread(target=self._server.serve_forever, daemon=True).start()  # pragma: allowlist secret
        self.url = f"http://127.0.0.1:{self._server.server_port}"

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def tool_results(self) -> list[str]:
        """The tool results of the conversation, as the model gets them."""
        return [
            _text(block["content"]) for block in self._blocks() if block["type"] == "tool_result"
        ]

    def notes(self) -> str:
        return "\n".join(b["text"] for b in self._blocks() if b["type"] == "text")

    def system_prompt(self) -> str:
        return _text(self.requests[-1].get("system", ""))

    def everything(self) -> str:
        return json.dumps(self.requests)

    def _blocks(self) -> list[dict]:
        blocks = []
        for message in self.requests[-1]["messages"]:
            content = message["content"]
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            blocks += content
        return blocks

    def answer(self, body: dict) -> dict:
        call = None
        # The CLI also makes calls of its own, without tools.
        if body.get("tools"):
            self.requests.append(body)
            call = self.script.pop(0) if self.script else None
        self._count += 1
        if call is None:
            return {"type": "text", "text": "done"}
        name, tool_input = call
        return {
            "type": "tool_use",
            "id": f"toolu_{self._count}",
            "name": name,
            "input": tool_input,
        }


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(block.get("text", "") for block in content)


def _events(block: dict, message: dict, stop: str):
    yield "message_start", {"message": message}
    if block["type"] == "tool_use":
        delta = {
            "type": "input_json_delta",
            "partial_json": json.dumps(block["input"]),
        }
        block = {**block, "input": {}}
    else:
        delta = {"type": "text_delta", "text": block["text"]}
        block = {**block, "text": ""}
    yield "content_block_start", {"index": 0, "content_block": block}
    yield "content_block_delta", {"index": 0, "delta": delta}
    yield "content_block_stop", {"index": 0}
    yield (
        "message_delta",
        {
            "delta": {"stop_reason": stop, "stop_sequence": None},
            "usage": {"output_tokens": 1},
        },
    )
    yield "message_stop", {}


def _handler(stub: StubLLM):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "count_tokens" in self.path:
                self._send("application/json", json.dumps({"input_tokens": 1}))
                return
            block = stub.answer(body)
            stop = "tool_use" if block["type"] == "tool_use" else "end_turn"
            message = {
                "id": "msg_stub",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
            if not body.get("stream"):
                message.update(content=[block], stop_reason=stop)
                self._send("application/json", json.dumps(message))
                return
            self._send(
                "text/event-stream",
                "".join(
                    f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n"
                    for name, data in _events(block, message, stop)
                ),
            )

        def _send(self, content_type: str, text: str):
            data = text.encode()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler

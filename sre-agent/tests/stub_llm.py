"""A scripted Anthropic API, so tests can run the real Claude CLI without a model.

It answers each request with the next scripted tool call and records what the CLI sends,
which is exactly what a model would see. A list of calls is sent as one answer, a string
is sent as text, a ValueError as a refused request, and a function gets this object and
returns what to send.

Each sub-agent has a script of its own, found by the prompt it was started with.
"""

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class StubLLM:
    def __init__(self, *tool_calls, agents: dict[str, list] | None = None):
        self._scripts = {prompt: list(calls) for prompt, calls in (agents or {}).items()}
        self._scripts[""] = list(tool_calls)
        self._requests: list[tuple[str, dict]] = []
        self._count = 0
        # A high number makes the CLI compact the conversation.
        self.input_tokens = 1
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self._server.daemon_threads = True  # pragma: allowlist secret
        threading.Thread(
            target=self._server.serve_forever, daemon=True  # pragma: allowlist secret
        ).start()  # pragma: allowlist secret
        self.url = f"http://127.0.0.1:{self._server.server_port}"

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def tool_results(self, agent: str = "") -> list[str]:
        """The tool results of one agent's conversation, as the model gets them."""
        return [_text(b["content"]) for b in self._blocks(agent) if b["type"] == "tool_result"]

    def notes(self) -> str:
        return "\n".join(b["text"] for b in self._blocks("") if b["type"] == "text")

    def system_prompt(self) -> str:
        return _text(self._last("").get("system", ""))

    def offered_tools(self, agent: str = "") -> set[str]:
        return {tool["name"] for tool in self._last(agent)["tools"]}

    def everything(self) -> str:
        return json.dumps([body for _, body in self._requests])

    def _last(self, agent: str) -> dict:
        return [body for name, body in self._requests if name == agent][-1]

    def _blocks(self, agent: str) -> list[dict]:
        return [b for m in self._last(agent)["messages"] for b in _as_blocks(m["content"])]

    def answer(self, body: dict) -> list[dict]:
        with self._lock:
            calls = None
            # The CLI also makes calls of its own, without tools.
            if body.get("tools"):
                # An agent's own prompt is the last text of its first message.
                texts = [b for b in _as_blocks(body["messages"][0]["content"]) if "text" in b]
                prompt = texts[-1]["text"].strip() if texts else ""
                agent = prompt if prompt in self._scripts else ""
                self._requests.append((agent, body))
                script = self._scripts[agent]
                calls = script.pop(0) if script else None
                if callable(calls):
                    calls = calls(self)
            if calls is None:
                return [{"type": "text", "text": "done"}]
            if isinstance(calls, ValueError):
                raise calls
            if isinstance(calls, str):
                return [{"type": "text", "text": calls}]
            blocks = []
            for name, tool_input in calls if isinstance(calls, list) else [calls]:
                self._count += 1
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": f"toolu_{self._count}",
                        "name": name,
                        "input": tool_input,
                    }
                )
            return blocks


def _as_blocks(content) -> list[dict]:
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(block.get("text", "") for block in content)


def _events(blocks: list[dict], message: dict, stop: str):
    yield "message_start", {"message": message}
    for index, block in enumerate(blocks):
        if block["type"] == "tool_use":
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
            block = {**block, "input": {}}
        else:
            delta = {"type": "text_delta", "text": block["text"]}
            block = {**block, "text": ""}
        yield "content_block_start", {"index": index, "content_block": block}
        yield "content_block_delta", {"index": index, "delta": delta}
        yield "content_block_stop", {"index": index}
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
            try:
                blocks = stub.answer(body)
            except ValueError as refusal:
                error = {"type": "invalid_request_error", "message": str(refusal)}
                self._send("application/json", json.dumps({"type": "error", "error": error}), 400)
                return
            stop = "tool_use" if blocks[0]["type"] == "tool_use" else "end_turn"
            message = {
                "id": f"msg_{uuid.uuid4().hex}",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": stub.input_tokens, "output_tokens": 1},
            }
            if not body.get("stream"):
                message.update(content=blocks, stop_reason=stop)
                self._send("application/json", json.dumps(message))
                return
            self._send(
                "text/event-stream",
                "".join(
                    f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n"
                    for name, data in _events(blocks, message, stop)
                ),
            )

        def _send(self, content_type: str, text: str, status: int = 200):
            data = text.encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler

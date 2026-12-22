"""Controllable OpenAI-compatible SSE upstream for local e2e baselines only.

Behaviour is driven by markers in the last user message so the same input can
be replayed on every path:
  [run:ID] [chunks:N] [interval:MS] [first:MS] [abort_after:K]
GET /_stats/ID returns what the mock actually sent for that run.

Messages without a [run:...] marker get "chat mode" (used by e2e/local-mvp):
a deterministic, clearly labelled simulated reply that quotes the input,
streamed in small pieces (or returned as one JSON body when stream=false),
with usage derived from text length. It is not inference.

Failover demo (e2e/local-mvp, section 11): MOCK_NAME names this instance in
its replies, and GET /_fault/<status> makes chat mode answer every request
with that HTTP status before any output (GET /_fault/ok restores normal
replies). Both are reachable only inside the compose network.

Benchmark extensions (e2e/sse-bench), inactive unless asked for:
- A chat message containing [pace:NxMS] streams N pieces numbered 0000, 0001,
  ... one every MS milliseconds (1 <= N <= 4000, 10 <= MS <= 5000) instead of
  the quoted reply; usage still counts one completion token per piece.
- MOCK_TIMING=1 prints one "TIMING {json}" line per chat stream with wall-clock
  times (received, role frame written, first and last content written) and the
  benchmark id found in the prompt (sNNN rNN iNNN). Prompts are not logged.
"""

import json
import os
import re
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROMPT_TOKENS = 1000
COMPLETION_TOKENS = 500
CHAT_MODEL = "mock-chat"
CHAT_PIECE_CHARS = 4
CHAT_INTERVAL = 0.08

RUNS = {}
CHAT_REQUESTS = [0]  # chat-mode requests received; GET /_stats/chat
MOCK_NAME = os.environ.get("MOCK_NAME", "")
FAULT = [None]  # HTTP status chat mode answers with; set via GET /_fault/<status>
MOCK_TIMING = os.environ.get("MOCK_TIMING") == "1"
LOCK = threading.Lock()


def marker(text, name, default):
    found = re.search(r"\[" + name + r":([^\]]+)\]", text)
    return found.group(1) if found else default


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            body = json.dumps({"object": "list", "data": [
                {"id": CHAT_MODEL, "object": "model", "created": 0, "owned_by": "mock-upstream"}]}).encode()
            self.send_response(200)
        elif self.path == "/_stats/chat":
            with LOCK:
                body = json.dumps({"requests": CHAT_REQUESTS[0], "name": MOCK_NAME, "fault": FAULT[0]}).encode()
            self.send_response(200)
        elif self.path.startswith("/_fault/"):
            value = self.path[len("/_fault/"):]
            with LOCK:
                FAULT[0] = None if value == "ok" else int(value)
                body = json.dumps({"name": MOCK_NAME, "fault": FAULT[0]}).encode()
            self.send_response(200)
        elif self.path.startswith("/_stats/"):
            with LOCK:
                stats = RUNS.get(self.path[len("/_stats/"):])
            body = json.dumps(stats or {}).encode()
            self.send_response(200 if stats else 404)
        else:
            body = b"{}"
            self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def write_chunk(self, data):
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def event(self, payload):
        self.write_chunk(b"data: " + json.dumps(payload).encode() + b"\n\n")

    def do_POST(self):
        self.received_at = time.time()
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        request = json.loads(raw or b"{}")
        text = ""
        for message in request.get("messages", []):
            if isinstance(message.get("content"), str):
                text = message["content"]
            elif isinstance(message.get("content"), list):
                text = " ".join(part.get("text", "") for part in message["content"] if isinstance(part, dict))
        if "[run:" not in text:
            self.chat(request, text)
            return
        run_id = marker(text, "run", "unknown")
        chunks = int(marker(text, "chunks", "20"))
        interval = int(marker(text, "interval", "50")) / 1000
        first = int(marker(text, "first", "300")) / 1000
        abort_after = int(marker(text, "abort_after", "-1"))
        include_usage = bool((request.get("stream_options") or {}).get("include_usage"))
        stats = {
            "run": run_id,
            "received_at": time.time(),
            "stream": request.get("stream"),
            "include_usage_requested": include_usage,
            "content_sent_at": [],
            "outcome": "running",
            "write_error_at": None,
            "write_error": None,
        }
        with LOCK:
            RUNS[run_id] = stats

        base = {"id": "chatcmpl-" + run_id, "object": "chat.completion.chunk",
                "created": int(time.time()), "model": request.get("model", "mock-sse")}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            self.event({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]})
            self.write_chunk(b": ping\n\n")
            time.sleep(first)
            for i in range(chunks):
                if i == abort_after:
                    # Close mid-stream without the terminating chunk, [DONE] or usage.
                    stats["outcome"] = "upstream_aborted"
                    stats["aborted_at"] = time.time()
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.close_connection = True
                    return
                if i:
                    time.sleep(interval)
                self.event({**base, "choices": [{"index": 0, "delta": {"content": "tok%d " % i}, "finish_reason": None}]})
                stats["content_sent_at"].append(time.time())
            self.event({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            if include_usage:
                self.event({**base, "choices": [], "usage": {"prompt_tokens": PROMPT_TOKENS, "completion_tokens": COMPLETION_TOKENS,
                                                             "total_tokens": PROMPT_TOKENS + COMPLETION_TOKENS}})
            self.write_chunk(b"data: [DONE]\n\n")
            self.write_chunk(b"")
            stats["outcome"] = "completed"
            stats["completed_at"] = time.time()
        except OSError as error:
            stats["outcome"] = "downstream_gone"
            stats["write_error_at"] = time.time()
            stats["write_error"] = type(error).__name__
            stats["content_written_before_error"] = len(stats["content_sent_at"])
            self.close_connection = True

    def chat(self, request, text):
        with LOCK:
            CHAT_REQUESTS[0] += 1
            fault = FAULT[0]
        if fault:
            body = json.dumps({"error": {"message": "%s injected fault %d" % (MOCK_NAME or "mock-upstream", fault),
                                         "type": "server_error", "code": "mock_fault"}}).encode()
            self.send_response(fault)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        interval = CHAT_INTERVAL
        pace = re.search(r"\[pace:(\d+)x(\d+)\]", text)
        if pace and 1 <= int(pace.group(1)) <= 4000 and 10 <= int(pace.group(2)) <= 5000:
            pieces = ["%04d" % (i % 10000) for i in range(int(pace.group(1)))]
            reply, interval = "".join(pieces), int(pace.group(2)) / 1000
        else:
            excerpt = " ".join(text.split())
            if len(excerpt) > 60:
                excerpt = excerpt[:60] + "…"
            reply = ("【模拟输出，非真实推理】收到你的消息：“%s”。这段回复由本地 mock-upstream 按固定规则生成，"
                     "每次相同输入都会得到相同内容，用来演示 SSE 逐段输出、用量记录和余额扣减。") % (excerpt or "（空）")
            if MOCK_NAME:
                reply = "【%s · 上游模型 %s】" % (MOCK_NAME, request.get("model", "")) + reply
            pieces = [reply[i:i + CHAT_PIECE_CHARS] for i in range(0, len(reply), CHAT_PIECE_CHARS)]
        prompt_chars = sum(len(m["content"]) for m in request.get("messages", []) if isinstance(m.get("content"), str))
        usage = {"prompt_tokens": max(1, -(-prompt_chars // 2)), "completion_tokens": len(pieces)}
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
        base = {"id": "chatcmpl-mock-%d" % int(time.time() * 1000), "created": int(time.time()),
                "model": request.get("model", CHAT_MODEL)}
        if not request.get("stream"):
            body = json.dumps({**base, "object": "chat.completion", "usage": usage, "choices": [
                {"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        base["object"] = "chat.completion.chunk"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        timing = {"recv": self.received_at}
        try:
            self.event({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]})
            timing["role"] = time.time()
            for piece in pieces:
                time.sleep(interval)
                self.event({**base, "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]})
                timing.setdefault("first", time.time())
            timing["last"] = time.time()
            self.event({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            if (request.get("stream_options") or {}).get("include_usage"):
                self.event({**base, "choices": [], "usage": usage})
            self.write_chunk(b"data: [DONE]\n\n")
            self.write_chunk(b"")
        except OSError:
            self.close_connection = True
            timing["error"] = time.time()
        if MOCK_TIMING:
            bench_id = re.search(r"s\d{3} r\d{2,} i\d{3,}", text)
            timing.update(id=bench_id.group(0) if bench_id else None, pieces=len(pieces))
            with LOCK:
                sys.stdout.write("TIMING " + json.dumps(timing) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    # The default listen backlog (5) resets connections when dozens of streams
    # start at once (e2e/sse-bench), which would be measured as gateway errors.
    ThreadingHTTPServer.request_queue_size = 256
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()

"""Stand-in for New API in the local roll-drill test (never deployed).

- GET /api/status -> {"success": true, "data": {"start_time": <unix s>}} like New API
  (success=false when the file named by FAKE_UNHEALTHY_FILE existed at startup).
- POST /v1/chat/completions, stream=true: the scripted mock-chat stream
  ([run:ID] [chunks:N] [interval:MS] [first:MS] -> "tok0 tok1 ..."), usage 1000/500,
  then data: [DONE]; X-Oneapi-Request-Id response header.
- SIGTERM: like New API's srv.Shutdown -- stop accepting (listener closed),
  let in-flight streams finish (up to SHUTDOWN_TIMEOUT_SECONDS), log, exit 0.
"""
import json
import os
import re
import signal
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

time.sleep(float(os.environ.get("FAKE_STARTUP_S", "2")))
START = int(time.time())
UNHEALTHY = os.path.exists(os.environ.get("FAKE_UNHEALTHY_FILE", "/nonexistent"))
ACTIVE = [0]
LOCK = threading.Lock()


def log(msg):
    sys.stdout.write(f"[SYS] {time.strftime('%Y/%m/%d - %H:%M:%S')} | {msg}\n")
    sys.stdout.flush()


def marker(text, name, default):
    m = re.search(r"\[" + name + r":([^\]]+)\]", text)
    return m.group(1) if m else default


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # one request per connection: no idle keep-alive to hold the drain

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/api/status"):
            body = json.dumps({"success": not UNHEALTHY, "data": {"start_time": START}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        text = " ".join(m.get("content", "") for m in req.get("messages", []) if isinstance(m.get("content"), str))
        chunks, interval = int(marker(text, "chunks", "20")), int(marker(text, "interval", "50")) / 1000
        first = int(marker(text, "first", "300")) / 1000
        rid = time.strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:12]
        with LOCK:
            ACTIVE[0] += 1
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Oneapi-Request-Id", rid)
            self.end_headers()
            base = {"id": "chatcmpl-" + rid, "object": "chat.completion.chunk", "created": int(time.time()),
                    "model": req.get("model", "mock-chat")}

            def ev(p):
                self.wfile.write(b"data: " + json.dumps(p).encode() + b"\n\n")
                self.wfile.flush()
            ev({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]})
            time.sleep(first)
            for i in range(chunks):
                ev({**base, "choices": [{"index": 0, "delta": {"content": f"tok{i} "}}]})
                if i < chunks - 1:
                    time.sleep(interval)
            ev({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            if (req.get("stream_options") or {}).get("include_usage"):
                ev({**base, "choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500}})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with LOCK:
                ACTIVE[0] -= 1


srv = ThreadingHTTPServer(("0.0.0.0", 3000), H)
srv.daemon_threads = False


def on_term(sig, _frame):
    log(f"received signal: {signal.Signals(sig).name.lower()}, shutting down...")
    srv.socket.close()  # listener closed at once: new connections are refused, like Go's Shutdown
    threading.Thread(target=srv.shutdown, daemon=True).start()


signal.signal(signal.SIGTERM, on_term)
log(f"started start_time={START} unhealthy={UNHEALTHY}")
try:
    srv.serve_forever(poll_interval=0.2)
except (OSError, ValueError):
    pass
deadline = time.time() + int(os.environ.get("SHUTDOWN_TIMEOUT_SECONDS", "120"))
while ACTIVE[0] and time.time() < deadline:
    time.sleep(0.1)
log("server forced to shutdown: deadline" if ACTIVE[0] else "server exited")
os._exit(0)

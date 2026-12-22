"""Bounded SSE benchmark for this project's gateway, against its own mock only.

Streams the controlled `mock-chat` model (e2e/sse-envoy/mock_upstream.py,
chat mode: a fixed simulated reply, 4 characters per event, one event per
80 ms; it is not inference) through Envoy + New API, in stages of N
simultaneous streams. Every stream uses a synthetic prompt of the same
length, so every reply has the same size and the stages are comparable.

  python3 bench.py --base https://host --key-file KEY.json --stages 1,10,25 \
      --max-usd 2 --out result.json

The key file is JSON with a "key" field and optionally "username" and
"password"; with them, each stage is checked against the user's own balance
and consume-log count through the normal user API. Keys and passwords are
never printed or written to the result.

Safety limits, checked before each stage; the run stops at the first failure:
  --max-requests   total streams for the whole run (default 200)
  --max-usd        projected spend for the whole run (default 2)
  --stage-timeout  seconds; streams still open after it count as failed (90)
  gates            after each stage: every stream 200, ended with stop and
                   [DONE], content intact and in order, TTFT p95 below
                   --ttft-p95-ms, charged quota == usage x price;
                   --gate-cmd runs before every stage and a non-zero exit
                   stops the run (e.g. a CPU or CPU-credit check)
Ctrl-C stops after writing what was measured. An "event" is one SSE content
chunk, not a token; tokens come only from the usage the upstream reports.
"""

import argparse
import http.client
import json
import os
import socket
import ssl
import statistics
import subprocess
import threading
import time
import urllib.parse
import urllib.request

MODEL = "mock-chat"
PIECE_CHARS = 4  # mock_upstream.CHAT_PIECE_CHARS
MOCK_FIRST_EVENT_MS = 80  # mock_upstream.CHAT_INTERVAL, slept before the first piece
QUOTA_PER_USD = 500_000


def expected_reply(prompt):
    # Mirrors mock_upstream.Handler.chat (single instance, MOCK_NAME unset).
    excerpt = " ".join(prompt.split())
    if len(excerpt) > 60:
        excerpt = excerpt[:60] + "…"
    return ("【模拟输出，非真实推理】收到你的消息：“%s”。这段回复由本地 mock-upstream 按固定规则生成，"
            "每次相同输入都会得到相同内容，用来演示 SSE 逐段输出、用量记录和余额扣减。") % excerpt


def prompt_for(stage, round_no, index):
    return "SSE基准 s%03d r%02d i%03d" % (stage, round_no, index)


def pct(values, q):
    if not values:
        return None
    values = sorted(values)
    k = (len(values) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return round(values[lo] + (values[hi] - values[lo]) * (k - lo), 1)


def dist(values):
    return {"n": len(values), "p50": pct(values, 0.5), "p90": pct(values, 0.9), "p95": pct(values, 0.95),
            "p99": pct(values, 0.99), "max": round(max(values), 1) if values else None}


class Target:
    def __init__(self, base):
        parts = urllib.parse.urlsplit(base)
        self.https = parts.scheme == "https"
        self.host, self.port = parts.hostname, parts.port or (443 if self.https else 80)
        self.context = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE")) if self.https else None

    def connect(self, timeout):
        if self.https:
            return http.client.HTTPSConnection(self.host, self.port, timeout=timeout, context=self.context)
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    def tcp_rtt_ms(self, samples=5):
        # A TCP handshake is one network round trip to Envoy (through the LB on
        # Azure) and involves neither TLS nor New API.
        times = []
        for _ in range(samples):
            t0 = time.perf_counter()
            socket.create_connection((self.host, self.port), timeout=10).close()
            times.append((time.perf_counter() - t0) * 1000)
        return round(statistics.median(times), 1)


def stream(target, key, prompt, timeout):
    r = {"status": None, "error": None, "events": 0, "done": False, "finish": None, "usage": None,
         "intact": False, "ordered": False}
    pieces, times, p1 = [], [], None
    try:
        conn = target.connect(timeout)
        r["t0"] = time.time()
        p0 = time.perf_counter()
        conn.connect()
        r["connect_ms"] = round((time.perf_counter() - p0) * 1000, 1)
        body = json.dumps({"model": MODEL, "stream": True, "stream_options": {"include_usage": True},
                           "messages": [{"role": "user", "content": prompt}]})
        p1 = time.perf_counter()
        conn.request("POST", "/v1/chat/completions", body=body,
                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        response = conn.getresponse()
        r["status"], r["headers_ms"] = response.status, round((time.perf_counter() - p1) * 1000, 1)
        if response.status != 200:
            r["error"] = response.read()[:160].decode(errors="replace")
        else:
            while True:
                line = response.readline()
                if not line:
                    break
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    r["done"] = True
                    continue
                event = json.loads(data)
                if event.get("usage"):
                    r["usage"] = [event["usage"]["prompt_tokens"], event["usage"]["completion_tokens"]]
                for choice in event.get("choices") or []:
                    content = (choice.get("delta") or {}).get("content")
                    if content:
                        times.append(time.perf_counter())
                        pieces.append(content)
                    r["finish"] = choice.get("finish_reason") or r["finish"]
        conn.close()
    except Exception as error:  # network errors are results, not crashes
        r["error"] = type(error).__name__ + ": " + str(error)[:120]
    r["t1"] = time.time()
    r["events"] = len(pieces)
    if times:
        r["ttft_ms"] = round((times[0] - p1) * 1000, 1)
        r["gaps_ms"] = [round((b - a) * 1000, 1) for a, b in zip(times, times[1:])]
        r["duration_ms"] = round((times[-1] - p1) * 1000, 1)
    expected = expected_reply(prompt)
    r["intact"] = "".join(pieces) == expected
    r["ordered"] = pieces == [expected[i:i + PIECE_CHARS] for i in range(0, len(expected), PIECE_CHARS)]
    return r


def run_round(target, key, size, round_no, timeout):
    results, barrier = [None] * size, threading.Barrier(size)

    def worker(i):
        barrier.wait()
        results[i] = stream(target, key, prompt_for(size, round_no, i), timeout)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(size)]
    for thread in threads:
        thread.start()
    deadline = time.time() + timeout
    for thread in threads:
        thread.join(max(0.0, deadline - time.time()))
    return [r or {"status": None, "error": "stage timeout", "events": 0, "done": False, "finish": None,
                  "intact": False, "ordered": False} for r in results]


def overlap(results):
    spans = [(r["t0"], r["t1"]) for r in results if r.get("t0") and r.get("t1")]
    if not spans:
        return 0, 0.0
    edges = sorted([(a, 1) for a, _ in spans] + [(b, -1) for _, b in spans], key=lambda e: (e[0], e[1]))
    live = peak = 0
    for _, step in edges:
        live += step
        peak = max(peak, live)
    return peak, round(min(b for _, b in spans) - max(a for a, _ in spans), 2)


def summarize(results, rtt, ratio, completion_ratio):
    ok = [r for r in results if r.get("status") == 200 and r["done"] and r["finish"] == "stop"]
    ttft = [r["ttft_ms"] for r in ok if "ttft_ms" in r]
    statuses = {}
    for r in results:
        label = str(r.get("status") or (r.get("error") or "error")[:40])
        statuses[label] = statuses.get(label, 0) + 1
    usage = [r["usage"] for r in ok if r.get("usage")]
    s = {
        "streams": len(results), "succeeded": len(ok), "statuses": statuses,
        "intact": sum(r["intact"] for r in ok), "ordered": sum(r["ordered"] for r in ok),
        "events_per_stream": sorted({r["events"] for r in ok}),
        "usage_per_stream": sorted({tuple(u) for u in usage}),
        "connect_ms": dist([r["connect_ms"] for r in results if "connect_ms" in r]),
        "headers_ms": dist([r["headers_ms"] for r in results if "headers_ms" in r]),
        "ttft_ms": dist(ttft),
        "event_gap_ms": dist([g for r in ok for g in r.get("gaps_ms", [])]),
        "stream_ms": dist([r["duration_ms"] for r in ok if "duration_ms" in r]),
        "tcp_rtt_ms": rtt,
        "expected_quota": sum(round((u[0] + u[1] * completion_ratio) * ratio) for u in usage),
    }
    s["usage_per_stream"] = [list(u) for u in s["usage_per_stream"]]
    if ttft and rtt is not None:
        # Estimate: median TTFT minus one network round trip and the mock's
        # fixed 80 ms before its first piece = Envoy + New API (auth, quota
        # checks, relay) + the hops to the mock inside the host.
        s["gateway_ttft_overhead_ms_est"] = round(pct(ttft, 0.5) - rtt - MOCK_FIRST_EVENT_MS, 1)
    return s


class Account:
    def __init__(self, base, creds):
        self.base, self.creds, self.token, self.user_id = base, creds, None, None

    def get(self, path):
        if not self.token:
            body = json.dumps({"username": self.creds["username"], "password": self.creds["password"]}).encode()
            request = urllib.request.Request(self.base + "/api/user/login", data=body, method="POST",
                                             headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read())["data"]
            self.token, self.user_id = data["access_token"], data["user"]["id"]
        request = urllib.request.Request(self.base + path, headers={"Authorization": "Bearer " + self.token,
                                                                    "New-Api-User": str(self.user_id)})
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())["data"]

    def snapshot(self):
        logs = self.get("/api/log/self?p=1&page_size=1&type=2")
        return {"quota": self.get("/api/user/self")["quota"],
                "consume_logs": logs.get("total") if isinstance(logs, dict) else None}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", required=True)
    ap.add_argument("--key-file", required=True)
    ap.add_argument("--stages", default="1,10,25,50,100")
    ap.add_argument("--rounds", type=int, default=1, help="rounds per stage; stage 1 runs at least 5")
    ap.add_argument("--pause", type=float, default=10, help="seconds between rounds and stages")
    ap.add_argument("--max-requests", type=int, default=200)
    ap.add_argument("--max-usd", type=float, default=2.0)
    ap.add_argument("--stage-timeout", type=float, default=90)
    ap.add_argument("--ttft-p95-ms", type=float, default=3000)
    ap.add_argument("--gate-cmd")
    ap.add_argument("--model-ratio", type=float, default=500, help="mock-chat ModelRatio (seed.sql)")
    ap.add_argument("--completion-ratio", type=float, default=2)
    ap.add_argument("--out", default="bench-result.json")
    args = ap.parse_args()

    with open(args.key_file) as f:
        creds = json.load(f)
    base = args.base.rstrip("/")
    target = Target(base)
    account = Account(base, creds) if creds.get("username") and creds.get("password") else None
    sample = prompt_for(1, 0, 0)
    usd_per_stream = ((-(-len(sample) // 2)) + -(-len(expected_reply(sample)) // PIECE_CHARS) * args.completion_ratio) \
        * args.model_ratio / QUOTA_PER_USD
    plan = [(int(s), max(args.rounds, 5) if int(s) == 1 else args.rounds) for s in args.stages.split(",")]
    report = {"model": MODEL, "plan": plan, "usd_per_stream_est": round(usd_per_stream, 4),
              "limits": {"max_requests": args.max_requests, "max_usd": args.max_usd,
                         "ttft_p95_ms": args.ttft_p95_ms, "stage_timeout_s": args.stage_timeout},
              "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "stages": [], "stopped": None}
    sent = 0

    def save():
        with open(args.out, "w") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)

    try:
        before = account.snapshot() if account else None
        for size, rounds in plan:
            need = size * rounds
            if sent + need > args.max_requests:
                report["stopped"] = f"stage {size}: would exceed --max-requests"
                break
            if (sent + need) * usd_per_stream > args.max_usd:
                report["stopped"] = f"stage {size}: projected spend would exceed --max-usd"
                break
            if args.gate_cmd and subprocess.run(args.gate_cmd, shell=True).returncode != 0:
                report["stopped"] = f"stage {size}: --gate-cmd failed"
                break
            start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            rtt = target.tcp_rtt_ms()
            results, windows = [], []
            for round_no in range(rounds):
                batch = run_round(target, key=creds["key"], size=size, round_no=round_no, timeout=args.stage_timeout)
                windows.append(overlap(batch))
                results += batch
                sent += size
                if round_no < rounds - 1:
                    time.sleep(args.pause)
            summary = summarize(results, rtt, args.model_ratio, args.completion_ratio)
            summary.update({"size": size, "rounds": rounds,
                            "window_utc": [start, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())],
                            "peak_concurrent_per_round": [w[0] for w in windows],
                            "all_overlap_s_per_round": [w[1] for w in windows]})
            if account:
                time.sleep(3)
                after = account.snapshot()
                summary["accounting"] = {
                    "charged": before["quota"] - after["quota"], "expected": summary["expected_quota"],
                    "new_consume_logs": None if before["consume_logs"] is None
                    else after["consume_logs"] - before["consume_logs"]}
                before = after
            report["stages"].append(summary)
            save()
            print(json.dumps({k: summary[k] for k in ("size", "rounds", "succeeded", "statuses", "intact", "ordered",
                                                         "peak_concurrent_per_round", "ttft_ms", "event_gap_ms")}
                             | {"accounting": summary.get("accounting")}, ensure_ascii=False))
            if min(summary["succeeded"], summary["intact"], summary["ordered"]) < need:
                report["stopped"] = f"stage {size}: not every stream completed intact"
                break
            if summary["ttft_ms"]["p95"] > args.ttft_p95_ms:
                report["stopped"] = f"stage {size}: TTFT p95 above --ttft-p95-ms"
                break
            accounting = summary.get("accounting")
            if accounting and (accounting["charged"] != accounting["expected"]
                               or accounting["new_consume_logs"] not in (None, need)):
                report["stopped"] = f"stage {size}: charges or consume logs differ from completed streams"
                break
            time.sleep(args.pause)
    except KeyboardInterrupt:
        report["stopped"] = "interrupted"
    report["requests_sent"] = sent
    report["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save()
    print("stopped:", report["stopped"] or "completed all stages", "| streams:", sent, "| result:", args.out)


if __name__ == "__main__":
    main()

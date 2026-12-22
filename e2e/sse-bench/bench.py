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

Long streams: a stage written SIZE@SECONDS (e.g. 10@15,25@60) asks the mock
for a paced stream of numbered pieces lasting about SECONDS (one piece every
--pace-ms, default 80; [pace:NxMS] in the prompt). --soak-seconds runs
--soak-slots streams continuously for that long, each slot cycling through
--soak-mix (stream lengths in seconds; 0 = the default short reply), and stops
at the first stream that does not complete intact.

Timing for attribution: each request carries X-Bench-Id (sNNN rNN iNNN, also
in the prompt) and the result keeps, per stream, the wall-clock send time,
New API's request id and the client-side timings (--keep-streams).
attribute.py joins them with the Envoy access log, the mock timing log and
New API's consume-log frt. --envoy-admin and --docker-project sample
connection counts and container CPU/memory once per second / every 10 s.
"""

import argparse
import collections
import http.client
import math
import json
import os
import re
import socket
import ssl
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

MODEL = "mock-chat"
PIECE_CHARS = 4  # mock_upstream.CHAT_PIECE_CHARS
MOCK_FIRST_EVENT_MS = 80  # mock_upstream.CHAT_INTERVAL, slept before the first piece
QUOTA_PER_USD = 500_000


def expected_reply(prompt):
    # Mirrors mock_upstream.Handler.chat (single instance, MOCK_NAME unset).
    pace = PACE.search(prompt)
    if pace:
        return "".join("%04d" % (i % 10000) for i in range(int(pace.group(1))))
    excerpt = " ".join(prompt.split())
    if len(excerpt) > 60:
        excerpt = excerpt[:60] + "…"
    return ("【模拟输出，非真实推理】收到你的消息：“%s”。这段回复由本地 mock-upstream 按固定规则生成，"
            "每次相同输入都会得到相同内容，用来演示 SSE 逐段输出、用量记录和余额扣减。") % excerpt


PACE = re.compile(r"\[pace:(\d+)x(\d+)\]")
BID = re.compile(r"s\d{3} r\d{2,} i\d{3,}")
ACTIVE = collections.Counter()  # streams open right now ("open") and receiving content ("content")
ACTIVE_LOCK = threading.Lock()


def bench_id(stage, round_no, index):
    return "s%03d r%02d i%03d" % (stage, round_no, index)


def prompt_for(stage, round_no, index, pieces=0, pace_ms=80):
    prompt = "SSE基准 " + bench_id(stage, round_no, index)
    return prompt + (" [pace:%dx%d]" % (pieces, pace_ms) if pieces else "")


def track(name, step):
    with ACTIVE_LOCK:
        ACTIVE[name] += step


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
    r = {"bid": BID.search(prompt).group(0), "status": None, "error": None, "events": 0, "done": False, "finish": None, "usage": None,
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
        track("open", 1)
        r["t_send"] = time.time()
        p1 = time.perf_counter()
        conn.request("POST", "/v1/chat/completions", body=body,
                     headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                              "X-Bench-Id": r["bid"]})
        response = conn.getresponse()
        r["status"], r["headers_ms"] = response.status, round((time.perf_counter() - p1) * 1000, 1)
        r["rid"] = response.getheader("X-Oneapi-Request-Id")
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
                        if not times:
                            track("content", 1)
                        times.append(time.perf_counter())
                        pieces.append(content)
                    r["finish"] = choice.get("finish_reason") or r["finish"]
        conn.close()
    except Exception as error:  # network errors are results, not crashes
        r["error"] = type(error).__name__ + ": " + str(error)[:120]
    if p1 is not None:
        track("open", -1)
        if times:
            track("content", -1)
    r["t1"] = time.time()
    r["events"] = len(pieces)
    if times:
        r["ttft_ms"] = round((times[0] - p1) * 1000, 1)
        r["gaps_ms"] = [round((b - a) * 1000, 1) for a, b in zip(times, times[1:])]
        r["max_gap_ms"] = max(r["gaps_ms"], default=0.0)
        r["duration_ms"] = round((times[-1] - p1) * 1000, 1)
    expected = expected_reply(prompt)
    r["intact"] = "".join(pieces) == expected
    r["ordered"] = pieces == [expected[i:i + PIECE_CHARS] for i in range(0, len(expected), PIECE_CHARS)]
    return r


def run_round(target, key, size, round_no, timeout, pieces=0, pace_ms=80):
    results, barrier = [None] * size, threading.Barrier(size)

    def worker(i):
        barrier.wait()
        results[i] = stream(target, key, prompt_for(size, round_no, i, pieces, pace_ms), timeout)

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
        "gaps_over_1s": sum(g > 1000 for r in ok for g in r.get("gaps_ms", [])),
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

    def get(self, path, retry=True):
        try:
            return self._get(path)
        except urllib.error.HTTPError as error:
            if error.code != 401 or not retry:
                raise
            self.token = None  # the login token expires during long runs; log in again
            return self.get(path, retry=False)

    def _get(self, path):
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


STREAM_FIELDS = ("bid", "rid", "status", "error", "t_send", "connect_ms", "headers_ms", "ttft_ms", "duration_ms",
                 "max_gap_ms", "events", "intact", "ordered", "usage")


class Sampler:
    """Client-side open/content stream counts every second; optionally Envoy
    connection/request gauges (admin API) and docker stats every 10 s."""

    def __init__(self, envoy_admin=None, docker_project=None):
        self.envoy_admin, self.docker_project = envoy_admin, docker_project
        self.points, self.docker, self.stop = [], [], threading.Event()

    # The staging Envoy config: HTTP connection manager "cosmocai", cluster "newapi".
    ENVOY_GAUGES = {"http.cosmocai.downstream_cx_active": "client_cx", "http.cosmocai.downstream_rq_active": "client_rq",
                    "cluster.newapi.upstream_cx_active": "newapi_cx", "cluster.newapi.upstream_rq_active": "newapi_rq"}

    def envoy_gauges(self):
        url = self.envoy_admin.rstrip("/") + "/stats?format=json&filter=^(http.cosmocai|cluster.newapi)\\."
        with urllib.request.urlopen(url, timeout=2) as response:
            stats = json.loads(response.read())["stats"]
        return {self.ENVOY_GAUGES[s["name"]]: s["value"] for s in stats if s.get("name") in self.ENVOY_GAUGES}

    def run(self):
        next_docker = 0.0
        while not self.stop.wait(1.0 - time.time() % 1.0):
            with ACTIVE_LOCK:
                point = {"t": round(time.time(), 1), "open": ACTIVE["open"], "content": ACTIVE["content"]}
            if self.envoy_admin:
                try:
                    point["envoy"] = self.envoy_gauges()
                except Exception as error:
                    point["envoy_error"] = type(error).__name__
            self.points.append(point)
            if self.docker_project and time.time() >= next_docker:
                next_docker = time.time() + 10
                threading.Thread(target=self.docker_stats, daemon=True).start()

    def docker_stats(self):
        out = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}"],
                             capture_output=True, text=True, timeout=30).stdout
        rows = {}
        for line in out.splitlines():
            name, cpu, mem = line.split("\t")
            if name.startswith(self.docker_project + "-"):
                rows[name[len(self.docker_project) + 1:]] = [cpu, mem.split(" / ")[0]]
        self.docker.append({"t": round(time.time(), 1), "containers": rows})

    def summary(self):
        open_counts = [p["open"] for p in self.points]
        result = {"seconds": len(self.points), "client_open_max": max(open_counts, default=0),
                  "client_open_p50": pct(open_counts, 0.5)}
        envoy = [p["envoy"] for p in self.points if "envoy" in p]
        if envoy:
            result["envoy_max"] = {k: max(e.get(k, 0) for e in envoy) for k in envoy[0]}
        return result


def parse_stages(spec, pace_ms):
    plan = []
    for item in spec.split(","):
        size, _, seconds = item.partition("@")
        seconds = float(seconds or 0)
        plan.append((int(size), seconds, math.ceil(seconds * 1000 / pace_ms) if seconds else 0))
    return plan


def usd_for(prompt, args):
    pieces = -(-len(expected_reply(prompt)) // PIECE_CHARS)
    return ((-(-len(prompt) // 2)) + pieces * args.completion_ratio) * args.model_ratio / QUOTA_PER_USD


def soak(target, key, args, usd_left, report, keep):
    """--soak-slots streams back to back for --soak-seconds; stops at the first
    stream that fails or when the projected spend reaches usd_left."""
    mix = [float(x) for x in args.soak_mix.split(",")]
    end, stop, lock = time.time() + args.soak_seconds, threading.Event(), threading.Lock()
    results, spent = [], [0.0]
    next_gate = [time.time() + 60]

    def slot(i):
        k = 0
        while not stop.is_set() and time.time() < end:
            seconds = mix[(i + k) % len(mix)]
            pieces = math.ceil(seconds * 1000 / args.pace_ms) if seconds else 0
            prompt = prompt_for(args.soak_slots, k, i, pieces, args.pace_ms)
            with lock:
                if spent[0] + usd_for(prompt, args) > usd_left:
                    report["stopped"] = report["stopped"] or "soak: projected spend would exceed --max-usd"
                    stop.set()
                    return
                spent[0] += usd_for(prompt, args)
            r = stream(target, key, prompt, seconds + 60)
            r["seconds"] = seconds
            with lock:
                results.append(r)
                if not (r.get("status") == 200 and r["done"] and r["finish"] == "stop" and r["intact"] and r["ordered"]):
                    report["stopped"] = report["stopped"] or f"soak: stream {r['bid']} did not complete intact"
                    stop.set()
            k += 1

    threads = [threading.Thread(target=slot, args=(i,), daemon=True) for i in range(args.soak_slots)]
    for t in threads:
        t.start()
        time.sleep(args.soak_stagger)
    try:
        while any(t.is_alive() for t in threads):
            time.sleep(1)
            if args.gate_cmd and time.time() >= next_gate[0]:
                next_gate[0] = time.time() + 60
                if subprocess.run(args.gate_cmd, shell=True).returncode != 0:
                    report["stopped"] = report["stopped"] or "soak: --gate-cmd failed"
                    stop.set()
    except KeyboardInterrupt:
        report["stopped"] = "interrupted"
        stop.set()
        for t in threads:
            t.join(5)
    windows = collections.defaultdict(list)
    start = min((r["t_send"] for r in results if r.get("t_send")), default=time.time())
    for r in results:
        windows[int((r.get("t_send", start) - start) // args.soak_window)].append(r)
    report["soak"] = {
        "slots": args.soak_slots, "mix_seconds": mix, "planned_s": args.soak_seconds,
        "all": summarize(results, None, args.model_ratio, args.completion_ratio),
        "by_length": {str(m): summarize([r for r in results if r["seconds"] == m], None, args.model_ratio,
                                        args.completion_ratio) for m in sorted(set(mix))},
        "windows": [{"from_s": w * args.soak_window, **{k: v for k, v in summarize(rs, None, args.model_ratio,
                    args.completion_ratio).items() if k in ("streams", "succeeded", "ttft_ms", "event_gap_ms",
                                                            "gaps_over_1s")}} for w, rs in sorted(windows.items())],
    }
    if keep:
        report["soak"]["streams"] = [{k: r.get(k) for k in STREAM_FIELDS + ("seconds",)} for r in results]
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", required=True)
    ap.add_argument("--key-file", required=True)
    ap.add_argument("--stages", default="1,10,25,50,100", help="SIZE or SIZE@SECONDS, comma separated; '' = none")
    ap.add_argument("--rounds", type=int, default=1, help="rounds per stage; stage 1 runs at least 5")
    ap.add_argument("--pause", type=float, default=10, help="seconds between rounds and stages")
    ap.add_argument("--pace-ms", type=int, default=80, help="piece interval of SIZE@SECONDS and soak streams")
    ap.add_argument("--soak-seconds", type=float, default=0)
    ap.add_argument("--soak-slots", type=int, default=25)
    ap.add_argument("--soak-mix", default="0,15,0,60", help="stream lengths in seconds each slot cycles through")
    ap.add_argument("--soak-stagger", type=float, default=0.2, help="seconds between slot starts")
    ap.add_argument("--soak-window", type=float, default=300, help="seconds per soak summary window")
    ap.add_argument("--max-requests", type=int, default=200)
    ap.add_argument("--max-usd", type=float, default=2.0)
    ap.add_argument("--stage-timeout", type=float, default=90, help="seconds; long stages get their length + 60")
    ap.add_argument("--ttft-p95-ms", type=float, default=3000)
    ap.add_argument("--gate-cmd")
    ap.add_argument("--keep-streams", action="store_true", help="store per-stream timings (for attribute.py)")
    ap.add_argument("--envoy-admin", help="Envoy admin URL to sample once per second (local stacks)")
    ap.add_argument("--docker-project", help="compose project whose containers docker stats samples every 10 s")
    ap.add_argument("--model-ratio", type=float, default=500, help="mock-chat ModelRatio (seed.sql)")
    ap.add_argument("--completion-ratio", type=float, default=2)
    ap.add_argument("--out", default="bench-result.json")
    args = ap.parse_args()

    with open(args.key_file) as f:
        creds = json.load(f)
    base = args.base.rstrip("/")
    target = Target(base)
    account = Account(base, creds) if creds.get("username") and creds.get("password") else None
    plan = [(size, seconds, pieces, max(args.rounds, 5) if size == 1 and not seconds else args.rounds)
            for size, seconds, pieces in (parse_stages(args.stages, args.pace_ms) if args.stages else [])]
    report = {"model": MODEL, "plan": [list(p) for p in plan], "pace_ms": args.pace_ms,
              "limits": {"max_requests": args.max_requests, "max_usd": args.max_usd,
                         "ttft_p95_ms": args.ttft_p95_ms, "stage_timeout_s": args.stage_timeout},
              "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "stages": [], "stopped": None}
    sent, spent_est = 0, 0.0
    sampler = Sampler(args.envoy_admin, args.docker_project)
    threading.Thread(target=sampler.run, daemon=True).start()

    def save():
        report["sampler"] = sampler.summary()
        report["timeline"] = sampler.points
        report["docker"] = sampler.docker
        with open(args.out, "w") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)

    try:
        before = account.snapshot() if account else None
        for size, seconds, pieces, rounds in plan:
            label = f"{size}@{seconds:g}s" if seconds else str(size)
            need = size * rounds
            stage_usd = need * usd_for(prompt_for(size, 0, 0, pieces, args.pace_ms), args)
            if sent + need > args.max_requests:
                report["stopped"] = f"stage {label}: would exceed --max-requests"
                break
            if spent_est + stage_usd > args.max_usd:
                report["stopped"] = f"stage {label}: projected spend would exceed --max-usd"
                break
            if args.gate_cmd and subprocess.run(args.gate_cmd, shell=True).returncode != 0:
                report["stopped"] = f"stage {label}: --gate-cmd failed"
                break
            start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            rtt = target.tcp_rtt_ms()
            results, windows = [], []
            timeout = max(args.stage_timeout, seconds + 60)
            for round_no in range(rounds):
                batch = run_round(target, creds["key"], size, round_no, timeout, pieces, args.pace_ms)
                windows.append(overlap(batch))
                results += batch
                sent += size
                if round_no < rounds - 1:
                    time.sleep(args.pause)
            spent_est += stage_usd
            summary = summarize(results, rtt, args.model_ratio, args.completion_ratio)
            summary.update({"size": size, "stream_s": seconds, "pieces": pieces or None, "rounds": rounds,
                            "window_utc": [start, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())],
                            "peak_concurrent_per_round": [w[0] for w in windows],
                            "all_overlap_s_per_round": [w[1] for w in windows]})
            if args.keep_streams:
                summary["streams"] = [{k: r.get(k) for k in STREAM_FIELDS} for r in results]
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
            print(json.dumps({k: summary[k] for k in ("size", "stream_s", "rounds", "succeeded", "statuses", "intact",
                                                         "ordered", "peak_concurrent_per_round", "ttft_ms",
                                                         "event_gap_ms", "gaps_over_1s")}
                             | {"accounting": summary.get("accounting")}, ensure_ascii=False))
            if min(summary["succeeded"], summary["intact"], summary["ordered"]) < need:
                report["stopped"] = f"stage {label}: not every stream completed intact"
                break
            if summary["ttft_ms"]["p95"] > args.ttft_p95_ms:
                report["stopped"] = f"stage {label}: TTFT p95 above --ttft-p95-ms"
                break
            accounting = summary.get("accounting")
            if accounting and (accounting["charged"] != accounting["expected"]
                               or accounting["new_consume_logs"] not in (None, need)):
                report["stopped"] = f"stage {label}: charges or consume logs differ from completed streams"
                break
            time.sleep(args.pause)
        if args.soak_seconds and not report["stopped"]:
            results = soak(target, creds["key"], args, args.max_usd - spent_est, report, args.keep_streams)
            sent += len(results)
            save()
            if account:
                time.sleep(3)
                after = account.snapshot()
                report["soak"]["accounting"] = {
                    "charged": before["quota"] - after["quota"], "expected": report["soak"]["all"]["expected_quota"],
                    "streams": len(results), "new_consume_logs": None if before["consume_logs"] is None
                    else after["consume_logs"] - before["consume_logs"]}
            print(json.dumps({k: report["soak"]["all"][k] for k in ("streams", "succeeded", "intact", "ordered",
                                                                      "ttft_ms", "event_gap_ms", "gaps_over_1s")}
                             | {"accounting": report["soak"].get("accounting")}, ensure_ascii=False))
    except KeyboardInterrupt:
        report["stopped"] = "interrupted"
    sampler.stop.set()
    report["requests_sent"] = sent
    report["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save()
    print("stopped:", report["stopped"] or "completed", "| streams:", sent, "| result:", args.out)


if __name__ == "__main__":
    main()

"""Streaming latency comparison: a New API gateway vs a direct OpenAI-compatible upstream.

Sends streaming chat completions with the official OpenAI Python SDK, using
identical parameters on both paths, and reports the client-observed timeline of
each. Targets are never defaulted: pass them explicitly. Keys are typed without
echo, one per destination; nothing secret is printed or written.

    ./run.sh --gateway-url https://<gateway>/v1 --direct-url https://<upstream>/v1 --model <model>
                        one request per path (asks for both keys, then RUN)
    ... --check         local checks only, no network, no keys
    ... --order direct-first
    ... --pairs 20      20 strictly serial pairs, alternating AB / BA order
    ... --long          10 serial long-text pairs (5 AB + 5 BA), max_tokens=2000
    ... --long --reasoning-effort none   same, with top-level reasoning_effort="none" on both paths
    ./run.sh --gateway-url ... --model ... --concurrent 5   gateway only: one batch of exactly 5 long-text requests
    ./run.sh --gateway-url ... --model ... --concurrent 5 --batches 10   gateway only: 10 such batches (max 50 requests)

Safety: no retries, redirects are never followed, each request may only go to
its own host, environment proxies/netrc/OPENAI_* variables are ignored, TLS
verification stays on, plain http is accepted only for loopback hosts. Errors
are reported by type and HTTP status only (never the response body, request
headers or the key).
"""
import argparse
import getpass
import json
import math
import os
import statistics
import sys
import time

DESTINATIONS = {
    "gateway": {
        "label": "gateway",
        "base_url": None,   # --gateway-url
        "key_prompt": "Key 1/2 - gateway token (the sk-... New API key for --gateway-url): ",
    },
    "direct": {
        "label": "direct",
        "base_url": None,   # --direct-url
        "key_prompt": "Key 2/2 - direct upstream API key (for --direct-url, NOT the gateway key): ",
    },
}
MODEL = None   # --model
PROMPT = "Reply with just: Hello from the gateway."
MAX_TOKENS = 64
TIMEOUT = {"connect": 10.0, "read": 60.0, "write": 10.0, "pool": 10.0}
TOTAL_LIMIT = 120.0
SLOW_MS = 15000.0          # "slow" threshold reported in the pairs summary
MAX_PAIRS = 20
CONSECUTIVE_FAIL_STOP = 3  # stop when one path fails this many times in a row

# Long-text mode: fixed prompt, fixed 10 pairs (5 AB + 5 BA).
LONG_PROMPT = ("Write an original essay of about 1,200 words on how lighthouses have guided ships through history "
               "and how they might be used in the future. Use plain paragraphs only: no title, headings, lists or code.")
LONG_MAX_TOKENS = 2000
LONG_PAIRS = 10
LONG_TOTAL_LIMIT = 300.0
LONG_TARGET = (1000, 2000)   # target completion_tokens range; below LONG_TARGET[0] = short sample
LONG_INVALID_TOKENS = 300    # first pair: both below this (or failed / no text) = obviously invalid -> stop
STALL_MS = 2000.0

# Test mode: only for the local synthetic validation (127.0.0.1 targets only).
TEST = os.environ.get("CCLB_TEST") == "1"
if TEST:
    for name in DESTINATIONS:
        url = os.environ[f"CCLB_TEST_{name.upper()}_URL"]
        if not url.startswith("http://127.0.0.1:"):
            sys.exit("test mode only allows http://127.0.0.1 targets")
        DESTINATIONS[name]["base_url"] = url
    MODEL = os.environ.get("CCLB_TEST_MODEL", "test-model")
    TIMEOUT["read"] = float(os.environ.get("CCLB_TEST_READ_TIMEOUT", TIMEOUT["read"]))
    TOTAL_LIMIT = float(os.environ.get("CCLB_TEST_TOTAL_LIMIT", TOTAL_LIMIT))
    LONG_TOTAL_LIMIT = float(os.environ.get("CCLB_TEST_TOTAL_LIMIT", LONG_TOTAL_LIMIT))
    SLOW_MS = float(os.environ.get("CCLB_TEST_SLOW_MS", SLOW_MS))
RESULTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results-test" if TEST else "results")

DEFINITIONS = """\
All times are milliseconds from t0 = just before the SDK call, measured on this
Mac with a fresh connection per destination (n = 1 each; not a statistic).
  dns_tcp       DNS lookup + TCP connect finished
  tls           TLS handshake finished
  headers       HTTP response status line + headers received (NOT a token)
  first_chunk   first parsed SSE chunk of any kind (may be role-only or empty)
  first_delta   first chunk carrying non-empty reasoning OR visible content
  first_reason  first non-empty reasoning delta (null if the model sent none)
  first_visible first non-empty visible content delta (what a chat UI shows)
  done          stream ended ([DONE] / connection closed)
  max_gap       largest gap between consecutive non-empty deltas
Chunks are SSE events, not tokens; token counts come only from `usage`.
Gateway timings include client->gateway, the gateway's proxy, New API and
gateway->upstream; direct timings include client->upstream. Their difference is NOT pure gateway
overhead (network paths differ, and one sample per path carries model and
queue variance)."""


def checked_base_url(url, option):
    """An explicit https base URL (plain http only for loopback); exits otherwise."""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(url or "")
        host, _ = u.hostname, u.port  # .port validates the port
    except ValueError:
        sys.exit(f"{option}: not a valid URL")
    if not host or u.username or u.password or u.query or u.fragment:
        sys.exit(f"{option}: needs scheme://host[:port]/path without credentials, query or fragment")
    if u.scheme == "http" and host not in ("127.0.0.1", "localhost", "::1"):
        sys.exit(f"{option}: plain http is only allowed for loopback hosts; use https")
    if u.scheme not in ("http", "https"):
        sys.exit(f"{option}: scheme must be https")
    return url.rstrip("/")


def configure(gateway_url, direct_url, model, need_direct=True):
    """Set the explicit targets (test mode keeps its loopback targets from the environment)."""
    global MODEL
    if TEST:
        return
    if not gateway_url:
        sys.exit("--gateway-url is required (no default target)")
    if need_direct and not direct_url:
        sys.exit("--direct-url is required for this mode (no default target)")
    if not model or any(c.isspace() for c in model):
        sys.exit("--model is required")
    DESTINATIONS["gateway"]["base_url"] = checked_base_url(gateway_url, "--gateway-url")
    if need_direct:
        DESTINATIONS["direct"]["base_url"] = checked_base_url(direct_url, "--direct-url")
        if DESTINATIONS["direct"]["base_url"] == DESTINATIONS["gateway"]["base_url"]:
            sys.exit("--gateway-url and --direct-url are identical")
    else:
        DESTINATIONS.pop("direct", None)
    MODEL = model


def ms(t, t0):
    return None if t is None else round((t - t0) * 1000, 1)


def preflight():
    import openai
    import httpx2
    print(f"python {sys.version.split()[0]}, openai {openai.__version__}, httpx2 {httpx2.__version__}")
    for name, d in DESTINATIONS.items():
        print(f"  {name:9} {d['base_url']}  model={MODEL}")
    print(f"  prompt={PROMPT!r} stream=true max_tokens={MAX_TOKENS} include_usage=true retries=0 redirects=off")
    print(f"  timeouts: {TIMEOUT}, total per request {TOTAL_LIMIT:.0f}s")


def run_one(name, key, prompt=PROMPT, max_tokens=MAX_TOKENS, total_limit=None, long=False, reasoning_effort=None,
            batch_t0=None, model=None, extra_headers=None, expect_text=None):
    import httpx2
    import openai

    dest = DESTINATIONS[name]
    allowed = httpx2.URL(dest["base_url"])
    marks, info = {}, {"redirect_blocked": False, "foreign_host_blocked": False, "sse_done": False, "eof": False}
    total_limit = total_limit or TOTAL_LIMIT

    class DoneWatch(httpx2.SyncByteStream):
        """Passes the body through unchanged; notes a real `data: [DONE]` SSE line and EOF."""
        def __init__(self, inner):
            self.inner, self.tail = inner, b""

        def __iter__(self):
            for part in self.inner:
                lines = (self.tail + part).split(b"\n")
                self.tail = lines.pop()[-64:]
                if any(ln.strip() in (b"data: [DONE]", b"data:[DONE]") for ln in lines):
                    info["sse_done"] = True
                yield part
            if self.tail.strip() in (b"data: [DONE]", b"data:[DONE]"):
                info["sse_done"] = True
            info["eof"] = True

        def close(self):
            self.inner.close()

    def trace(event, _info):
        # Only event names and times are kept; _info is never inspected.
        marks.setdefault(event, time.perf_counter())

    class TracingTransport(httpx2.HTTPTransport):
        def handle_request(self, request):
            if (request.url.scheme, request.url.host, request.url.port) != (allowed.scheme, allowed.host, allowed.port):
                info["foreign_host_blocked"] = True
                raise RuntimeError("blocked")
            request.extensions = {**request.extensions, "trace": trace}
            response = super().handle_request(request)
            response.stream = DoneWatch(response.stream)
            return response

    def on_response(response):
        if 300 <= response.status_code < 400:
            info["redirect_blocked"] = True

    http = httpx2.Client(
        transport=TracingTransport(verify=True, trust_env=False, retries=0),
        trust_env=False, follow_redirects=False, timeout=httpx2.Timeout(**TIMEOUT),
        event_hooks={"response": [on_response]},
    )
    client = openai.OpenAI(api_key=key, base_url=dest["base_url"], organization=None, project=None,
                           max_retries=0, http_client=http, timeout=httpx2.Timeout(**TIMEOUT))
    r = {"destination": name, "base_url": dest["base_url"], "ok": False}
    t = {}
    gaps, last_delta = [], None
    vis = []  # (time, chars) of each non-empty visible content delta
    text, reasoning_chars, chunks = [], 0, 0
    finish, usage = None, None
    t0 = time.perf_counter()
    start_unix = time.time()
    try:
        with client.chat.completions.with_streaming_response.create(
            model=model or MODEL, messages=[{"role": "user", "content": prompt}],
            stream=True, max_tokens=max_tokens, stream_options={"include_usage": True},
            **({"reasoning_effort": reasoning_effort} if reasoning_effort else {}),
            **({"extra_headers": extra_headers} if extra_headers else {}),
        ) as resp:
            t["sdk_headers"] = time.perf_counter()
            r["status"] = resp.status_code
            r["http_version"] = resp.http_response.http_version
            r["content_type"] = resp.headers.get("content-type", "").split(";")[0]
            if batch_t0 is not None:
                # New API's per-request id (not a secret) to match the console usage log.
                r["request_id"] = resp.headers.get("x-oneapi-request-id") or resp.headers.get("x-request-id")
            for chunk in resp.parse():
                now = time.perf_counter()
                chunks += 1
                t.setdefault("first_chunk", now)
                if now - t0 > total_limit:
                    r["error"] = "total_time_limit"
                    break
                if chunk.usage is not None:
                    usage = chunk.usage.model_dump(exclude_none=True)
                for choice in chunk.choices or []:
                    delta = choice.delta
                    extra = delta.model_extra or {}
                    rs = extra.get("reasoning_content") or extra.get("reasoning") or ""
                    content = delta.content or ""
                    if rs:
                        reasoning_chars += len(rs)
                        t.setdefault("first_reason", now)
                    if content:
                        text.append(content)
                        vis.append((now, len(content)))
                        t.setdefault("first_visible", now)
                    if rs or content:
                        t.setdefault("first_delta", now)
                        if last_delta is not None:
                            gaps.append(now - last_delta)
                        last_delta = now
                        t["last_delta"] = now
                    if choice.finish_reason:
                        finish = choice.finish_reason
            t["done"] = time.perf_counter()
        r["ok"] = "error" not in r and finish is not None
    except openai.APIStatusError as e:
        r["http_status"] = e.status_code
        r["error"] = f"{type(e).__name__} http_status={e.status_code}"
    except openai.APITimeoutError:
        r["error"] = "timeout"
    except openai.APIConnectionError:
        r["error"] = "connection_error (DNS, TCP, TLS or network)"
    except Exception as e:  # never print str(e): it may carry a response body
        r["error"] = type(e).__name__
    finally:
        http.close()
    t_end = time.perf_counter()
    if info["redirect_blocked"]:
        r["error"] = (r.get("error", "") + " redirect_not_followed").strip()
        r["fatal"] = True
    if info["foreign_host_blocked"]:
        r["error"] = "request_to_other_host_blocked"
        r["fatal"] = True
    if r.get("ok") and r.get("content_type") != "text/event-stream":
        r["ok"] = False
        r["error"] = "not_an_event_stream"
        r["fatal"] = True
    r["ms"] = {
        "dns_tcp": ms(marks.get("connection.connect_tcp.complete"), t0),
        "tls": ms(marks.get("connection.start_tls.complete"), t0),
        "headers": ms(marks.get("http11.receive_response_headers.complete") or t.get("sdk_headers"), t0),
        "first_chunk": ms(t.get("first_chunk"), t0),
        "first_delta": ms(t.get("first_delta"), t0),
        "first_reason": ms(t.get("first_reason"), t0),
        "first_visible": ms(t.get("first_visible"), t0),
        "done": ms(t.get("done"), t0),
        "max_gap": round(max(gaps) * 1000, 1) if gaps else None,
        "median_gap": round(statistics.median(gaps) * 1000, 1) if gaps else None,
    }
    visible = "".join(text)
    r.update(chunks=chunks, delta_events=len(gaps) + (1 if last_delta else 0), reasoning_chars=reasoning_chars,
             visible_chars=len(visible), visible_preview=visible[:60].encode("unicode_escape").decode(),
             finish_reason=finish, usage=usage)
    if expect_text is not None:
        # Only the comparison result is kept, never the text.
        r["text_intact"] = visible == expect_text
    if long:
        r["sse_done"] = info["sse_done"]
        r["stream_end"] = ("http_error" if r.get("http_status") else "sse_done" if info["sse_done"] else "eof_without_done" if info["eof"]
                           else "client_stopped" if r.get("error") == "total_time_limit" else "aborted")
        r["complete"] = bool(r["ok"] and info["sse_done"])
        ct = (usage or {}).get("completion_tokens")
        r["completion_tokens"] = ct
        r["reasoning_tokens"] = ((usage or {}).get("completion_tokens_details") or {}).get("reasoning_tokens")
        r["reasoning_tokens_status"] = ("not_reported" if not isinstance(r["reasoning_tokens"], (int, float))
                                        else "zero" if r["reasoning_tokens"] == 0 else "positive")
        r["had_reasoning_deltas"] = reasoning_chars > 0
        r["length_class"] = ("no_usage" if ct is None else "short" if ct < LONG_TARGET[0] else "in_target"
                             if ct <= LONG_TARGET[1] else "over_target")
        body = {"visible_deltas": len(vis)}
        if vis:
            vg = [b[0] - a[0] for a, b in zip(vis, vis[1:])]
            dur = vis[-1][0] - vis[0][0]
            body["body_ms"] = round(dur * 1000, 1)
            body["gap_p95_ms"] = round(p95(vg) * 1000, 1) if vg else None
            body["gap_max_ms"] = round(max(vg) * 1000, 1) if vg else None
            body["stalls_gt_2s"] = sum(1 for g in vg if g * 1000 > STALL_MS)
            # Steady streaming puts ~10% of the text in the last 10% of the body time;
            # a buffered-then-flushed stream puts most of it there.
            cut = vis[-1][0] - 0.1 * dur
            body["tail10_char_share"] = round(sum(c for tt, c in vis if tt >= cut) / max(1, sum(c for _, c in vis)), 3) if dur > 0 else None
            body["end_burst"] = bool(body["tail10_char_share"] is not None and body["tail10_char_share"] >= 0.5)
            body["visible_chars_per_s"] = round(len(visible) / dur, 1) if dur > 0 else None
        if ct and t.get("first_delta") and t.get("last_delta") and t["last_delta"] > t["first_delta"]:
            body["tokens_per_s"] = round(ct / (t["last_delta"] - t["first_delta"]), 1)
        r["body"] = body
    if batch_t0 is not None:
        # Times on the batch clock (ms since the batch start barrier) to compute real overlap.
        r["batch_ms"] = {
            "start": round((t0 - batch_t0) * 1000, 1),
            "first_visible": None if t.get("first_visible") is None else round((t["first_visible"] - batch_t0) * 1000, 1),
            "last_delta": None if t.get("last_delta") is None else round((t["last_delta"] - batch_t0) * 1000, 1),
            "end": round((t_end - batch_t0) * 1000, 1),
        }
        r["start_utc"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(start_unix)) + f".{int(start_unix % 1 * 1000):03d}Z"
        end_unix = start_unix + (t_end - t0)
        r["end_utc"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(end_unix)) + f".{int(end_unix % 1 * 1000):03d}Z"
    return r


def p95(values):
    """Nearest-rank 95th percentile: the ceil(0.95 * n)-th smallest value."""
    v = sorted(values)
    return v[math.ceil(0.95 * len(v)) - 1]


def describe(values):
    if not values:
        return {"n": 0}
    return {"n": len(values), "median": round(statistics.median(values), 1), "p95": round(p95(values), 1),
            "min": round(min(values), 1), "max": round(max(values), 1),
            f"ge_{SLOW_MS / 1000:g}s": sum(1 for x in values if x >= SLOW_MS)}


def summarize(requests):
    metrics = ["headers", "first_delta", "first_visible", "done"]
    out = {"definition": "latency stats use successful requests only (finish_reason received, no error); "
                         "first_visible additionally needs visible content. median = statistics.median; "
                         "p95 = nearest rank (ceil(0.95*n)-th smallest). Units: ms.",
           "paths": {}, "paired_difference_gateway_minus_direct": {}}
    for name in DESTINATIONS:
        rs = [r for r in requests if r["destination"] == name]
        ok = [r for r in rs if r["ok"]]
        errors = {}
        for r in rs:
            if not r["ok"]:
                errors[r.get("error", "incomplete (no finish_reason)")] = errors.get(r.get("error", "incomplete (no finish_reason)"), 0) + 1
        usage, cost, with_usage = {}, 0.0, 0
        for r in rs:
            u = r.get("usage") or {}
            if u:
                with_usage += 1
            for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                if isinstance(u.get(k), (int, float)):
                    usage[k] = usage.get(k, 0) + u[k]
            rt = (u.get("completion_tokens_details") or {}).get("reasoning_tokens")
            if isinstance(rt, (int, float)):
                usage["reasoning_tokens"] = usage.get("reasoning_tokens", 0) + rt
            if isinstance(u.get("estimated_cost"), (int, float)):
                cost += u["estimated_cost"]
        out["paths"][name] = {
            "requests": len(rs), "ok": len(ok), "failed": len(rs) - len(ok),
            "ok_without_visible_content": sum(1 for r in ok if not r["visible_chars"]),
            "errors": errors,
            **{m: describe([r["ms"][m] for r in ok if r["ms"][m] is not None]) for m in metrics},
            "usage_sum": usage, "requests_with_usage": with_usage,
            "cost_usd": round(cost, 6) if cost else "not reported by this path",
        }
    pairs = {}
    for r in requests:
        pairs.setdefault(r["pair"], {})[r["destination"]] = r
    for m in metrics:
        diffs, by_first = [], {"gateway": [], "direct": []}
        for p in pairs.values():
            s, d = p.get("gateway"), p.get("direct")
            if s and d and s["ok"] and d["ok"] and s["ms"][m] is not None and d["ms"][m] is not None:
                x = s["ms"][m] - d["ms"][m]
                diffs.append(x)
                by_first[s["pair_order"][0]].append(x)
        out["paired_difference_gateway_minus_direct"][m] = {
            **describe(diffs), "gateway_slower": sum(1 for x in diffs if x > 0),
            "median_when_gateway_first": round(statistics.median(by_first["gateway"]), 1) if by_first["gateway"] else None,
            "median_when_direct_first": round(statistics.median(by_first["direct"]), 1) if by_first["direct"] else None,
        }
    out["slow_requests"] = [{"pair": r["pair"], "destination": r["destination"], "metric": m, "ms": r["ms"][m]}
                            for r in requests for m in ("first_delta", "first_visible", "done")
                            if r["ms"][m] is not None and r["ms"][m] >= SLOW_MS]
    return out


def stop_reason(r, streak):
    if r.get("fatal"):
        return f"{r['destination']}: {r['error']}"
    st = r.get("http_status")
    if st is not None and 300 <= st < 500:
        kind = {401: "authentication", 403: "permission", 402: "quota/balance", 429: "rate limit or quota",
                404: "wrong path or model", 400: "bad request/config", 422: "bad request/config"}.get(st, "client error")
        return f"{r['destination']}: HTTP {st} ({kind})"
    if streak[r["destination"]] >= CONSECUTIVE_FAIL_STOP:
        return f"{r['destination']}: {CONSECUTIVE_FAIL_STOP} failures in a row (last: {r.get('error', 'incomplete')})"
    return None


def new_result_path(prefix):
    os.makedirs(RESULTS_DIR, mode=0o700, exist_ok=True)
    stem = os.path.join(RESULTS_DIR, time.strftime(prefix + "-%Y%m%d-%H%M%S"))
    return next(p for p in (stem + (f"-{n}" if n else "") + ".json" for n in range(100)) if not os.path.exists(p))


def obviously_invalid(r):
    ct = r.get("completion_tokens")
    return not r["ok"] or not r["visible_chars"] or (ct is not None and ct < LONG_INVALID_TOKENS)


def reasoning_seen(r):
    return r["had_reasoning_deltas"] or r["reasoning_tokens_status"] == "positive"


def run_long(keys, first_order, reasoning_effort=None):
    n = LONG_PAIRS
    path = new_result_path("long-reasoning-none" if reasoning_effort == "none" else "long")
    settings = {"stream": True, "max_tokens": LONG_MAX_TOKENS, "stream_options": {"include_usage": True}}
    if reasoning_effort:
        settings["reasoning_effort"] = reasoning_effort
    doc = {"mode": "long", "request_settings": settings,
           "pairs_planned": n, "model": MODEL, "prompt": LONG_PROMPT, "max_tokens": LONG_MAX_TOKENS,
           "target_completion_tokens": LONG_TARGET, "test_mode": TEST, "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "completed": False, "stopped_early": None, "requests": [], "summary": None}
    requests, streak = doc["requests"], {k: 0 for k in DESTINATIONS}
    stop = None
    try:
        for i in range(n):
            order = first_order if i % 2 == 0 else first_order[::-1]
            tag = "AB" if order == first_order else "BA"
            parts = []
            for name in order:
                r = run_one(name, keys[name], LONG_PROMPT, LONG_MAX_TOKENS, LONG_TOTAL_LIMIT, long=True,
                            reasoning_effort=reasoning_effort)
                r.update(pair=i + 1, pair_order=order, position=order.index(name) + 1)
                r.pop("visible_preview", None)
                requests.append(r)
                streak[name] = 0 if r["ok"] else streak[name] + 1
                write_private_json(path, doc)
                b, m = r["body"], r["ms"]
                f = lambda v: "-" if v is None else f"{v:.0f}"
                parts.append(f"{name} ttft={f(m['first_delta'])} vis={f(m['first_visible'])} done={f(m['done'])} "
                             f"tok={r['completion_tokens'] if r['completion_tokens'] is not None else '-'} "
                             f"{r['finish_reason'] or '-'} {r['stream_end']} stalls={b.get('stalls_gt_2s', '-')}"
                             + (f" reasoning_deltas={'yes' if r['had_reasoning_deltas'] else 'no'}"
                                f" reasoning_tokens={r['reasoning_tokens_status']}" if reasoning_effort else "")
                             + ("" if r["ok"] else f" FAIL {r.get('error', 'incomplete')}"))
                stop = stop_reason(r, streak)
                if stop:
                    break
            print(f"long {i + 1:2}/{n} {tag}  " + " | ".join(parts), flush=True)
            if not stop and i == 0 and reasoning_effort == "none":
                still = [r["destination"] for r in requests if reasoning_seen(r)]
                if still:
                    stop = ("reasoning_effort=none did NOT disable reasoning on: " + ", ".join(still)
                            + " (reasoning deltas or positive reasoning tokens in the first pair)")
                    print("\n!! " + stop)
            if not stop and i == 0 and all(obviously_invalid(r) for r in requests):
                stop = "first pair obviously invalid on both paths (failed, no text, or far below the target length)"
            if stop:
                break
    except KeyboardInterrupt:
        stop = "interrupted by the user"
    doc["completed"] = stop is None
    doc["stopped_early"] = stop
    doc["summary"] = summarize_long(requests)
    for name, p in doc["summary"]["paths"].items():
        rs = [r for r in requests if r["destination"] == name]
        p["requests_with_reasoning_deltas"] = sum(1 for r in rs if r["had_reasoning_deltas"])
        p["reasoning_tokens_status"] = {k: sum(1 for r in rs if r["reasoning_tokens_status"] == k)
                                        for k in {r["reasoning_tokens_status"] for r in rs}}
    doc["summary"]["request_settings"] = settings
    write_private_json(path, doc)
    if stop:
        print(f"\nSTOPPED EARLY: {stop}. Partial data kept.")
    print_long_summary(doc["summary"])
    print(f"\nsaved (no secrets): {path}")
    return 0 if doc["completed"] and all(r["complete"] for r in requests) else 1


def summarize_long(requests):
    base = summarize(requests)
    out = {"definition": base["definition"] + " Long mode: complete = finish_reason received AND a real SSE "
           "`data: [DONE]` line seen; tokens_per_s = usage.completion_tokens (includes reasoning tokens) / "
           "(last non-empty delta - first non-empty delta); body = first to last visible content delta; "
           f"gaps are between consecutive visible deltas; stall = gap > {STALL_MS / 1000:g}s; "
           "tail10_char_share = share of visible characters received in the last 10% of the body time "
           "(~0.1 when steady; end_burst when >= 0.5). Chunks are SSE events, not tokens.",
           "paths": {}, "paired_difference_gateway_minus_direct": base["paired_difference_gateway_minus_direct"],
           "slow_requests": base["slow_requests"]}
    for name in DESTINATIONS:
        rs = [r for r in requests if r["destination"] == name]
        ok = [r for r in rs if r["ok"]]
        bodies = [r["body"] for r in ok]
        p = dict(base["paths"][name])
        p.update({
            "complete_with_done": sum(1 for r in rs if r["complete"]),
            "finish_reason": {k: sum(1 for r in rs if r["finish_reason"] == k) for k in {r["finish_reason"] for r in rs}},
            "stream_end": {k: sum(1 for r in rs if r["stream_end"] == k) for k in {r["stream_end"] for r in rs}},
            "length_class": {k: sum(1 for r in rs if r["length_class"] == k) for k in {r["length_class"] for r in rs}},
            "completion_tokens": describe([r["completion_tokens"] for r in ok if r["completion_tokens"] is not None]),
            "body_ms": describe([b["body_ms"] for b in bodies if b.get("body_ms") is not None]),
            "gap_p95_ms": describe([b["gap_p95_ms"] for b in bodies if b.get("gap_p95_ms") is not None]),
            "gap_max_ms": describe([b["gap_max_ms"] for b in bodies if b.get("gap_max_ms") is not None]),
            "stalls_gt_2s_total": sum(b.get("stalls_gt_2s", 0) for b in bodies),
            "requests_with_stall": sum(1 for b in bodies if b.get("stalls_gt_2s")),
            "end_burst_requests": sum(1 for b in bodies if b.get("end_burst")),
            "tail10_char_share": describe([b["tail10_char_share"] for b in bodies if b.get("tail10_char_share") is not None]),
            "tokens_per_s": describe([b["tokens_per_s"] for b in bodies if b.get("tokens_per_s") is not None]),
            "first_delta_p95_under_2s": (p["first_delta"].get("p95") < 2000) if p["first_delta"].get("n") else None,
        })
        out["paths"][name] = p
    pairs = {}
    for r in requests:
        pairs.setdefault(r["pair"], {})[r["destination"]] = r
    d = [p["gateway"]["body"]["tokens_per_s"] - p["direct"]["body"]["tokens_per_s"] for p in pairs.values()
         if all(k in p and p[k]["ok"] and p[k]["body"].get("tokens_per_s") is not None for k in ("gateway", "direct"))]
    out["paired_difference_gateway_minus_direct"]["tokens_per_s"] = describe(d)
    return out


def print_long_summary(sm):
    print(f"\nRequest settings: {json.dumps(sm.get('request_settings', {}))}")
    print("Per path, long mode (successful requests only; ms unless noted; p95 = nearest rank):")
    print(f"{'path':10} {'metric':18} {'n':>3} {'median':>9} {'p95':>9} {'min':>9} {'max':>9}")
    for name, p in sm["paths"].items():
        for m in ("first_delta", "first_visible", "done", "body_ms", "gap_p95_ms", "gap_max_ms", "completion_tokens", "tokens_per_s", "tail10_char_share"):
            d = p[m]
            print(f"{name:10} {m:18} {d['n']:>3} {d.get('median', '-'):>9} {d.get('p95', '-'):>9} {d.get('min', '-'):>9} {d.get('max', '-'):>9}")
        print(f"{'':10} requests={p['requests']} ok={p['ok']} complete_with_[DONE]={p['complete_with_done']} failed={p['failed']} "
              f"ok_without_visible={p['ok_without_visible_content']}")
        print(f"{'':10} finish_reason={p['finish_reason']} stream_end={p['stream_end']} length={p['length_class']}")
        print(f"{'':10} stalls>2s={p['stalls_gt_2s_total']} in {p['requests_with_stall']} requests, end_burst={p['end_burst_requests']}, "
              f"first_delta p95<2s: {p['first_delta_p95_under_2s']}")
        print(f"{'':10} reasoning: deltas in {p.get('requests_with_reasoning_deltas', '-')} requests,"
              f" reasoning_tokens={p.get('reasoning_tokens_status', '-')}")
        print(f"{'':10} usage={json.dumps(p['usage_sum'])} cost={p['cost_usd']}")
        for e, c in p["errors"].items():
            print(f"{'':10} error x{c}: {e}")
    print("\nPaired difference, gateway minus direct (same pair, both ok):")
    for m in ("first_delta", "first_visible", "done", "tokens_per_s"):
        d = sm["paired_difference_gateway_minus_direct"][m]
        print(f"  {m:14} n={d['n']} median={d.get('median', '-')} p95={d.get('p95', '-')} min={d.get('min', '-')} max={d.get('max', '-')}")
    print("\nThe difference between paths includes different network routes; it is NOT the gateway's own overhead."
          " Chunks are not tokens; token counts come only from usage (completion_tokens includes reasoning).")


CONCURRENT_N = 5
BATCHES = 10
BATCH_FAIL_STOP = 3   # a batch with at least this many failed requests counts as "bad"; 2 bad batches in a row stop


def overlap(intervals):
    """intervals: (start, end) in ms. Returns peak concurrency, time at each level and mean concurrency."""
    ev = sorted([(a, 1) for a, b in intervals] + [(b, -1) for a, b in intervals], key=lambda e: (e[0], e[1]))
    level, last, at = 0, None, {}
    peak = 0
    for x, d in ev:
        if last is not None and x > last and level:
            at[level] = at.get(level, 0) + (x - last)
        level += d
        peak = max(peak, level)
        last = x
    union = sum(at.values())
    busy = sum(b - a for a, b in intervals)
    return {"peak": peak, "ms_at_level": {str(k): round(v, 1) for k, v in sorted(at.items())},
            "union_ms": round(union, 1), "mean_concurrency": round(busy / union, 2) if union else None}


def run_concurrent_batch(key, n=CONCURRENT_N):
    """Release n gateway long-text requests together and wait for all of them.
    Returns (results, started_utc, interrupted)."""
    import threading
    doc = {}
    results = [None] * n
    barrier = threading.Barrier(n + 1)
    batch = {}

    def worker(i):
        barrier.wait()
        try:
            results[i] = run_one("gateway", key, LONG_PROMPT, LONG_MAX_TOKENS, LONG_TOTAL_LIMIT, long=True,
                                 reasoning_effort="none", batch_t0=batch["t0"])
        except Exception as e:  # never str(e)
            results[i] = {"destination": "gateway", "ok": False, "complete": False, "error": "worker " + type(e).__name__}

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(n)]
    for th in threads:
        th.start()
    batch["t0"] = time.perf_counter()
    doc["started_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"-> {n} concurrent requests to {DESTINATIONS['gateway']['label']} started", flush=True)
    barrier.wait()
    interrupted = False
    try:
        for th in threads:
            while th.is_alive():
                th.join(0.5)
    except KeyboardInterrupt:
        interrupted = True
    for i, r in enumerate(results):
        if r is None:
            r = results[i] = {"destination": "gateway", "ok": False, "complete": False, "error": "unfinished (interrupted)"}
        r["slot"] = i + 1
        r.pop("visible_preview", None)
        # Per-request cost: only a number the response itself reported; otherwise explicitly null,
        # to be reconciled with the gateway usage log via billing_reconcile.
        u = r.get("usage") or {}
        reported = next(((k, u[k]) for k in ("estimated_cost", "cost") if isinstance(u.get(k), (int, float))), None)
        r["cost_usd"] = round(reported[1], 8) if reported else None
        r["cost_source"] = f"response usage.{reported[0]}" if reported else "not reported in the response; reconcile with the gateway usage log"
        r["billing_reconcile"] = {"request_id": r.get("request_id"), "start_utc": r.get("start_utc"), "end_utc": r.get("end_utc"),
                                  "prompt_tokens": u.get("prompt_tokens"), "completion_tokens": u.get("completion_tokens"),
                                  "console_charge": None}
    return results, doc["started_utc"], interrupted


def run_concurrent(key, n=CONCURRENT_N):
    import threading
    path = new_result_path("concurrent5")
    settings = {"stream": True, "max_tokens": LONG_MAX_TOKENS, "stream_options": {"include_usage": True},
                "reasoning_effort": "none"}
    doc = {"mode": "concurrent", "destination": "gateway", "base_url": DESTINATIONS["gateway"]["base_url"],
           "concurrency": n, "request_settings": settings, "model": MODEL, "prompt": LONG_PROMPT,
           "test_mode": TEST, "started_utc": None, "requests": [], "summary": None}
    results, doc["started_utc"], interrupted = run_concurrent_batch(key, n)
    doc["requests"] = results
    doc["interrupted"] = interrupted
    doc["summary"] = summarize_concurrent(results)
    write_private_json(path, doc)
    print_concurrent(doc)
    print(f"\nsaved (no secrets): {path}  (no response text stored)")
    return 0 if not interrupted and all(r.get("complete") for r in results) else 1


def batch_stop_reason(results, prev_bad):
    """Reason to skip the remaining batches, or None. Returns (reason, this_batch_bad)."""
    for r in results:
        if r.get("fatal"):
            return f"slot {r.get('slot')}: {r.get('error')}", True
        st = r.get("http_status")
        if st is not None and 300 <= st < 500:
            kind = {401: "authentication", 403: "permission", 402: "quota/balance", 429: "rate limit or quota",
                    404: "wrong path or model", 400: "bad request/config", 422: "bad request/config"}.get(st, "client error")
            return f"slot {r.get('slot')}: HTTP {st} ({kind})", True
    failed = sum(1 for r in results if not r.get("ok"))
    bad = failed >= BATCH_FAIL_STOP
    if failed == len(results):
        return f"all {failed} requests of the batch failed", True
    if bad and prev_bad:
        return f"{BATCH_FAIL_STOP}+ failed requests in two batches in a row", True
    return None, bad


def batch_row(b, sm):
    g = lambda k, f: sm[k].get(f)
    return {"batch": b["batch"], "started_utc": b["started_utc"], "ended_utc": b["ended_utc"],
            "wall_ms": b["wall_ms"], "gap_before_ms": b["gap_before_ms"],
            "requests": sm["requests"], "complete": sm["complete_with_done"], "failed": sm["requests"] - sm["ok"],
            "ok_without_visible": sm["ok_without_visible_content"], "start_spread_ms": sm["start_spread_ms"],
            "overlap_active_peak": sm["overlap_active"].get("peak"), "overlap_active_mean": sm["overlap_active"].get("mean_concurrency"),
            "overlap_streaming_peak": sm["overlap_streaming"].get("peak"),
            "overlap_streaming_mean": sm["overlap_streaming"].get("mean_concurrency"),
            "first_delta_median": g("first_delta", "median"), "first_visible_median": g("first_visible", "median"),
            "first_visible_max": g("first_visible", "max"), "done_median": g("done", "median"), "done_max": g("done", "max"),
            "gap_max_ms_max": g("gap_max_ms", "max"), "stalls_gt_2s": sm["stalls_gt_2s_total"],
            "end_burst_requests": sm["end_burst_requests"], "tokens_per_s_median": g("tokens_per_s", "median"),
            "completion_tokens_sum": sm["usage_sum"].get("completion_tokens"),
            "cost_reported_requests": sm["cost_reported_requests"], "cost_usd_reported_sum": sm["cost_usd_reported_sum"]}


def run_batches(key, n=CONCURRENT_N, batches=BATCHES):
    path = new_result_path(f"concurrent{n}x{batches}")
    settings = {"stream": True, "max_tokens": LONG_MAX_TOKENS, "stream_options": {"include_usage": True},
                "reasoning_effort": "none"}
    doc = {"mode": "concurrent_batches", "destination": "gateway", "base_url": DESTINATIONS["gateway"]["base_url"],
           "concurrency": n, "batches_planned": batches, "max_requests": n * batches, "request_settings": settings,
           "model": MODEL, "prompt": LONG_PROMPT, "test_mode": TEST, "completed": False, "stopped_early": None,
           "stop_rules": f"stop the remaining batches on any 3xx/4xx, a non-SSE reply, a batch where all requests "
                         f"failed, or {BATCH_FAIL_STOP}+ failed requests in two batches in a row; Ctrl-C stops after "
                         "recording the current batch. No retries, no replacement requests.",
           "batches": [], "summary": None}
    stop, prev_bad, prev_end = None, False, None
    for b in range(1, batches + 1):
        print(f"\n== batch {b}/{batches}", flush=True)
        t_start = time.perf_counter()
        results, started_utc, interrupted = run_concurrent_batch(key, n)
        t_end = time.perf_counter()
        for r in results:
            r["batch"] = b
        entry = {"batch": b, "started_utc": started_utc, "ended_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 "wall_ms": round((t_end - t_start) * 1000, 1),
                 "gap_before_ms": round((t_start - prev_end) * 1000, 1) if prev_end else None,
                 "interrupted": interrupted, "requests": results, "summary": summarize_concurrent(results)}
        prev_end = t_end
        doc["batches"].append(entry)
        reason, prev_bad = batch_stop_reason(results, prev_bad)
        if interrupted:
            reason = "interrupted by the user"
        stop = reason
        doc["stopped_early"] = stop
        doc["summary"] = summarize_batches(doc)
        write_private_json(path, doc)   # saved after every batch
        row = batch_row(entry, entry["summary"])
        f = lambda v: "-" if v is None else f"{v:.0f}"
        print(f"batch {b:2}/{batches}: complete={row['complete']}/{row['requests']} failed={row['failed']} "
              f"first_visible median={f(row['first_visible_median'])} max={f(row['first_visible_max'])} "
              f"done median={f(row['done_median'])} gap_max={f(row['gap_max_ms_max'])} stalls>2s={row['stalls_gt_2s']} "
              f"overlap peak={row['overlap_active_peak']} mean={row['overlap_active_mean']}", flush=True)
        if stop:
            break
    doc["completed"] = stop is None and len(doc["batches"]) == batches
    doc["summary"] = summarize_batches(doc)
    write_private_json(path, doc)
    if stop:
        print(f"\nSTOPPED EARLY after batch {len(doc['batches'])}: {stop}. Remaining batches not sent; data kept.")
    print_batches(doc)
    print(f"\nsaved (no secrets): {path}  (no response text stored)")
    allr = [r for e in doc["batches"] for r in e["requests"]]
    return 0 if doc["completed"] and all(r.get("complete") for r in allr) else 1


def summarize_batches(doc):
    allr = [r for e in doc["batches"] for r in e["requests"]]
    overall = summarize_concurrent(allr)
    for k in ("overlap_active", "overlap_streaming", "start_spread_ms"):
        overall.pop(k, None)  # batch clocks differ; overlap is per batch (see trend)
    overall["definition"] += (" Overall stats pool every request of every batch; overlap and start spread are only "
                              "meaningful per batch (see trend). cost_usd_total stays null unless every request "
                              "reported a cost.")
    trend = [batch_row(e, e["summary"]) for e in doc["batches"]]
    half = len(trend) // 2

    def med(rows, k):
        v = [x[k] for x in rows if x[k] is not None]
        return round(statistics.median(v), 1) if v else None
    halves = None
    if half:
        halves = {k: {"first_half": med(trend[:half], k), "second_half": med(trend[half:], k)}
                  for k in ("first_visible_median", "done_median", "gap_max_ms_max", "tokens_per_s_median")}
    return {"batches_run": len(doc["batches"]), "requests_sent": len(allr), "overall": overall, "trend": trend,
            "trend_halves_median_of_batch_values": halves}


def print_batches(doc):
    sm = doc["summary"]
    print(f"\nBatches run: {sm['batches_run']}/{doc['batches_planned']}  requests sent: {sm['requests_sent']} (max {doc['max_requests']})")
    hdr = f"{'b':>2} {'ok':>4} {'fail':>4} {'1st_vis_med':>11} {'1st_vis_max':>11} {'done_med':>9} {'gapmax':>7} {'stall':>5} {'burst':>5} {'peak':>4} {'mean':>5} {'tok/s':>6} {'gap_before':>10}"
    print(hdr)
    f = lambda v: "-" if v is None else f"{v:.0f}"
    for t in sm["trend"]:
        print(f"{t['batch']:>2} {t['complete']:>4} {t['failed']:>4} {f(t['first_visible_median']):>11} {f(t['first_visible_max']):>11} "
              f"{f(t['done_median']):>9} {f(t['gap_max_ms_max']):>7} {t['stalls_gt_2s']:>5} {t['end_burst_requests']:>5} "
              f"{t['overlap_active_peak'] or '-':>4} {t['overlap_active_mean'] or '-':>5} {f(t['tokens_per_s_median']):>6} {f(t['gap_before_ms']):>10}")
    if sm["trend_halves_median_of_batch_values"]:
        print("first half vs second half (median of per-batch values): " + json.dumps(sm["trend_halves_median_of_batch_values"]))
    o = sm["overall"]
    print(f"\nAll requests: ok={o['ok']} complete_with_[DONE]={o['complete_with_done']} ok_without_visible={o['ok_without_visible_content']} "
          f"errors={o['errors']}")
    print(f"finish_reason={o['finish_reason']} stream_end={o['stream_end']} length={o['length_class']} "
          f"reasoning_deltas_in={o['requests_with_reasoning_deltas']} reasoning_tokens={o['reasoning_tokens_status']}")
    for k in ("first_delta", "first_visible", "done", "gap_p95_ms", "gap_max_ms", "tokens_per_s", "completion_tokens"):
        d = o[k]
        print(f"  {k:18} n={d['n']} median={d.get('median', '-')} p95={d.get('p95', '-')} min={d.get('min', '-')} max={d.get('max', '-')}")
    print(f"stalls>2s={o['stalls_gt_2s_total']} end_burst={o['end_burst_requests']} usage={json.dumps(o['usage_sum'])}")
    print(f"cost: total={o['cost_usd_total']} ({o['cost_status']})")
    print("Per-request start/end UTC, request_id and token counts are in billing_reconcile for matching the gateway usage log.")


def summarize_concurrent(rs):
    timed = [r for r in rs if "batch_ms" in r]
    starts = [r["batch_ms"]["start"] for r in timed]
    whole = overlap([(r["batch_ms"]["start"], r["batch_ms"]["end"]) for r in timed])
    streaming = overlap([(r["batch_ms"]["first_visible"], r["batch_ms"]["last_delta"]) for r in timed
                         if r["batch_ms"]["first_visible"] is not None and r["batch_ms"]["last_delta"] is not None])
    ok = [r for r in rs if r.get("ok")]
    bodies = [r["body"] for r in ok]
    usage = {}
    for r in rs:
        u = r.get("usage") or {}
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if isinstance(u.get(k), (int, float)):
                usage[k] = usage.get(k, 0) + u[k]
    costs = [r.get("cost_usd") for r in rs]
    known = [c for c in costs if c is not None]
    count = lambda key: {k: sum(1 for r in rs if r.get(key) == k) for k in {r.get(key) for r in rs}}
    return {
        "definition": "batch_ms = ms since all 5 threads were released together; a request is active from its SDK "
                      "call to the end of its stream (or error); streaming = first visible text to last non-empty "
                      "delta. peak = max simultaneously active requests; mean_concurrency = sum of active time / time "
                      "with at least one active. p95 = nearest rank. tokens_per_s = completion_tokens (incl. "
                      "reasoning) / (last - first non-empty delta). Chunks are not tokens.",
        "requests": len(rs), "ok": len(ok), "complete_with_done": sum(1 for r in rs if r.get("complete")),
        "ok_without_visible_content": sum(1 for r in ok if not r.get("visible_chars")),
        "errors": {e: sum(1 for r in rs if r.get("error") == e) for e in {r.get("error") for r in rs if r.get("error")}},
        "finish_reason": count("finish_reason"), "stream_end": count("stream_end"), "length_class": count("length_class"),
        "reasoning_tokens_status": count("reasoning_tokens_status"),
        "requests_with_reasoning_deltas": sum(1 for r in rs if r.get("had_reasoning_deltas")),
        "start_spread_ms": round(max(starts) - min(starts), 1) if starts else None,
        "overlap_active": whole, "overlap_streaming": streaming,
        "first_delta": describe([r["ms"]["first_delta"] for r in ok if r["ms"]["first_delta"] is not None]),
        "first_visible": describe([r["ms"]["first_visible"] for r in ok if r["ms"]["first_visible"] is not None]),
        "done": describe([r["ms"]["done"] for r in ok if r["ms"]["done"] is not None]),
        "gap_p95_ms": describe([b["gap_p95_ms"] for b in bodies if b.get("gap_p95_ms") is not None]),
        "gap_max_ms": describe([b["gap_max_ms"] for b in bodies if b.get("gap_max_ms") is not None]),
        "stalls_gt_2s_total": sum(b.get("stalls_gt_2s", 0) for b in bodies),
        "end_burst_requests": sum(1 for b in bodies if b.get("end_burst")),
        "tokens_per_s": describe([b["tokens_per_s"] for b in bodies if b.get("tokens_per_s") is not None]),
        "completion_tokens": describe([r["completion_tokens"] for r in ok if r.get("completion_tokens") is not None]),
        "usage_sum": usage,
        "cost_reported_requests": len(known),
        "cost_usd_reported_sum": round(sum(known), 8) if known else None,
        "cost_usd_total": round(sum(known), 8) if known and len(known) == len(rs) else None,
        "cost_status": ("all reported in the responses" if known and len(known) == len(rs) else
                        f"{len(known)} of {len(rs)} reported in the responses; the total stays null until the rest are "
                        "reconciled with the gateway usage log (billing_reconcile per request)"),
        "request_ids": [r.get("request_id") for r in rs],
    }


def print_concurrent(doc):
    f = lambda v: "-" if v is None else f"{v:.0f}"
    print(f"\n{'slot':>4} {'start':>6} {'1st_vis':>8} {'end':>7} {'done':>7} {'tok':>5} {'finish':>7} {'stream_end':>17} {'gapmax':>7} {'stalls':>6}  status / request_id")
    for r in doc["requests"]:
        b, m, bm = r.get("body", {}), r.get("ms", {}), r.get("batch_ms", {})
        print(f"{r['slot']:>4} {f(bm.get('start')):>6} {f(bm.get('first_visible')):>8} {f(bm.get('end')):>7} {f(m.get('done')):>7} "
              f"{r.get('completion_tokens') if r.get('completion_tokens') is not None else '-':>5} {r.get('finish_reason') or '-':>7} "
              f"{r.get('stream_end', '-'):>17} {f(b.get('gap_max_ms')):>7} {b.get('stalls_gt_2s', '-'):>6}  "
              f"{'complete' if r.get('complete') else 'ok' if r.get('ok') else 'FAIL ' + r.get('error', 'incomplete')} / {r.get('request_id') or '-'}")
    sm = doc["summary"]
    print(f"\nrequests={sm['requests']} ok={sm['ok']} complete_with_[DONE]={sm['complete_with_done']} "
          f"ok_without_visible={sm['ok_without_visible_content']} errors={sm['errors']}")
    print(f"finish_reason={sm['finish_reason']} stream_end={sm['stream_end']} length={sm['length_class']} "
          f"reasoning_deltas_in={sm['requests_with_reasoning_deltas']} reasoning_tokens={sm['reasoning_tokens_status']}")
    print(f"start spread={sm['start_spread_ms']} ms; active overlap: peak={sm['overlap_active'].get('peak')} "
          f"mean={sm['overlap_active'].get('mean_concurrency')} ms_at_level={sm['overlap_active'].get('ms_at_level')}")
    print(f"streaming overlap: peak={sm['overlap_streaming'].get('peak')} mean={sm['overlap_streaming'].get('mean_concurrency')} "
          f"ms_at_level={sm['overlap_streaming'].get('ms_at_level')}")
    for k in ("first_delta", "first_visible", "done", "gap_p95_ms", "gap_max_ms", "tokens_per_s", "completion_tokens"):
        d = sm[k]
        print(f"  {k:18} n={d['n']} median={d.get('median', '-')} p95={d.get('p95', '-')} min={d.get('min', '-')} max={d.get('max', '-')}")
    print(f"stalls>2s={sm['stalls_gt_2s_total']} end_burst={sm['end_burst_requests']} usage={json.dumps(sm['usage_sum'])}")
    print(f"cost: per request {[r.get('cost_usd') for r in doc['requests']]}; total={sm['cost_usd_total']} ({sm['cost_status']})")
    print("Times: 'start'/'1st_vis'/'end' are ms on the shared batch clock; 'done' is ms from that request's own start."
          " Compare with the serial long runs and the gateway usage log (match by request_id / UTC time).")


def write_private_json(path, doc):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f, indent=2)
    os.replace(tmp, path)


def run_pairs(keys, n, first_order):
    os.makedirs(RESULTS_DIR, mode=0o700, exist_ok=True)
    stem = os.path.join(RESULTS_DIR, time.strftime("pairs-%Y%m%d-%H%M%S"))
    path = next(p for p in (stem + (f"-{n}" if n else "") + ".json" for n in range(100)) if not os.path.exists(p))
    doc = {"mode": "pairs", "pairs_planned": n, "model": MODEL, "prompt": PROMPT, "max_tokens": MAX_TOKENS,
           "test_mode": TEST, "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "completed": False,
           "stopped_early": None, "requests": [], "summary": None}
    requests, streak = doc["requests"], {k: 0 for k in DESTINATIONS}
    stop = None
    try:
        for i in range(n):
            order = first_order if i % 2 == 0 else first_order[::-1]
            tag = "AB" if order == first_order else "BA"
            parts = []
            for name in order:
                r = run_one(name, keys[name])
                r.update(pair=i + 1, pair_order=order, position=order.index(name) + 1)
                requests.append(r)
                streak[name] = 0 if r["ok"] else streak[name] + 1
                write_private_json(path, doc)
                fv, dn = r["ms"]["first_visible"], r["ms"]["done"]
                parts.append(f"{name} first_visible={'-' if fv is None else f'{fv:.0f}'} done={'-' if dn is None else f'{dn:.0f}'} "
                             + ("ok" if r["ok"] else f"FAIL {r.get('error', 'incomplete')}"))
                stop = stop_reason(r, streak)
                if stop:
                    break
            print(f"pair {i + 1:2}/{n} {tag}  " + " | ".join(parts), flush=True)
            if stop:
                break
    except KeyboardInterrupt:
        stop = "interrupted by the user"
    doc["completed"] = stop is None
    doc["stopped_early"] = stop
    doc["summary"] = summarize(requests)
    write_private_json(path, doc)
    if stop:
        print(f"\nSTOPPED EARLY: {stop}. Partial data kept.")
    print_summary(doc["summary"])
    print(f"\nsaved (no secrets): {path}")
    return 0 if doc["completed"] and all(r["ok"] for r in requests) else 1


def print_summary(sm):
    slow = f"ge_{SLOW_MS / 1000:g}s"
    print("\nPer path (successful requests only; ms; p95 = nearest rank):")
    print(f"{'path':10} {'metric':14} {'n':>3} {'median':>9} {'p95':>9} {'max':>9} {'>=' + slow[3:]:>6}")
    for name, p in sm["paths"].items():
        for m in ("first_delta", "first_visible", "done"):
            d = p[m]
            print(f"{name:10} {m:14} {d['n']:>3} {d.get('median', '-'):>9} {d.get('p95', '-'):>9} {d.get('max', '-'):>9} {d.get(slow, '-'):>6}")
        print(f"{'':10} requests={p['requests']} ok={p['ok']} failed={p['failed']} "
              f"ok_without_visible={p['ok_without_visible_content']} usage={json.dumps(p['usage_sum'])} cost={p['cost_usd']}")
        for e, c in p["errors"].items():
            print(f"{'':10} error x{c}: {e}")
    print("\nPaired difference, gateway minus direct (same pair, both ok; ms):")
    for m in ("first_delta", "first_visible", "done"):
        d = sm["paired_difference_gateway_minus_direct"][m]
        print(f"  {m:14} n={d['n']} median={d.get('median', '-')} p95={d.get('p95', '-')} min={d.get('min', '-')} "
              f"max={d.get('max', '-')} gateway_slower={d['gateway_slower']}/{d['n']} "
              f"(median gateway-first={d['median_when_gateway_first']}, direct-first={d['median_when_direct_first']})")
    print(f"\nRequests >= {SLOW_MS / 1000:g}s: " + (", ".join(f"pair {s['pair']} {s['destination']} {s['metric']}={s['ms']:.0f}"
                                                           for s in sm["slow_requests"]) or "none"))
    print("\nThe difference between paths includes different network routes (client->gateway->upstream vs"
          " client->upstream); it is NOT the gateway's own overhead. Chunks are not tokens.")


def print_table(results):
    keys = ["dns_tcp", "tls", "headers", "first_chunk", "first_delta", "first_reason", "first_visible", "done", "max_gap", "median_gap"]
    names = [r["destination"] for r in results]
    print(f"\n{'ms':14}" + "".join(f"{n:>14}" for n in names))
    for k in keys:
        print(f"{k:14}" + "".join(f"{'-' if r['ms'][k] is None else r['ms'][k]:>14}" for r in results))
    for k in ["status", "http_version", "content_type", "chunks", "delta_events", "reasoning_chars", "visible_chars", "finish_reason"]:
        print(f"{k:14}" + "".join(f"{str(r.get(k, '-')):>14}" for r in results))
    for r in results:
        print(f"\n[{r['destination']}] ok={r['ok']}" + (f" error={r['error']}" if r.get("error") else ""))
        print(f"  visible: {r['visible_preview']!r}")
        print(f"  usage:   {json.dumps(r['usage']) if r['usage'] else 'not reported'}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gateway-url", metavar="URL", help="New API gateway base URL, e.g. https://<gateway>/v1 (required)")
    ap.add_argument("--direct-url", metavar="URL",
                    help="direct OpenAI-compatible upstream base URL (required except with --concurrent)")
    ap.add_argument("--model", help="model name sent on both paths (required)")
    ap.add_argument("--check", action="store_true", help="local checks only; no network, no keys")
    ap.add_argument("--order", choices=["gateway-first", "direct-first"], default="gateway-first",
                    help="single run: request order; --pairs: order of the first pair")
    ap.add_argument("--pairs", type=int, metavar="N",
                    help=f"run N strictly serial pairs (max {MAX_PAIRS}), alternating AB / BA order")
    ap.add_argument("--long", action="store_true",
                    help=f"long-text mode: {LONG_PAIRS} serial pairs (5 AB + 5 BA), max_tokens={LONG_MAX_TOKENS}")
    ap.add_argument("--reasoning-effort", choices=["none"],
                    help='with --long only: send top-level reasoning_effort="none" on both paths')
    ap.add_argument("--concurrent", type=int, choices=[CONCURRENT_N],
                    help="gateway only: one batch of exactly 5 concurrent long-text requests (reasoning_effort=none)")
    ap.add_argument("--batches", type=int, choices=[BATCHES],
                    help=f"with --concurrent 5 only: run {BATCHES} batches in a row (max {CONCURRENT_N * BATCHES} requests)")
    args = ap.parse_args()
    if args.batches and not args.concurrent:
        ap.error("--batches is only available together with --concurrent 5")
    if args.concurrent and (args.long or args.pairs is not None or args.reasoning_effort):
        ap.error("--concurrent cannot be combined with --long, --pairs or --reasoning-effort (its settings are fixed)")
    if args.long and args.pairs is not None:
        ap.error("--long and --pairs cannot be combined")
    if args.reasoning_effort and not args.long:
        ap.error("--reasoning-effort is only available together with --long")
    if args.pairs is not None and not 1 <= args.pairs <= MAX_PAIRS:
        ap.error(f"--pairs must be between 1 and {MAX_PAIRS}")
    configure(args.gateway_url, args.direct_url, args.model, need_direct=not args.concurrent)
    for var in [v for v in os.environ if v.startswith("OPENAI_")]:
        del os.environ[var]  # this process only; never read stored keys or org/project ids
    preflight()
    if args.check:
        print("local check OK (no request sent)")
        return 0
    if not sys.stdin.isatty() and not TEST:
        sys.exit("run this in an interactive terminal (keys are read without echo)")

    order = ["gateway", "direct"] if args.order == "gateway-first" else ["direct", "gateway"]
    if args.concurrent and args.batches:
        print(f"\nConcurrent batches mode: {args.batches} batches x {CONCURRENT_N} streaming requests to"
              f" {DESTINATIONS['gateway']['base_url']} only (at most {args.batches * CONCURRENT_N} requests).")
        print(f"  Each batch releases its {CONCURRENT_N} requests together and waits until all have finished before the"
              " next batch starts. No direct-path request, no retries, no replacement requests.")
        print(f"  prompt={LONG_PROMPT!r}")
        print(f'  max_tokens={LONG_MAX_TOKENS}, reasoning_effort="none", include_usage, per-request limit {LONG_TOTAL_LIMIT:.0f}s')
        print(f"  Stops the remaining batches on any 3xx/4xx (auth, quota, rate limit, config), a non-SSE reply, a batch where"
              f" all requests failed, or {BATCH_FAIL_STOP}+ failures in two batches in a row. Saved after every batch.")
    elif args.concurrent:
        print(f"\nConcurrent mode: exactly {CONCURRENT_N} streaming requests to {DESTINATIONS['gateway']['base_url']} only,"
              " all released together, in one batch. No direct-path request, no retries, no repeat.")
        print(f"  prompt={LONG_PROMPT!r}")
        print(f'  max_tokens={LONG_MAX_TOKENS}, reasoning_effort="none", include_usage, per-request limit {LONG_TOTAL_LIMIT:.0f}s')
    elif args.long:
        print(f"\nLong-text mode: {LONG_PAIRS} strictly serial pairs = at most {LONG_PAIRS} streaming requests per destination"
              f" ({2 * LONG_PAIRS} total), 5 {order[0]}-first + 5 {order[1]}-first, max_tokens={LONG_MAX_TOKENS},"
              f" per-request limit {LONG_TOTAL_LIMIT:.0f}s.")
        print(f"  prompt={LONG_PROMPT!r}")
        if args.reasoning_effort:
            print(f'  reasoning_effort="{args.reasoning_effort}" (top-level, both paths). Stops after the first pair if'
                  " either path still streams reasoning or reports positive reasoning tokens.")
        print("Stops early on any 3xx/4xx, a non-SSE reply, "
              f"{CONSECUTIVE_FAIL_STOP} failures in a row on one path, or an obviously invalid first pair. No retries;"
              " short answers are not retried.")
    elif args.pairs:
        print(f"\nPairs mode: {args.pairs} strictly serial pairs = at most {args.pairs} streaming requests per destination"
              f" ({2 * args.pairs} total), order alternating {order[0]}-first / {order[1]}-first.")
        print("Stops early on any 3xx/4xx (auth, quota, rate limit, wrong path or model), a non-SSE reply,"
              f" or {CONSECUTIVE_FAIL_STOP} failures in a row on one path. No retries.")
    else:
        print(f"\nThis sends exactly 2 streaming requests (one each, order: {' then '.join(order)}).")
    keys = {}
    for name in (["gateway"] if args.concurrent else ["gateway", "direct"]):
        prompt = ("Key 1/1 - gateway token (the temporary sk-... New API key for --gateway-url): "
                  if args.batches else DESTINATIONS[name]["key_prompt"])
        k = getpass.getpass(prompt).strip()
        if not k or any(c.isspace() or not c.isprintable() for c in k):
            sys.exit("empty or malformed key; nothing was sent")
        keys[name] = k
    if not args.concurrent and keys["gateway"] == keys["direct"]:
        sys.exit("the two keys are identical - one of them is the wrong key; nothing was sent")
    if not keys["gateway"].startswith("sk-"):
        a = input("The gateway key does not start with 'sk-' (New API tokens do). Continue anyway? [y/N] ")
        if a.strip().lower() != "y":
            sys.exit("cancelled; nothing was sent")
    print("\n" + "=" * 64)
    print("READY - " + ("the gateway key is" if args.concurrent else "both keys are") + " entered and passed the local checks.")
    print("Nothing has been sent yet. Do NOT paste any key anywhere else.")
    print("When the target is ready (e.g. the test channel is enabled), type RUN.")
    print("Type cancel to stop.")
    print("=" * 64)
    while True:
        try:
            answer = input("RUN / cancel: ").strip()
        except EOFError:
            answer = "cancel"
        if answer == "RUN":
            break
        if answer.lower() == "cancel":
            sys.exit("cancelled; nothing was sent")
        print("  waiting: type RUN (exactly) to send, or cancel")

    if args.concurrent and args.batches:
        try:
            return run_batches(keys.pop("gateway"), CONCURRENT_N, args.batches)
        finally:
            keys.clear()
    if args.concurrent:
        try:
            return run_concurrent(keys.pop("gateway"))
        finally:
            keys.clear()
    if args.long:
        try:
            return run_long(keys, order, args.reasoning_effort)
        finally:
            keys.clear()
    if args.pairs:
        try:
            return run_pairs(keys, args.pairs, order)
        finally:
            keys.clear()

    results = []
    for name in order:
        print(f"-> {DESTINATIONS[name]['label']} ...", flush=True)
        results.append(run_one(name, keys.pop(name)))
    keys.clear()
    results.sort(key=lambda r: r["destination"] != "gateway")
    print_table(results)
    print("\n" + DEFINITIONS)

    out_dir = RESULTS_DIR
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    stem = os.path.join(out_dir, time.strftime("latency-%Y%m%d-%H%M%S"))
    for n in range(100):
        path = stem + (f"-{n}" if n else "") + ".json"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            continue
    with os.fdopen(fd, "w") as f:
        json.dump({"model": MODEL, "prompt": PROMPT, "max_tokens": MAX_TOKENS, "order": order,
                   "test_mode": TEST, "results": results}, f, indent=2)
    print(f"\nsaved (no secrets): {path}")
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\ninterrupted")
        sys.exit(130)

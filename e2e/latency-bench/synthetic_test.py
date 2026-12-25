"""Synthetic validation of bench.py: local 127.0.0.1 mock servers only, fake
keys, driven through a pseudo-terminal like a person typing. No real service,
no real credential."""
import json, os, pty, re, select, shutil, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
KEY_S = "sk-GWKEYMARK" + "a1b2c3"
KEY_D = "DIKEYMARK" + "z9y8x7"
results = []
log = []           # every request the mocks received
MODE = {}          # port -> mode


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""), flush=True)


def chunk(delta=None, finish=None, usage=None, choices=True):
    c = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": []}
    if choices:
        c["choices"] = [{"index": 0, "delta": delta or {}, "finish_reason": finish}]
    if usage:
        c["usage"] = usage
    return "data: " + json.dumps(c) + "\n\n"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        port = self.server.server_address[1]
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        log.append({"port": port, "path": self.path, "t": time.perf_counter(), "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": json.loads(body or b"{}")})
        mode = MODE.get(port, "ok")
        if isinstance(mode, list):
            mode = mode.pop(0) if mode else "ok"
        if mode == "redirect":
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{TRAP}{self.path}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if mode == "402":
            b = b'{"error":{"message":"SECRETBODY insufficient quota"}}'
            self.send_response(402)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        if mode.startswith("long"):
            return self.long(mode, port)
        if mode == "429":
            b = b'{"error":{"message":"SECRETBODY rate limited"}}'
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        if mode == "401":
            b = b'{"error":{"message":"SECRETBODY invalid key"}}'
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        w = lambda s, d=0.0: (time.sleep(d), self.wfile.write(s.encode()), self.wfile.flush())
        time.sleep(0.15)  # "queue" before the first byte, after headers
        w(chunk({"role": "assistant", "content": ""}))
        w(": ping\n\n", 0.1)
        if mode == "stall":
            time.sleep(5)
            return
        if mode == "slow":
            time.sleep(1.5)
        if mode != "noreason":
            for p in ["Think", "ing..."]:
                w(chunk({"reasoning_content": p}), 0.1)
        if mode != "empty":
            for p in ["Hello", " from", " gateway."]:
                w(chunk({"content": p}), 0.05)
        w(chunk({}, finish="stop"))
        u = {"prompt_tokens": 12, "completion_tokens": 9, "total_tokens": 21}
        if port == PD:
            u["estimated_cost"] = 0.0000125
        w(chunk(usage=u, choices=False))
        w("data: [DONE]\n\n")


REQ_IDS = iter(range(1000, 100000))


def long_stream(self, mode, port):
    self.send_response(200)
    self.send_header("Content-Type", "text/event-stream")
    if port == PS:
        self.send_header("X-Oneapi-Request-Id", f"rid{next(REQ_IDS)}")
    self.end_headers()
    w = lambda s_, d=0.0: (time.sleep(d), self.wfile.write(s_.encode()), self.wfile.flush())
    time.sleep(0.1)
    w(chunk({"role": "assistant", "content": ""}))
    if not mode.startswith("long_nr"):
        for p_ in ["Plan", "ning"]:
            w(chunk({"reasoning_content": p_}), 0.05)
    if mode != "long_nobody":
        n = 5 if mode == "long_cut" else 120
        for i in range(n):
            d = 0.01
            if mode == "long_stall" and i == 60:
                d = 2.5
            if mode == "long_burst":
                d = 0.01 if i < 5 else (1.5 if i == 5 else 0)
            w(chunk({"content": "word "}), d)
    if mode == "long_cut":
        return
    w(chunk({}, finish="length" if mode == "long_length" else "stop"))
    ct = {"long_length": 2000, "long_short": 400, "long_nobody": 150}.get(mode, 1400)
    if mode != "long_nousage":
        u = {"prompt_tokens": 40, "completion_tokens": ct, "total_tokens": ct + 40,
             "completion_tokens_details": {"reasoning_tokens": {"long_nr": 0, "long_nr_cost": 0, "long_nr_hidden": 90}.get(mode, 100)}}
        if mode == "long_nr_unreported":
            del u["completion_tokens_details"]
        if port == PD or mode == "long_nr_cost":
            u["estimated_cost"] = 0.0004
        w(chunk(usage=u, choices=False))
    if mode != "long_eof":
        w("data: [DONE]\n\n")


H.long = long_stream


def serve():
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s.server_address[1]


PS, PD, TRAP = serve(), serve(), serve()
ENV = dict(os.environ, CCLB_TEST="1", CCLB_TEST_GATEWAY_URL=f"http://127.0.0.1:{PS}/v1",
           CCLB_TEST_DIRECT_URL=f"http://127.0.0.1:{PD}/v1/openai", CCLB_TEST_READ_TIMEOUT="2",
           OPENAI_API_KEY="ENVKEYLEAK", OPENAI_ORG_ID="orgLEAK", OPENAI_PROJECT_ID="projLEAK",
           OPENAI_BASE_URL="http://127.0.0.1:9/v1",
           HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9", ALL_PROXY="http://127.0.0.1:9",
           NO_PROXY="", CCLB_TEST_SLOW_MS="1200")


def drive(steps, args=()):
    """steps: list of (regex to wait for, text to type or None). Returns (rc, output)."""
    m, s = pty.openpty()
    p = subprocess.Popen([os.path.join(HERE, "run.sh"), *args], stdin=s, stdout=s, stderr=s, env=ENV, close_fds=True)
    os.close(s)
    buf = b""

    def read_until(rx, limit=20):
        nonlocal buf
        end = time.time() + limit
        while time.time() < end:
            if re.search(rx.encode(), buf):
                return True
            r, _, _ = select.select([m], [], [], 0.2)
            if r:
                try:
                    d = os.read(m, 4096)
                except OSError:
                    return False
                if not d:
                    return False
                buf += d
        return False

    for rx, text in steps:
        if not read_until(rx):
            break
        if callable(text):
            text = text()
        if text is not None:
            os.write(m, (text + "\n").encode())
    try:
        while True:
            r, _, _ = select.select([m], [], [], 30)
            if not r:
                break
            d = os.read(m, 4096)
            if not d:
                break
            buf += d
    except OSError:
        pass
    rc = p.wait(timeout=60)
    os.close(m)
    return rc, buf.decode(errors="replace")


def keys(ks=KEY_S, kd=KEY_D):
    return [("Key 1/2", ks), ("Key 2/2", kd)]


def no_secrets(out):
    return all(x not in out for x in ("GWKEYMARK", "DIKEYMARK", "SECRETBODY", "ENVKEYLEAK", "Bearer"))


def saved(out):
    m_ = re.search(r"saved \(no secrets\): (\S+)", out)
    return json.load(open(m_.group(1))) if m_ else None, (open(m_.group(1)).read() if m_ else "")


# 1. Happy path, with the READY gate.
seen_at_ready = []
rc, out = drive(keys() + [("READY", None), ("RUN / cancel:", lambda: (seen_at_ready.append(len(log)), "")[1]),
                          ("waiting: type RUN", "run"), ("waiting: type RUN", "RUN")])
check("READY banner warns not to paste keys", "READY - both keys" in out and "Do NOT paste any key" in out
      and "type RUN" in out, out[-600:])
check("nothing sent before RUN (blank line and wrong case keep waiting)", seen_at_ready == [0] and out.count("waiting: type RUN") == 2)
check("happy path exit 0", rc == 0, out[-800:])
data, raw = saved(out)
check("exactly 2 requests, one per destination", len(log) == 2 and {l["port"] for l in log} == {PS, PD})
by = {l["port"]: l for l in log}
check("gateway key only to gateway, direct key only to direct",
      by[PS]["headers"].get("authorization") == "Bearer " + KEY_S and by[PD]["headers"].get("authorization") == "Bearer " + KEY_D)
check("paths are <base>/chat/completions", by[PS]["path"] == "/v1/chat/completions" and by[PD]["path"] == "/v1/openai/chat/completions")
b = by[PS]["body"]
check("identical request bodies", by[PS]["body"] == by[PD]["body"])
check("body: model, prompt, stream, max_tokens, include_usage",
      b.get("model") == "test-model" and b.get("messages") == [{"role": "user", "content": "Reply with just: Hello from the gateway."}]
      and b.get("stream") is True and b.get("max_tokens") == 64 and b.get("stream_options") == {"include_usage": True}, json.dumps(b))
hdrs = " ".join(by[PS]["headers"]) + " ".join(by[PS]["headers"].values())
check("OPENAI_ORG_ID / OPENAI_PROJECT_ID / env key not sent", "orgLEAK" not in hdrs and "projLEAK" not in hdrs and "ENVKEYLEAK" not in hdrs
      and "openai-organization" not in by[PS]["headers"])
check("proxy env and OPENAI_BASE_URL ignored (requests reached the mocks)", len(log) == 2)
check("keys never echoed or printed; no secrets in saved JSON", no_secrets(out) and no_secrets(raw))
r = {x["destination"]: x for x in data["results"]} if data else {}
st = r.get("gateway", {})
msd = st.get("ms", {})
check("ok, finish_reason=stop, usage parsed", st.get("ok") and st.get("finish_reason") == "stop"
      and st.get("usage", {}).get("completion_tokens") == 9, json.dumps(st)[:400])
check("visible text assembled", st.get("visible_preview") == "Hello from gateway." and st.get("reasoning_chars") == len("Thinking..."))
order_ok = all(msd.get(k) is not None for k in ("dns_tcp", "headers", "first_chunk", "first_delta", "first_reason", "first_visible", "done")) and \
    msd["dns_tcp"] <= msd["headers"] < msd["first_chunk"] < msd["first_delta"] == msd["first_reason"] < msd["first_visible"] <= msd["done"]
check("timeline ordered: connect <= headers < first_chunk < first_delta=first_reason < first_visible <= done", order_ok, json.dumps(msd))
check("headers are not the first token (role chunk/ping excluded; >=250 ms gap to first_delta)",
      order_ok and msd["first_chunk"] - msd["headers"] >= 120 and msd["first_delta"] - msd["headers"] >= 250, json.dumps(msd))
check("tls null on plain-HTTP mock (no fake value)", msd.get("tls") is None)
check("definitions printed", "headers       HTTP response status line + headers received (NOT a token)" in out)
check("saved file mode 600", data is not None and oct(os.stat(re.search(r"saved \(no secrets\): (\S+)", out).group(1)).st_mode & 0o777) == "0o600")

# 2. Content-only model: first_reason null, first_delta == first_visible.
log.clear(); MODE[PS] = "noreason"
rc, out = drive(keys() + [("RUN / cancel:", "RUN")], args=("--order", "direct-first"))
data, _ = saved(out)
st = {x["destination"]: x for x in data["results"]}["gateway"] if data else {}
check("no reasoning: first_reason null, first_delta == first_visible", st.get("ms", {}).get("first_reason") is None
      and st["ms"]["first_delta"] == st["ms"]["first_visible"], json.dumps(st.get("ms")))
check("--order direct-first sends direct first", [l["port"] for l in log] == [PD, PS])
MODE.clear()

# 3. Redirect is not followed; 401 body never printed; stall hits the read timeout.
log.clear(); MODE[PS] = "redirect"; MODE[PD] = "401"
rc, out = drive(keys() + [("RUN / cancel:", "RUN")])
data, raw = saved(out)
r = {x["destination"]: x for x in data["results"]} if data else {}
check("redirect not followed (trap never hit), reported", all(l["port"] != TRAP for l in log)
      and "redirect_not_followed" in r.get("gateway", {}).get("error", ""), json.dumps(r.get("gateway", {}).get("error")))
check("401 reported as status only, body hidden", r.get("direct", {}).get("error") == "AuthenticationError http_status=401"
      and no_secrets(out) and no_secrets(raw), out[-500:])
check("failure exit code 1, still one request each (no retry)", rc == 1 and len(log) == 2)
log.clear(); MODE[PS] = "stall"; MODE[PD] = "ok"
rc, out = drive(keys() + [("RUN / cancel:", "RUN")])
data, _ = saved(out)
r = {x["destination"]: x for x in data["results"]} if data else {}
check("stalled stream -> timeout after read limit, no retry", r.get("gateway", {}).get("error") == "timeout" and len(log) == 2
      and r.get("direct", {}).get("ok"), json.dumps(r.get("gateway", {}).get("error")))
MODE.clear()

# 4. Refusals send nothing.
log.clear()
rc, out = drive(keys(KEY_S, KEY_S))
check("identical keys refused, nothing sent", rc != 0 and "identical" in out and not log)
rc, out = drive(keys("GWNOPREFIX" + "x1", KEY_D) + [("Continue anyway", "n")])
check("gateway key without sk- needs confirmation; n cancels", rc != 0 and "cancelled" in out and not log and "GWNOPREFIX" not in out)
rc, out = drive(keys() + [("RUN / cancel:", "cancel")])
check("cancel at READY sends nothing", rc != 0 and "nothing was sent" in out and not log)
rc, out = drive([("Key 1/2", "")])
check("empty key refused", rc != 0 and "nothing was sent" in out and not log)

# 5. Pairs mode.
def pairs_doc(out):
    m_ = re.search(r"saved \(no secrets\): (\S+)", out)
    return (json.load(open(m_.group(1))), open(m_.group(1)).read(), m_.group(1)) if m_ else (None, "", None)


def nearest_rank_p95(v):
    v = sorted(v)
    return v[-(-95 * len(v) // 100) - 1]


log.clear(); MODE.clear()
MODE[PS] = ["ok"] * 6 + ["slow"] + ["ok"] * 13
MODE[PD] = ["ok"] * 9 + ["empty"] + ["ok"] * 10
seen = []
rc, out = drive(keys() + [("READY", None), ("RUN / cancel:", lambda: (seen.append(len(log)), "RUN")[1])], args=("--pairs", "20"))
doc, raw, path = pairs_doc(out)
check("pairs: READY gate, nothing sent before RUN", seen == [0] and "Do NOT paste any key" in out)
check("pairs: 20 pairs completed, 40 requests, 20 per path", doc and doc["completed"] and len(log) == 40
      and sum(1 for l in log if l["port"] == PS) == 20, out[-600:])
ports = [l["port"] for l in log]
expected = []
for i in range(20):
    expected += [PS, PD] if i % 2 == 0 else [PD, PS]
check("pairs: strictly alternating AB / BA (10 each)", ports == expected)
check("pairs: every request carries its own key and identical body",
      all(l["headers"]["authorization"] == "Bearer " + (KEY_S if l["port"] == PS else KEY_D) for l in log)
      and all(l["body"] == log[0]["body"] for l in log))
check("pairs: one progress line per pair", len(re.findall(r"^pair +\d+/20 (AB|BA) ", out, re.M)) == 20)
sm = doc["summary"] if doc else {}
stg, di = sm.get("paths", {}).get("gateway", {}), sm.get("paths", {}).get("direct", {})
fv = sorted(r["ms"]["first_visible"] for r in doc["requests"] if r["destination"] == "gateway" and r["ok"])
check("pairs: per-path median / nearest-rank P95 / max match the details",
      stg["first_visible"]["n"] == 20 and stg["first_visible"]["p95"] == round(nearest_rank_p95(fv), 1)
      and stg["first_visible"]["max"] == round(fv[-1], 1)
      and stg["first_visible"]["median"] == round((fv[9] + fv[10]) / 2, 1), json.dumps(stg.get("first_visible")))
check("pairs: slow request counted (>= threshold) and listed", stg["first_visible"].get("ge_1.2s") == 1
      and any(x["pair"] == 7 and x["destination"] == "gateway" for x in sm["slow_requests"]), json.dumps(sm.get("slow_requests")))
check("pairs: ok without visible content counted, excluded from first_visible",
      di["ok"] == 20 and di["ok_without_visible_content"] == 1 and di["first_visible"]["n"] == 19 and di["first_delta"]["n"] == 20)
pd_ = sm["paired_difference_gateway_minus_direct"]["first_visible"]
check("pairs: paired difference uses only pairs with both values (19), split by order",
      pd_["n"] == 19 and pd_["median_when_gateway_first"] is not None and pd_["median_when_direct_first"] is not None, json.dumps(pd_))
check("pairs: usage summed, cost only where reported", stg["usage_sum"].get("total_tokens") == 420
      and stg["cost_usd"] == "not reported by this path" and di["cost_usd"] == round(20 * 0.0000125, 6), json.dumps([stg["usage_sum"], di["cost_usd"]]))
check("pairs: summary printed with paired difference and gateway caveat",
      "Paired difference, gateway minus direct" in out and "NOT the gateway's own overhead" in out)
check("pairs: no secrets in output or JSON; mode 600", no_secrets(out) and no_secrets(raw)
      and oct(os.stat(path).st_mode & 0o777) == "0o600")
check("pairs: exit 0", rc == 0, out[-300:])

log.clear(); MODE.clear(); MODE[PD] = ["ok", "ok", "429"]
rc, out = drive(keys() + [("RUN / cancel:", "RUN")], args=("--pairs", "20"))
doc, raw, _ = pairs_doc(out)
check("pairs: 429 stops immediately (3rd direct request), partial data kept", rc == 1 and len(log) == 6 and doc and not doc["completed"]
      and "HTTP 429" in doc["stopped_early"] and len(doc["requests"]) == 6 and "STOPPED EARLY" in out, out[-500:])
check("pairs: 429 body hidden", no_secrets(out) and no_secrets(raw))

log.clear(); MODE.clear(); MODE[PS] = ["stall"] * 3
rc, out = drive(keys() + [("RUN / cancel:", "RUN")], args=("--pairs", "20"))
doc, _, _ = pairs_doc(out)
check("pairs: 3 consecutive failures on one path stop the run", rc == 1 and doc and "3 failures in a row" in (doc["stopped_early"] or "")
      and sum(1 for l in log if l["port"] == PS) == 3 and doc["summary"]["paths"]["gateway"]["failed"] == 3, out[-500:])

log.clear(); MODE.clear(); MODE[PS] = "redirect"
rc, out = drive(keys() + [("RUN / cancel:", "RUN")], args=("--pairs", "20"))
doc, _, _ = pairs_doc(out)
check("pairs: redirect stops at once, not followed", rc == 1 and len(log) == 1 and all(l["port"] != TRAP for l in log)
      and "redirect_not_followed" in (doc["stopped_early"] or ""), out[-400:])
MODE.clear(); log.clear()

r = subprocess.run([os.path.join(HERE, "run.sh"), "--pairs", "21"], capture_output=True, text=True, env=ENV)
check("pairs: more than 20 refused", r.returncode != 0 and "between 1 and 20" in r.stderr and not log)

# 6. Long-text mode.
ENV["CCLB_TEST_READ_TIMEOUT"] = "5"
LONG_PROMPT = ("Write an original essay of about 1,200 words on how lighthouses have guided ships through history "
               "and how they might be used in the future. Use plain paragraphs only: no title, headings, lists or code.")
log.clear(); MODE.clear()
MODE[PS] = ["long_ok", "long_length", "long_eof", "long_stall", "long_burst", "long_short", "long_nousage", "long_ok", "long_ok", "long_ok"]
MODE[PD] = ["long_ok", "long_nobody", "long_cut"] + ["long_ok"] * 7
seen = []
rc, out = drive(keys() + [("READY", None), ("RUN / cancel:", lambda: (seen.append(len(log)), "RUN")[1])], args=("--long",))
doc, raw, path = pairs_doc(out)
check("long: READY gate, nothing sent before RUN", seen == [0] and "Do NOT paste any key" in out)
check("long: 10 pairs, 20 requests, 10 per path, completed", doc and doc["completed"] and len(log) == 20
      and sum(1 for l in log if l["port"] == PS) == 10, out[-800:])
expected = []
for i in range(10):
    expected += [PS, PD] if i % 2 == 0 else [PD, PS]
check("long: strictly alternating AB / BA (5 each)", [l["port"] for l in log] == expected)
lb = log[0]["body"]
check("long: fixed prompt, max_tokens=2000, stream, include_usage, identical bodies",
      lb["messages"] == [{"role": "user", "content": LONG_PROMPT}] and lb["max_tokens"] == 2000 and lb["stream"] is True
      and lb["stream_options"] == {"include_usage": True} and all(l["body"] == lb for l in log), json.dumps(lb)[:300])
check("long (default): no reasoning_effort in the request body", "reasoning_effort" not in lb)
check("long: keys isolated per path", all(l["headers"]["authorization"] == "Bearer " + (KEY_S if l["port"] == PS else KEY_D) for l in log))
R = {(r["pair"], r["destination"]): r for r in doc["requests"]}
sp = lambda i: R[(i, "gateway")]
check("long: complete = finish + real [DONE]", sp(1)["complete"] and sp(1)["stream_end"] == "sse_done" and sp(1)["finish_reason"] == "stop")
check("long: finish_reason=length recorded, in target", sp(2)["finish_reason"] == "length" and sp(2)["length_class"] == "in_target" and sp(2)["complete"])
check("long: EOF without [DONE] distinguished (ok but not complete)", sp(3)["ok"] and not sp(3)["complete"]
      and sp(3)["stream_end"] == "eof_without_done", json.dumps({k: sp(3)[k] for k in ("ok", "stream_end")}))
check("long: 2.5 s pause counted as one >2s stall", sp(4)["body"]["stalls_gt_2s"] == 1 and sp(4)["body"]["gap_max_ms"] >= 2400
      and not sp(4)["body"]["end_burst"], json.dumps(sp(4)["body"]))
check("long: steady stream not flagged as end burst (tail share ~0.1)", sp(1)["body"]["tail10_char_share"] < 0.3 and not sp(1)["body"]["end_burst"], json.dumps(sp(1)["body"]))
check("long: buffered-then-flushed stream flagged as end burst", sp(5)["body"]["end_burst"] and sp(5)["body"]["stalls_gt_2s"] == 0, json.dumps(sp(5)["body"]))
check("long: short sample classified, not retried", sp(6)["length_class"] == "short" and sum(1 for l in log if l["port"] == PS) == 10)
check("long: missing usage classified (no token rate)", sp(7)["length_class"] == "no_usage" and "tokens_per_s" not in sp(7)["body"])
dp = lambda i: R[(i, "direct")]
check("long: no visible text counted", dp(2)["ok"] and dp(2)["visible_chars"] == 0 and dp(2)["body"]["visible_deltas"] == 0)
check("long: truncated stream (EOF, no finish) is a failure", not dp(3)["ok"] and dp(3)["stream_end"] == "eof_without_done", json.dumps({k: dp(3).get(k) for k in ("ok", "stream_end", "error")}))
b1 = sp(1)["body"]
check("long: tokens_per_s = completion_tokens / (last - first non-empty delta)", b1.get("tokens_per_s") and 300 < b1["tokens_per_s"] < 2000, json.dumps(b1))
sm = doc["summary"]["paths"]
st, di = sm["gateway"], sm["direct"]
check("long: per-path completeness tallies", st["complete_with_done"] == 9 and st["stream_end"].get("eof_without_done") == 1
      and st["finish_reason"] == {"stop": 9, "length": 1} and st["length_class"] == {"in_target": 8, "short": 1, "no_usage": 1}
      and di["failed"] == 1 and di["ok_without_visible_content"] == 1,
      json.dumps({k: st[k] for k in ("complete_with_done", "stream_end", "finish_reason", "length_class")}))
check("long: stall / burst aggregates", st["stalls_gt_2s_total"] == 1 and st["requests_with_stall"] == 1 and st["end_burst_requests"] == 1)
check("long: first_delta P95 vs 2 s target reported", st["first_delta_p95_under_2s"] is True and st["first_delta"]["n"] == 10)
check("long: cost only where reported", st["cost_usd"] == "not reported by this path" and di["cost_usd"] == round(9 * 0.0004, 6), json.dumps(di["cost_usd"]))
check("long: paired tokens_per_s difference present",
      doc["summary"]["paired_difference_gateway_minus_direct"]["tokens_per_s"]["n"] >= 6)
check("long: no visible text stored in JSON, no secrets, mode 600", '"visible_preview"' not in raw and "word word" not in raw
      and no_secrets(out) and no_secrets(raw) and oct(os.stat(path).st_mode & 0o777) == "0o600")
check("long: summary prints definitions and caveat", "complete_with_[DONE]" in out and "NOT the gateway's own overhead" in out)
check("long: exit 1 because not every request was complete", rc == 1)

log.clear(); MODE.clear(); MODE[PS] = ["long_nobody"]; MODE[PD] = ["long_cut"]
rc, out = drive(keys() + [("RUN / cancel:", "RUN")], args=("--long",))
doc, _, _ = pairs_doc(out)
check("long: obviously invalid first pair stops after 2 requests", rc == 1 and len(log) == 2 and doc
      and "first pair obviously invalid" in (doc["stopped_early"] or ""), out[-400:])

log.clear(); MODE.clear(); MODE[PS] = ["402"]
rc, out = drive(keys() + [("RUN / cancel:", "RUN")], args=("--long",))
doc, raw, _ = pairs_doc(out)
check("long: 402 quota stops at once, body hidden", rc == 1 and len(log) == 1 and "HTTP 402" in (doc["stopped_early"] or "")
      and no_secrets(out) and no_secrets(raw), out[-400:])
MODE.clear(); log.clear()
r = subprocess.run([os.path.join(HERE, "run.sh"), "--long", "--pairs", "2"], capture_output=True, text=True, env=ENV)
check("long: cannot be combined with --pairs", r.returncode != 0 and "cannot be combined" in r.stderr and not log)

# 7. --long --reasoning-effort none.
log.clear(); MODE.clear()
MODE[PS] = ["long_nr"] * 9 + ["long_nr_unreported"]
MODE[PD] = ["long_nr_unreported"] + ["long_nr"] * 9
rc, out = drive(keys() + [("READY", None), ("RUN / cancel:", "RUN")], args=("--long", "--reasoning-effort", "none"))
doc, raw, path = pairs_doc(out)
check("none: announced before keys", 'reasoning_effort="none" (top-level, both paths)' in out)
check("none: 10 pairs, 20 requests, alternating AB/BA", doc and doc["completed"] and [l["port"] for l in log] == expected, out[-600:])
nb = log[0]["body"]
check("none: SDK body = default long body + top-level reasoning_effort \"none\" (every request, both paths)",
      all(l["body"].get("reasoning_effort") == "none" for l in log)
      and {k: v for k, v in nb.items() if k != "reasoning_effort"} == lb and all(l["body"] == nb for l in log), json.dumps(nb)[:400])
check("none: request settings recorded", doc["request_settings"] == {"stream": True, "max_tokens": 2000,
      "stream_options": {"include_usage": True}, "reasoning_effort": "none"} and doc["summary"]["request_settings"]["reasoning_effort"] == "none")
check("none: separate result file name", os.path.basename(path).startswith("long-reasoning-none-"))
R = {(r["pair"], r["destination"]): r for r in doc["requests"]}
check("none: per request: no reasoning deltas, tokens zero vs not reported",
      not R[(1, "gateway")]["had_reasoning_deltas"] and R[(1, "gateway")]["reasoning_tokens_status"] == "zero"
      and R[(1, "direct")]["reasoning_tokens_status"] == "not_reported")
st, di = doc["summary"]["paths"]["gateway"], doc["summary"]["paths"]["direct"]
check("none: summary reasoning counts", st["requests_with_reasoning_deltas"] == 0 and st["reasoning_tokens_status"] == {"zero": 9, "not_reported": 1}
      and di["reasoning_tokens_status"] == {"zero": 9, "not_reported": 1}, json.dumps([st["reasoning_tokens_status"], di["reasoning_tokens_status"]]))
check("none: without reasoning, first_delta == first_visible", all(r["ms"]["first_delta"] == r["ms"]["first_visible"] for r in doc["requests"]))
check("none: progress and summary show reasoning status", "reasoning_deltas=no reasoning_tokens=zero" in out
      and '"reasoning_effort": "none"' in out and "reasoning: deltas in 0 requests" in out)
check("none: no secrets, mode 600, exit 0", no_secrets(out) and no_secrets(raw) and oct(os.stat(path).st_mode & 0o777) == "0o600" and rc == 0, out[-300:])

log.clear(); MODE.clear(); MODE[PS] = ["long_ok"]; MODE[PD] = ["long_nr"]
rc, out = drive(keys() + [("RUN / cancel:", "RUN")], args=("--long", "--reasoning-effort", "none"))
doc, _, _ = pairs_doc(out)
check("none: reasoning deltas in first pair -> warning, stop after 2 requests, samples kept",
      rc == 1 and len(log) == 2 and "!! reasoning_effort=none did NOT disable reasoning on: gateway" in out
      and doc and len(doc["requests"]) == 2 and "did NOT disable" in doc["stopped_early"], out[-500:])
log.clear(); MODE.clear(); MODE[PS] = ["long_nr"]; MODE[PD] = ["long_nr_hidden"]
rc, out = drive(keys() + [("RUN / cancel:", "RUN")], args=("--long", "--reasoning-effort", "none"))
doc, _, _ = pairs_doc(out)
check("none: positive reasoning tokens without deltas also stop", rc == 1 and len(log) == 2
      and "did NOT disable reasoning on: direct" in (doc["stopped_early"] or ""), out[-400:])
log.clear(); MODE.clear(); MODE[PS] = ["long_nr", "long_ok"] + ["long_nr"] * 8; MODE[PD] = ["long_nr"] * 10
rc, out = drive(keys() + [("RUN / cancel:", "RUN")], args=("--long", "--reasoning-effort", "none"))
doc, _, _ = pairs_doc(out)
check("none: reasoning after the first pair is counted, not a stop", doc and doc["completed"] and len(log) == 20
      and doc["summary"]["paths"]["gateway"]["requests_with_reasoning_deltas"] == 1, out[-300:])
MODE.clear(); log.clear()
r = subprocess.run([os.path.join(HERE, "run.sh"), "--reasoning-effort", "none"], capture_output=True, text=True, env=ENV)
check("none: requires --long", r.returncode != 0 and "only available together with --long" in r.stderr and not log)

# 8. --concurrent 5 (gateway only).
log.clear(); MODE.clear(); MODE[PS] = ["long_nr"] * 5; MODE[PD] = ["long_nr"] * 5
seen = []
rc, out = drive([("Key 1/2", KEY_S), ("READY", None), ("RUN / cancel:", lambda: (seen.append(len(log)), "RUN")[1])],
                args=("--concurrent", "5"))
doc, raw, path = pairs_doc(out)
check("conc: one hidden gateway key only, READY gate, nothing before RUN", "Key 2/2" not in out and seen == [0]
      and "READY - the gateway key is entered" in out and "Do NOT paste any key" in out, out[:600])
check("conc: exactly 5 requests, all to gateway, none to direct", len(log) == 5 and all(l["port"] == PS for l in log), out[-600:])
check("conc: body = reasoning-none long body, gateway key on all", all(l["body"] == nb for l in log)
      and all(l["headers"]["authorization"] == "Bearer " + KEY_S for l in log), json.dumps(log[0]["body"])[:300])
arr = sorted(l["t"] for l in log)
check("conc: all 5 arrived at the server within 0.5 s (started together)", arr[-1] - arr[0] < 0.5, f"{arr[-1] - arr[0]:.3f}s")
sm = doc["summary"] if doc else {}
check("conc: 5 complete with real [DONE], finish stop", sm.get("complete_with_done") == 5 and sm["finish_reason"] == {"stop": 5}
      and sm["stream_end"] == {"sse_done": 5}, json.dumps({k: sm.get(k) for k in ("complete_with_done", "finish_reason", "stream_end")}))
check("conc: measured overlap peak 5 for active and streaming phases; small start spread",
      sm["overlap_active"]["peak"] == 5 and sm["overlap_streaming"]["peak"] == 5 and sm["overlap_active"]["mean_concurrency"] > 3
      and sm["start_spread_ms"] < 200, json.dumps([sm["overlap_active"], sm["overlap_streaming"], sm["start_spread_ms"]]))
rq = doc["requests"]
check("conc: per request batch-clock start/first_visible/end, UTC start/end, request id",
      all(r["batch_ms"]["start"] <= r["batch_ms"]["first_visible"] <= r["batch_ms"]["end"] and r["start_utc"].endswith("Z")
          and r["end_utc"] >= r["start_utc"] for r in rq) and sorted(r["request_id"] for r in rq) == sorted(set(r["request_id"] for r in rq))
      and all(r["request_id"].startswith("rid") for r in rq), json.dumps(rq[0].get("batch_ms")))
check("conc: gaps, tokens_per_s, usage recorded", sm["gap_max_ms"]["n"] == 5 and sm["tokens_per_s"]["n"] == 5
      and sm["usage_sum"].get("completion_tokens") == 7000)
check("conc: per-request cost field present, null when not reported, with reconcile data",
      all("cost_usd" in r and r["cost_usd"] is None and r["cost_source"].startswith("not reported")
          and r["billing_reconcile"]["request_id"] == r["request_id"] and r["billing_reconcile"]["completion_tokens"] == 1400
          and r["billing_reconcile"]["start_utc"] == r["start_utc"] and r["billing_reconcile"]["console_charge"] is None for r in rq)
      and sm["cost_usd_total"] is None and sm["cost_reported_requests"] == 0 and sm["cost_status"].startswith("0 of 5"),
      json.dumps({k: rq[0].get(k) for k in ("cost_usd", "cost_source", "billing_reconcile")}))
check("conc: settings recorded; no text, no secrets; mode 600; prefix; exit 0",
      doc["request_settings"]["reasoning_effort"] == "none" and doc["base_url"].endswith("/v1") and '"visible_preview"' not in raw
      and "word word" not in raw and no_secrets(out) and no_secrets(raw) and oct(os.stat(path).st_mode & 0o777) == "0o600"
      and os.path.basename(path).startswith("concurrent5-") and rc == 0, out[-300:])

log.clear(); MODE.clear(); MODE[PS] = ["long_nr_cost", "402", "long_eof", "long_cut", "long_nr"]
rc, out = drive([("Key 1/2", KEY_S), ("RUN / cancel:", "RUN")], args=("--concurrent", "5"))
doc, raw, _ = pairs_doc(out)
sm = doc["summary"] if doc else {}
check("conc: mixed failures - still exactly 5 requests, no retry, each classified", len(log) == 5 and rc == 1
      and sm["complete_with_done"] == 2 and sm["errors"].get("PermissionDeniedError http_status=402", 0) + sum(
          v for k, v in sm["errors"].items() if "402" in k) >= 1
      and sm["stream_end"].get("eof_without_done") == 2 and sm["stream_end"].get("http_error") == 1, json.dumps({k: sm.get(k) for k in ("complete_with_done", "errors", "stream_end")}))
check("conc: error body hidden", no_secrets(out) and no_secrets(raw))
cs = sorted((r["cost_usd"] for r in doc["requests"]), key=lambda c: c is None)
check("conc: reported cost kept per request, missing ones null, total null, partial sum shown",
      cs[0] == 0.0004 and all(c is None for c in cs[1:]) and sm["cost_reported_requests"] == 1
      and sm["cost_usd_reported_sum"] == 0.0004 and sm["cost_usd_total"] is None and sm["cost_status"].startswith("1 of 5")
      and any(r["cost_source"] == "response usage.estimated_cost" for r in doc["requests"]), json.dumps(cs))
log.clear(); MODE.clear()
rc, out = drive([("Key 1/2", KEY_S), ("RUN / cancel:", "cancel")], args=("--concurrent", "5"))
check("conc: cancel at READY sends nothing", rc != 0 and "nothing was sent" in out and not log)
r = subprocess.run([os.path.join(HERE, "run.sh"), "--concurrent", "5", "--long"], capture_output=True, text=True, env=ENV)
r2 = subprocess.run([os.path.join(HERE, "run.sh"), "--concurrent", "6"], capture_output=True, text=True, env=ENV)
check("conc: only exactly 5, not combinable", r.returncode != 0 and "cannot be combined" in r.stderr and r2.returncode != 0 and not log)

# 9. --concurrent 5 --batches 10.
import glob
def watch_batches(stop_evt, seen):
    while not stop_evt.is_set():
        for f in glob.glob(os.path.join(HERE, "results-test", "concurrent5x10-*.json")):
            try:
                seen.add(len(json.load(open(f))["batches"]))
            except (ValueError, OSError):
                pass
        time.sleep(0.1)

for f in glob.glob(os.path.join(HERE, "results-test", "concurrent5x10-*.json")):
    os.remove(f)
log.clear(); MODE.clear(); MODE[PS] = ["long_nr"] * 50
evt, seen_counts = threading.Event(), set()
wt = threading.Thread(target=watch_batches, args=(evt, seen_counts)); wt.start()
seen = []
rc, out = drive([("Key 1/1", KEY_S), ("READY", None), ("RUN / cancel:", lambda: (seen.append(len(log)), "RUN")[1])],
                args=("--concurrent", "5", "--batches", "10"))
evt.set(); wt.join()
doc, raw, path = pairs_doc(out)
check("batches: one hidden key labelled 1/1, no second key prompt", "Key 1/1 - gateway token" in out and "Key 2/2" not in out
      and "Key 1/2" not in out)
check("batches: READY gate, nothing sent before RUN", seen == [0] and "Do NOT paste any key" in out)
check("batches: 10 batches x 5 = 50 requests, all to gateway, completed", doc and doc["completed"] and len(log) == 50
      and all(l["port"] == PS for l in log) and doc["summary"]["requests_sent"] == 50, out[-800:])
check("batches: every request uses the reasoning-none long body and the gateway key",
      all(l["body"] == nb for l in log) and all(l["headers"]["authorization"] == "Bearer " + KEY_S for l in log))
arr = sorted(l["t"] for l in log)
clusters = [arr[i:i + 5] for i in range(0, 50, 5)]
check("batches: server saw 10 groups of 5 that each arrived within 0.5 s", all(c[-1] - c[0] < 0.5 for c in clusters)
      and all(clusters[i + 1][0] - clusters[i][-1] > 1.0 for i in range(9)), json.dumps([round(c[-1] - c[0], 3) for c in clusters]))
B = doc["batches"]
check("batches: next batch starts only after every request of the previous batch ended",
      all(min(r["start_utc"] for r in B[i + 1]["requests"]) >= max(r["end_utc"] for r in B[i]["requests"]) for i in range(9)))
check("batches: per-batch real overlap peak 5", all(e["summary"]["overlap_active"]["peak"] == 5 and e["summary"]["overlap_streaming"]["peak"] == 5 for e in B))
tr = doc["summary"]["trend"]
check("batches: trend has one row per batch with first_visible, done, gaps, stalls, overlap, gap_before",
      len(tr) == 10 and all(t["first_visible_median"] is not None and t["done_median"] is not None and t["overlap_active_peak"] == 5 for t in tr)
      and tr[0]["gap_before_ms"] is None and all(t["gap_before_ms"] is not None and t["gap_before_ms"] >= 0 for t in tr[1:])
      and doc["summary"]["trend_halves_median_of_batch_values"]["first_visible_median"]["second_half"] is not None)
allr = [r for e in B for r in e["requests"]]
check("batches: 50 unique request_ids, batch/slot recorded, per-request cost null + reconcile",
      len({r["request_id"] for r in allr}) == 50 and all(r["batch"] == e["batch"] for e in B for r in e["requests"])
      and all(r["cost_usd"] is None and r["billing_reconcile"]["request_id"] == r["request_id"] for r in allr))
o = doc["summary"]["overall"]
check("batches: overall pools 50 requests; [DONE] and finish counted; cost total null with status",
      o["requests"] == 50 and o["complete_with_done"] == 50 and o["stream_end"] == {"sse_done": 50} and o["finish_reason"] == {"stop": 50}
      and o["first_visible"]["n"] == 50 and o["cost_usd_total"] is None and o["cost_status"].startswith("0 of 50")
      and "overlap_active" not in o)
check("batches: file written after each batch (watcher saw intermediate counts)", len(seen_counts & set(range(1, 10))) >= 5, sorted(seen_counts))
check("batches: progress line per batch + trend table + summary", len(re.findall(r"^batch +\d+/10: complete=", out, re.M)) == 10
      and "first half vs second half" in out and "billing_reconcile" in out)
check("batches: no text, no secrets, mode 600, prefix concurrent5x10-, exit 0", '"visible_preview"' not in raw and "word word" not in raw
      and no_secrets(out) and no_secrets(raw) and oct(os.stat(path).st_mode & 0o777) == "0o600"
      and os.path.basename(path).startswith("concurrent5x10-") and rc == 0, out[-300:])

log.clear(); MODE.clear(); MODE[PS] = ["long_nr"] * 10 + ["429"] + ["long_nr"] * 39
rc, out = drive([("Key 1/1", KEY_S), ("RUN / cancel:", "RUN")], args=("--concurrent", "5", "--batches", "10"))
doc, raw, _ = pairs_doc(out)
check("batches: 429 in batch 3 stops the remaining batches; 15 requests; data kept", rc == 1 and len(log) == 15 and doc
      and not doc["completed"] and "HTTP 429" in (doc["stopped_early"] or "") and len(doc["batches"]) == 3
      and "STOPPED EARLY after batch 3" in out and no_secrets(out) and no_secrets(raw), out[-500:])

log.clear(); MODE.clear(); MODE[PS] = (["long_cut"] * 3 + ["long_nr"] * 2) * 2 + ["long_nr"] * 40
rc, out = drive([("Key 1/1", KEY_S), ("RUN / cancel:", "RUN")], args=("--concurrent", "5", "--batches", "10"))
doc, _, _ = pairs_doc(out)
check("batches: 3+ failures in two batches in a row stop after batch 2 (10 requests)", rc == 1 and len(log) == 10 and doc
      and "two batches in a row" in (doc["stopped_early"] or "") and doc["batches"][0]["summary"]["stream_end"].get("eof_without_done") == 3, out[-500:])

log.clear(); MODE.clear(); MODE[PS] = ["long_cut"] * 5 + ["long_nr"] * 45
rc, out = drive([("Key 1/1", KEY_S), ("RUN / cancel:", "RUN")], args=("--concurrent", "5", "--batches", "10"))
doc, _, _ = pairs_doc(out)
check("batches: a batch where all 5 failed stops at once (5 requests)", rc == 1 and len(log) == 5 and doc
      and "all 5 requests of the batch failed" in (doc["stopped_early"] or ""), out[-400:])

log.clear(); MODE.clear(); MODE[PS] = ["long_cut"] * 3 + ["long_nr"] * 47
rc, out = drive([("Key 1/1", KEY_S), ("RUN / cancel:", "RUN")], args=("--concurrent", "5", "--batches", "10"))
doc, _, _ = pairs_doc(out)
check("batches: one bad batch alone does not stop; no replacement requests (exactly 50)", doc and doc["completed"] and len(log) == 50
      and doc["summary"]["overall"]["complete_with_done"] == 47 and rc == 1, out[-300:])

log.clear(); MODE.clear()
rc, out = drive([("Key 1/1", KEY_S), ("RUN / cancel:", "cancel")], args=("--concurrent", "5", "--batches", "10"))
check("batches: cancel at READY sends nothing", rc != 0 and "nothing was sent" in out and not log)
r = subprocess.run([os.path.join(HERE, "run.sh"), "--batches", "10"], capture_output=True, text=True, env=ENV)
r2 = subprocess.run([os.path.join(HERE, "run.sh"), "--concurrent", "5", "--batches", "11"], capture_output=True, text=True, env=ENV)
check("batches: requires --concurrent 5 and exactly 10", r.returncode != 0 and "only available together with --concurrent" in r.stderr
      and r2.returncode != 0 and "invalid choice" in r2.stderr and not log)

# Explicit targets outside test mode (no default target; --check sends nothing).
REAL = {k: v for k, v in ENV.items() if k != "CCLB_TEST"}
GW, DI = "https://gw.example.invalid/v1", "https://up.example.invalid/v1"


def run_check(*a):
    return subprocess.run([os.path.join(HERE, "run.sh"), *a], capture_output=True, text=True, env=REAL, timeout=60)


r = run_check("--check")
check("targets: no default target, --gateway-url required", r.returncode != 0 and "--gateway-url is required" in r.stderr, r.stderr[-200:])
r = run_check("--gateway-url", GW, "--model", "m", "--check")
check("targets: compare modes require --direct-url", r.returncode != 0 and "--direct-url is required" in r.stderr, r.stderr[-200:])
r = run_check("--gateway-url", GW, "--direct-url", DI, "--check")
check("targets: --model required", r.returncode != 0 and "--model is required" in r.stderr, r.stderr[-200:])
r = run_check("--gateway-url", "http://gw.example.invalid/v1", "--direct-url", DI, "--model", "m", "--check")
check("targets: plain http refused for non-loopback hosts", r.returncode != 0 and "only allowed for loopback" in r.stderr, r.stderr[-200:])
r = run_check("--gateway-url", "https://u:p@gw.example.invalid/v1", "--direct-url", DI, "--model", "m", "--check")
check("targets: credentials in the URL refused", r.returncode != 0 and "without credentials" in r.stderr, r.stderr[-200:])
r = run_check("--gateway-url", GW, "--direct-url", GW, "--model", "m", "--check")
check("targets: identical gateway and direct URLs refused", r.returncode != 0 and "identical" in r.stderr, r.stderr[-200:])
r = run_check("--gateway-url", GW, "--direct-url", DI, "--model", "m", "--check")
check("targets: explicit https targets pass --check without sending", r.returncode == 0 and "local check OK" in r.stdout
      and GW in r.stdout and DI in r.stdout and "model=m" in r.stdout, r.stdout[-300:] + r.stderr[-200:])
r = run_check("--gateway-url", GW, "--model", "m", "--concurrent", "5", "--check")
check("targets: --concurrent needs only the gateway", r.returncode == 0 and DI not in r.stdout, r.stderr[-200:])
r = run_check("--roll-drill", "--check")
r2 = run_check("--roll-drill", "--gateway-url", GW, "--check")
check("targets: roll drill requires --gateway-url and passes --check with it", r.returncode != 0 and "--gateway-url is required" in r.stderr
      and r2.returncode == 0 and GW in r2.stdout, r.stderr[-200:] + r2.stderr[-200:])
check("targets: no request reached the mocks", not log)

shutil.rmtree(os.path.join(HERE, "results-test"), ignore_errors=True)
print(f"SUMMARY {sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)

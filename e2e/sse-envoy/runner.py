"""SSE baseline runner: direct New API vs the same instance behind Envoy.

  python runner.py bootstrap   # one-time: admin, mock channel, token, test pricing
  python runner.py measure     # run scenarios on both paths, write /results

Stdlib + psql only. Uses mock model "mock-sse" and a generated local token.
"""

import http.client
import json
import os
import secrets
import socket
import statistics
import subprocess
import sys
import time
import urllib.request

PATHS = {"direct": ("new-api", 3000), "envoy": ("envoy", 10000)}
MOCK = "http://mock-upstream:8080"
MODEL = "mock-sse"
TOKEN_NAME = "sse-e2e"
MODEL_RATIO = 1
COMPLETION_RATIO = 2
UPSTREAM_USAGE = (1000, 500)
REPEAT = int(os.getenv("REPEAT", "3"))
SLOW_CHUNKS = int(os.getenv("SLOW_CHUNKS", "20"))
SLOW_INTERVAL_MS = int(os.getenv("SLOW_INTERVAL_MS", "1000"))

SCENARIOS = [
    # name, mock params, client cancel after N content events, repeats
    ("normal", {"chunks": 20, "interval": 50, "first": 300}, None, REPEAT),
    ("slow_long", {"chunks": SLOW_CHUNKS, "interval": SLOW_INTERVAL_MS, "first": 1000}, None, 1),
    ("client_cancel", {"chunks": 100, "interval": 200, "first": 300}, 5, 1),
    ("upstream_abort", {"chunks": 20, "interval": 50, "first": 300, "abort_after": 8}, None, 1),
]


def psql(sql):
    result = subprocess.run(["psql", "-At", "-v", "ON_ERROR_STOP=1", "-F", "\t", "-c", sql],
                            capture_output=True, text=True, check=True)
    return result.stdout.strip()


def bootstrap():
    password = secrets.token_urlsafe(18) + "Aa1!"
    body = json.dumps({"username": "e2eroot", "password": password, "confirmPassword": password,
                       "SelfUseModeEnabled": False, "DemoSiteEnabled": False}).encode()
    request = urllib.request.Request("http://new-api:3000/api/setup", data=body,
                                     headers={"Content-Type": "application/json"})
    print("setup:", urllib.request.urlopen(request).read().decode()[:200])
    user_id = psql("SELECT id FROM users WHERE username='e2eroot'")
    now = int(time.time())
    key = secrets.token_hex(24)
    psql(f"UPDATE users SET quota=10000000, used_quota=0 WHERE id={user_id}")
    channel_id = psql(
        "INSERT INTO channels (type, key, status, name, base_url, models, \"group\", created_time, "
        "auto_ban, priority, weight, other, other_info, settings, channel_info) VALUES "
        f"(1, 'sk-mock-not-a-secret', 1, 'mock-upstream', '{MOCK}', '{MODEL}', 'default', {now}, "
        "0, 0, 0, '', '', '', '{}') RETURNING id").splitlines()[0]
    psql("INSERT INTO abilities (\"group\", model, channel_id, enabled, priority, weight) "
         f"VALUES ('default', '{MODEL}', {channel_id}, true, 0, 0)")
    psql("INSERT INTO tokens (user_id, key, status, name, created_time, accessed_time, expired_time, "
         "remain_quota, unlimited_quota, model_limits_enabled, model_limits, used_quota, \"group\", "
         "cross_group_retry, allow_user_quota_query, allow_ips) VALUES "
         f"({user_id}, '{key}', 1, '{TOKEN_NAME}', {now}, {now}, -1, 5000000, false, false, '', 0, '', "
         "false, false, '')")
    for name, value in (("ModelRatio", {MODEL: MODEL_RATIO}), ("CompletionRatio", {MODEL: COMPLETION_RATIO})):
        psql(f"INSERT INTO options (key, value) VALUES ('{name}', '{json.dumps(value)}') "
             "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    print(f"bootstrap ok: user={user_id} channel={channel_id} token={TOKEN_NAME}")


def accounting(token_key):
    user = psql("SELECT u.quota, u.used_quota, t.remain_quota, t.used_quota FROM users u "
                f"JOIN tokens t ON t.user_id=u.id WHERE t.key='{token_key}'").split("\t")
    return {"user_quota": int(user[0]), "user_used": int(user[1]),
            "token_remain": int(user[2]), "token_used": int(user[3]),
            "max_log_id": int(psql("SELECT COALESCE(MAX(id),0) FROM logs") or 0)}


def new_logs(after_id):
    rows = psql("SELECT id, type, quota, prompt_tokens, completion_tokens, use_time, is_stream, "
                f"content, other FROM logs WHERE id>{after_id} ORDER BY id")
    logs = []
    for row in rows.splitlines():
        parts = row.split("\t")
        logs.append({"id": int(parts[0]), "type": int(parts[1]), "quota": int(parts[2]),
                     "prompt_tokens": int(parts[3]), "completion_tokens": int(parts[4]),
                     "use_time_s": int(parts[5]), "is_stream": parts[6], "content": parts[7][:300],
                     "other": parts[8][:600]})
    return logs


def mock_stats(run_id):
    try:
        return json.loads(urllib.request.urlopen(f"{MOCK}/_stats/{run_id}", timeout=5).read())
    except Exception as error:  # noqa: BLE001 - report, do not fail the run
        return {"error": repr(error)}


def classify(data):
    if data == "[DONE]":
        return "done", None
    try:
        event = json.loads(data)
    except ValueError:
        return "unparsable", data[:200]
    if "error" in event:
        return "error", json.dumps(event["error"])[:300]
    choices = event.get("choices") or []
    if not choices:
        return ("usage", event["usage"]) if event.get("usage") else ("empty", None)
    delta = choices[0].get("delta") or {}
    if delta.get("content"):
        return "content", delta["content"]
    if choices[0].get("finish_reason"):
        return "finish", choices[0]["finish_reason"]
    return ("role" if delta.get("role") else "empty"), None


def stream_once(path, token_key, scenario, params, cancel_after, run_id):
    host, port = PATHS[path]
    markers = " ".join(f"[{k}:{v}]" for k, v in params.items())
    body = json.dumps({"model": MODEL, "stream": True, "stream_options": {"include_usage": True},
                       "messages": [{"role": "user", "content": f"sse baseline [run:{run_id}] {markers}"}]})
    conn = http.client.HTTPConnection(host, port, timeout=120)
    events, comments = [], []
    end_reason, t_cancel, t_first_line = "eof", None, None
    t0 = time.time()
    conn.request("POST", "/v1/chat/completions", body=body,
                 headers={"Authorization": f"Bearer sk-{token_key}", "Content-Type": "application/json"})
    response = conn.getresponse()
    t_headers = time.time()
    headers = {k.lower(): v for k, v in response.getheaders()
               if k.lower() in ("content-type", "transfer-encoding", "content-length", "cache-control",
                                "x-accel-buffering", "server", "connection")}
    try:
        while True:
            line = response.readline()
            now = time.time()
            if not line:
                break
            t_first_line = t_first_line or now
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            if text.startswith(":"):
                comments.append({"t": now, "text": text[:80]})
            elif text.startswith("data:"):
                kind, value = classify(text[5:].strip())
                events.append({"t": now, "kind": kind, "value": value})
            elif text and response.status != 200:
                events.append({"t": now, "kind": "body", "value": text[:300]})
            if cancel_after and sum(e["kind"] == "content" for e in events) >= cancel_after:
                t_cancel = time.time()
                conn.sock.shutdown(socket.SHUT_RDWR)
                conn.close()
                end_reason = "client_cancelled"
                break
    except Exception as error:  # noqa: BLE001 - the abort scenario expects this
        end_reason = f"{type(error).__name__}: {error}"[:200]
    t_end = time.time()
    conn.close()

    def ms(value):
        return None if value is None else round((value - t0) * 1000, 1)

    content = [e for e in events if e["kind"] == "content"]
    kinds = {}
    for event in events:
        kinds[event["kind"]] = kinds.get(event["kind"], 0) + 1
    return {
        "path": path, "scenario": scenario, "run": run_id, "status": response.status, "headers": headers,
        "t0": t0, "t_cancel": t_cancel, "headers_ms": ms(t_headers), "first_line_ms": ms(t_first_line),
        "first_event_ms": ms(events[0]["t"] if events else None),
        "ttft_content_ms": ms(content[0]["t"] if content else None),
        "last_content_ms": ms(content[-1]["t"] if content else None), "end_ms": ms(t_end),
        "event_kinds": kinds, "comments": len(comments), "content_events": len(content),
        "content_text": "".join(e["value"] for e in content),
        "content_recv_at": [e["t"] for e in content],
        "done": any(e["kind"] == "done" for e in events),
        "usage": next((e["value"] for e in events if e["kind"] == "usage"), None),
        "errors": [e["value"] for e in events if e["kind"] in ("error", "body", "unparsable")],
        "end_reason": end_reason,
    }


def analyse(result, mock, params):
    sent = mock.get("content_sent_at") or []
    recv = result.pop("content_recv_at")
    pairs = list(zip(sent, recv))
    lag = [round((r - s) * 1000, 1) for s, r in pairs]
    analysis = {
        "mock_outcome": mock.get("outcome"),
        "mock_content_sent": len(sent),
        "mock_include_usage_requested": mock.get("include_usage_requested"),
        "chunk_lag_ms_median": statistics.median(lag) if lag else None,
        "chunk_lag_ms_max": max(lag) if lag else None,
        "ttft_minus_upstream_first_ms": lag[0] if lag else None,
        # Streamed, not buffered: first content reached the client before upstream wrote its last one.
        "streamed_incrementally": bool(sent and recv and recv[0] < sent[-1]) if len(sent) > 1 else None,
    }
    expected = "".join(f"tok{i} " for i in range(params["chunks"]))
    if result["scenario"] in ("normal", "slow_long"):
        analysis["content_complete"] = result["content_text"] == expected
    if result["t_cancel"] and mock.get("write_error_at"):
        analysis["upstream_stop_after_cancel_ms"] = round((mock["write_error_at"] - result["t_cancel"]) * 1000, 1)
        analysis["mock_content_written_before_error"] = mock.get("content_written_before_error")
    if mock.get("aborted_at"):
        analysis["client_end_after_upstream_abort_ms"] = round(
            (result["t0"] + result["end_ms"] / 1000 - mock["aborted_at"]) * 1000, 1)
    return analysis


def wait_for_settlement(before_max_id, mock_run, timeout=40):
    deadline = time.time() + timeout
    while time.time() < deadline:
        stats = mock_stats(mock_run)
        done = stats.get("outcome") not in (None, "running")
        if done and psql(f"SELECT COUNT(*) FROM logs WHERE id>{before_max_id} AND type IN (2,5,6)") != "0":
            time.sleep(1.0)  # let quota updates that follow the log write land
            return stats, True
        time.sleep(0.25)
    return mock_stats(mock_run), False


def measure():
    token_key = psql(f"SELECT key FROM tokens WHERE name='{TOKEN_NAME}'")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    results = []
    for scenario, params, cancel_after, repeats in SCENARIOS:
        for rep in range(repeats):
            for path in PATHS:
                run_id = f"{stamp}-{scenario}-{rep}-{path}"
                before = accounting(token_key)
                result = stream_once(path, token_key, scenario, params, cancel_after, run_id)
                mock, settled = wait_for_settlement(before["max_log_id"], run_id)
                after = accounting(token_key)
                result["analysis"] = analyse(result, mock, params)
                result["accounting"] = {
                    "settled_log_seen": settled,
                    "user_quota_delta": after["user_quota"] - before["user_quota"],
                    "user_used_delta": after["user_used"] - before["user_used"],
                    "token_remain_delta": after["token_remain"] - before["token_remain"],
                    "token_used_delta": after["token_used"] - before["token_used"],
                    "logs": new_logs(before["max_log_id"]),
                }
                result["mock"] = {k: v for k, v in mock.items() if k != "content_sent_at"}
                results.append(result)
                a = result["analysis"]
                print(f"{scenario:15} {path:6} status={result['status']} ttft={result['ttft_content_ms']}ms "
                      f"end={result['end_ms']}ms content={result['content_events']} done={result['done']} "
                      f"end_reason={result['end_reason']} mock={a['mock_outcome']} "
                      f"charged={-result['accounting']['user_quota_delta']}", flush=True)
                time.sleep(0.5)
    expected_quota = (UPSTREAM_USAGE[0] + UPSTREAM_USAGE[1] * COMPLETION_RATIO) * MODEL_RATIO
    output = {"stamp": stamp, "expected_quota_known_usage": expected_quota,
              "pricing": {"model_ratio": MODEL_RATIO, "completion_ratio": COMPLETION_RATIO, "group_ratio": 1},
              "upstream_usage": {"prompt_tokens": UPSTREAM_USAGE[0], "completion_tokens": UPSTREAM_USAGE[1]},
              "scenarios": SCENARIOS, "results": results}
    os.makedirs("/results", exist_ok=True)
    for name in (f"run-{stamp}.json", "latest.json"):
        with open(f"/results/{name}", "w") as file:
            json.dump(output, file, indent=2)
    print(f"wrote /results/run-{stamp}.json (expected quota with known usage: {expected_quota})")


if __name__ == "__main__":
    {"bootstrap": bootstrap, "measure": measure}[sys.argv[1]]()

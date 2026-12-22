"""SSE concurrency and rate-limit check for a *throwaway* local MVP instance.

Sets up a random test administrator and test user (funded with the
administrator's normal "add quota" action), then streams through Envoy with
the mock's scripted mode ([run:ID] markers, usage 1000/500; mock-chat's
model ratio is lowered to 1 on this instance so a call costs 2,000 quota and
the user stays below the $10 trusted-balance threshold): 1, 5 and 10 simultaneous streams (the 10 run
for ~16 s), then New API's per-user model request limits. Nothing secret is
printed. Run only on an instance you will destroy (it claims first-time setup):

  MVP_INSTANCE=concurrency MVP_PORT=18084 ./mvp.sh up
  MVP_INSTANCE=concurrency python3 concurrency.py http://127.0.0.1:18084 --claim-setup
  MVP_INSTANCE=concurrency ./mvp.sh destroy

Stdlib only (http.client SSE parsing). Takes about 2.5 minutes, mostly
waiting out rate-limit windows.
"""

import http.client
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse

from lifecycle import Site, need, self_quota

HERE = os.path.dirname(os.path.abspath(__file__))
INSTANCE = os.environ.get("MVP_INSTANCE", "concurrency")
COMPOSE = ["docker", "compose", "-p", f"newapi-{INSTANCE}", "--env-file", f"{HERE}/.env.{INSTANCE}",
           "-f", f"{HERE}/docker-compose.yml"]
MODEL_RATIO = 1
QUOTA_PER_CALL = MODEL_RATIO * (1000 + 500 * 2)


def compose_exec(*args):
    return subprocess.run(COMPOSE + ["exec", "-T", *args], capture_output=True, text=True)


def psql(sql):
    return compose_exec("postgres", "psql", "-U", "newapi", "-d", "newapi", "-At", "-F", "\t", "-c", sql).stdout.strip()


def mock_run(run_id):
    out = compose_exec("new-api", "wget", "-qO-", f"http://mock-upstream:8080/_stats/{run_id}")
    if out.returncode:
        return None
    stats = json.loads(out.stdout)
    return {"outcome": stats["outcome"], "content_sent": len(stats["content_sent_at"]),
            "received_at": stats["received_at"]}


def sse(base, key, run_id, chunks, interval, first=300):
    target = urllib.parse.urlsplit(base)
    body = json.dumps({"model": "mock-chat", "stream": True, "stream_options": {"include_usage": True},
                       "messages": [{"role": "user", "content":
                                     f"并发测试 [run:{run_id}] [chunks:{chunks}] [interval:{interval}] [first:{first}]"}]})
    result = {"run": run_id, "chunks": chunks, "interval_ms": interval, "contents": [], "done": False,
              "finish": None, "usage": None, "error": None}
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=120)
    result["t_start"] = time.time()
    conn.request("POST", "/v1/chat/completions", body=body,
                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    response = conn.getresponse()
    result["status"] = response.status
    if response.status != 200:
        result["error"] = response.read()[:200].decode(errors="replace")
        result["t_end"] = time.time()
        conn.close()
        return result
    while True:
        line = response.readline()
        if not line:
            break
        line = line.decode().strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            result["done"] = True
            continue
        event = json.loads(data)
        if event.get("usage"):
            result["usage"] = [event["usage"]["prompt_tokens"], event["usage"]["completion_tokens"]]
        for choice in event.get("choices") or []:
            if (choice.get("delta") or {}).get("content"):
                result["contents"].append((time.time(), choice["delta"]["content"]))
            result["finish"] = choice.get("finish_reason") or result["finish"]
    result["t_end"] = time.time()
    conn.close()
    return result


def summarize(result):
    contents = result.pop("contents")
    texts = [text for _, text in contents]
    times = [t for t, _ in contents]
    gaps = [b - a for a, b in zip(times, times[1:])]
    summary = {k: v for k, v in result.items() if k not in ("t_start", "t_end")}
    summary.update({
        "content_events": len(texts),
        "content_intact": texts == [f"tok{i} " for i in range(result["chunks"])],
        "ttft_ms": round((times[0] - result["t_start"]) * 1000) if times else None,
        "max_gap_ms": round(max(gaps) * 1000) if gaps else None,
        "duration_s": round(result["t_end"] - result["t_start"], 2),
        "mock": mock_run(result["run"]),
    })
    return summary


def run_parallel(base, key, runs):
    results = [None] * len(runs)
    barrier = threading.Barrier(len(runs))

    def worker(i, spec):
        barrier.wait()
        if spec.get("delay"):
            time.sleep(spec["delay"])
        results[i] = sse(base, key, spec["run"], spec["chunks"], spec["interval"])

    threads = [threading.Thread(target=worker, args=(i, spec)) for i, spec in enumerate(runs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def overlap(results):
    ok = [r for r in results if r["status"] == 200]
    if len(ok) < 2:
        return None
    latest_start, earliest_end = max(r["t_start"] for r in ok), min(r["t_end"] for r in ok)
    return {"all_overlapping": latest_start < earliest_end, "shared_window_s": round(earliest_end - latest_start, 2),
            "span_s": round(max(r["t_end"] for r in ok) - min(r["t_start"] for r in ok), 2)}


class Ledger:
    def __init__(self, site, access, user_id):
        self.site, self.access, self.user_id = site, access, user_id
        self.mark()

    def mark(self):
        self.balance = self_quota(self.site, self.access)[0]
        self.max_log = int(psql("SELECT COALESCE(MAX(id), 0) FROM logs") or 0)

    def delta(self):
        time.sleep(1.5)
        balance = self_quota(self.site, self.access)[0]
        rows = psql(f"SELECT type, quota FROM logs WHERE id > {self.max_log} AND user_id = {self.user_id}").splitlines()
        consume = [int(q) for t, q in (row.split("\t") for row in rows) if t == "2"]
        result = {"charged": self.balance - balance, "consume_logs": len(consume), "consume_log_sum": sum(consume),
                  "other_logs": len(rows) - len(consume)}
        self.mark()
        return result


def main():
    if len(sys.argv) < 3 or sys.argv[2] != "--claim-setup":
        sys.exit("usage: concurrency.py <envoy url> --claim-setup   (completes first-time setup!)")
    site = Site(sys.argv[1])
    report = {}

    def record(name, value):
        report[name] = value
        print(name, json.dumps(value, ensure_ascii=False))

    admin_user, admin_pass = "adm" + secrets.token_hex(3), secrets.token_urlsafe(18) + "Aa1!"
    need(not site.call("GET", "/api/setup")["data"]["root_init"], "instance must be uninitialized")
    result = site.call("POST", "/api/setup", {"username": admin_user, "password": admin_pass,
                                              "confirmPassword": admin_pass, "SelfUseModeEnabled": False,
                                              "DemoSiteEnabled": False})
    need(result.get("success"), "setup", result.get("message"))
    admin = site.login(admin_user, admin_pass)
    result = site.call("PUT", "/api/option/", {"key": "ModelRatio", "value": json.dumps({"mock-chat": MODEL_RATIO})},
                       bearer=admin)
    need(result.get("success"), "set ModelRatio", result.get("message"))
    user, password = "cc" + secrets.token_hex(3), secrets.token_urlsafe(18) + "Aa1!"
    need(site.call("POST", "/api/user/register", {"username": user, "password": password,
                                                  "password2": password}).get("success"), "register")
    user_id = int(psql(f"SELECT id FROM users WHERE username='{user}'"))
    result = site.call("POST", "/api/user/manage", {"id": user_id, "action": "add_quota", "mode": "add",
                                                    "value": 60 * QUOTA_PER_CALL}, bearer=admin)
    need(result.get("success"), "add_quota", result.get("message"))
    access = site.login(user, password)
    need(site.call("POST", "/api/token/", {"name": "concurrency", "expired_time": -1, "unlimited_quota": True,
                                           "remain_quota": 0}, bearer=access).get("success"), "create key")
    items = site.call("GET", "/api/token/?p=1&size=10", bearer=access)["data"]
    items = items["items"] if isinstance(items, dict) else items
    key = site.call("POST", f"/api/token/{items[0]['id']}/key", bearer=access)["data"]["key"]
    key = key if key.startswith("sk-") else "sk-" + key
    ledger = Ledger(site, access, user_id)
    record("setup", {"user_role": 1, "funded_quota": 60 * QUOTA_PER_CALL, "quota_per_call": QUOTA_PER_CALL})

    for label, count, chunks, interval in (("c1", 1, 20, 100), ("c5", 5, 20, 100), ("c10", 10, 40, 400)):
        runs = [{"run": f"{label}-{i}-{secrets.token_hex(2)}", "chunks": chunks, "interval": interval}
                for i in range(count)]
        results = run_parallel(site.base, key, runs)
        shared = overlap(results)
        streams = [summarize(r) for r in results]
        record(f"concurrency_{label}", {
            "streams": count, "overlap": shared,
            "ok": sum(s["status"] == 200 and s["done"] and s["finish"] == "stop" for s in streams),
            "intact": sum(s["content_intact"] for s in streams),
            "ttft_ms": [min(s["ttft_ms"] for s in streams), max(s["ttft_ms"] for s in streams)],
            "max_gap_ms": max(s["max_gap_ms"] for s in streams), "expected_gap_ms": interval,
            "duration_s": [min(s["duration_s"] for s in streams), max(s["duration_s"] for s in streams)],
            "mock_completed": sum((s["mock"] or {}).get("outcome") == "completed" for s in streams),
            "accounting": ledger.delta(), "expected_charge": count * QUOTA_PER_CALL})

    def set_limits(total, success):
        for option, value in (("ModelRequestRateLimitDurationMinutes", "1"), ("ModelRequestRateLimitCount", str(total)),
                              ("ModelRequestRateLimitSuccessCount", str(success)),
                              ("ModelRequestRateLimitEnabled", "true")):
            result = site.call("PUT", "/api/option/", {"key": option, "value": value}, bearer=admin)
            need(result.get("success"), "set " + option, result.get("message"))

    def outcome(results):
        rows = []
        for r in results:
            s = summarize(r)
            rows.append({"run": s["run"].split("-")[0] + "-" + s["run"].split("-")[1], "status": s["status"],
                         "done": s["done"], "intact": s["content_intact"], "error": (s["error"] or "")[:110],
                         "reached_mock": s["mock"] is not None})
        return rows

    # Total request count: 4 per minute, refilled one at a time (every 15 s).
    set_limits(4, 0)
    runs = [{"run": f"rt-{i}-{secrets.token_hex(2)}", "chunks": 20, "interval": 150, "delay": 0 if i < 4 else 0.8}
            for i in range(6)]
    results = run_parallel(site.base, key, runs)
    rejected_at = time.time()
    record("rate_total_4_per_min", {"requests": outcome(results), "accounting": ledger.delta()})
    probes = []
    for wait_until in (1, 16, 16.5):
        time.sleep(max(0, rejected_at + wait_until - time.time()))
        result = sse(site.base, key, f"rtp-{wait_until}-{secrets.token_hex(2)}", 3, 50)
        probes.append({"after_s": wait_until, **outcome([result])[0]})
    record("rate_total_recovery", {"probes": probes, "accounting": ledger.delta()})

    # Successful request count: 3 per minute, counted only when a request finishes.
    time.sleep(max(0, rejected_at + 61 - time.time()))
    set_limits(0, 3)
    runs = [{"run": f"rs-{i}-{secrets.token_hex(2)}", "chunks": 20, "interval": 300, "delay": 0 if i < 5 else 2}
            for i in range(6)]
    results = run_parallel(site.base, key, runs)
    finished_at = time.time()
    record("rate_success_3_per_min_concurrent", {"requests": outcome(results), "overlap": overlap(results),
                                                  "accounting": ledger.delta()})
    after = sse(site.base, key, f"rsa-0-{secrets.token_hex(2)}", 3, 50)
    record("rate_success_after_streams_finished", {"request": outcome([after])[0], "accounting": ledger.delta()})
    time.sleep(max(0, finished_at + 61 - time.time()))
    recovered = sse(site.base, key, f"rsr-0-{secrets.token_hex(2)}", 3, 50)
    record("rate_success_after_window", {"request": outcome([recovered])[0], "accounting": ledger.delta()})

    with open(os.path.join(HERE, "concurrency-result.json"), "w") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=1)
    print("wrote concurrency-result.json")


if __name__ == "__main__":
    main()

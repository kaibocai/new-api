"""API-level self-test for a *throwaway* local MVP instance (stdlib only).

It completes first-time setup with SELFTEST_USER / SELFTEST_PASS from the
environment (never printed), so only run it against an instance you will
destroy, e.g.:
  MVP_INSTANCE=selftest MVP_PORT=18081 ./mvp.sh up
  SELFTEST_USER=... SELFTEST_PASS=... python3 selftest.py http://127.0.0.1:18081 --claim-setup
  MVP_INSTANCE=selftest ./mvp.sh destroy
Every request goes through the Envoy entry given as the URL.
"""

import http.client
import json
import os
import sys
import time
import urllib.parse
import urllib.request

PROMPT = "你好，请简单介绍一下你自己"


def call(base, method, path, body=None, bearer=None):
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def check(condition, label, detail=""):
    print(("PASS " if condition else "FAIL ") + label + (f" — {detail}" if detail else ""))
    if not condition:
        sys.exit(1)


def stream_chat(base, key):
    target = urllib.parse.urlsplit(base)
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=60)
    body = json.dumps({"model": "mock-chat", "stream": True,
                       "messages": [{"role": "user", "content": PROMPT}]})
    t0 = time.time()
    conn.request("POST", "/v1/chat/completions", body=body,
                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    response = conn.getresponse()
    content_times, text, done = [], "", False
    while True:
        line = response.readline()
        if not line:
            break
        line = line.decode().strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            done = True
            continue
        event = json.loads(data)
        for choice in event.get("choices") or []:
            piece = (choice.get("delta") or {}).get("content")
            if piece:
                content_times.append(time.time() - t0)
                text += piece
    conn.close()
    return response.status, response.getheader("Content-Type"), content_times, text, done


def main():
    if len(sys.argv) < 3 or sys.argv[2] != "--claim-setup":
        sys.exit("usage: selftest.py <envoy url> --claim-setup   (completes first-time setup!)")
    base = sys.argv[1].rstrip("/")
    user, password = os.environ["SELFTEST_USER"], os.environ["SELFTEST_PASS"]

    with urllib.request.urlopen(base + "/", timeout=10) as response:
        html = response.read().decode()
    check(response.status == 200 and "<script" in html and "use frontend dev server" not in html,
          "full web console HTML served via Envoy", f"{len(html)} bytes")

    setup = call(base, "GET", "/api/setup")["data"]
    check(not setup["root_init"], "instance not yet initialized")
    result = call(base, "POST", "/api/setup", {"username": user, "password": password, "confirmPassword": password,
                                               "SelfUseModeEnabled": False, "DemoSiteEnabled": False})
    check(result["success"], "first-time setup", result.get("message", ""))

    login = call(base, "POST", "/api/user/login", {"username": user, "password": password})
    check(login["success"], "admin login")
    access = login["data"]["access_token"]

    before = call(base, "GET", "/api/user/self", bearer=access)["data"]
    check(before["quota"] > 0, "admin has test quota", f"quota={before['quota']}")

    created = call(base, "POST", "/api/token/", {"name": "selftest-key", "remain_quota": 0, "unlimited_quota": True,
                                                 "expired_time": -1}, bearer=access)
    check(created["success"], "create API key", created.get("message", ""))
    tokens = call(base, "GET", "/api/token/?p=1&size=10", bearer=access)["data"]
    items = tokens["items"] if isinstance(tokens, dict) else tokens
    token_id = next(t["id"] for t in items if t["name"] == "selftest-key")
    key = call(base, "POST", f"/api/token/{token_id}/key", bearer=access)["data"]["key"]
    key = key if key.startswith("sk-") else "sk-" + key

    status, content_type, times, text, done = stream_chat(base, key)
    check(status == 200 and "text/event-stream" in (content_type or ""), "SSE response via Envoy", content_type)
    check(len(times) >= 5, "incremental content events", f"{len(times)} events")
    spread = times[-1] - times[0]
    check(spread > 1.0, "content spread over time (not buffered to the end)",
          f"first {times[0]*1000:.0f} ms, last {times[-1]*1000:.0f} ms")
    check(done and text.startswith("【模拟输出，非真实推理】"), "complete simulated reply with [DONE]", text[:40] + "…")

    time.sleep(2)
    after = call(base, "GET", "/api/user/self", bearer=access)["data"]
    logs = call(base, "GET", "/api/log/self?p=1&page_size=10&type=2", bearer=access)["data"]
    log_items = logs["items"] if isinstance(logs, dict) else logs
    consumed = [log for log in log_items if log.get("model_name") == "mock-chat"]
    check(len(consumed) == 1, "one usage log for mock-chat")
    log = consumed[0]
    expected = 500 * (log["prompt_tokens"] + 2 * log["completion_tokens"])
    print(f"     log: prompt={log['prompt_tokens']} completion={log['completion_tokens']} "
          f"quota={log['quota']} token={log.get('token_name')}")
    check(log["quota"] == expected, "charge = 500 × (prompt + 2 × completion) (seeded demo prices)",
          f"{log['quota']} == {expected}")
    delta = before["quota"] - after["quota"]
    check(delta == log["quota"], "balance decreased by the logged charge",
          f"{before['quota']} → {after['quota']} (−{delta})")
    print("ALL PASS")


if __name__ == "__main__":
    main()

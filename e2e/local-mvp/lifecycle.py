"""Customer lifecycle check for a *throwaway* local MVP instance.

Completes first-time setup with a random test administrator, confirms the
compliance terms (needed for redemption codes), registers two customers and
walks them through zero balance, redemption, one real streaming call to the
local Ollama qwen3.5:9b, key limits, running out of balance and recovery.
All accounts, passwords, codes and keys are random, kept in memory only and
never printed. Only run it against an instance you will destroy:

  MVP_INSTANCE=lifecycle MVP_PORT=18082 ./mvp.sh up && MVP_INSTANCE=lifecycle ./mvp.sh ollama
  <pip install openai>  python3 lifecycle.py http://127.0.0.1:18082 --claim-setup
  MVP_INSTANCE=lifecycle ./mvp.sh destroy

Upstream evidence: the mock's chat-request counter (read inside the compose
network) and the number of POST "/api/chat" lines in the Ollama access log
(OLLAMA_LOG, default ~/.ollama-serve.log; ollama.sh start logs to
~/.ollama/serve.log). Both assume nothing else uses them during the run.
"""

import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request

from openai import APIStatusError, OpenAI

QUOTA_PER_USD = 500_000
PRICES = {"qwen3.5:9b": (5, 2), "mock-chat": (500, 2)}  # model ratio, completion ratio (seed*.sql)
MOCK_PROMPT = "生命周期测试"
QWEN_PROMPT = "用一句话介绍一下杭州。"


def usd(quota):
    return f"${quota / QUOTA_PER_USD:.6f}"


class Site:
    def __init__(self, base):
        self.base = base.rstrip("/")

    def call(self, method, path, body=None, bearer=None):
        headers = {"Content-Type": "application/json"}
        if bearer:
            headers["Authorization"] = "Bearer " + bearer
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            return {"success": False, "http_status": error.code, "message": error.read()[:200].decode(errors="replace")}

    def login(self, user, password):
        result = self.call("POST", "/api/user/login", {"username": user, "password": password})
        need(result.get("success"), "login", result.get("message"))
        return result["data"]["access_token"]


def need(condition, label, detail=""):
    if not condition:
        sys.exit(f"STOP {label}: {detail}")


def mock_requests():
    instance = os.environ.get("MVP_INSTANCE", "lifecycle")
    here = os.path.dirname(os.path.abspath(__file__))
    out = subprocess.run(["docker", "compose", "-p", f"newapi-{instance}", "--env-file", f"{here}/.env.{instance}",
                          "-f", f"{here}/docker-compose.yml", "exec", "-T", "new-api", "wget", "-qO-",
                          "http://mock-upstream:8080/_stats/chat"], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)["requests"]


def ollama_chats():
    path = os.path.expanduser(os.environ.get("OLLAMA_LOG", "~/.ollama-serve.log"))
    with open(path, errors="replace") as log:
        return sum('"/api/chat"' in line for line in log)


def upstream():
    return {"mock": mock_requests(), "ollama": ollama_chats()}


def stream(site, key, model, prompt, max_tokens=None):
    client = OpenAI(base_url=site.base + "/v1", api_key=key, max_retries=0)
    t0, times, text, finish, usage = time.time(), [], "", None, None
    try:
        chunks = client.chat.completions.create(model=model, messages=[{"role": "user", "content": prompt}],
                                                stream=True, stream_options={"include_usage": True},
                                                **({"max_tokens": max_tokens} if max_tokens else {}))
        for chunk in chunks:
            for choice in chunk.choices:
                if choice.delta.content:
                    times.append(time.time() - t0)
                    text += choice.delta.content
                finish = choice.finish_reason or finish
            if chunk.usage:
                usage = (chunk.usage.prompt_tokens, chunk.usage.completion_tokens)
    except APIStatusError as error:
        message = error.body.get("message") if isinstance(error.body, dict) else str(error.body)
        return {"ok": False, "status": error.status_code, "error": (message or "")[:160]}
    return {"ok": True, "events": len(times), "first_s": round(times[0], 2) if times else None,
            "last_s": round(times[-1], 2) if times else None, "finish": finish, "usage": usage, "text": text}


def expected(model, usage):
    ratio, completion = PRICES[model]
    return round((usage[0] + usage[1] * completion) * ratio)


def self_quota(site, access):
    data = site.call("GET", "/api/user/self", bearer=access)["data"]
    return data["quota"], data["used_quota"]


def logs(site, access):
    data = site.call("GET", "/api/log/self?p=1&page_size=100&type=2", bearer=access)["data"]
    return data["items"] if isinstance(data, dict) else data


def create_key(site, access, name, remain=None):
    body = {"name": name, "expired_time": -1, "unlimited_quota": remain is None, "remain_quota": remain or 0}
    result = site.call("POST", "/api/token/", body, bearer=access)
    need(result.get("success"), "create key " + name, result.get("message"))
    items = site.call("GET", "/api/token/?p=1&size=50", bearer=access)["data"]
    items = items["items"] if isinstance(items, dict) else items
    token = next(t for t in items if t["name"] == name)
    key = site.call("POST", f"/api/token/{token['id']}/key", bearer=access)["data"]["key"]
    return token["id"], key if key.startswith("sk-") else "sk-" + key


def key_state(site, access, token_id):
    data = site.call("GET", f"/api/token/{token_id}", bearer=access)["data"]
    return {"remain": data["remain_quota"], "used": data["used_quota"], "unlimited": data["unlimited_quota"]}


def main():
    if len(sys.argv) < 3 or sys.argv[2] != "--claim-setup":
        sys.exit("usage: lifecycle.py <envoy url> --claim-setup   (completes first-time setup!)")
    site = Site(sys.argv[1])
    report = {}

    def record(name, **values):
        report[name] = values
        print(name, json.dumps(values, ensure_ascii=False))

    admin_user, admin_pass = "adm" + secrets.token_hex(3), secrets.token_urlsafe(18) + "Aa1!"
    need(not site.call("GET", "/api/setup")["data"]["root_init"], "instance must be uninitialized")
    result = site.call("POST", "/api/setup", {"username": admin_user, "password": admin_pass,
                                              "confirmPassword": admin_pass, "SelfUseModeEnabled": False,
                                              "DemoSiteEnabled": False})
    need(result.get("success"), "setup", result.get("message"))
    admin = site.login(admin_user, admin_pass)
    result = site.call("POST", "/api/option/payment_compliance", {"confirmed": True}, bearer=admin)
    record("00_admin_compliance_confirmed", success=result.get("success"), message=result.get("message", ""))
    need(result.get("success"), "compliance")

    customers = {}
    for label in ("A", "B"):
        user, password = "cust" + secrets.token_hex(3), secrets.token_urlsafe(18) + "Aa1!"
        result = site.call("POST", "/api/user/register", {"username": user, "password": password, "password2": password})
        need(result.get("success"), "register " + label, result.get("message"))
        access = site.login(user, password)
        me = site.call("GET", "/api/user/self", bearer=access)["data"]
        customers[label] = access
        record(f"01_register_{label}", role=me["role"], group=me["group"], quota=me["quota"], used=me["used_quota"])
    a, b = customers["A"], customers["B"]

    a_key_id, a_key = create_key(site, a, "a-main")
    for model in ("qwen3.5:9b", "mock-chat"):
        before = upstream()
        result = stream(site, a_key, model, MOCK_PROMPT)
        after = upstream()
        record(f"02_zero_balance_{model}", result=result, balance=self_quota(site, a),
               upstream_delta={k: after[k] - before[k] for k in after}, logs=len(logs(site, a)))

    codes = {}
    for name, quota, count in (("A-1usd", QUOTA_PER_USD, 1), ("B-small", 50_000, 2)):
        result = site.call("POST", "/api/redemption/", {"name": name, "quota": quota, "count": count, "expired_time": 0},
                           bearer=admin)
        need(result.get("success"), "create codes " + name, result.get("message"))
        codes[name] = result["data"]
    record("03_codes_created", A=f"1 × {usd(QUOTA_PER_USD)}", B=f"2 × {usd(50_000)}")

    first = site.call("POST", "/api/user/topup", {"key": codes["A-1usd"][0]}, bearer=a)
    after_first = self_quota(site, a)
    second = site.call("POST", "/api/user/topup", {"key": codes["A-1usd"][0]}, bearer=a)
    record("04_A_redeem_once_then_again", first={"success": first.get("success"), "credited": first.get("data")},
           balance_after_first=after_first,
           second={"success": second.get("success"), "message": second.get("message")},
           balance_after_second=self_quota(site, a))

    before_q, before_up = self_quota(site, a), upstream()
    result = stream(site, a_key, "qwen3.5:9b", QWEN_PROMPT, max_tokens=64)
    time.sleep(2)
    after_q, after_up = self_quota(site, a), upstream()
    log = next((entry for entry in logs(site, a) if entry["model_name"] == "qwen3.5:9b"), {})
    other = json.loads(log.get("other") or "{}")
    record("05_A_qwen_sdk_stream", result={k: v for k, v in result.items() if k != "text"},
           text_head=result.get("text", "")[:40],
           expected=expected("qwen3.5:9b", result["usage"]) if result.get("usage") else None,
           log={"quota": log.get("quota"), "prompt": log.get("prompt_tokens"), "completion": log.get("completion_tokens"),
                "usage_billing_path": other.get("usage_billing_path")},
           balance=[before_q[0], after_q[0], before_q[0] - after_q[0]],
           key=key_state(site, a, a_key_id), upstream_delta={k: after_up[k] - before_up[k] for k in after_up})

    for name, remain in (("a-limit-1k", 1_000), ("a-limit-10k", 10_000)):
        key_id, key = create_key(site, a, name, remain)
        for attempt in (1, 2):
            before_q, before_up = self_quota(site, a), upstream()
            result = stream(site, key, "mock-chat", MOCK_PROMPT)
            time.sleep(1)
            after_q, after_up = self_quota(site, a), upstream()
            record(f"06_A_key_{name}_call{attempt}", result={k: v for k, v in result.items() if k != "text"},
                   charged=before_q[0] - after_q[0], balance_after=after_q[0], key=key_state(site, a, key_id),
                   upstream_delta={k: after_up[k] - before_up[k] for k in after_up})

    result = site.call("POST", "/api/user/topup", {"key": codes["B-small"][0]}, bearer=b)
    record("07_B_redeem_small", success=result.get("success"), credited=result.get("data"), balance=self_quota(site, b))
    b_key_id, b_key = create_key(site, b, "b-main")
    for attempt in range(1, 5):
        before_q, before_up = self_quota(site, b), upstream()
        result = stream(site, b_key, "mock-chat", MOCK_PROMPT)
        time.sleep(1)
        after_q, after_up = self_quota(site, b), upstream()
        record(f"08_B_drain_call{attempt}", result={k: v for k, v in result.items() if k != "text"},
               charged=before_q[0] - after_q[0], balance_after=after_q[0],
               upstream_delta={k: after_up[k] - before_up[k] for k in after_up})
        if not result["ok"]:
            break

    result = site.call("POST", "/api/user/topup", {"key": codes["B-small"][1]}, bearer=b)
    balance = self_quota(site, b)
    before_up = upstream()
    call = stream(site, b_key, "mock-chat", MOCK_PROMPT)
    time.sleep(1)
    after_up = upstream()
    record("09_B_redeem_again_same_key", redeem={"success": result.get("success"), "credited": result.get("data")},
           balance_after_redeem=balance, call={k: v for k, v in call.items() if k != "text"},
           balance_after_call=self_quota(site, b), upstream_delta={k: after_up[k] - before_up[k] for k in after_up})

    summary = {}
    for label, access in customers.items():
        entries = logs(site, access)
        quota, used = self_quota(site, access)
        summary[label] = {"balance": quota, "used": used, "logs": len(entries),
                          "log_sum": sum(entry["quota"] for entry in entries),
                          "log_users": sorted({entry.get("username") for entry in entries})}
    summary["A_and_B_log_users_disjoint"] = not set(summary["A"]["log_users"]) & set(summary["B"]["log_users"])
    record("10_isolation", **summary)

    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lifecycle-result.json")
    with open(out, "w") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=1)
    print("wrote", out)


if __name__ == "__main__":
    main()

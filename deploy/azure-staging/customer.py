"""Test customer for the Azure staging site, using only normal user flows.

  python3 customer.py <https://host> register   # sign up; prints username, id, balance
  python3 customer.py <https://host> key USD     # create a key limited to USD
  python3 customer.py <https://host> sdk         # one OpenAI SDK stream + accounting check

The password, session and key are kept in .local/test-customer.json (mode 600)
and never printed. Credit is added by the site administrator in the console;
this script never uses administrator credentials. Needs the `openai` package.
"""

import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request

from openai import OpenAI

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, ".local", "test-customer.json")
QUOTA_PER_USD = 500_000
MODEL = "mock-chat"
MODEL_RATIO, COMPLETION_RATIO = 500, 2  # e2e/local-mvp/seed.sql
PROMPT = "你好，这是 staging 客户端到端测试。"


def call(base, method, path, body=None, bearer=None, user_id=None):
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    if user_id is not None:
        headers["New-Api-User"] = str(user_id)
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        return {"success": False, "http_status": error.code, "message": error.read()[:200].decode(errors="replace")}


def need(condition, label, detail=""):
    if not condition:
        sys.exit(f"STOP {label}: {detail}")


def load():
    with open(STATE) as f:
        return json.load(f)


def save(state):
    state = {k: v for k, v in state.items() if not k.startswith("_")}
    os.makedirs(os.path.dirname(STATE), mode=0o700, exist_ok=True)
    fd = os.open(STATE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)


def access_token(base, state):
    if not state.get("_access"):
        result = call(base, "POST", "/api/user/login", {"username": state["username"], "password": state["password"]})
        need(result.get("success"), "login", result.get("message"))
        state["_access"], state["user_id"] = result["data"]["access_token"], result["data"]["user"]["id"]
    return state["_access"]


def me(base, state):
    data = call(base, "GET", "/api/user/self", bearer=access_token(base, state), user_id=state["user_id"])
    need(data.get("success"), "self", data.get("message"))
    return data["data"]


def logs(base, state):
    data = call(base, "GET", "/api/log/self?p=1&page_size=20&type=2", bearer=access_token(base, state),
                user_id=state["user_id"])
    need(data.get("success"), "logs", data.get("message"))
    items = data["data"]
    return items["items"] if isinstance(items, dict) else items


def register(base):
    need(not os.path.exists(STATE), "register", f"{STATE} already exists")
    state = {"username": "stgtest" + secrets.token_hex(3), "password": secrets.token_urlsafe(18) + "Aa1!"}
    result = call(base, "POST", "/api/user/register",
                  {"username": state["username"], "password": state["password"], "password2": state["password"]})
    need(result.get("success"), "register", result.get("message"))
    save(state)
    user = me(base, state)
    print(json.dumps({"username": user["username"], "id": user["id"], "role": user["role"], "group": user["group"],
                      "quota": user["quota"], "used_quota": user["used_quota"]}))


def create_key(base, usd):
    state = load()
    need("key" not in state, "key", "a key was already created")
    access = access_token(base, state)
    quota = int(float(usd) * QUOTA_PER_USD)
    result = call(base, "POST", "/api/token/", {"name": "staging-e2e", "expired_time": -1, "unlimited_quota": False,
                                                "remain_quota": quota}, bearer=access, user_id=state["user_id"])
    need(result.get("success"), "create key", result.get("message"))
    items = call(base, "GET", "/api/token/?p=1&size=10", bearer=access, user_id=state["user_id"])["data"]
    items = items["items"] if isinstance(items, dict) else items
    token = next(t for t in items if t["name"] == "staging-e2e")
    key = call(base, "POST", f"/api/token/{token['id']}/key", bearer=access, user_id=state["user_id"])["data"]["key"]
    state["key"], state["token_id"] = (key if key.startswith("sk-") else "sk-" + key), token["id"]
    save(state)
    print(json.dumps({"token_id": token["id"], "remain_quota": quota, "unlimited": False}))


def token_remaining(base, state):
    data = call(base, "GET", f"/api/token/{state['token_id']}", bearer=access_token(base, state),
                user_id=state["user_id"])["data"]
    return data["remain_quota"], data["used_quota"]


def sdk(base):
    state = load()
    before, token_before = me(base, state), token_remaining(base, state)
    seen = {log["id"] for log in logs(base, state)}
    client = OpenAI(base_url=base + "/v1", api_key=state["key"], max_retries=0)
    t0, times, text, finish, usage, chunks = time.time(), [], "", None, None, 0
    for chunk in client.chat.completions.create(model=MODEL, messages=[{"role": "user", "content": PROMPT}],
                                                stream=True, stream_options={"include_usage": True}):
        chunks += 1
        for choice in chunk.choices:
            if choice.delta.content:
                times.append(time.time() - t0)
                text += choice.delta.content
            finish = choice.finish_reason or finish
        if chunk.usage:
            usage = (chunk.usage.prompt_tokens, chunk.usage.completion_tokens)
    time.sleep(2)
    after, token_after = me(base, state), token_remaining(base, state)
    new = [log for log in logs(base, state) if log["id"] not in seen]
    expected = round((usage[0] + usage[1] * COMPLETION_RATIO) * MODEL_RATIO) if usage else None
    print(json.dumps({
        "stream": {"sdk_chunks": chunks, "content_events": len(times), "first_content_s": round(times[0], 3),
                   "last_content_s": round(times[-1], 3), "finish": finish, "chars": len(text),
                   "simulated_label": text.startswith("【模拟输出，非真实推理】")},
        "usage_from_upstream": usage,
        "expected_quota": expected,
        "balance": {"before": before["quota"], "after": after["quota"], "charged": before["quota"] - after["quota"],
                    "used_quota_delta": after["used_quota"] - before["used_quota"]},
        "key": {"remain_delta": token_before[0] - token_after[0], "used_delta": token_after[1] - token_before[1]},
        "consume_logs": [{"model": log["model_name"], "quota": log["quota"], "prompt": log["prompt_tokens"],
                          "completion": log["completion_tokens"], "is_stream": log.get("is_stream")} for log in new],
    }, ensure_ascii=False))


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    site, action = sys.argv[1].rstrip("/"), sys.argv[2]
    if action == "register":
        register(site)
    elif action == "key":
        create_key(site, sys.argv[3])
    elif action == "sdk":
        sdk(site)
    else:
        sys.exit(__doc__)

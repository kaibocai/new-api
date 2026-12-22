"""Primary/backup failover demo for a *throwaway* local MVP instance.

Completes first-time setup with a random test administrator, registers a
test user, funds it with the administrator's normal "add quota" action and
streams the demo model mock-failover through Envoy with the official OpenAI
SDK while switching faults on the two demo mocks. Accounts, passwords and keys
are random, kept in memory only and never printed. Run it only on an instance
you will destroy (it claims first-time setup):

  MVP_INSTANCE=failover MVP_PORT=18083 ./mvp.sh up && MVP_INSTANCE=failover ./mvp.sh failover
  sleep 65   # New API loads channels, prices and RetryTimes every 60 s
  MVP_INSTANCE=failover python3 failover.py http://127.0.0.1:18083 --claim-setup
  MVP_INSTANCE=failover ./mvp.sh destroy

Upstream evidence is each mock's request counter; channel and charge evidence
comes from New API's logs table (read with psql inside the compose project).
"""

import json
import os
import secrets
import subprocess
import sys
import time

from openai import APIStatusError, OpenAI

from lifecycle import Site, need, self_quota

HERE = os.path.dirname(os.path.abspath(__file__))
INSTANCE = os.environ.get("MVP_INSTANCE", "failover")
COMPOSE = ["docker", "compose", "-p", f"newapi-{INSTANCE}", "--env-file", f"{HERE}/.env.{INSTANCE}",
           "-f", f"{HERE}/docker-compose.yml", "--profile", "failover"]
MODEL = "mock-failover"
PROMPT = "故障切换演示"


def compose_exec(*args):
    return subprocess.run(COMPOSE + ["exec", "-T", *args], capture_output=True, text=True, check=True).stdout.strip()


def mock(name, path):
    return json.loads(compose_exec("new-api", "wget", "-qO-", f"http://mock-{name}:8080{path}"))


def psql(sql):
    return compose_exec("postgres", "psql", "-U", "newapi", "-d", "newapi", "-At", "-F", "\t", "-c", sql)


def counters():
    return {name: mock(name, "/_stats/chat")["requests"] for name in ("primary", "backup")}


def stream(site, key):
    client = OpenAI(base_url=site.base + "/v1", api_key=key, max_retries=0)
    t0, events, text, finish, usage = time.time(), 0, "", None, None
    first = None
    try:
        for chunk in client.chat.completions.create(model=MODEL, messages=[{"role": "user", "content": PROMPT}],
                                                    stream=True, stream_options={"include_usage": True}):
            for choice in chunk.choices:
                if choice.delta.content:
                    events += 1
                    first = first or round(time.time() - t0, 2)
                    text += choice.delta.content
                finish = choice.finish_reason or finish
            if chunk.usage:
                usage = [chunk.usage.prompt_tokens, chunk.usage.completion_tokens]
    except APIStatusError as error:
        message = error.body.get("message") if isinstance(error.body, dict) else str(error.body)
        return {"ok": False, "status": error.status_code, "error": (message or "")[:140]}
    served_by = text[1:text.index(" ·")] if text.startswith("【mock-") else None
    return {"ok": True, "served_by": served_by, "events": events, "first_s": first, "finish": finish, "usage": usage}


def main():
    if len(sys.argv) < 3 or sys.argv[2] != "--claim-setup":
        sys.exit("usage: failover.py <envoy url> --claim-setup   (completes first-time setup!)")
    site = Site(sys.argv[1])
    report = []

    admin_user, admin_pass = "adm" + secrets.token_hex(3), secrets.token_urlsafe(18) + "Aa1!"
    need(not site.call("GET", "/api/setup")["data"]["root_init"], "instance must be uninitialized")
    result = site.call("POST", "/api/setup", {"username": admin_user, "password": admin_pass,
                                              "confirmPassword": admin_pass, "SelfUseModeEnabled": False,
                                              "DemoSiteEnabled": False})
    need(result.get("success"), "setup", result.get("message"))
    admin = site.login(admin_user, admin_pass)

    user, password = "fo" + secrets.token_hex(3), secrets.token_urlsafe(18) + "Aa1!"
    result = site.call("POST", "/api/user/register", {"username": user, "password": password, "password2": password})
    need(result.get("success"), "register", result.get("message"))
    user_id = int(psql(f"SELECT id FROM users WHERE username='{user}'"))
    result = site.call("POST", "/api/user/manage", {"id": user_id, "action": "add_quota", "mode": "add",
                                                    "value": 500_000}, bearer=admin)
    need(result.get("success"), "admin add_quota", result.get("message"))
    access = site.login(user, password)
    result = site.call("POST", "/api/token/", {"name": "failover-demo", "expired_time": -1, "unlimited_quota": True,
                                               "remain_quota": 0}, bearer=access)
    need(result.get("success"), "create key", result.get("message"))
    items = site.call("GET", "/api/token/?p=1&size=10", bearer=access)["data"]
    items = items["items"] if isinstance(items, dict) else items
    key = site.call("POST", f"/api/token/{items[0]['id']}/key", bearer=access)["data"]["key"]
    key = key if key.startswith("sk-") else "sk-" + key

    channels = dict(line.split("\t")[::-1] for line in psql(
        f"SELECT c.id, c.name FROM channels c JOIN abilities a ON a.channel_id=c.id WHERE a.model='{MODEL}'").splitlines())
    channel_names = {int(v): k for k, v in channels.items()}
    retry_times = psql("SELECT value FROM options WHERE key='RetryTimes'")
    setup = {"user_role": site.call("GET", "/api/user/self", bearer=access)["data"]["role"],
             "start_balance": self_quota(site, access)[0], "retry_times": retry_times,
             "channels_for_model": sorted(channels), "models_on_site": sorted(
                 {m["model_name"] for m in site.call("GET", "/api/pricing")["data"]})}
    print("setup", json.dumps(setup, ensure_ascii=False))

    plan = [("1 正常：两边都正常", "ok", "ok", 3), ("2 主渠道输出前返回 503", "503", "ok", 2),
            ("3 主渠道恢复", "ok", "ok", 2), ("4 主渠道返回 400（不可重试）", "400", "ok", 1),
            ("5 主备都返回 503", "503", "503", 1)]
    for label, primary, backup, calls in plan:
        mock("primary", f"/_fault/{primary}")
        mock("backup", f"/_fault/{backup}")
        for attempt in range(1, calls + 1):
            max_log = int(psql("SELECT COALESCE(MAX(id), 0) FROM logs"))
            before_up, before_q = counters(), self_quota(site, access)[0]
            result = stream(site, key)
            time.sleep(1.5)
            after_up, after_q = counters(), self_quota(site, access)[0]
            rows = psql(f"SELECT type, channel_id, quota, other::jsonb->'admin_info'->>'use_channel' FROM logs "
                        f"WHERE id > {max_log} AND user_id = {user_id} ORDER BY id").splitlines()
            logs = [{"type": {"2": "consume", "5": "error"}.get(t, t), "channel": channel_names.get(int(c), c),
                     "quota": int(q), "use_channel": u} for t, c, q, u in (r.split("\t") for r in rows)]
            entry = {"scenario": label, "attempt": attempt, "fault": {"primary": primary, "backup": backup},
                     "client": result, "upstream_calls": {k: after_up[k] - before_up[k] for k in after_up},
                     "charged": before_q - after_q, "logs": logs}
            report.append(entry)
            print(json.dumps(entry, ensure_ascii=False))
    mock("primary", "/_fault/ok")
    mock("backup", "/_fault/ok")

    with open(os.path.join(HERE, "failover-result.json"), "w") as handle:
        json.dump({"setup": setup, "calls": report}, handle, ensure_ascii=False, indent=1)
    print("wrote failover-result.json")


if __name__ == "__main__":
    main()

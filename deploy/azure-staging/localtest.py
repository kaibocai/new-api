"""Local acceptance test for the cosmocai staging stack (deploy/azure-staging/app).

Runs the same compose stack, Envoy and `cosmocai` script the Azure VM uses,
on this machine, then checks the things the cloud environment depends on:
strict TLS with the private CA, the setup lock (including path tricks), the
operator unlock, SDK streaming through TLS, a stream longer than 15 s, and a
release (`cosmocai roll`) while a stream is in flight. It claims first-time
setup, so only point it at a throwaway local stack:

  export CC_PROJECT=cosmocai-localtest CC_DATA=/tmp/cosmocai-localtest \
         CC_FQDN=cosmocai-stg.localtest CC_PUBLIC_IP=127.0.0.1 CC_PUBLIC_PORT=18443 \
         CC_HTTPS_BIND=127.0.0.1:18443 CC_ENVOY_ADMIN_PORT=19901 CC_IMAGE_TAG=localtest
  ./app/cosmocai up
  python3 localtest.py            # needs the openai package
  docker compose -p cosmocai-localtest -f app/docker-compose.yml --env-file "$CC_DATA/secrets.env" down
  rm -rf "$CC_DATA"

Prints no passwords or keys; writes localtest-result.json (git-ignored).
"""

import http.client
import json
import os
import secrets
import ssl
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "e2e", "local-mvp"))

DATA = os.environ["CC_DATA"]
CA = os.path.join(DATA, "tls", "ca.pem")
os.environ["SSL_CERT_FILE"] = CA  # what the staging home page tells SDK users to do
PORT = int(os.environ.get("CC_PUBLIC_PORT", "18443"))
BASE = f"https://127.0.0.1:{PORT}"
COSMOCAI = os.path.join(HERE, "app", "cosmocai")
COMPOSE = ["docker", "compose", "-p", os.environ["CC_PROJECT"], "-f", os.path.join(HERE, "app", "docker-compose.yml"),
           "--env-file", os.path.join(DATA, "secrets.env")]

from openai import OpenAI  # noqa: E402

from lifecycle import Site, create_key, need  # noqa: E402

report = {}


def record(name, value):
    report[name] = value
    print(name, json.dumps(value, ensure_ascii=False))


def raw(method, path, body=None, context=None):
    conn = http.client.HTTPSConnection("127.0.0.1", PORT, timeout=30,
                                       context=context or ssl.create_default_context(cafile=CA))
    conn.request(method, path, body=json.dumps(body) if body is not None else None,
                 headers={"Content-Type": "application/json"})
    response = conn.getresponse()
    result = (response.status, response.getheader("location"), response.read()[:160].decode(errors="replace"))
    conn.close()
    return result


def psql(sql):
    return subprocess.run(COMPOSE + ["exec", "-T", "postgres", "psql", "-U", "newapi", "-d", "newapi", "-At", "-c", sql],
                          capture_output=True, text=True, check=True).stdout.strip()


def sdk_stream(key, content, model="mock-chat"):
    client = OpenAI(base_url=BASE + "/v1", api_key=key, max_retries=0, timeout=120)
    started, pieces, times, finish, usage = time.time(), [], [], None, None
    for chunk in client.chat.completions.create(model=model, stream=True, stream_options={"include_usage": True},
                                                messages=[{"role": "user", "content": content}]):
        if chunk.usage:
            usage = [chunk.usage.prompt_tokens, chunk.usage.completion_tokens]
        for choice in chunk.choices:
            if choice.delta.content:
                pieces.append(choice.delta.content)
                times.append(time.time() - started)
            finish = choice.finish_reason or finish
    return {"chunks": len(pieces), "text": "".join(pieces), "first_s": round(times[0], 2) if times else None,
            "last_s": round(times[-1], 2) if times else None, "finish": finish, "usage": usage,
            "duration_s": round(time.time() - started, 2)}


def main():
    site = Site(BASE)

    # 1. TLS: trusted only through the private CA; certificate names the FQDN and IP.
    plain_env = {k: v for k, v in os.environ.items() if k != "SSL_CERT_FILE"}
    check = subprocess.run(["curl", "-sS", "-o", "/dev/null", BASE + "/api/status"], env=plain_env,
                           capture_output=True, text=True)
    public_trust = "unexpectedly trusted" if check.returncode == 0 else "rejected: " + check.stderr.strip()[:90]
    record("tls", {"with_private_ca": raw("GET", "/api/status")[0], "with_public_roots": public_trust})

    # 2. Setup lock: valid setup payloads must not get through any path variant.
    admin_user, admin_pass = "stg" + secrets.token_hex(3), secrets.token_urlsafe(18) + "Aa1!"
    payload = {"username": admin_user, "password": admin_pass, "confirmPassword": admin_pass,
               "SelfUseModeEnabled": False, "DemoSiteEnabled": False}
    need(raw("GET", "/api/setup")[0] == 200, "GET /api/setup must stay open")
    variants = {}
    for path in ("/api/setup", "//api/setup", "/api/./setup", "/api/x/../setup", "/API/setup", "/api/setup/",
                 "/api/%73etup", "/api%2Fsetup", "/api/setup?x=1"):
        status, location, _ = raw("POST", path, payload)
        variants[path] = status if not location else f"{status} -> {location}"
    initialized = site.call("GET", "/api/setup")["data"]["status"]
    record("setup_locked", {"variants": variants, "initialized_after": initialized})
    need(not initialized, "setup lock was bypassed")

    # 3. Operator unlock, setup by "the user", lock again.
    subprocess.run([COSMOCAI, "unlock-setup", "5"], check=True, capture_output=True)
    result = site.call("POST", "/api/setup", payload)
    subprocess.run([COSMOCAI, "lock-setup"], check=True, capture_output=True)
    record("setup_after_unlock", {"success": result.get("success"), "relocked_post": raw("POST", "/api/setup", payload)[0],
                                  "initialized": site.call("GET", "/api/setup")["data"]["status"]})
    need(result.get("success"), "setup after unlock", result.get("message"))

    # 4. A normal user with a key; quota from the administrator (< $10, normal billing path).
    admin = site.login(admin_user, admin_pass)
    user, password = "u" + secrets.token_hex(3), secrets.token_urlsafe(18) + "Aa1!"
    need(site.call("POST", "/api/user/register", {"username": user, "password": password,
                                                  "password2": password}).get("success"), "register")
    user_id = int(psql(f"SELECT id FROM users WHERE username = '{user}'"))
    need(site.call("POST", "/api/user/manage", {"id": user_id, "action": "add_quota", "mode": "add",
                                                "value": 4_000_000}, bearer=admin).get("success"), "add quota")
    access = site.login(user, password)
    _, key = create_key(site, access, "staging-test")

    # 5. SDK streaming over TLS (SSL_CERT_FILE) and a stream longer than 15 s.
    normal = sdk_stream(key, "你好，staging")
    record("sdk_stream", {k: normal[k] for k in ("chunks", "first_s", "last_s", "finish", "usage", "duration_s")}
           | {"mock_label": normal["text"].startswith("【模拟输出")})
    long_run = sdk_stream(key, "长流 [run:long1] [chunks:40] [interval:450] [first:200]")
    record("long_stream", {k: long_run[k] for k in ("chunks", "first_s", "last_s", "finish", "usage", "duration_s")}
           | {"intact": long_run["text"] == "".join(f"tok{i} " for i in range(40))})

    # 6. Release while a 40 s stream is in flight; short requests keep coming.
    before_logs = int(psql(f"SELECT count(*) FROM logs WHERE user_id = {user_id} AND type = 2"))
    old_ids = subprocess.run(COMPOSE + ["ps", "-q", "new-api"], capture_output=True, text=True).stdout.split()
    holder = {}
    inflight = threading.Thread(target=lambda: holder.update(
        sdk_stream(key, "发布中 [run:roll1] [chunks:40] [interval:1000] [first:200]")))
    inflight.start()
    time.sleep(3)
    roll = subprocess.Popen([COSMOCAI, "roll"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    probes = []
    while roll.poll() is None:
        try:
            probes.append("ok" if sdk_stream(key, "探测")["finish"] == "stop" else "incomplete")
        except Exception as error:  # noqa: BLE001 - record any client-visible failure
            probes.append(type(error).__name__)
        time.sleep(0.5)
    roll_out = roll.stdout.read()
    inflight.join()
    new_ids = subprocess.run(COMPOSE + ["ps", "-q", "new-api"], capture_output=True, text=True).stdout.split()
    time.sleep(2)
    after_logs = int(psql(f"SELECT count(*) FROM logs WHERE user_id = {user_id} AND type = 2"))
    succeeded = probes.count("ok") + (1 if holder.get("finish") == "stop" else 0)
    record("release_roll", {
        "roll_ok": roll.returncode == 0, "replica_replaced": not set(old_ids) & set(new_ids),
        "inflight": {k: holder.get(k) for k in ("chunks", "finish", "usage", "duration_s")}
        | {"intact": holder.get("text") == "".join(f"tok{i} " for i in range(40))},
        "probes_during_roll": {"total": len(probes), "ok": probes.count("ok"),
                               "failed": sorted({p for p in probes if p != "ok"})},
        "consume_logs_added": after_logs - before_logs, "successful_requests": succeeded,
        "roll_output": [line for line in roll_out.splitlines() if "replica" in line or "roll" in line]})

    # 7. Branding seeded by `cosmocai up` (New API reloads options every 60 s).
    for _ in range(40):
        status = site.call("GET", "/api/status")["data"]
        if status.get("system_name") == "cosmocai":
            break
        time.sleep(3)
    home = site.call("GET", "/api/home_page_content")["data"]
    record("branding", {"system_name": status.get("system_name"), "logo_data_uri": status.get("logo", "").startswith("data:image/svg"),
                        "home_has_base_url": f"https://{os.environ['CC_FQDN']}:{PORT}/v1" in home,
                        "home_models": [m for m in ("mock-chat", "qwen3.5:9b") if m in home]})

    # 8. Exposure: only Envoy publishes ports, and its admin API is loopback only.
    ports = subprocess.run(["docker", "ps", "--filter", f"label=com.docker.compose.project={os.environ['CC_PROJECT']}",
                            "--format", "{{.Names}}\t{{.Ports}}"], capture_output=True, text=True).stdout
    record("published_ports", [line for line in ports.splitlines() if "->" in line])

    with open(os.path.join(HERE, "localtest-result.json"), "w") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=1)
    print("wrote localtest-result.json")


if __name__ == "__main__":
    main()

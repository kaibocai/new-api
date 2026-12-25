"""Offline validation of the roll drill (local Docker test stack only; no real deployment, no real key).

Stack: roll-drill/test (project ccdrilltest, Envoy v1.32.3 with a typical newapi cluster/retry
settings on 127.0.0.1:19950, admin 127.0.0.1:19951; fake New API with graceful SIGTERM drain).
The VM script runs through the same az-drill.sh payload, executed by /bin/sh (CCDRILL_LOCAL=1).
"""
import glob
import json
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
LB = os.path.dirname(HERE)
TEST = os.path.join(HERE, "test")
COMPOSE = ["docker", "compose", "-p", "ccdrilltest", "-f", os.path.join(TEST, "compose.yml")]
FAKE_KEY = "sk-fake-drill-test-key"
VM_ENV = {**os.environ, "DRILL_TEST": "1", "DRILL_PROJECT": "ccdrilltest", "DRILL_COMPOSE_FILE": os.path.join(TEST, "compose.yml"),
          "DRILL_ADMIN_PORT": "19951", "DRILL_DIR": "/tmp/ccdrill-test/d", "CCDRILL_LOCAL": "1"}
CLIENT_ENV = {**os.environ, "CCLB_TEST": "1", "CCLB_TEST_GATEWAY_URL": "http://127.0.0.1:19950/v1",
              "CCLB_TEST_DIRECT_URL": "http://127.0.0.1:19950/v1"}
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""), flush=True)


def az(*args, env=None):
    if args and args[0] == "arm":  # a finished drill process may still be stopping its event recorder (~1 s)
        for _ in range(20):
            if "running=no" in subprocess.run([os.path.join(HERE, "az-drill.sh"), "status"], env=VM_ENV,
                                              capture_output=True, text=True).stdout:
                break
            time.sleep(0.5)
    p = subprocess.run([os.path.join(HERE, "az-drill.sh"), *args], env=env or VM_ENV, capture_output=True, text=True, timeout=400)
    return p.returncode, p.stdout + p.stderr


def replicas():
    ids = subprocess.run(COMPOSE + ["ps", "-q", "new-api"], capture_output=True, text=True).stdout.split()
    return [subprocess.run(["docker", "inspect", "-f", "{{.Id}} {{.State.Health.Status}}", i], capture_output=True, text=True).stdout.split()
            for i in ids]


def wait_single_healthy(limit=60):
    end = time.time() + limit
    while time.time() < end:
        r = replicas()
        if len(r) == 1 and r[0][1] == "healthy":
            st = subprocess.run(["curl", "-s", "http://127.0.0.1:19951/stats?filter=cluster.newapi.membership_healthy"],
                                capture_output=True, text=True).stdout
            if "membership_healthy: 1" in st:
                return r[0][0]
        time.sleep(1)
    return None


def vm_state():
    try:
        return open("/tmp/ccdrill-test/d/state").read().strip()
    except OSError:
        return None


def wait_state(pred, limit):
    end = time.time() + limit
    while time.time() < end:
        s = vm_state()
        if s and pred(s):
            return s
        time.sleep(1)
    return vm_state()


def drive(steps, extra_env=None, limit=300):
    m, s = pty.openpty()
    p = subprocess.Popen([os.path.join(LB, "run.sh"), "--roll-drill"], stdin=s, stdout=s, stderr=s,
                         env={**CLIENT_ENV, **(extra_env or {})}, close_fds=True)
    os.close(s)
    buf = b""
    end_all = time.time() + limit

    def read_until(rx, lim=30):
        nonlocal buf
        end = time.time() + lim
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
        if text is not None:
            os.write(m, (text + "\n").encode())
    try:
        while time.time() < end_all:
            r, _, _ = select.select([m], [], [], 5)
            if r:
                d = os.read(m, 4096)
                if not d:
                    break
                buf += d
            elif p.poll() is not None:
                break
    except OSError:
        pass
    p.wait(timeout=30)
    os.close(m)
    return p.returncode, buf.decode(errors="replace")


KEY_RUN = [(r"Key 1/1", FAKE_KEY), (r"RUN / cancel", "RUN")]


def newest(pattern):
    files = sorted(glob.glob(os.path.join(LB, "results-test", pattern)), key=os.path.getmtime)
    return files[-1] if files else None


def curl_streams(n, chunks, interval):
    procs = []
    for i in range(n):
        body = json.dumps({"model": "mock-chat", "stream": True, "messages": [
            {"role": "user", "content": f"[run:c{i}] [chunks:{chunks}] [interval:{interval}] [first:100]"}]})
        procs.append(subprocess.Popen(["curl", "-sN", "-H", f"X-Bench-Id: drill-c-L{i}", "-H", "Content-Type: application/json",
                                       "-d", body, "http://127.0.0.1:19950/v1/chat/completions"], stdout=subprocess.PIPE, text=True))
    return procs


def main():
    shutil.rmtree(os.path.join(LB, "results-test"), ignore_errors=True)
    os.makedirs(os.path.join(TEST, "flags"), exist_ok=True)
    flag = os.path.join(TEST, "flags", "unhealthy")
    if os.path.exists(flag):
        os.remove(flag)
    subprocess.run(COMPOSE + ["down", "-v", "--remove-orphans"], capture_output=True)
    subprocess.run(COMPOSE + ["up", "-d", "--scale", "new-api=1"], capture_output=True)
    old = wait_single_healthy()
    check("test stack: one healthy replica", old)
    shutil.rmtree("/tmp/ccdrill-test", ignore_errors=True)
    os.makedirs("/tmp/ccdrill-test")

    # Explicit config: no default target, strict parsing, settings reach the VM script through the payload
    base_env = {k: v for k, v in os.environ.items() if not k.startswith(("DRILL_", "CCDRILL_"))}
    cfg = "/tmp/ccdrill-test/drill.env"
    rc, out = az("precheck", env=base_env)
    check("config: no DRILL_CONFIG = refused, no default target", rc == 2 and "no default target" in out, out[-200:])
    for bad, why in (("DRILL_PROJECT=a;touch /tmp/x\n", "characters outside"), ("FOO=bar\n", "unknown key")):
        with open(cfg, "w") as f:
            f.write(bad)
        rc, out = az("precheck", env={**base_env, "DRILL_CONFIG": cfg})
        check(f"config: rejected ({why})", rc == 2 and why in out, out[-200:])
    rc, out = az("precheck", env={k: v for k, v in VM_ENV.items() if k != "DRILL_PROJECT"})
    check("vm script: missing DRILL_PROJECT = CONFIG FAIL, nothing done", rc == 2 and "CONFIG FAIL" in out and "PRECHECK" not in out, out[-200:])
    with open(cfg, "w") as f:
        f.write(f"# test\nDRILL_PROJECT=ccdrilltest\nDRILL_COMPOSE_FILE={os.path.join(TEST, 'compose.yml')}\n"
                "DRILL_ADMIN_PORT=19951\nDRILL_DIR=/tmp/ccdrill-test/d\n"
                "DRILL_COMPOSE_ENV=/tmp/ccdrill-test/a.env:/tmp/ccdrill-test/b.env\n")
    # compose env files are handed to docker compose, never sourced: shell syntax in them must not run
    with open("/tmp/ccdrill-test/a.env", "w") as f:
        f.write("DRILL_ENV_MARK=a\nX1=`touch /tmp/ccdrill-test/pwned`\nX2=$(touch /tmp/ccdrill-test/pwned)\n")
    with open("/tmp/ccdrill-test/b.env", "w") as f:
        f.write("DRILL_ENV_MARK=b\n")
    rc, out = az("precheck", env={**base_env, "DRILL_TEST": "1", "CCDRILL_LOCAL": "1", "DRILL_CONFIG": cfg})
    check("config: DRILL_* settings from DRILL_CONFIG reach the VM script", rc == 0 and "PRECHECK OK" in out, out[-300:])
    check("compose env files parsed by compose, shell syntax never executed", not os.path.exists("/tmp/ccdrill-test/pwned"))
    stub = subprocess.run(["/bin/bash", "-c", 'docker() { printf "%s|" "$@"; }; eval "$(sed -n "/^compose()/,/^}/p" "$0")"; '
                           'DRILL_PROJECT=p DRILL_COMPOSE_FILE=f DRILL_COMPOSE_ENV=/a.env:/b.env compose ps -q',
                           os.path.join(HERE, "vm-drill.sh")], capture_output=True, text=True).stdout
    check("compose: one --env-file per entry, in order, before the subcommand",
          stub == "compose|-p|p|-f|f|--env-file|/a.env|--env-file|/b.env|ps|-q|", stub)
    with open(cfg, "a") as f:
        f.write("DRILL_SOURCE=/tmp/ccdrill-test/a.env\n")
    rc, out = az("precheck", env={**base_env, "DRILL_TEST": "1", "CCDRILL_LOCAL": "1", "DRILL_CONFIG": cfg})
    check("config: DRILL_SOURCE refused by az-drill.sh", rc == 2 and "DRILL_SOURCE is not supported" in out, out[-200:])
    for extra, why in (({"DRILL_SOURCE": "/tmp/ccdrill-test/a.env"}, "DRILL_SOURCE"), ({"DRILL_COMPOSE_ENV": "rel.env"}, "absolute-paths")):
        rc, out = az("precheck", env={**VM_ENV, **extra})
        check(f"vm script: {why} = CONFIG FAIL, nothing done", rc == 2 and "CONFIG FAIL" in out and why in out
              and "PRECHECK" not in out, out[-200:])

    # --check: no network, no key
    rc, out = subprocess.run([os.path.join(LB, "run.sh"), "--roll-drill", "--check"], env=CLIENT_ENV, capture_output=True, text=True).returncode, ""
    check("--roll-drill --check exits 0 without a key", rc == 0)
    rc = subprocess.run([os.path.join(LB, "run.sh"), "--check"], env=CLIENT_ENV, capture_output=True, text=True).returncode
    check("old bench --check still works", rc == 0)

    # cancel at RUN: nothing sent
    before = len(glob.glob(os.path.join(LB, "results-test", "rolldrill-*.json")))
    rc, out = drive([(r"Key 1/1", FAKE_KEY), (r"RUN / cancel", "cancel")], limit=30)
    check("cancel at RUN: exits, nothing saved", rc != 0 and "nothing was sent" in out
          and len(glob.glob(os.path.join(LB, "results-test", "rolldrill-*.json"))) == before)
    check("key never echoed (cancel)", FAKE_KEY not in out)

    # 1. Happy path
    rc, out = az("arm", "5")
    check("arm: precheck OK and ARMED", rc == 0 and "PRECHECK OK" in out and "ARMED" in out, out[-300:])
    check("arm: background copy staged from the in-memory script",
          "cmd_run()" in open(os.path.join(VM_ENV["DRILL_DIR"], "drill.sh")).read())
    rc, out = drive(KEY_RUN, {"CCLB_TEST_DRILL_CHUNKS": "50", "CCLB_TEST_DRILL_INTERVAL_MS": "600"})
    check("happy: client verdict client_side_pass", rc == 0 and "client verdict: client_side_pass" in out, out[-800:])
    check("happy: key never echoed", FAKE_KEY not in out)
    st = wait_state(lambda s: s not in ("armed", "waiting", "rolling"), 200)
    check("happy: VM state done", st == "done", st)
    res = newest("rolldrill-*[0-9].json")
    doc = json.load(open(res))
    raw = open(res).read()
    check("happy: result has no key and no stream text", FAKE_KEY not in raw and "tok1 " not in raw)
    check("happy: at most 8 model calls, 5 long + >=1 probe", doc["calls_sent"] <= 8 and len(doc["long"]) == 5 and doc["probes"],
          doc["calls_sent"])
    check("happy: old left rotation while long streams active",
          (doc["detections"].get("old_out_of_rotation") or {}).get("long_active") == 5, doc["detections"])
    check("happy: request ids recorded", all(r.get("request_id") for r in doc["long"] + doc["probes"]))
    time.sleep(12)  # Envoy flushes access logs every 10 s by default (--file-flush-interval-msec)
    rc, out = az("collect")
    col = re.search(r"saved: (\S+)", out)
    check("collect: 4 parts saved", rc == 0 and col, out[-300:])
    if col:
        j = subprocess.run([sys.executable, os.path.join(HERE, "join.py"), res, col.group(1)], capture_output=True, text=True)
        print(j.stdout[-1500:])
        check("join: PASS (old replica served 5 in-flight streams through SIGTERM, probes on new replica)",
              j.returncode == 0 and "verdict: PASS" in j.stdout, j.stdout[-600:])
        jd = json.load(open(os.path.splitext(res)[0] + "-joined.json"))
        check("join: SIGTERM from docker kill event", jd["term_source"] == "docker kill event (signal 15)", jd["term_source"])
        check("join: every long stream had text before TERM and ended after it",
              all((r.get("text_before_term_s") or 0) > 0 and (r.get("envoy_end_after_term_s") or 0) > 0 for r in jd["long"]))
        check("join: probes after TERM on new replica while old streams ran",
              all((r.get("sent_after_term_s") or 0) > 0 and r.get("old_streams_still_running") for r in jd["probes"]))
        check("join: billing marked unverified in test (no DB)", jd["billing"] == {"verified": False})
        check("join: old exit code 0", jd["replica"].get("old_exit_code") == "0")
    if os.environ.get("DRILL_ONLY_HAPPY"):
        return 0
    new = wait_single_healthy()
    check("happy: back to one healthy replica, a different one", new and new != old)

    # 2. Window missed: streams too short; VM keeps the old replica
    old = new
    rc, out = az("arm", "5")
    rc, out = drive(KEY_RUN, {"CCLB_TEST_DRILL_CHUNKS": "8", "CCLB_TEST_DRILL_INTERVAL_MS": "500"})
    check("missed: client reports window missed, no probe", "WINDOW MISSED" in out.upper() or "window_missed_local" in out, out[-600:])
    st = wait_state(lambda s: s not in ("armed", "waiting", "rolling"), 200)
    check("missed: VM window_missed_old_kept", st == "window_missed_old_kept", st)
    res = newest("rolldrill-*[0-9].json")
    doc = json.load(open(res))
    check("missed: 5 model calls only", doc["calls_sent"] == 5 and not doc["probes"], doc["calls_sent"])
    check("missed: original replica kept", wait_single_healthy() == old)
    time.sleep(12)  # Envoy flushes access logs every 10 s by default (--file-flush-interval-msec)
    rc, out = az("collect")
    col = re.search(r"saved: (\S+)", out)
    j = subprocess.run([sys.executable, os.path.join(HERE, "join.py"), res, col.group(1)], capture_output=True, text=True)
    check("missed: join verdict WINDOW_MISSED", "verdict: WINDOW_MISSED" in j.stdout, j.stdout[-400:])

    # 3. Disarm before trigger: no change
    rc, out = az("arm", "5")
    rc, out = az("disarm")
    check("disarm: state disarmed, nothing changed", "state=disarmed" in out and wait_single_healthy() == old, out)

    # 4. Expiry without trigger: no change
    rc, out = az("arm", "1", env={**VM_ENV, "DRILL_TEST_DEADLINE_S": "4"})
    st = wait_state(lambda s: s not in ("armed", "waiting"), 20)
    check("expiry: expired_no_change", st == "expired_no_change" and wait_single_healthy() == old, st)

    # 5. New replica never healthy: dropped, old keeps serving, streams complete
    open(flag, "w").close()
    rc, out = az("arm", "5", env={**VM_ENV, "DRILL_HEALTH_TIMEOUT": "8"})
    procs = curl_streams(5, 30, 600)
    st = wait_state(lambda s: s not in ("armed", "waiting", "rolling"), 120)
    outs = [p.communicate(timeout=120)[0] for p in procs]
    os.remove(flag)
    check("unhealthy new: aborted_new_unhealthy", st == "aborted_new_unhealthy", st)
    check("unhealthy new: old kept and all 5 streams complete",
          wait_single_healthy() == old and all(o.count("tok") == 30 and "[DONE]" in o for o in outs))

    # 6. Two replicas: arm refused, recover keeps the oldest healthy one
    subprocess.run(COMPOSE + ["up", "-d", "--no-deps", "--no-recreate", "--scale", "new-api=2", "new-api"], capture_output=True)
    time.sleep(8)
    rc, out = az("arm", "5")
    check("arm refused with 2 replicas", rc != 0 and "ARM REFUSED" in out, out[-300:])
    rc, out = az("recover")
    check("recover: one healthy replica, the original", rc == 0 and wait_single_healthy() == old, out[-300:])

    # 7. Regression: the existing synthetic suite still passes (run_one change)
    p = subprocess.run([sys.executable, os.path.join(LB, "synthetic_test.py")], capture_output=True, text=True, timeout=1500)
    tail = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else ""
    check("existing synthetic_test.py passes", p.returncode == 0, tail)
    print("existing suite: " + tail)

    passed = sum(1 for _, ok in results if ok)
    print(f"\n{passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        if os.environ.get("DRILL_KEEP"):
            sys.exit(0)
        subprocess.run(COMPOSE + ["down", "-v", "--remove-orphans"], capture_output=True)
        shutil.rmtree("/tmp/ccdrill-test", ignore_errors=True)
        shutil.rmtree(os.path.join(LB, "results-test"), ignore_errors=True)
        f = os.path.join(TEST, "flags", "unhealthy")
        if os.path.exists(f):
            os.remove(f)

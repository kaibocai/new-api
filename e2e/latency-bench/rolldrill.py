"""Rolling-replacement drill client: New API behind Envoy, scripted mock-chat only.

While 5 long scripted mock-chat SSE streams run on the current New API replica,
the VM side (roll-drill/vm-drill.sh, armed beforehand) starts a second replica
of the same image, waits until it is healthy, then SIGTERMs the old one, which
drains. This client:
  1. checks /api/status 3 times: exactly one replica (one start_time) answers;
  2. releases 5 long streams together ([chunks:N] [interval:MS], ~100 s each);
  3. polls /api/status once a second on one keep-alive connection: a second
     start_time = new replica in rotation; then EJECT_CONSEC answers in a row
     from the new replica only = old replica out of rotation (it got SIGTERM);
  4. only then, and only while the old streams are still running, sends up to 3
     short probe streams (one every 2 s) that must be served by the new replica;
  5. saves a JSON without keys or response text; join it with the VM evidence
     (roll-drill/az-drill.sh collect) using roll-drill/join.py.

At most 8 model calls (5 long + 3 probes), all mock-chat; no retries, no
replacements, no redirects, no other host. /api/status polls are not model
calls (at most MAX_POLLS, 1 per second, far below New API's 360 per 180 s).
"""
import argparse
import getpass
import os
import sys
import threading
import time

import bench
from bench import DESTINATIONS, TEST, overlap, run_one, write_private_json

MODEL = "mock-chat"
LONG_N = 5
PROBES = 3
CHUNKS = int(os.environ.get("CCLB_TEST_DRILL_CHUNKS", 100)) if TEST else 100
INTERVAL_MS = int(os.environ.get("CCLB_TEST_DRILL_INTERVAL_MS", 1000)) if TEST else 1000
FIRST_MS = 300
PROBE_CHUNKS, PROBE_INTERVAL_MS, PROBE_FIRST_MS = 5, 100, 100
MAX_TOKENS = 600                  # scripted mock replies ignore it; keeps the pre-consume small
POLL_S = float(os.environ.get("CCLB_TEST_DRILL_POLL_S", 1.0)) if TEST else 1.0
MAX_POLLS = 300
BASELINE_POLLS = 3
EJECT_CONSEC = 4
PROBE_SPACING_S = 2.0
LONG_TOTAL_LIMIT = CHUNKS * INTERVAL_MS / 1000 + 60
END_GRACE_S = 10.0               # after the long streams end: keep polling this long, then stop


def utc(unix):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(unix)) + f".{int(unix % 1 * 1000):03d}Z"


def expected(n):
    return "".join(f"tok{i} " for i in range(n))


class StatusPoller:
    """GET /api/status on one keep-alive connection (same Envoy worker), host-locked, no redirects."""

    def __init__(self, run_id, t0):
        import httpx2
        base = DESTINATIONS["gateway"]["base_url"]
        self.url = base[: -len("/v1")] + "/api/status" if base.endswith("/v1") else base.rstrip("/") + "/api/status"
        self.allowed = httpx2.URL(self.url)
        allowed = self.allowed

        class Locked(httpx2.HTTPTransport):
            def handle_request(self, request):
                if (request.url.scheme, request.url.host, request.url.port) != (allowed.scheme, allowed.host, allowed.port):
                    raise RuntimeError("blocked")
                return super().handle_request(request)

        self.http = httpx2.Client(transport=Locked(verify=True, trust_env=False, retries=0), trust_env=False,
                                  follow_redirects=False, timeout=httpx2.Timeout(3.0))
        self.run_id, self.t0, self.n, self.polls = run_id, t0, 0, []

    def poll(self):
        self.n += 1
        now = time.time()
        p = {"n": self.n, "ms": round((time.perf_counter() - self.t0) * 1000, 1), "utc": utc(now)}
        try:
            resp = self.http.get(self.url, headers={"X-Bench-Id": f"drill-{self.run_id}-S{self.n}"})
            p["status"] = resp.status_code
            if resp.status_code == 200:
                p["start_time"] = (resp.json().get("data") or {}).get("start_time")
        except Exception as e:  # never str(e)
            p["error"] = type(e).__name__
        self.polls.append(p)
        return p

    def close(self):
        self.http.close()


def clean(r, kind, slot, bid):
    r.pop("visible_preview", None)
    r.update(kind=kind, slot=slot, bench_id=bid)
    return r


def run_drill(key):
    run_id = time.strftime("%H%M%S")
    path = bench.new_result_path("rolldrill")
    doc = {"mode": "roll-drill", "run_id": run_id, "base_url": DESTINATIONS["gateway"]["base_url"], "model": MODEL,
           "settings": {"long_streams": LONG_N, "chunks": CHUNKS, "interval_ms": INTERVAL_MS, "first_ms": FIRST_MS,
                        "probes_max": PROBES, "probe_chunks": PROBE_CHUNKS, "max_tokens": MAX_TOKENS,
                        "include_usage": True, "poll_s": POLL_S, "eject_consecutive": EJECT_CONSEC},
           "test_mode": TEST, "started_utc": utc(time.time()), "stopped": None, "calls_sent": 0,
           "baseline_start_time": None, "new_start_time": None, "detections": {}, "status_polls": [],
           "long": [], "probes": [], "summary": None}
    t0 = time.perf_counter()
    poller = StatusPoller(run_id, t0)
    doc["status_polls"] = poller.polls
    save = lambda: write_private_json(path, doc)  # noqa: E731
    try:
        base = []
        for i in range(BASELINE_POLLS):
            base.append(poller.poll())
            if i < BASELINE_POLLS - 1:
                time.sleep(POLL_S)
        starts = {p.get("start_time") for p in base}
        if any(p.get("status") != 200 for p in base) or len(starts) != 1 or None in starts:
            doc["stopped"] = ("baseline: /api/status did not answer from exactly one replica "
                              f"(statuses {[p.get('status') or p.get('error') for p in base]}, {len(starts)} start_time value(s)); "
                              "no model request sent")
            return finish(doc, path, poller)
        old = doc["baseline_start_time"] = starts.pop()
        print(f"baseline: one replica answers (start_time {old}). Releasing {LONG_N} long streams.", flush=True)

        long_res = [None] * LONG_N
        barrier = threading.Barrier(LONG_N + 1)
        batch = {}

        def worker(i):
            barrier.wait()
            bid = f"drill-{run_id}-L{i + 1}"
            prompt = f"roll drill [run:{bid}] [chunks:{CHUNKS}] [interval:{INTERVAL_MS}] [first:{FIRST_MS}]"
            try:
                r = run_one("gateway", key, prompt, MAX_TOKENS, LONG_TOTAL_LIMIT, long=True, batch_t0=batch["t0"],
                            model=MODEL, extra_headers={"X-Bench-Id": bid}, expect_text=expected(CHUNKS))
            except Exception as e:  # never str(e)
                r = {"destination": "gateway", "ok": False, "complete": False, "error": "worker " + type(e).__name__}
            long_res[i] = clean(r, "long", i + 1, bid)

        threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(LONG_N)]
        for th in threads:
            th.start()
        batch["t0"] = t0
        doc["long_released_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        barrier.wait()
        doc["calls_sent"] += LONG_N
        save()

        new = None
        consec = 0
        probes_done = False
        ended = None
        while len(poller.polls) < MAX_POLLS:
            time.sleep(POLL_S)
            p = poller.poll()
            st = p.get("start_time")
            alive = sum(th.is_alive() for th in threads)
            if st is not None and st != old and new is None:
                new = doc["new_start_time"] = st
                doc["detections"]["new_replica_first_seen"] = {"poll": p["n"], "ms": p["ms"], "utc": p["utc"], "long_active": alive}
                print(f"  {p['utc']} new replica answers (start_time {st}); {alive} long streams active", flush=True)
            if new is not None and not probes_done:
                consec = consec + 1 if st == new else 0
                if consec >= EJECT_CONSEC:
                    doc["detections"]["old_out_of_rotation"] = {"poll": p["n"], "ms": p["ms"], "utc": p["utc"], "long_active": alive}
                    probes_done = True
                    if alive == 0:
                        doc["detections"]["window_missed_local"] = "all long streams had ended before the old replica left rotation; no probe sent"
                        print("  WINDOW MISSED: long streams already finished; no probe sent", flush=True)
                    elif any(r and str(r.get("http_status", "")).startswith(("3", "4")) for r in long_res):
                        doc["detections"]["probes_skipped"] = "a long stream got a 3xx/4xx; no probe sent"
                    else:
                        print(f"  {p['utc']} old replica out of rotation; {alive} long streams still active -> probes", flush=True)
                        send_probes(doc, key, run_id, threads, poller, t0, save)
            save()
            if not any(th.is_alive() for th in threads):
                ended = ended or time.perf_counter()
                if not probes_done and time.perf_counter() - ended < END_GRACE_S:
                    continue  # keep watching the replicas a little longer (evidence only, no probe)
                if new is None:
                    doc["detections"]["no_new_replica"] = "no second replica answered before the long streams ended (VM drill not armed / not triggered?)"
                elif not probes_done:
                    doc["detections"]["window_missed_local"] = "the long streams ended before the old replica left rotation; no probe sent"
                for _ in range(2):  # final state
                    time.sleep(POLL_S)
                    poller.poll()
                break
        else:
            doc["detections"]["poll_limit"] = f"stopped polling after {MAX_POLLS} polls"
        for th in threads:
            while th.is_alive():
                th.join(0.5)
        doc["long"] = long_res
    except KeyboardInterrupt:
        doc["stopped"] = "interrupted by the user (unfinished streams were cut by this client)"
        doc["long"] = [r or {"kind": "long", "ok": False, "complete": False, "error": "unfinished (interrupted)"} for r in long_res] \
            if "long_res" in locals() else []
    return finish(doc, path, poller)


def send_probes(doc, key, run_id, threads, poller, t0, save):
    for k in range(PROBES):
        alive = sum(th.is_alive() for th in threads)
        if alive == 0:
            doc["detections"]["probes_stopped"] = f"long streams ended after {k} probe(s)"
            break
        bid = f"drill-{run_id}-P{k + 1}"
        prompt = f"roll drill probe [run:{bid}] [chunks:{PROBE_CHUNKS}] [interval:{PROBE_INTERVAL_MS}] [first:{PROBE_FIRST_MS}]"
        r = run_one("gateway", key, prompt, MAX_TOKENS, 60, long=True, batch_t0=t0, model=MODEL,
                    extra_headers={"X-Bench-Id": bid}, expect_text=expected(PROBE_CHUNKS))
        doc["calls_sent"] += 1
        r = clean(r, "probe", k + 1, bid)
        r["long_active_at_send"] = alive
        doc["probes"].append(r)
        print(f"  probe {k + 1}: " + ("ok" if r.get("complete") and r.get("text_intact") else f"FAIL {r.get('error') or r.get('stream_end')}")
              + f" ({alive} long streams active)", flush=True)
        save()
        if r.get("fatal") or str(r.get("http_status", "")).startswith(("3", "4")):
            doc["detections"]["probes_stopped"] = f"probe {k + 1} got {r.get('error')}"
            break
        if k < PROBES - 1:
            time.sleep(PROBE_SPACING_S)
            poller.poll()


def summarize(doc):
    lg, pr = [r for r in doc["long"] if r], doc["probes"]
    ej = (doc["detections"].get("old_out_of_rotation") or {}).get("ms")
    ends = {}
    for r in lg + pr:
        ends[r.get("stream_end", "unknown")] = ends.get(r.get("stream_end", "unknown"), 0) + 1
    long_ok = [r for r in lg if r.get("complete") and r.get("text_intact")]
    bm = [r.get("batch_ms") or {} for r in lg]
    sm = {
        "model_calls_sent": doc["calls_sent"],
        "long": {"n": len(lg), "complete_and_intact": len(long_ok),
                 "first_visible_max_ms": max((b.get("first_visible") or 0 for b in bm), default=None),
                 "running_when_old_left_rotation": None if ej is None else sum(1 for b in bm if (b.get("end") or 0) > ej),
                 "overlap": overlap([(b["start"], b["end"]) for b in bm if b.get("start") is not None and b.get("end") is not None])},
        "probes": {"n": len(pr), "complete_and_intact": sum(1 for r in pr if r.get("complete") and r.get("text_intact")),
                   "sent_while_long_active": sum(1 for r in pr if r.get("long_active_at_send"))},
        "stream_end": ends,
        "status_polls": {"n": len(doc["status_polls"]),
                         "errors": sum(1 for p in doc["status_polls"] if p.get("status") != 200)},
    }
    if doc.get("stopped"):
        verdict = "stopped"
    elif "window_missed_local" in doc["detections"] or "no_new_replica" in doc["detections"]:
        verdict = "window_missed"
    elif len(long_ok) == LONG_N and pr and sm["probes"]["complete_and_intact"] == len(pr) and sm["probes"]["sent_while_long_active"] == len(pr):
        verdict = "client_side_pass (confirm replica identity, SIGTERM timing and billing with join.py)"
    else:
        verdict = "fail"
    sm["client_verdict"] = verdict
    return sm


def finish(doc, path, poller):
    poller.close()
    doc["summary"] = summarize(doc)
    write_private_json(path, doc)
    sm = doc["summary"]
    print("\nRoll drill (client view):")
    if doc.get("stopped"):
        print(f"  STOPPED: {doc['stopped']}")
    for r in doc["long"]:
        if r:
            b = r.get("batch_ms") or {}
            print(f"  {r.get('bench_id', '?'):22} end={r.get('stream_end')} complete={r.get('complete')} intact={r.get('text_intact')}"
                  f" first_visible={b.get('first_visible')}ms end={b.get('end')}ms rid={r.get('request_id')}")
    for r in doc["probes"]:
        b = r.get("batch_ms") or {}
        print(f"  {r.get('bench_id'):22} end={r.get('stream_end')} complete={r.get('complete')} intact={r.get('text_intact')}"
              f" start={b.get('start')}ms rid={r.get('request_id')}")
    for k, v in doc["detections"].items():
        print(f"  {k}: {v}")
    print(f"  model calls sent: {sm['model_calls_sent']} (max {LONG_N + PROBES}); status polls: {sm['status_polls']['n']}")
    print(f"  client verdict: {sm['client_verdict']}")
    print(f"\nsaved (no secrets, no response text): {path}")
    print("Next: collect the VM evidence (az-drill.sh collect) and run join.py on both files.")
    return 0 if sm["client_verdict"].startswith("client_side_pass") else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gateway-url", metavar="URL", help="gateway base URL, e.g. https://<gateway>/v1 (required)")
    ap.add_argument("--check", action="store_true", help="local checks only; no network, no key")
    args = ap.parse_args()
    bench.configure(args.gateway_url, None, MODEL, need_direct=False)
    for var in [v for v in os.environ if v.startswith("OPENAI_")]:
        del os.environ[var]
    import openai
    import httpx2
    print(f"python {sys.version.split()[0]}, openai {openai.__version__}, httpx2 {httpx2.__version__}")
    print(f"Roll drill: {DESTINATIONS['gateway']['base_url']} only, model {MODEL} (scripted mock, no real model).")
    print(f"  {LONG_N} long streams released together: {CHUNKS} pieces every {INTERVAL_MS} ms (~{CHUNKS * INTERVAL_MS / 1000:.0f} s), include_usage")
    print(f"  then up to {PROBES} short probe streams, only after the old replica has left rotation and while the long")
    print(f"  streams still run. At most {LONG_N + PROBES} model calls; no retries, no replacements, no redirects.")
    print(f"  /api/status is polled every {POLL_S:g} s (at most {MAX_POLLS}) to see the replicas change.")
    if args.check:
        print("local check OK (no request sent)")
        return 0
    if not sys.stdin.isatty() and not TEST:
        sys.exit("run this in an interactive terminal (the key is read without echo)")
    key = getpass.getpass("Key 1/1 - gateway token (the temporary sk-... New API key for --gateway-url): ").strip()
    if not key or any(c.isspace() or not c.isprintable() for c in key):
        sys.exit("empty or malformed key; nothing was sent")
    if not key.startswith("sk-"):
        a = input("The gateway key does not start with 'sk-' (New API tokens do). Continue anyway? [y/N] ")
        if a.strip().lower() != "y":
            sys.exit("cancelled; nothing was sent")
    print("\n" + "=" * 64)
    print("READY - the gateway key is entered and passed the local checks.")
    print("Nothing has been sent yet. Do NOT paste any key anywhere else.")
    print("Type RUN only after the VM side reports ARMED (roll-drill/az-drill.sh arm).")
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
    try:
        return run_drill(key)
    finally:
        key = None


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\ninterrupted")
        sys.exit(130)

"""Join the roll-drill client JSON with the VM evidence and decide the outcome.

    python3 join.py <rolldrill-...json> <collect-...txt>

All drill timing comparisons use the VM clock only (drill log UTC, Envoy t0,
Docker event times); the client clock is used only for client-relative offsets.
Prints the verdict and writes <client json stem>-joined.json (no secrets, no text).
"""
import json
import os
import re
import sys
from datetime import datetime, timezone


def epoch(utc_text):
    return datetime.strptime(utc_text.rstrip("Z"), "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=timezone.utc).timestamp()


def kv(line):
    return dict(m.groups() for m in re.finditer(r"(\w+)=(\S*)", line))


def parse_collect(text):
    ev = {"drill": [], "req": {}, "status": [], "bill": {}, "events": [], "params": {}, "ends": {}}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("PARAMS "):
            ev["params"] = kv(line)
        elif line.startswith("REQ "):
            d = kv(line)
            ev["req"][d.get("bid")] = d
        elif line.startswith("STATUS "):
            ev["status"].append(kv(line))
        elif line.startswith("BILL rid="):
            d = kv(line)
            ev["bill"].setdefault(d.get("rid"), []).append(d)
        elif line.startswith("EVENT "):
            ev["events"].append(kv(line))
        elif line.startswith("STATUS_ERR "):
            ev.setdefault("status_err", []).append(line.split(" ", 1)[1])
        elif line.startswith("END part="):
            d = kv(line)
            if d.get("page") == d.get("pages"):
                ev["ends"][d["part"]] = True
        elif re.match(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ", line):
            ts, rest = line.split(" ", 1)
            ev["drill"].append((epoch(ts), rest))
    return ev


def first(drill, prefix):
    return next(((t, r) for t, r in drill if r.startswith(prefix)), (None, None))


def main():
    client_path, collect_path = sys.argv[1], sys.argv[2]
    doc = json.load(open(client_path))
    vm = parse_collect(open(collect_path).read())
    issues, notes = [], []
    for part in ("drill", "events", "envoy", "bill"):
        if part not in vm["ends"]:
            issues.append(f"collect part '{part}' missing or truncated")
    old_ip, new_ip = vm["params"].get("old_ip"), vm["params"].get("new_ip")
    term_t, _ = first(vm["drill"], "TERM_SEND")
    stopped_t, stopped = first(vm["drill"], "OLD_STOPPED")
    envoy_new_t, _ = first(vm["drill"], "ENVOY_NEW_HOST healthy")
    final_t, final = first(vm["drill"], "FINAL")
    states = [r.split(" ", 1)[1] for _, r in vm["drill"] if r.startswith("STATE ")]
    vm_state = states[-1] if states else vm["params"].get("state")
    kill = next((e for e in vm["events"] if e.get("action") == "kill"), None)
    kill_t = int(kill["ns"]) / 1e9 if kill else None
    if kill and kill.get("sig") not in ("15", "SIGTERM"):
        issues.append(f"first kill event used signal {kill.get('sig')} (expected 15)")
    if any(e.get("action") == "kill" and e.get("sig") == "9" for e in vm["events"]):
        issues.append("SIGKILL seen: the old replica did not finish draining within the stop timeout")
    term = kill_t or term_t
    out = {"client": os.path.basename(client_path), "vm_state": vm_state, "old_ip": old_ip, "new_ip": new_ip,
           "term_utc": None if term is None else datetime.fromtimestamp(term, timezone.utc).isoformat(timespec="milliseconds"),
           "term_source": "docker kill event (signal 15)" if kill_t else "drill log TERM_SEND" if term_t else None,
           "long": [], "probes": [], "billing": {}, "replica": {}}
    if vm_state != "done":
        issues.append(f"VM drill state is {vm_state!r}, not 'done'")
    if term is None:
        issues.append("no SIGTERM evidence (the roll did not reach the old replica)")
    if stopped:
        d = kv(stopped)
        out["replica"] = {"old_exit_code": d.get("exit_code"), "stop_rc": d.get("stop_rc"),
                          "drain_s": None if term is None or stopped_t is None else round(stopped_t - term, 1),
                          "new_healthy_in_envoy_before_term_s": None if envoy_new_t is None or term is None else round(term - envoy_new_t, 1),
                          "final": final}
        if d.get("exit_code") != "0":
            issues.append(f"old replica exit code {d.get('exit_code')} (0 = clean drain)")
    if final and "replicas=1" not in final:
        issues.append("final replica count is not 1")
    if final and "new_health=healthy" not in final:
        issues.append("new replica not healthy at the end")

    long_end_max = None
    for r in doc.get("long", []):
        if not r:
            continue
        e = vm["req"].get(r.get("bench_id"))
        row = {"bench_id": r.get("bench_id"), "client_complete": r.get("complete"), "text_intact": r.get("text_intact"),
               "stream_end": r.get("stream_end"), "request_id": r.get("request_id")}
        if not e:
            issues.append(f"{r.get('bench_id')}: no Envoy access log line")
        else:
            t0, dur = float(e["t0"]), float(e["dur"].rstrip("ms")) / 1000
            fv = ((r.get("ms") or {}).get("first_visible") or 0) / 1000
            row.update(upstream=e.get("up"), code=e.get("code"), envoy_bytes=e.get("bytes"),
                       envoy_start_utc=datetime.fromtimestamp(t0, timezone.utc).isoformat(timespec="milliseconds"),
                       envoy_end_after_term_s=None if term is None else round(t0 + dur - term, 1),
                       text_before_term_s=None if term is None else round(term - (t0 + fv), 1))
            long_end_max = max(long_end_max or 0, t0 + dur)
            if old_ip and e.get("up") != f"{old_ip}:3000":
                issues.append(f"{r.get('bench_id')}: served by {e.get('up')}, not the old replica")
            if term is not None and not (t0 + fv < term < t0 + dur):
                issues.append(f"{r.get('bench_id')}: was not streaming text when SIGTERM was sent")
            if e.get("code") != "200":
                issues.append(f"{r.get('bench_id')}: Envoy code {e.get('code')}")
        if not (r.get("complete") and r.get("text_intact")):
            issues.append(f"{r.get('bench_id')}: client saw {r.get('stream_end')} complete={r.get('complete')} intact={r.get('text_intact')}")
        out["long"].append(row)
    if len(out["long"]) != 5:
        issues.append(f"{len(out['long'])} long streams recorded (expected 5)")

    for r in doc.get("probes", []):
        e = vm["req"].get(r.get("bench_id"))
        row = {"bench_id": r.get("bench_id"), "client_complete": r.get("complete"), "text_intact": r.get("text_intact"),
               "request_id": r.get("request_id")}
        if not e:
            issues.append(f"{r.get('bench_id')}: no Envoy access log line")
        else:
            t0 = float(e["t0"])
            row.update(upstream=e.get("up"), code=e.get("code"), flags=e.get("flags"),
                       sent_after_term_s=None if term is None else round(t0 - term, 1),
                       old_streams_still_running=None if long_end_max is None else t0 < long_end_max)
            if new_ip and e.get("up") != f"{new_ip}:3000":
                issues.append(f"{r.get('bench_id')}: served by {e.get('up')}, not the new replica")
            if term is not None and t0 <= term:
                issues.append(f"{r.get('bench_id')}: reached Envoy before SIGTERM (outside the window)")
            if long_end_max is not None and t0 >= long_end_max:
                issues.append(f"{r.get('bench_id')}: old streams had already ended")
        if not (r.get("complete") and r.get("text_intact")):
            issues.append(f"{r.get('bench_id')}: client saw {r.get('stream_end')} complete={r.get('complete')}")
        out["probes"].append(row)
    if not out["probes"]:
        issues.append("no probe was sent (window missed or stopped)")

    after_term_old = [s for s in vm["status"] if term is not None and old_ip and s.get("up") == f"{old_ip}:3000"
                      and float(s.get("t0", "0..0").split("..")[-1]) > term + 3]
    if after_term_old:
        issues.append(f"/api/status still reached the old replica more than 3 s after SIGTERM ({len(after_term_old)} run(s))")
    out["status_runs"] = vm["status"]
    # Observation, not a drill failure: non-200 answers to the 1/s /api/status polls (e.g. around SIGTERM).
    out["status_non_200"] = vm.get("status_err", [])
    if out["status_non_200"]:
        notes.append(f"{len(out['status_non_200'])} /api/status poll(s) got a non-200 answer: {out['status_non_200']}")

    rids = [r.get("request_id") for r in doc.get("long", []) + doc.get("probes", []) if r and r.get("request_id")]
    if not vm["bill"] and any("BILL unavailable" in ln or "BILL query failed" in ln for ln in open(collect_path)):
        notes.append("billing not verified (no database evidence)")
        out["billing"] = {"verified": False}
    else:
        rows = {rid: vm["bill"].get(rid, []) for rid in rids}
        consume = {rid: [b for b in v if b.get("type") == "2"] for rid, v in rows.items()}
        missing = [rid for rid, v in consume.items() if len(v) != 1]
        out["billing"] = {"verified": True, "requests": len(rids), "one_consume_log_each": not missing,
                          "missing_or_duplicate": missing,
                          "quota_total": sum(int(b["quota"]) for v in consume.values() for b in v if b.get("quota", "").isdigit()),
                          "other_mock_chat_logs_in_window": sum(len(v) for k, v in vm["bill"].items() if k not in rids)}
        if missing:
            issues.append(f"billing: {len(missing)} request(s) without exactly one consume log")
    # WINDOW_MISSED: nothing in the drill failed, but no probe could be sent inside the window.
    out["verdict"] = "PASS" if not issues else "WINDOW_MISSED" if not out["probes"] else "FAIL"
    out["issues"], out["notes"] = issues, notes
    dst = os.path.splitext(client_path)[0] + "-joined.json"
    fd = os.open(dst + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(out, f, indent=2)
    os.replace(dst + ".tmp", dst)
    print(f"verdict: {out['verdict']}  (VM state {vm_state}; SIGTERM {out['term_utc']} from {out['term_source']})")
    print(f"replica: {out['replica']}")
    for row in out["long"]:
        print(f"  {row['bench_id']:22} up={row.get('upstream')} code={row.get('code')} text_before_term={row.get('text_before_term_s')}s"
              f" ended {row.get('envoy_end_after_term_s')}s after TERM complete={row['client_complete']} intact={row['text_intact']}")
    for row in out["probes"]:
        print(f"  {row['bench_id']:22} up={row.get('upstream')} code={row.get('code')} sent {row.get('sent_after_term_s')}s after TERM"
              f" old_streams_running={row.get('old_streams_still_running')} complete={row['client_complete']}")
    print(f"billing: {out['billing']}")
    for i in issues:
        print(f"  ISSUE: {i}")
    for n in notes:
        print(f"  note: {n}")
    print(f"saved: {dst}")
    return 0 if out["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())

"""Splits each benchmark stream's time to first content by hop.

  python3 attribute.py --result result.json --key-file KEY.json --base URL \
      [--envoy-log envoy.log --mock-log mock.log] --out attribution.json

Inputs, all for the same run (bench.py --keep-streams):
- result.json: client timings per stream, with New API's request id (rid);
- the consume logs of the key's user: New API's own "frt", from the moment a
  channel is selected (after token auth) to the first upstream frame with
  output;
- optionally the Envoy access log (deploy/azure-staging/app/envoy.yaml format:
  t0, then microsecond offsets) and the mock's MOCK_TIMING=1 lines. Envoy and
  the mock run on one host and read the same clock, so their wall times can be
  subtracted; client times are only ever used as durations.

Segments per stream (ms), each computed from that stream's own records:
  envoy_in        Envoy: request start -> first byte sent to New API
  newapi_pre      New API before the upstream: token auth, channel selection,
                  quota pre-check, request conversion, connecting to the mock
                  (mock received - Envoy sent)
  mock_role       mock: request received -> role frame written
  newapi_fwd      New API: mock's role frame -> its first byte at Envoy
  holdback        part of newapi_fwd spent waiting for the mock's next frame:
                  New API's OpenAI stream handler (relay/channel/openai,
                  lastStreamData) sends each frame only when the following one
                  arrives, so the role frame leaves with the first content and
                  the first content leaves with the second piece
                  (= mock first content - mock role frame)
  newapi_fwd_proc newapi_fwd - holdback: New API's own forwarding work
  envoy_out       Envoy: first byte from New API -> first byte to the client
  gateway         envoy_in + newapi_pre + newapi_fwd + envoy_out, i.e. Envoy's
                  first byte out minus the mock's own time; no client or
                  network time, but it contains the holdback
  gateway_proc    gateway - holdback: Envoy and New API processing only
  content_extra   (client TTFT - client headers) - (mock first content - mock
                  role frame): how much later the first content frame crosses
                  the gateway than the role frame did; ~0 means the first byte
                  timing also holds for the first content
  client_net      client headers - Envoy first byte out: network round trip,
                  TLS records and client-side scheduling
  frt             New API's own figure (ms, integer); it includes the mock's
                  wait before its first content
Without the Envoy and mock logs (e.g. a staging host that was not released
with them) only frt, client TTFT and TTFT - frt are reported.
"""

import argparse
import json
import re
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bench import Account, dist  # noqa: E402

ENVOY = re.compile(r"t0=([\d.]+) rxend=(\d+) ustx=(\d+) usrx=(\d+) dstx=(\d+) rid=(\S+) bid=(.+)$")


def load_envoy(path):
    rows = {}
    for line in open(path, errors="replace"):
        found = ENVOY.search(line.strip())
        if found:
            t0, rxend, ustx, usrx, dstx, rid, bid = found.groups()
            rows[bid.strip()] = {"t0": float(t0), "rxend": int(rxend) / 1000, "ustx": int(ustx) / 1000,
                                 "usrx": int(usrx) / 1000, "dstx": int(dstx) / 1000, "rid": rid}
    return rows


def load_mock(path):
    rows = {}
    for payload in re.findall(r"TIMING (\{[^{}]*\})", open(path, errors="replace").read()):
        row = json.loads(payload)
        if row.get("id"):
            rows[row["id"]] = row
    return rows


def load_frt(account, rids, pages):
    found = {}
    for page in range(1, pages + 1):
        data = account.get(f"/api/log/self?p={page}&page_size=100&type=2")
        items = data.get("items") if isinstance(data, dict) else data
        if not items:
            break
        for item in items:
            if item.get("request_id") in rids:
                other = json.loads(item.get("other") or "{}")
                found[item["request_id"]] = {"frt": other.get("frt"), "use_time_s": item.get("use_time")}
        if rids <= found.keys():
            break
    return found


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--result", required=True)
    ap.add_argument("--key-file", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--envoy-log")
    ap.add_argument("--mock-log")
    ap.add_argument("--pages", type=int, default=30, help="consume-log pages (100 each) to search for frt")
    ap.add_argument("--out", default="attribution.json")
    args = ap.parse_args()

    result = json.load(open(args.result))
    envoy = load_envoy(args.envoy_log) if args.envoy_log else {}
    mock = load_mock(args.mock_log) if args.mock_log else {}
    streams = [(stage, s) for stage in result["stages"] for s in stage.get("streams", [])
               if s.get("status") == 200 and s.get("ttft_ms") is not None]
    frt = load_frt(Account(args.base.rstrip("/"), json.load(open(args.key_file))),
                   {s["rid"] for _, s in streams if s.get("rid")}, args.pages)

    report = {"source": os.path.basename(args.result), "stages": []}
    for stage in result["stages"]:
        rows = []
        for st, s in streams:
            if st is not stage:
                continue
            row = {"ttft": s["ttft_ms"], "headers": s["headers_ms"]}
            f = frt.get(s.get("rid"))
            if f and f["frt"] is not None:
                row["frt"] = f["frt"]
                row["ttft_minus_frt"] = round(s["ttft_ms"] - f["frt"], 1)
            e, m = envoy.get(s["bid"]), mock.get(s["bid"])
            if e and m and "role" in m and "first" in m:
                sent_up = e["t0"] + e["ustx"] / 1000
                row.update({
                    "envoy_in": e["ustx"],
                    "newapi_pre": round((m["recv"] - sent_up) * 1000, 2),
                    "mock_role": round((m["role"] - m["recv"]) * 1000, 2),
                    "newapi_fwd": round((e["t0"] + e["usrx"] / 1000 - m["role"]) * 1000, 2),
                    "envoy_out": round(e["dstx"] - e["usrx"], 2),
                    "content_extra": round(s["ttft_ms"] - s["headers_ms"] - (m["first"] - m["role"]) * 1000, 1),
                    "client_net": round(s["headers_ms"] - e["dstx"], 1),
                })
                row["holdback"] = round((m["first"] - m["role"]) * 1000, 2)
                row["newapi_fwd_proc"] = round(row["newapi_fwd"] - row["holdback"], 2)
                row["gateway"] = round(row["envoy_in"] + row["newapi_pre"] + row["newapi_fwd"] + row["envoy_out"], 2)
                row["gateway_proc"] = round(row["gateway"] - row["holdback"], 2)
                if "frt" in row:
                    # New API's start = its first upstream content (~ mock first) - frt.
                    start = m["first"] - row["frt"] / 1000
                    row["newapi_auth_select"] = round((start - sent_up) * 1000, 1)
                    row["newapi_quota_to_mock"] = round((m["recv"] - start) * 1000, 1)
            rows.append(row)
        keys = sorted({k for r in rows for k in r})
        report["stages"].append({
            "size": stage["size"], "stream_s": stage.get("stream_s", 0), "rounds": stage["rounds"],
            "streams": len(rows), "joined_envoy_mock": sum("gateway" in r for r in rows),
            "joined_frt": sum("frt" in r for r in rows),
            "segments_ms": {k: dist([r[k] for r in rows if k in r]) for k in keys},
            "gateway_proc_le_100ms": sum(r["gateway_proc"] <= 100 for r in rows if "gateway_proc" in r),
        })
    with open(args.out, "w") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    for stage in report["stages"]:
        seg = stage["segments_ms"]
        print(json.dumps({"size": stage["size"], "n": stage["streams"], "joined": stage["joined_envoy_mock"],
                          "frt": stage["joined_frt"]} | {k: [seg[k]["p50"], seg[k]["p95"], seg[k]["max"]]
                                                         for k in seg}, ensure_ascii=False))


if __name__ == "__main__":
    main()

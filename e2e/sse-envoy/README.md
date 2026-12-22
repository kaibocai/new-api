# Local SSE baseline: direct New API vs Envoy → New API

Test-only harness. It compares two paths to **one** New API instance built from
this checkout (`Dockerfile.dev`, backend only), using a controllable
OpenAI-compatible mock upstream. Nothing here is used by the default
deployment, no real model, payment or cloud resource is called, and the only
credentials are throwaway local values.

```
runner ──► new-api:3000 ───────────────► mock-upstream:8080   (path "direct")
runner ──► envoy:10000 ──► new-api:3000 ► mock-upstream:8080  (path "envoy")
                 postgres:15 + redis:7 (isolated compose project, no host ports)
```

| File | Purpose |
|---|---|
| `docker-compose.yml` | Project `newapi-sse-e2e`: New API from source, PostgreSQL, Redis, Envoy v1.32.3, mock, runner |
| `envoy.yaml` | Plain pass-through, `timeout: 0s` on the route (Envoy's default 15 s would cut long streams) |
| `mock_upstream.py` | Stdlib SSE upstream; role chunk + `: ping` immediately, content chunks on a schedule, usage + `[DONE]`; can abort mid-stream; records what it sent at `/_stats/<run>`. Requests without a `[run:...]` marker get a deterministic simulated chat reply (used by `../local-mvp`), counted at `/_stats/chat` |
| `runner.py` | `bootstrap` (admin via `/api/setup`, mock channel, token, test pricing via SQL) and `measure` (scenarios × paths, accounting from PostgreSQL) |
| `run.sh` | Up → bootstrap once → restart New API → measure; `./run.sh down` cleans up |
| `RESULTS.md` | Measured results of the first baseline |

## Run

Requires Docker with Compose v2. From the repository root:

```bash
e2e/sse-envoy/run.sh                                  # ~1.5 min after images are built
REPEAT=5 SLOW_CHUNKS=120 e2e/sse-envoy/run.sh         # longer: 5× normal, ~2 min slow stream
```

`REPEAT`, `SLOW_CHUNKS` and `SLOW_INTERVAL_MS` are optional; other scenario
sizes are in `SCENARIOS` in `runner.py`. Re-running reuses the bootstrapped
database; run `down` first for a fresh one.

Raw output: `e2e/sse-envoy/results/run-<UTC stamp>.json` and `results/latest.json`
(git-ignored). Each result row contains client timings, event classification,
mock send/stop times, user/token quota deltas and the new `logs` rows.

## Scenarios (same input on both paths, interleaved direct/envoy)

| Scenario | Mock behaviour | Client |
|---|---|---|
| `normal` (×REPEAT, default 3) | role+ping at 0, first content at 300 ms, 20 chunks every 50 ms, finish, usage 1000/500, `[DONE]` | reads to end |
| `slow_long` | first content at 1 s, 20 chunks every 1 s (~21 s, longer than Envoy's default route timeout) | reads to end |
| `client_cancel` | 100 chunks every 200 ms | closes the socket after 5 content events |
| `upstream_abort` | 20 chunks every 50 ms, closes the TCP connection after 8 (no terminating chunk, no usage, no `[DONE]`) | reads to end |

Metric definitions:

- **TTFT (content)**: request start → first SSE event whose `delta.content` is non-empty. Response headers, `:` comments, the role chunk and empty deltas do not count.
- **chunk lag**: client receive time of content *i* − mock send time of content *i* (same Docker VM clock).
- **streamed incrementally**: the first content reached the client before the mock wrote its last content.
- **upstream stop after cancel**: mock's first failed write − client cancel time (resolution is one mock interval, 200 ms, because a closed peer is only detected on write).
- **accounting**: user `quota`/`used_quota` and token `remain_quota`/`used_quota` before/after, and new `logs` rows. Test pricing: model ratio 1, completion ratio 2, group ratio 1 → known usage 1000/500 ⇒ 2000 quota.

## Cleanup

```bash
e2e/sse-envoy/run.sh down     # removes this project's containers, network and PostgreSQL volume
docker image rm newapi-sse-e2e/new-api:local newapi-sse-e2e/runner:local   # optional
rm -rf e2e/sse-envoy/results  # optional
```

Only resources of compose project `newapi-sse-e2e` are touched.

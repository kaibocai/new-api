# SSE baseline results — direct vs Envoy (local, mock upstream)

Source: `e2e/sse-envoy/results/run-20261221T200306Z.json` (git-ignored raw output,
second full run). The first full run (`run-20261221T193349Z.json`) gave the same
numbers within ±10 ms on every metric and identical accounting. A third,
shortened run (`REPEAT=1 SLOW_CHUNKS=3`, `run-20261221T200555Z.json`) only
checked that the env overrides reach the runner; it is not a full baseline.

Environment: branch `e2e/sse-envoy-baseline` at `712452ffe` (+ this harness,
uncommitted), New API built from that checkout with `Dockerfile.dev`,
PostgreSQL 15-alpine, Redis 7-alpine, Envoy v1.32.3, Docker Desktop 28.0.4
(macOS, 16 vCPU). HTTP/1.1 everywhere, client inside the compose network.
Single runs per path except `normal` (3 each); no load test.

## Measured (observed facts)

### Timing (ms from request start; median for `normal`)

| Scenario | Path | Headers | TTFT content | End | Chunk lag median / max | Incremental | Complete + `[DONE]` |
|---|---|---|---|---|---|---|---|
| normal | direct | 306.3 | **356.4** | 1290.1 | 51.4 / 55.7 | yes | yes / yes |
| normal | envoy | 306.1 | **358.0** | 1301.8 | 51.8 / 56.7 | yes | yes / yes |
| slow_long (~20 s) | direct | 1005.5 | **2007.9** | 20037.1 | 1001.3 / 1003.6 | yes | yes / yes |
| slow_long (~20 s) | envoy | 1005.5 | **2006.1** | 20044.3 | 1001.7 / 1004.3 | yes | yes / yes |
| client_cancel | direct | 306.8 | 507.6 | 1321.7 (cancel) | 204.3 / 204.6 | yes | n/a |
| client_cancel | envoy | 306.5 | 506.4 | 1311.0 (cancel) | 201.5 / 201.7 | yes | n/a |
| upstream_abort | direct | 307.0 | 358.0 | 676.3 | 52.2 / 53.0 | yes | 8 of 8 sent / see below |
| upstream_abort | envoy | 308.9 | 359.8 | 677.3 | 52.2 / 53.1 | yes | 8 of 8 sent / see below |

Mock reference: first content leaves the mock ≈ 303–305 ms after request start
(`normal`), ≈ 1004 ms (`slow_long`).

- **Envoy overhead is not measurable at this resolution**: TTFT difference
  +1.6 ms (normal) / −1.8 ms (slow), chunk-lag medians within 0.5 ms. Envoy
  added `server: envoy` and dropped `connection: keep-alive`; `content-type:
  text/event-stream`, `x-accel-buffering: no`, chunked encoding preserved.
- **Not buffered to the end** on either path: content arrives spread out at
  the upstream cadence, the first content arrives long before the mock writes
  the last one.
- **One-event hold-back in New API (both paths)**: every content chunk reaches
  the client ≈ one upstream inter-chunk interval after the mock sends it (50 ms,
  1000 ms, 200 ms lag in the three schedules). Response headers and the role
  chunk, which the mock sends at t≈3 ms, reach the client only when the first
  content arrives at New API (headers ≈ 306 ms / 1005 ms). Consequently
  client-visible TTFT = upstream first content + next upstream gap (slow stream:
  ≈ 2.0 s instead of ≈ 1.0 s). Cause in code: `OaiStreamHandler`
  (`relay/channel/openai/relay-openai.go`) writes `lastStreamData` only when the
  next event arrives. The consume log's `frt` (≈ 305 ms / 1004 ms) measures
  upstream arrival, not what the client saw.
- **Upstream `: ping` comment lines are dropped** by New API's stream scanner
  (0 comments seen by the client on both paths); New API's own ping is off by
  default (`ping_interval_enabled=false`).
- TTFT excluded headers, the role chunk and empty deltas; on both paths the
  first event the client saw was the role chunk (at the same time as headers),
  and the first non-empty content ≈ 50 ms later.

### Disconnects

| Scenario | Path | Client saw | Upstream (mock) | New API log |
|---|---|---|---|---|
| client_cancel | direct | 5 content, closed socket | first failed write **404.9 ms** after cancel; wrote 7 of 100 chunks, then `BrokenPipeError` | `stream ended: reason=client_gone end_error="context canceled", received=7` |
| client_cancel | envoy | 5 content, closed socket | first failed write **401.1 ms** after cancel; wrote 7 of 100 | same; Envoy access log flag `DC` (downstream connection termination) |
| upstream_abort | direct | HTTP 200, all 8 contents, then a **synthesized usage chunk (46/24) and `[DONE]`**, no `finish_reason`, no error event; stream ended 7.3 ms after the abort | closed TCP after 8 contents, no terminator | `scanner error: unexpected EOF`, `reason=scanner_error` |
| upstream_abort | envoy | identical to direct (7.6 ms) | same | same |

- The client cancel propagates through Envoy to New API to the upstream on
  both paths; the upstream stopped producing within the mock's detection
  resolution (2 × 200 ms writes). 95 of 100 chunks were never generated.
- On upstream abort the client cannot tell the truncated stream from a normal
  one except by the missing `finish_reason`: status is 200, a usage chunk and
  `[DONE]` are emitted. This is New API behaviour, identical with Envoy.

### Accounting (user and token quota deltas, `logs` rows)

Pricing for the test model: model ratio 1, completion ratio 2, group ratio 1.
Known upstream usage 1000 prompt / 500 completion ⇒ expected **2000** quota.

| Scenario | Path | Charged (user Δ = token Δ = log quota) | Log tokens (prompt/completion) | Usage source |
|---|---|---|---|---|
| normal ×3 | direct | 2000 each | 1000 / 500 | upstream (`usage_billing_path: upstream`) |
| normal ×3 | envoy | 2000 each | 1000 / 500 | upstream |
| slow_long | direct / envoy | 2000 / 2000 | 1000 / 500 | upstream |
| client_cancel | direct / envoy | 75 / 75 | 39 / 18 | local estimate (`local_count_tokens: true`, decision `stream_not_successful`) |
| upstream_abort | direct / envoy | 94 / 94 | 46 / 24 | local estimate |

- Every request produced exactly one consume log (type 2), and user `quota`,
  user `used_quota`, token `remain_quota`, token `used_quota` moved by exactly
  the log's quota. No error/refund rows. Envoy did not change any charge.
- With known usage, the charge equals the expected 2000.
- Without upstream usage (cancel/abort), New API charges a local estimate of the
  prompt plus the text **it received from upstream** (cancel: 7 chunks read, 5
  delivered to the client). Prompt estimates differ between scenarios only
  because the scenario markers in the prompt differ; they match across paths.

### Ad hoc: Envoy with its default route timeout (not part of `run.sh`)

Same `slow_long` request through a temporary second Envoy whose config was
`envoy.yaml` without `timeout: 0s`:
HTTP 200, 13 of 20 contents, stream ended at **16.0 s** with a plain EOF — no
`[DONE]`, no error event. Envoy access log `UT` (upstream request timeout,
15003 ms). New API saw `client_gone`; the mock was stopped (`BrokenPipeError`,
15 chunks written). Charged **117** (33/42, local estimate) instead of 2000.
A deployment that keeps Envoy's 15 s default will silently truncate long
streams and fall back to estimated billing.

## Expectations vs observations

| Expectation | Observed |
|---|---|
| Envoy pass-through adds negligible latency | Yes (≤ 2 ms, within noise) |
| SSE is not buffered by Envoy or New API | Yes, but New API holds back one event |
| Client cancel stops the upstream | Yes, on both paths, ≤ ~0.4 s at 200 ms resolution |
| Charge for cancelled stream reflects what the client received | No: reflects what New API read (2 chunks more), via local estimate |
| Upstream abort is visible to the client | Not as an error: 200 + synthesized usage + `[DONE]`, only `finish_reason` missing |

## Not verified (boundaries)

- Real providers: their usage/billing on cancel, real `: ping`/keep-alive
  behaviour, and whether they keep generating after the TCP close. The mock
  stops on the first failed write.
- HTTP/2 or TLS between client/Envoy/New API; Envoy features beyond plain
  routing (buffer, compression, retries, rate limits, ext_authz); Envoy
  `stream_idle_timeout` (default 5 min) with long silent gaps.
- Streams longer than ~20 s, gaps longer than New API's `STREAMING_TIMEOUT`
  (120 s), New API ping enabled, concurrency/load, multi-node, MySQL/SQLite,
  `BATCH_UPDATE_ENABLED=true` (disabled here so balances are read immediately),
  Responses/Claude/Gemini formats, tool calls, pre-consume/trusted-quota paths
  for low balances, subscriptions.
- Timing resolution: same Docker VM clock for all containers; values are
  single-machine medians of 3 (normal) or single runs.

## Issues recorded (no business code changed)

1. One-event hold-back in `OaiStreamHandler` adds one upstream inter-chunk gap to
   client TTFT and to every chunk, and delays response headers until the first
   upstream content (independent of Envoy).
2. Upstream truncation is reported to the client as a normal completion
   (200, usage chunk, `[DONE]`); only the missing `finish_reason` reveals it.
3. Cancel/abort billing uses a local estimate of the text New API received,
   which can include chunks the client never got and can differ from what the
   provider bills.
4. Envoy's default 15 s route timeout must be disabled (`timeout: 0s`) or
   sized for SSE; otherwise long streams are cut silently and billed by estimate.

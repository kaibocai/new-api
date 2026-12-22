# SSE 基准（e2e/sse-bench）

`bench.py` 是一个轻量、有上限的 SSE 基准：把本项目自带的模拟模型 `mock-chat` 经 Envoy 和 New API 流式调用，按 N 路**同时**发起的阶段逐级推进。它只使用合成数据，不访问任何第三方模型。

- 上游是 `e2e/sse-envoy/mock_upstream.py` 的 chat 模式：固定的模拟回复，每 80 ms 发一段，每段 4 个字符，**不是推理**。
- 每一路的提示词长度相同（`SSE基准 s010 r00 i003` 这种格式），回复长度也相同：28 个内容事件；上游 usage 为 10 个提示 token、28 个补全 token。所以各阶段之间可以公平比较。
- “事件”指一段 SSE 内容，不等于 token。token 只取上游 usage 报告的值。
- 依赖只有 Python 标准库（使用 `http.client`，不经过 SDK，以便自己计时）。

## 用法

```bash
# key 文件是 JSON，含 "key"；可选 "username"/"password"，用于逐阶段核对本用户的余额和消费日志
python3 e2e/sse-bench/bench.py --base https://<host> --key-file <key.json> \
    --stages 1,10,25,50,100 --max-usd 12 --max-requests 200 \
    --gate-cmd "deploy/azure-staging/stage.sh azure-metrics --gate 30 70" \
    --out result.json
```

私有 CA 的站点要设置 `SSL_CERT_FILE`。Key 和密码不会被打印，也不会写进结果文件。

### 长流与持续运行

```bash
# 阶段写成 并发@秒数：要求 mock 每 --pace-ms（默认 80）发一段编号内容（0000、0001…），持续约这么多秒
python3 e2e/sse-bench/bench.py ... --stages 10@15,25@60,10@180 --max-usd 100
# 持续运行：25 个槽位不间断地发流，每个槽位按 --soak-mix 轮换流长度（秒；0 = 默认短回复），共 30 分钟
caffeinate -dims python3 e2e/sse-bench/bench.py ... --stages '' --soak-seconds 1800 --soak-slots 25 \
    --soak-mix 0,15,0,60 --max-usd 1500 --max-requests 5000
```

- 长流由提示词里的 `[pace:段数x毫秒]` 触发，只在基准里使用；没有这个标记时，mock 的行为和以前完全相同。
- 长流的 usage 仍是“每段 1 个补全 token”，提示 token 按字符数折半，所以应扣额度可以逐流核对。
- 持续运行遇到第一个不完整的流就停止；每 60 秒执行一次 `--gate-cmd`，按 `--soak-window`（默认 300 秒）分窗口汇总。
- **本机必须防止休眠**（`caffeinate`）。一次 10 路 × 180 秒的运行中，Mac 进入了待机：服务端用单调时钟测得的时长正常，但客户端按墙钟计算的截止时间提前到了，3 路被误记为超时。
- `--envoy-admin URL` 每秒采样 Envoy 的连接数和请求数；`--docker-project NAME` 每 10 秒采样容器的 CPU 和内存。客户端每秒自己记录正在进行的流数，所以短峰值不依赖 15 秒一次的 Prometheus 快照。

### TTFT 分段（attribute.py）

```bash
python3 e2e/sse-bench/bench.py ... --keep-streams --out result.json      # 保存每路的计时和 New API request id
docker logs <project>-envoy-1 > envoy.log; docker logs <project>-mock-upstream-1 > mock.log   # 需要 CC_MOCK_TIMING=1
python3 e2e/sse-bench/attribute.py --result result.json --key-file key.json --base <url> \
    --envoy-log envoy.log --mock-log mock.log --out attribution.json
```

- 每个请求带 `X-Bench-Id`（和提示词里的 `sNNN rNN iNNN` 相同）。
- 测试栈中有三份计时，都按请求关联起来：
  - Envoy 访问日志：请求开始时间，以及到“发给 New API”“收到 New API 首字节”“首字节发给客户端”的微秒偏移；
  - mock 计时（`MOCK_TIMING=1`）：收到请求、写出 role 帧、写出首段内容和末段的时刻；
  - New API 消费日志里的 `frt`：从选定渠道（令牌鉴权之后）到收到上游第一帧有内容数据。
- Envoy 和 mock 在同一台主机上，读同一个时钟，墙钟时刻可以直接相减；客户端时间只作为时长使用。
- 各段的定义写在 `attribute.py` 文件头。所有分位数都是**逐请求计算各段后**再取分位，不是用分位数相减。

## 阶段门槛与上限

每个阶段开始前检查以下上限；任何一项不满足，就停止，并写出已测到的结果：

| 项目 | 默认值 |
|---|---|
| 整个运行的总流数 `--max-requests` | 200 |
| 按单价预估的总花费 `--max-usd` | $2 |
| 单阶段超时 `--stage-timeout` | 90 s，超时的流算失败 |
| `--rounds` | 每档轮数；不指定时单路 5 轮、其他档 1 轮。指定后对所有档生效（例如 `--stages 1 --rounds 1` 只发 1 个请求） |
| `--gate-cmd` | 每阶段前执行一次，退出码非 0 就停止。Azure 上用 `stage.sh azure-metrics --gate <最少 CPU 积分> <最高 CPU%>` |

每个阶段结束后还要通过以下检查，否则不进入下一阶段：
- 每一路都返回 200，以 `stop` 和 `[DONE]` 结束；
- 内容完整且顺序正确：与 mock 的确定性回复逐段比较；
- TTFT p95 不超过 `--ttft-p95-ms`（默认 3000）；
- 实际扣费等于 usage × 价格，新增消费日志数等于成功流数。

Ctrl-C 会中止运行，已测结果照常写入。

## 记录的指标（每阶段）

| 指标 | 含义 |
|---|---|
| `peak_concurrent_per_round`、`all_overlap_s_per_round` | 按每一路实际开始、结束时间算出的峰值并发；所有流**同时**存在的时间窗口长度 |
| `connect_ms` | TCP + TLS 建连 |
| `headers_ms` | 请求发出 → 响应头到达 |
| `ttft_ms` | 请求发出 → 第一段**非空内容**。role 帧、ping、空 delta 不算 |
| `event_gap_ms` | 相邻内容事件的间隔，mock 固定为 80 ms |
| `stream_ms` | 请求发出 → 最后一段内容 |
| 分位数 | 都附带样本数 n |
| `tcp_rtt_ms` | 纯 TCP 握手，一个网络往返 |
| `gateway_ttft_overhead_ms_est` | **粗略估算**：TTFT p50 − 一个网络往返 − mock 首段前固定的 80 ms。用分位数相减，而且没有扣除下面 D 节发现的“晚一帧”，只供参考；准确的拆分用 `attribute.py` |
| `gaps_over_1s`、每路 `max_gap_ms` | 中途超过 1 秒的停顿次数；每一路最长的事件间隔 |
| `sampler` / `timeline` / `docker` | 客户端每秒记录的进行中流数（`open`）和已开始收内容的流数（`content`）；可选的 Envoy 指标（每秒）和容器 CPU、内存（每 10 秒） |
| `accounting` | 本用户余额的变化、按 usage × 价格应扣的值、新增消费日志数 |

资源利用率不在客户端测，而是按每阶段记录的 `window_utc`，到监控里看同一时间段：VM 上的 Prometheus/Grafana（`cosmocai monitor`），或 Azure 平台指标（`stage.sh azure-metrics`）。

## 实测结果（2026-12-22）

### A. 本机隔离栈

同一份 staging 编排（`deploy/azure-staging/app`），项目名 `cosmocai-bench`，只在 127.0.0.1:18445 上运行。测完已删除，包括数据和镜像。测试管理员和测试用户都是一次性的，额度通过管理员的“增加额度”加给测试用户。

| 并发 | 成功 / 完整 / 有序 | 真实重叠 | TTFT p50 / p95 / p99（ms） | 事件间隔 p50 / p95 / max（ms） | 网关开销估算 | 扣费 = 应扣，日志数 |
|---|---|---|---|---|---|---|
| 1 ×5 轮 | 5/5/5 | — | 170 / 174 / 174 | 81.8 / 85.1 / 86.5 | 88 ms | 165,000 = 165,000，5 条 |
| 10 | 10/10/10 | 10 路，2.30 s | 166 / 186 / 189 | 81.2 / 84.2 / 86.4 | 84 ms | 330,000 = 330,000，10 条 |
| 25（mock 修复后） | 25/25/25 | 25 路，2.31 s | 171 / 174 / 175 | 81.1 / 85.3 / 96.1 | 90 ms | 825,000 = 825,000，25 条 |
| 100（mock 修复后） | 100/100/100 | 100 路，2.30 s | 259 / 282 / 286 | 81.0 / 82.2 / 84.8 | 177 ms | 3,300,000 = 3,300,000，100 条 |

**第一次运行发现的是 mock 的问题，不是网关的问题。** Python 的 `ThreadingHTTPServer` 默认监听队列只有 5，所以：
- 25 路时：TTFT p90 约 1.24 s，原因是 SYN 被丢后约 1 s 重传；
- 50 路时：3 路返回 500。New API 日志为 `connection reset by peer`（连接 mock 时）。这 3 路没有扣费，也没有消费日志，阶段门槛按设计停止了运行。

把 `mock_upstream.py` 的 `request_queue_size` 改为 256 之后，25 路和 100 路都通过。50 路因为本机测试额度不够，没有在修复后重跑；100 路已覆盖更高的负载。

### B. Azure Staging

路径：Mac → 公网 HTTPS（Let's Encrypt）→ Azure L4 LB → Envoy → New API → mock-chat，B2ms 单节点。测试客户 `stgtest<随机后缀>` 是通过正常注册创建的普通用户，额度由站点管理员在后台增加 $12。

| 并发 | 成功 / 完整 / 有序 | 真实重叠 | 响应头 p50（ms） | TTFT p50 / p95（ms） | 事件间隔 p50 / p95 / max（ms） | 扣费 = 应扣，日志数 |
|---|---|---|---|---|---|---|
| 1 ×5 轮 | 5/5/5 | — | 154 | 235 / 235 | 80.5 / 129 / 147 | 165,000 = 165,000，5 条 |
| 10 | 10/10/10 | 10 路，2.56 s | 367 | 367 / 381 | 80.0 / 144 / 173 | 330,000 = 330,000，10 条 |
| 25 | 25/25/25 | 25 路，2.65 s | 652 | 674 / 731 | 80.2 / 146 / 172 | 825,000 = 825,000，25 条 |
| 50 | 50/50/50 | 50 路，2.51 s | 456 | 536 / 814 | 80.1 / 143 / 172 | 1,650,000 = 1,650,000，50 条 |

- **网络往返**：TCP 握手中位数约 66 ms（另行测量）。按此估算，单路的网关开销约 88 ms（235 − 66 − 80），与本机一致。
- **10 路时变慢**：响应头和 TTFT 比单路多出约 130 ms；本机直到 25 路都没有这个现象。这是观测事实，原因尚未查明，可能是 B2ms 的 2 个 vCPU、Envoy 并发 TLS，或 New API 的并发处理。监控上线后可以对照查看。之后的逐请求分段（D 节）显示，25 路时的增量几乎都在“New API 选定渠道到 mock 收到请求”这一段。
- **事件间隔**：p95 为 130–145 ms，本机为 85 ms。抖动来自公网和 TLS 分段，但内容和顺序都完整。
- **CPU 积分**：两个阶段前，Azure 平台指标显示 CPU 约 5%，CPU Credits Remaining 约 332，门槛通过。
- **扣费路径**：1、10、25 路时余额高于 $10，New API 不走预扣，按“信任额度”直接结算。50 路开始时余额为 $9.29，低于 $10，走预扣路径；50 路全部成功，实扣仍等于应扣，日志 50 条。
- **25、50 路**（2026-12-22，发布 45ce2213，mock 监听队列修复已生效）：
  - 全部 200，以 `stop` 和 `[DONE]` 结束，每路 28 个内容事件，内容完整、顺序正确；每路 usage 为 10 个提示 token、28 个补全 token；每路扣费 33,000。
  - TTFT 主要增加在响应头之前，即 Envoy 和 New API 在转发前的鉴权、额度检查和数据库处理，以及 mock 的首个响应头。连接建立（TCP + TLS）p50 为 180 ms 和 233 ms。按 TTFT p50 − 一个往返 − 80 ms 估算，网关开销约为 525 ms（25 路）和 390 ms（50 路）。
  - 50 路的 p50 反而低于 25 路，样本只有各 1 轮，波动较大，不能据此下结论。
  - 事件间隔与单路相同，流开始后没有额外卡顿。
- **资源**：
  - 每阶段前门槛通过。25 路前，CPU Credits Remaining 为 334.3，5 分钟平均 CPU 42.4%（受刚结束的发布构建影响）；50 路前分别为 334.1 和 32.3%。之后的 5 分钟平均 CPU 为 16.9%，积分 334.2。
  - VM 上的 Prometheus：阶段所在的 1 分钟内，平均 CPU 为 7.8% 和 8.8%，最低可用内存约 6.4 GB；Envoy 下游 5xx 为 0。
- **余额**：测试客户钱包从 $10.94 减到 $5.99（已用 3,004,500 额度），Key 剩余 $4.99。按用户选择没有跑 100 路，也没有追加额度。
- **监控的局限**（实测发现）：
  - Prometheus 每 15 秒抓取一次，抓不到这种约 3 秒的突发，所以活跃连接数的瞬时值读数为 0。要看并发，需要用计数器，或缩短抓取间隔。
  - node-exporter 没有使用宿主机网络，网卡流量指标是它自己容器的，不代表 VM。VM 网络请看 Azure 平台指标。

### D. TTFT 分段（2026-12-22）

**结论**
- 本机：Envoy 和 New API 自身的处理时间（不含客户端建连、网络和上游等待）在 1、10、25、50 路时 p95 都不超过 33 ms，265 个请求全部低于 100 ms。
- Staging（发布 1ac8ffb9 后逐请求对齐，见“Azure Staging 逐请求分段”）：单路时网关处理为 20.4 ms，**25 路时 p95 为 342.5 ms，未达到 100 ms**。几乎全部落在“New API 选定渠道到 mock 收到请求”这一段，其中包含 mock 自身接受连接的排队，New API 与 mock 各占多少仍分不开。
- 另外发现 New API 结构上会让首段内容**晚一个上游帧间隔**才发出（见“晚一帧”），这不是处理开销。

**本机隔离栈**：每个请求都对齐了 Envoy、mock 和 `frt` 三份记录（265/265）。下表为各段 p50 / p95（ms）：

| 并发 × 轮数 | 网关处理（gateway_proc） | 其中 New API 转发前 | 其中鉴权和选渠道 | 其中额度检查到 mock 收到 | New API 转发首帧本身 | Envoy 进 + 出 | 晚一帧（holdback） | 客户端与本机网络 | 客户端 TTFT |
|---|---|---|---|---|---|---|---|---|---|
| 1 × 10 | 4.2 / 6.5 | 3.5 / 5.7 | 0.7 / 3.0 | 2.5 / 3.6 | 0.2 / 0.7 | 0.2 / 0.9 | 82.0 / 85.2 | 1.3 / 2.3 | 168 / 177 |
| 10 × 3 | 5.2 / 7.2 | 4.6 / 6.9 | 0.8 / 2.0 | 3.1 / 6.1 | 0.2 / 0.5 | 0.1 / 0.3 | 80.9 / 81.6 | 1.1 / 1.9 | 168 / 171 |
| 25 × 3 | 7.2 / 22.3 | 6.9 / 22.0 | 0.9 / 2.5 | 5.9 / 20.7 | 0.1 / 0.2 | 0.1 / 0.3 | 80.9 / 81.4 | 1.3 / 2.9 | 171 / 186 |
| 50 × 3 | 15.2 / 32.1 | 15.0 / 32.0 | 4.0 / 29.1 | 4.7 / 14.0 | 0.1 / 0.2 | 0.1 / 0.4 | 80.8 / 81.4 | 2.2 / 3.9 | 179 / 196 |

- “鉴权和选渠道”与“额度检查到 mock 收到”按 `frt` 推算：New API 的起点 ≈ mock 写出首段内容的时刻 − `frt`。`frt` 只精确到 1 ms，所以这两列有 ±1–2 ms 误差；两列之和（“New API 转发前”）是直接测得的。
- **晚一帧**：New API 的 OpenAI 流处理（`relay/channel/openai/relay-openai.go`，`lastStreamData`）每收到下一帧，才发出上一帧。所以 role 帧要等首段内容到达才发出，首段内容要等第二段到达才发出。
  - 实测首字节从 New API 出来的时间，比 mock 写出 role 帧晚约 81 ms，正好等于 mock 的帧间隔。
  - 客户端看到首段内容，比看到首字节再晚一个间隔（`content_extra` ≈ 0）。
  - 影响：客户端 TTFT 比上游真实首段晚“上游第 1、2 段之间的间隔”：mock 为 80 ms，真实模型取决于它的出字节奏。
  - 这是核心转发逻辑，本次只记录，没有修改。
- **客户端没有引入等待**：每个请求的“客户端与本机网络”（客户端收到响应头 − Envoy 发出首字节）p95 不超过 4 ms；TTFT 从建连完成后开始计时，建连（TCP + TLS）单独记录。
- 并发增加时，主要变化在 New API 转发前（50 路 p95 32 ms）；mock 写出 role 帧在 50 路时 p95 为 3.3 ms。

**Azure Staging**（运行 45ce2213，未发布新的日志格式）：只能对齐客户端计时和消费日志里的 `frt`，三档全部对齐（45/45）。

| 并发 × 轮数 | TCP 往返 | 建连 p50 / p95 | 响应头 p50 / p95 | TTFT p50 / p95 | `frt` p50 / p95 / max | TTFT − `frt`（逐请求）p50 / p95 | 扣费 = 应扣，日志 |
|---|---|---|---|---|---|---|---|
| 1 × 10 | 70 | 172 / 221 | 168 / 296 | 257 / 333 | 92 / 99.5 / 100 | 164 / 240 | 330,000 = 330,000，10 条 |
| 10 × 1 | 66 | 159 / 163 | 366 / 387 | 444 / 465 | 143.5 / 303 / 309 | 222 / 322 | 330,000 = 330,000，10 条 |
| 25 × 1 | 68 | 156 / 174 | 398 / 433 | 477 / 514 | 325 / 362 / 377 | 150 / 172 | 825,000 = 825,000，25 条 |

- `frt` 覆盖的区间：New API 额度检查、请求转换、连接 mock、mock 写出 role 帧，加上 mock 固定的 80 ms，直到 New API 收到首段内容。本机同一区间 p50 约 85–87 ms（50 路时 p95 95 ms）；Staging 在 10 路时 p95 为 303 ms，25 路时 p50 就已经到 325 ms。所以 **Staging 的变慢有很大一部分在这个区间内**。
- 这个区间里 New API 和 mock 各占多少，Staging 上分不开：mock 也跑在同一台 2 vCPU 的 B2ms 上，需要 mock 计时日志才能拆开。
- TTFT − `frt` 包括：一个网络往返、Envoy、令牌鉴权和选渠道、晚一帧的约 80 ms，以及客户端读取。单路时它的 p95 达 240 ms，波动大。不发布新的 Envoy 日志格式，无法继续拆分。
- 结论：**不能证明** Staging 的网关处理 p95 在 100 ms 内；10 路和 25 路时，仅 `frt` 减去 mock 的 80 ms，p95 就超过 200 ms。
- 费用：45 路共 1,485,000 额度（$2.97）。之后测试客户钱包约 $3.02，Key 剩余约 $2.02。

**Azure Staging 逐请求分段**（2026-12-22 16:0x UTC，运行 1ac8ffb9；已重启 Envoy，mock 以 `restart-mock 1` 开启计时）

按授权只跑单路 1 次和 25 路 1 轮，共 26 个请求。每个请求都对齐了 Envoy 日志、mock 计时和 `frt`（1/1、25/25），各段先逐请求计算，再取分位数。下表为 p50 / p95（ms），单路只有 1 个样本：

| 段 | 单路 × 1 | 25 路 × 1 |
|---|---|---|
| 网关处理（gateway_proc，不含晚一帧） | 20.4 | 300.6 / 342.5 |
| 网关含晚一帧（gateway） | 100.8 | 381.0 / 422.9 |
| 其中 Envoy 入 | 0.3 | 1.1 / 7.6 |
| 其中 New API 鉴权和选渠道（按 `frt` 推算，±1–2 ms） | 3.7 | 13.5 / 25.4 |
| 其中 New API 选定渠道到 mock 收到请求（按 `frt` 推算） | 16.0 | 282.4 / 323.6 |
| 其中 New API 转发首帧本身 | 0.3 | 0.3 / 1.4 |
| 其中 Envoy 出 | 0.1 | 0.1 / 0.1 |
| 晚一帧（holdback） | 80.4 | 80.3 / 82.7 |
| mock 收到到写出 role 帧 | 0.7 | 0.3 / 2.8 |
| 客户端与公网（client_net） | 61.0 | 92.0 / 233.7 |
| 首段内容比首字节多出的时间（content_extra） | 2.1 | −1.5 / 47.1 |
| 客户端 TTFT | 245 | 575 / 595 |
| `frt` | 97 | 363 / 404 |

- **结论**：单路时，网关处理为 20.4 ms，含晚一帧为 100.8 ms。25 路时，网关处理 p95 为 342.5 ms，含晚一帧 p95 为 422.9 ms，**未达到 100 ms 的目标**。
- **集中在哪里**：25 路时，几乎全部增量落在“New API 选定渠道到 mock 收到请求”这一段（p95 323.6 ms）。Envoy 入和出、New API 转发首帧、mock 写 role 帧都只有几毫秒。
- **测量边界**：mock 的“收到”时刻取在 `do_POST` 开始处，即 TCP 接受、开线程、解析请求头之后。所以这一段同时包含 New API 的额度预扣、请求转换和连接 mock，以及 mock（单进程 Python，与 New API 在同一台 2 vCPU VM 上）接受连接的排队。**仅凭这些数据分不开两者**。
- **未经证实的可能因素**（只是推测）：
  - 测试余额已低于 $10，New API 走预扣路径，同一用户、同一 Key 的 25 个并发请求会写同一行额度；
  - mock 在 2 vCPU 上同时接受 25 个连接时排队。
  - 本机 50 路这一段 p95 只有 14 ms，两种环境的 CPU 和余额路径都不同。
- **客户端没有拉长网关数字**：网关各段只用 VM 上 Envoy 与 mock 的同一时钟计算，客户端时间只作为时长使用。25 路时客户端与公网 p95 为 233.7 ms，是在网关之外另算的。
- **其他检查**：26 个流全部完整、有序、正常结束；25 路事件间隔 p95 141.6 ms，最大 171 ms，没有超过 1 秒的停顿；实扣 = 应扣（33,000；825,000），消费日志 1 + 25 条。
- **资源**：发布刚结束时 CPU 门槛（≤70%）一度不通过，原因是 Azure 指标的时间窗口里还包含镜像构建；VM 上实时 CPU 约 9% 在用。等门槛通过后才开始。CPU 积分约 394。
- **费用**：26 个请求共 858,000 额度（$1.716）。之后钱包 $1.305，Key 剩 $0.305。

### E. 长流与持续运行（本机隔离栈，2026-12-22）

只在本机做，没有在 Staging 上做（原因见下）。mock 每 80 ms 发一段，每段 1 个补全 token。额度是测试管理员加给一次性测试用户的模拟额度。

| 阶段 | 成功 / 完整 / 有序 | 全部同时存在的时长 | TTFT p50 / p95（ms） | 事件间隔 p50 / p95 / max（ms） | 超过 1 秒的停顿 | 每路时长 p50 | 扣费 = 应扣，日志 |
|---|---|---|---|---|---|---|---|
| 10 路 × 15 秒 | 10/10/10 | 15.3 s | 175 / 179 | 81.2 / 83.8 / 90.2 | 0 | 15.3 s | 1,965,000 = 1,965,000，10 条 |
| 25 路 × 60 秒 | 25/25/25 | 约 61 s | 173 / 179 | 81.1 / 84.5 / 92.2 | 0 | 61 s | 18,962,500 = 18,962,500，25 条 |
| 10 路 × 180 秒（第 1 次） | 7/7/7，3 路被客户端记为超时 | — | 180 / 180 | 81.2 / 84.4 / 226 | 0 | 183.6 s | 实扣 22,585,000，日志 10 条（10 路全扣） |
| 10 路 × 180 秒（防休眠后重跑） | 10/10/10 | 约 183 s | 175 / 177 | 81.1 / 83.4 / 92.8 | 0 | 183.6 s | 22,585,000 = 22,585,000，10 条 |
| 25 路混合 × 30 分钟 | 2260/2260/2260 | 一直有 25 路同时进行（每秒采样 1864 次，p50 = 25） | 165 / 168（max 176） | 81.1 / 83.6 / 117 | 0 | 见下 | 581,616,500 = 581,616,500，2260 条 |

- **第 1 次 180 秒运行**：
  - `pmset` 日志显示，Mac 在 08:27–08:34 进入了待机，Docker 虚拟机随之暂停。
  - Envoy 日志中 10 路都是 200，各发出完整的 461,897 字节，时长 183.6 s（单调时钟）。10 路都按完整用量扣费。
  - 客户端按墙钟计算的截止时间在待机期间被跨过，所以把 3 路记为超时。这是测试主机待机造成的，不是网关问题。重跑和持续运行都用 `caffeinate` 防止休眠。
- **混合流量**：每个槽位依次发短回复（约 2.3 s）、15 秒、短回复、60 秒，循环 30 分钟。
  - 按长度统计：短流 1125 路、15 秒 563 路、60 秒 572 路，TTFT p95 分别为 168、168、168 ms，事件间隔最大分别为 105、115、117 ms。
  - 每 5 分钟一个窗口，共 6 个窗口：每窗口 348–400 路，TTFT p95 为 167.9–168.9 ms，事件间隔 p95 为 83.5–83.8 ms，没有逐步变差。
- **资源与连接趋势**（30 分钟，每 10 秒一次 `docker stats`，共 177 次；前 1/4 时段平均 → 后 1/4 时段平均）：

  | 容器 | 内存（MiB） | 内存最大（MiB） | CPU p50 / p95 / max（Docker 虚拟机的单核百分比） |
  |---|---|---|---|
  | New API | 80 → 78 | 96 | 5.8 / 8.1 / 9.5 |
  | Envoy | 75 → 75 | 77 | 4.4 / 5.4 / 8.4 |
  | PostgreSQL | 49 → 51 | 54 | 0.7 / 2.3 / 3.9 |
  | Redis | 12 → 12 | 13 | 0.6 / 0.9 / 1.2 |
  | mock | 14 → 14 | 14 | 4.5 / 5.6 / 7.7 |

  - Envoy 每秒采样：进行中的请求数前后都约为 25（max 26），活动连接数没有增长。
  - Envoy 到 New API 的连接池稳定在 99 个，后续 25 路 × 15 秒的复核中没有再增长：连接被复用，没有泄漏迹象。
  - 持续运行中的连接数采样把监听器、连接管理器和每个 worker 的计数加在了一起，大约是实际值的 3 倍，但前后平稳（约 80 → 78）。之后已改为只取连接管理器和集群的计数，并用复核运行验证：客户端连接 25、New API 请求 25。
- **第一次 30 分钟运行作废**：流量本身全部完成，Envoy 日志 2279/2279 为 200。但结束时测试用户的登录 token 已经过期，核对余额返回 401，脚本在写出结果之前退出，客户端结果丢失。已改为遇到 401 自动重新登录，并在核对余额前先保存结果，然后完整重跑，即上表的数据。
- **为什么没在 Staging 上做**：
  - Staging 已运行 1ac8ffb9，mock 已支持 `[pace:…]` 长流模式。
  - 测试 Key 只剩 $0.305，钱包 $1.305。
  - 按“10 路 × 15 秒”估算：500 ms 间隔约 $0.8，80 ms 间隔约 $3.9，都超过 Key 余额。要做就需要追加额度或调整 Key，本轮按要求都没有做。

### C. 尚未完成

- Staging 的 100 路：按用户选择不跑。
- Staging 的 TTFT 细分：已逐请求拆到各段（见 D 节）。25 路时“New API 选定渠道到 mock 收到请求”这一段里，New API（额度预扣、请求转换、连接）和 mock 接受连接的排队各占多少，仍分不开。要分开，需要在 mock 里记录 TCP 接受时刻，或者把 mock 移到另一台机器；后者需要新资源，没有做。
- Staging 每档只有 1 轮，单路只有 1 个样本，分位数只能作参考。
- Staging 的长流和持续运行：代码已发布，但 Key 余额（$0.305）不够（见 E 节）。
- 30 分钟以上的持续运行，以及长于 180 秒的单路流，都没有测。
- 只测正常业务，不做极限压测；没有覆盖低余额走预扣时的长流。
- “晚一帧”只是记录了现象，没有修改核心转发逻辑。

## 重现（本机隔离栈）

```bash
cd deploy/azure-staging
export CC_PROJECT=cosmocai-bench CC_DATA=/tmp/cosmocai-bench CC_FQDN=cosmocai-stg.localtest \
       CC_PUBLIC_IP=127.0.0.1 CC_PUBLIC_PORT=18445 CC_HTTPS_BIND=127.0.0.1:18445 \
       CC_ENVOY_ADMIN_PORT=19902 CC_IMAGE_TAG=bench CC_PROM_PORT=19090 CC_GRAFANA_PORT=13300 CC_MOCK_TIMING=1
./app/cosmocai up && ./app/cosmocai monitor up && ./app/cosmocai unlock-setup 10
export SSL_CERT_FILE=$CC_DATA/tls/ca.pem
python3 ../../e2e/sse-bench/local_fixture.py https://127.0.0.1:18445 $CC_DATA/bench-key.json 15   # 占用初始化！只对一次性栈
./app/cosmocai lock-setup
python3 ../../e2e/sse-bench/bench.py --base https://127.0.0.1:18445 --key-file $CC_DATA/bench-key.json \
    --stages 1,10,25,100 --pause 5 --max-usd 14 --out $CC_DATA/result.json
# D、E 节用的是 $3000 模拟额度（上面 local_fixture.py 的最后一个参数），然后：
B="python3 ../../e2e/sse-bench/bench.py --base https://127.0.0.1:18445 --key-file $CC_DATA/bench-key.json \
   --keep-streams --envoy-admin http://127.0.0.1:19902 --docker-project cosmocai-bench --pause 5"
$B --stages 1 --rounds 10 --out $CC_DATA/attr-1.json && $B --stages 10,25,50 --rounds 3 --max-usd 50 --max-requests 400 --out $CC_DATA/attr-n.json
docker logs cosmocai-bench-envoy-1 > $CC_DATA/envoy.log 2>&1; docker logs cosmocai-bench-mock-upstream-1 > $CC_DATA/mock.log 2>&1
python3 ../../e2e/sse-bench/attribute.py --result $CC_DATA/attr-n.json --key-file $CC_DATA/bench-key.json \
   --base https://127.0.0.1:18445 --envoy-log $CC_DATA/envoy.log --mock-log $CC_DATA/mock.log --out $CC_DATA/attribution.json
caffeinate -dims $B --stages 10@15,25@60,10@180 --max-usd 100 --max-requests 100 --out $CC_DATA/long.json
caffeinate -dims $B --stages '' --soak-seconds 1800 --soak-slots 25 --soak-mix 0,15,0,60 --max-usd 1300 \
   --max-requests 5000 --out $CC_DATA/soak.json
# 清理
docker compose -p cosmocai-bench -f app/docker-compose.yml -f app/monitoring/compose.monitoring.yml \
    --env-file $CC_DATA/secrets.env down -v && docker image rm cosmocai/new-api:bench && rm -rf $CC_DATA
```

在 Docker Desktop 上，`node-exporter`（`pid: host`）在一次清理时卡在不可中断的 I/O 状态（D），`down` 和 `rm -f` 都删不掉它。它没有发布端口，也不占 CPU，重启 Docker Desktop 后会消失；之后再执行 `docker rm -f cosmocai-bench-node-exporter-1 && docker network rm cosmocai-bench_default`。

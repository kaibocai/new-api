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

## 阶段门槛与上限

每个阶段开始前检查以下上限；任何一项不满足，就停止，并写出已测到的结果：

| 项目 | 默认值 |
|---|---|
| 整个运行的总流数 `--max-requests` | 200 |
| 按单价预估的总花费 `--max-usd` | $2 |
| 单阶段超时 `--stage-timeout` | 90 s，超时的流算失败 |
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
| `gateway_ttft_overhead_ms_est` | **估算值**：TTFT p50 − 一个网络往返 − mock 首段前固定的 80 ms，即 Envoy、New API（鉴权、额度检查、转发）和本机内部各跳的耗时 |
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
- **10 路时变慢**：响应头和 TTFT 比单路多出约 130 ms；本机直到 25 路都没有这个现象。这是观测事实，原因尚未查明，可能是 B2ms 的 2 个 vCPU、Envoy 并发 TLS，或 New API 的并发处理。监控上线后可以对照查看。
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

### C. 尚未完成

- Staging 的 100 路：按用户选择本轮不跑。
- 并发时 TTFT 变慢的原因：已确认主要发生在响应头之前，但还没细分到 Envoy、New API 还是数据库。
- 长流和持续运行：mock chat 模式每路固定约 2.3 s。更长的流要用 `[run:]` 脚本模式，它固定报告 1000/500 token，在 staging 价格下每路约 $2，不适合用于基准。
- 只测正常业务，不做极限压测；没有覆盖低余额走预扣时的并发行为。

## 重现（本机隔离栈）

```bash
cd deploy/azure-staging
export CC_PROJECT=cosmocai-bench CC_DATA=/tmp/cosmocai-bench CC_FQDN=cosmocai-stg.localtest \
       CC_PUBLIC_IP=127.0.0.1 CC_PUBLIC_PORT=18445 CC_HTTPS_BIND=127.0.0.1:18445 \
       CC_ENVOY_ADMIN_PORT=19902 CC_IMAGE_TAG=bench CC_PROM_PORT=19090 CC_GRAFANA_PORT=13300
./app/cosmocai up && ./app/cosmocai monitor up && ./app/cosmocai unlock-setup 10
export SSL_CERT_FILE=$CC_DATA/tls/ca.pem
python3 ../../e2e/sse-bench/local_fixture.py https://127.0.0.1:18445 $CC_DATA/bench-key.json 15   # 占用初始化！只对一次性栈
./app/cosmocai lock-setup
python3 ../../e2e/sse-bench/bench.py --base https://127.0.0.1:18445 --key-file $CC_DATA/bench-key.json \
    --stages 1,10,25,100 --pause 5 --max-usd 14 --out $CC_DATA/result.json
# 清理
docker compose -p cosmocai-bench -f app/docker-compose.yml -f app/monitoring/compose.monitoring.yml \
    --env-file $CC_DATA/secrets.env down -v && docker image rm cosmocai/new-api:bench && rm -rf $CC_DATA
```

# 流式延迟与滚动替换演练（e2e/latency-bench）

用官方 OpenAI Python SDK 从客户端测量 SSE 流式请求，有两类用途：

1. 对比同一模型在两条路径上的表现：经 New API 网关（`--gateway-url`），和直连 OpenAI 兼容上游（`--direct-url`）。也可以只对网关做 5 路并发测试。
2. 滚动替换演练（`--roll-drill`）：在 5 条 SSE 正在输出时，用同一镜像替换 New API 副本，检验在途流能否完整结束、新请求能否由新副本接入。**只使用模拟上游 `mock-chat`。**

工具不内置任何目标地址、模型、账号或部署信息，所有目标都必须显式传入。与 `e2e/sse-bench`（只用标准库、按阶段压测 mock-chat）不同，本目录用的是真实 SDK 的客户端视角。

## 前提

- Python 3.10+。`run.sh` 首次运行时在本目录创建 `.venv`，并安装固定版本的 `openai==3.75.0`。`.venv/` 和 `results/` 已被 git 忽略。
- 网关 Key 是 New API 控制台里的令牌（`sk-…`）。直连 Key 是上游自己的 API Key。两把 Key 都在终端无回显输入，不读取环境变量或已保存的密钥。
- 滚动替换演练还需要：
  - 部署方式为 New API + Envoy 的 docker compose，Envoy 中的集群名为 `newapi`，New API 服务名为 `new-api`，端口 3000，并有 `/api/status`；
  - 在该部署上配置好 `mock-chat` 渠道，上游为 `e2e/sse-envoy/mock_upstream.py`，它支持 `[run:…] [chunks:N] [interval:MS]` 脚本模式；
  - 计费证据通过 compose 中的 `postgres` 服务读取 `logs` 表（数据库和用户都是 `newapi`），只读取 request_id、type、quota、token 数和时间，不读取用户信息；
  - 演练 VM 侧通过 Azure CLI（`az vm run-command`）执行。

## 目标地址（必须显式传入）

```bash
./run.sh --gateway-url https://<gateway>/v1 --direct-url https://<upstream>/v1 --model <model> --check
```

- 没有默认目标。缺少 `--gateway-url` 或 `--model` 时直接退出；除 `--concurrent` 和 `--roll-drill` 外，还必须提供 `--direct-url`。
- 只接受 https。明文 http 只允许回环地址（127.0.0.1、localhost、::1），用于本地测试。URL 中不能带用户名、密码、query 或 fragment，两条路径也不能相同。
- `--check` 只做本地检查：打印 SDK 版本、目标地址和参数，不联网，也不要求输入 Key。

## 模式

所有模式在两把 Key（或一把网关 Key）输入并通过本地检查后，都会显示 `READY` 并停下，**只有输入 `RUN` 才发送请求**，输入 `cancel` 则什么都不发。这样可以在临发送前才启用测试渠道，或等待演练 `ARMED`。

| 命令（在上面的目标参数之后追加） | 发送的请求 |
|---|---|
| （无） | 每路 1 个短请求（`max_tokens=64`），顺序可用 `--order direct-first` 调整 |
| `--pairs N` | N 组（最多 20）严格串行，AB/BA 交替 |
| `--long` | 10 组串行长文本（5 组 AB + 5 组 BA），`max_tokens=2000`，每路最多 10 个 |
| `--long --reasoning-effort none` | 同上，两路都在请求体顶层加 `"reasoning_effort": "none"`；第一组任一路仍有推理增量或推理 token 为正数时提前停止 |
| `--concurrent 5` | 只发往网关：恰好 5 个长文本请求同时起跑，一批 |
| `--concurrent 5 --batches 10` | 只发往网关：10 批 × 5 个，每批全部结束后才开始下一批（最多 50 个） |
| `--roll-drill` | 只发往网关的 `mock-chat`：滚动替换演练（见下文），不需要 `--model` |

长文本模式的提示词是固定的原创短文请求，所有长文本模式（含并发）都一样，便于横向比较。

**提前停止**（已完成的数据会保留）：
- 任何 3xx 或 4xx：认证、额度、限流、模型或路径配置错误；
- 回应不是 SSE；
- 同一路连续失败 3 次；
- 长文本第一组明显无效；
- 并发多批时：某一批全部失败，或连续两批各有 3 个及以上失败。

所有模式都不重试，不补发，长度不足也不重发。

## 指标口径

时间单位为毫秒，从调用 SDK 之前开始算。每个请求都新建连接。

| 字段 | 含义 |
|---|---|
| `dns_tcp` / `tls` | DNS + TCP 连接完成 / TLS 握手完成 |
| `headers` | 收到响应头。**不是首 Token** |
| `first_chunk` | 第一个 SSE 数据块（可能只含 role，或为空） |
| `first_delta` | 第一个非空推理**或**可见内容增量（首 Token 近似值） |
| `first_visible` | 第一个非空可见正文 |
| `done` | 流结束 |
| `stream_end` | `sse_done`：收到真正的 `data: [DONE]`；`eof_without_done`：连接结束但没收到 `[DONE]`；`aborted` / `http_error` / `client_stopped` |
| `complete` | 收到 `finish_reason` **且**收到 `[DONE]` |
| `body.gap_p95_ms` / `gap_max_ms` / `stalls_gt_2s` | 相邻正文增量间隔的 P95 和最大值；超过 2 秒的停顿次数 |
| `body.tail10_char_share` / `end_burst` | 最后 10% 正文时间内收到的字符占比；≥0.5 记为末尾突发，可能是被缓冲后一次刷出 |
| `body.tokens_per_s` | usage.completion_tokens ÷ 首末非空增量的时间差（秒）。包含推理 token；没有 usage 时不计算 |
| `batch_ms.*` / `overlap_*` | 并发模式下共用的批次时钟，以及据此计算的真实重叠（峰值和平均并发） |
| `request_id` | New API 响应头 `X-Oneapi-Request-Id`，用于对照使用日志 |

- 汇总给出样本数、中位数、P95（nearest rank）、最小值和最大值。配对模式另给出配对差（网关减直连）。
- 数据块（chunk）不是 token，token 只看 usage。
- 两条路径的差值包含不同的网络路径（客户端→网关→上游，对比客户端→上游），**不等于**网关本身的开销。

## 费用

- 工具**不内置任何价格**。`cost_usd` 只有在响应的 usage 自带成本（`estimated_cost` 或 `cost`）时才填数字，否则为 `null`，需要按 `request_id` 和 UTC 时间到 New API 使用日志里对账（`billing_reconcile`）。
- 实际费用（真实上游费用，或站内模拟额度）取决于目标部署的模型和分组倍率，以及上游价格。运行前请按自己的配置估算，并确认账户和 Key 的额度。工具不估价。

## 结果文件

- 写入 `results/<mode>-<时间>.json`，目录权限 700，文件权限 600。并发多批模式每批写一次盘。
- 只保存计时、计数、usage、状态码和错误类型。**不保存 Key、请求头、响应体或生成的正文。**
- 结果中含有部署的 `base_url` 和 `request_id`，公开前请自行脱敏；`results/` 已被 git 忽略。

## 安全行为

- 不重试，不跟随重定向。每个请求只能发往它自己的主机（scheme、host、port 必须一致）。
- 忽略代理、netrc 和所有 `OPENAI_*` 环境变量，TLS 校验保持开启。
- 出错时只显示错误类型和 HTTP 状态码。
- 必须在交互终端中运行。两把 Key 不能相同；网关 Key 不以 `sk-` 开头时需要确认。

## 滚动替换演练（`--roll-drill`，仅模拟上游）

**只调用 `mock-chat`，不调用真实模型。** 真实长文通常只持续 20 秒左右，短于“新副本启动并通过健康检查 + 稳定等待 + SIGTERM”所需的时间，窗口无法可靠命中。mock-chat 脚本流每条约 100 秒（`tok0 … tok99`），正文可以逐字校验，且短于应用 120 秒的排空上限。

### 线上变更门禁

| 命令 | 对目标 VM 的影响 |
|---|---|
| `precheck`、`status`、`collect` | 只读。脚本在内存中执行，不在 VM 上写文件 |
| `disarm` | 只在等待阶段取消，不改动副本 |
| `arm`、`recover`，以及 `RUN` | **线上变更**：会新建并替换 New API 副本，产生模型调用（消耗 mock-chat 对应的额度） |

在执行 `arm` 或 `recover`、以及输入 `RUN` 之前，必须先得到该环境负责人的明确授权，并确认：
- 无关流量已停止，`precheck` 显示在途请求为 0；
- 测试 Key 的额度足够；
- 回滚和数据库备份方案已就绪。

本工具不构建镜像、不切换 git ref，也不改 Envoy、compose、数据库、网络或计费配置。

### 机制

- **VM 侧**（`roll-drill/vm-drill.sh`，由 `roll-drill/az-drill.sh` 通过 `az vm run-command` 下发）
  - `arm` 会先做预检，要求同时满足：
    - 恰好一个健康副本；
    - Envoy `newapi` 集群 1/1 健康，且在途请求为 0；
    - 运行中的镜像与镜像标签一致；
    - 源码检出位于 `DRILL_EXPECT_SHA`，且工作区干净；
    - 可用内存 ≥ 1 GB。
  - 预检通过后，启动临时 systemd 单元 `newapi-roll-drill`，在后台等待：Envoy 的 `upstream_rq_active` 连续 1.5 秒 ≥ 5 时触发。超过时限仍未触发则不做任何改动。
  - 触发后的步骤：
    1. `compose up --no-deps --no-recreate --no-build --scale new-api=2`；
    2. 等 Docker 和 Envoy 都把新副本标为健康，再等 5 秒；
    3. 确认旧副本仍有在途请求后，执行 `docker stop -t 130`（SIGTERM 排空）；
    4. 记录排空过程，并实时记录 Docker 事件；旧副本退出后 `docker rm`。
  - 出现以下任一情况都保留旧副本继续服务，排空后移除新副本：新副本不健康、Envoy 始终未接纳新副本、窗口错过。
- **客户端**（`./run.sh --roll-drill`）
  1. 连续 3 次 `/api/status` 确认只有一个副本（只有一个 `start_time`）在应答。
  2. 同时放出 5 条长流。
  3. 每秒在同一连接上轮询 `/api/status`：出现第二个 `start_time` 说明新副本已进入轮询；之后连续 4 次只由新副本应答，说明旧副本已退出轮询。
  4. 只有这时、且旧流仍在输出，才发出最多 3 个短探针。

  模型调用最多 8 次，不重试，不补发。
- **判定**（`roll-drill/join.py`）
  - 只用 VM 时钟：drill 日志、Envoy 访问日志和 Docker kill 事件。
  - 结论为 `PASS`、`WINDOW_MISSED` 或 `FAIL`，并逐条列出原因。
  - 计费核对：每个 request_id 恰好一条消费日志。

### 私有配置

复制 `roll-drill/drill.env.example`，放在 git 之外（或放到已被 git 忽略的 `roll-drill/drill.env`）并填写：
- Azure 订阅、资源组、VM 名称；
- compose 项目名和 compose 文件路径，以及可选的 compose env 文件（`DRILL_COMPOSE_ENV`，绝对路径，多个用 `:` 分隔，按顺序作为 `--env-file` 交给 docker compose 解析；多个文件需要支持重复 `--env-file` 的 Compose v2）；
- 源码目录和期望的 40 位提交 SHA；
- Envoy admin 端口。

配置文件只逐行解析，不会被 `source`。值只允许 `[A-Za-z0-9_./:@-]`，出现未知键时拒绝运行。VM 侧也不 `source` 任何部署文件：compose env 文件只由 docker compose 解析；旧的 `DRILL_SOURCE` 键已不支持，出现时 az-drill.sh 和 vm-drill.sh 都会拒绝运行。

### 操作步骤（各命令都在本目录执行）

```bash
export DRILL_CONFIG=/path/to/private/drill.env
roll-drill/az-drill.sh precheck                       # 只读
./run.sh --roll-drill --gateway-url https://<gateway>/v1   # 输入 Key → READY，先不要输入 RUN
roll-drill/az-drill.sh arm 20                         # 另一个终端，需已授权：预检后等待，20 分钟内有效
#   看到 ARMED 后回到客户端输入 RUN，约 2 分钟后结束
roll-drill/az-drill.sh status                         # STATE done / aborted_* / window_missed_old_kept
roll-drill/az-drill.sh collect                        # 证据 → results/rolldrill-collect-<时间>.txt
python3 roll-drill/join.py results/rolldrill-<时间>.json results/rolldrill-collect-<时间>.txt
```

- RUN 之前想取消：在客户端输入 `cancel`，再执行 `az-drill.sh disarm`。不 disarm 的话，到期后也会自动结束，不做任何改动。
- 流结束后至少等 15 秒再执行 `collect`：Envoy 默认每 10 秒才把访问日志刷到 stdout（`--file-flush-interval-msec`），太早收集会缺少长流的访问日志行，join 会判为 FAIL。
- 如果某个命令的输出没有 `DRILL_EXIT` 标记，说明 VM 状态未知：先运行 `status`，**不要重复 `arm`**。
- `recover` 只在 `status` 显示有 2 个副本或没有副本时使用。它会把部署恢复为一个健康副本，同样属于线上变更。

## 离线验证

```bash
python3 synthetic_test.py              # 只用 127.0.0.1 上的模拟服务器和假 Key，经伪终端驱动
.venv/bin/python roll-drill/drill_test.py   # 需要 Docker：本地 compose 项目 ccdrilltest（Envoy + 假 New API），结束后自动清理
```

`drill_test.py` 覆盖以下场景，最后会重跑 `synthetic_test.py`：
- 正常替换；
- 窗口错过；
- disarm 和到期不触发；
- 新副本不健康；
- 已有 2 个副本时拒绝 arm，以及 recover；
- 配置校验。

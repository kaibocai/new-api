# 本地可试用 MVP：New API 控制台 + Envoy + 模拟模型

在本机一条命令起一套完整的 New API（Web 控制台 + Go 后端，均从当前仓库源码构建），
经**同一个本地 Envoy 入口**提供控制台和 OpenAI 兼容 API，上游是确定性的模拟模型。
仅供本地试用：不连接真实模型、不接支付、不用云资源，不改变默认部署。

```
浏览器 / curl ──► 127.0.0.1:18080 (Envoy) ──► new-api:3000 ──► mock-upstream:8080（模拟模型 mock-chat）
                                                │
                                      PostgreSQL 15 + Redis 7（独立数据卷，不对外暴露）
```

> **模拟输出，非真实推理。** `mock-chat` 的回复固定以“【模拟输出，非真实推理】”开头并引用你的输入，
> 相同输入得到相同内容；约 0.08 秒吐出 4 个字，用来观察 SSE 逐段输出。
> 用量按文本长度算：输入 token = 所有消息字符数 ÷ 2（向上取整），输出 token = 分段数。

## 1. 启动

需要 Docker Desktop（含 Compose v2）。在仓库根目录：

```bash
e2e/local-mvp/mvp.sh          # 首次会构建镜像（含前端），之后几十秒
```

首次运行会在 `e2e/local-mvp/.env.local-mvp` 生成随机的数据库密码和会话密钥（权限 600、已被 git 忽略、不会打印）。
脚本只在首次写入演示数据：渠道“mock-chat（本地模拟）”和演示价格；**不创建任何账号或 Key**。

## 2. 首次进入：自己设置管理员

打开 <http://127.0.0.1:18080>，首次会进入“初始化 New API”向导（`/setup`）：

1. 数据库检查 → 下一步
2. 管理员账户：**自己**填写用户名（≤12 字符）和强密码
3. 使用模式：保持默认即可
4. 确认并初始化，然后用刚设置的账号登录

管理员初始余额为 **$200**（New API 默认值）。初始化前任何能访问本机 18080 端口的人都可以抢先设置，
所以端口只绑定 `127.0.0.1`，启动后请尽快完成这一步。

## 3. 创建 API Key

控制台左侧 **API 密钥** → **创建 API 密钥** → 填名称 → **保存更改**。
在列表里点 Key 旁的复制按钮拿到完整 `sk-...`。别把 Key 贴进聊天、文档或仓库。

## 4. 调用示例（经 Envoy，流式）

```bash
export NEWAPI_KEY='sk-...'      # 只在本机终端里设置
curl -N http://127.0.0.1:18080/v1/chat/completions \
  -H "Authorization: Bearer $NEWAPI_KEY" -H "Content-Type: application/json" \
  -d '{"model":"mock-chat","stream":true,"messages":[{"role":"user","content":"用一句话说明什么是 SSE"}]}'
```

会看到 `data: {...}` 一行行陆续出现（约 2 秒），最后是 `data: [DONE]`。
去掉 `"stream":true` 则一次返回完整 JSON。也可以直接在控制台 **游乐场** 选 `mock-chat` 对话，回复会逐段出现。

## 5. 查看用量和余额

- **使用日志**：每次调用一行，含 Key 名、模型、输入/输出 token、费用、首字时间、耗时。
- **钱包**：当前余额、总用量、请求数。
- **数据看板 / 概览**：汇总图表。

演示价格是故意调高的（输入 $1 / 1K token，输出 $2 / 1K token），这样一次约 $0.06 的调用能在余额上看出来。
例如“用一句话说明什么是 SSE”这条消息记为 7 输入 / 26 输出 token，扣 $0.059，$200 → $199.94。
价格可在控制台 **模型** 里修改；`mvp.sh` 不会覆盖你改过的价格。

## 7. 可选：接入本机 Ollama（qwen3.5:9b，真实推理）

Ollama 原生运行在 Mac 上（Metal GPU），**只监听 `127.0.0.1:11434`**，局域网访问不到；
容器经 Docker Desktop 的 `host.docker.internal` 访问它。不使用任何云推理（`OLLAMA_NO_CLOUD=1`）。

```bash
e2e/local-mvp/ollama.sh start    # 后台启动：8K 上下文、并发 1、最多加载 1 个模型
e2e/local-mvp/ollama.sh pull     # 只下载 qwen3.5:9b（约 7.6 GB，已下载过可跳过）
e2e/local-mvp/mvp.sh ollama      # 只写入一次渠道“Ollama 本机 qwen3.5:9b”和价格，60 秒内生效
e2e/local-mvp/ollama.sh status   # 版本、已下载模型、是否已加载（不发推理）
e2e/local-mvp/ollama.sh stop
```

- 二进制来自 Ollama 官方 GitHub Release 的 `ollama-darwin.tgz`（校验 sha256 与 Apple 签名后解压到 `~/.local/ollama-<版本>/`），模型在 `~/.ollama/models`。重启电脑后需重新 `ollama.sh start`。
- 渠道默认 `think=false`（关闭思考）和 `num_ctx=8192`；请求里显式带 `reasoning_effort`（如 `"low"`）时保留调用方的设置。
- 演示价格：输入 $10 / 1M token，输出 $20 / 1M token，只在该模型还没有价格时写入；可在控制台 **模型** 中修改。
- **不要**点渠道“测试”按钮，除非你就是想发一次真实推理；自动渠道测试默认关闭。

在控制台试用：左侧 **游乐场** → 右下角模型选择 `qwen3.5:9b` → 输入消息发送。
首次请求要先把模型加载进内存，会多等十几秒；之后回复逐段出现。
结束后看 **使用日志** 和 **钱包**；`ollama.sh status` 的 CONTEXT 一列可确认实际上下文长度。
用 curl 时把第 4 节示例里的 `"model":"mock-chat"` 换成 `"model":"qwen3.5:9b"` 即可。

## 8. 以普通客户身份用 OpenAI 官方 SDK 调用（经 Envoy → New API → 本机 Ollama）

客户端只需要改三处：`base_url`、`api_key`、`model`，其余就是标准 OpenAI SDK 用法。

1. 在 <http://127.0.0.1:18080/sign-up> 用“创建账户”注册一个普通用户（当前站点允许密码注册，无需邮箱验证）。
2. **新用户注册后额度为 0**（`QuotaForNewUser` 默认 0）。要调用需先给该用户加额度：管理员在控制台 **用户** 列表里对该用户调整额度（可能要求再次验证身份），或用兑换码。额度只需覆盖本次实际消耗：预扣只按估算输入 token × 预扣倍率（默认 1）× 模型倍率计算，与 `max_tokens` 无关；
下面这种短对话预扣约 100、实扣约 415，给 **1,000 额度（$0.002）** 足够（按规则推算，未单独实测）。
3. 用该用户登录 → **API 密钥** → **创建 API 密钥** → 复制完整 `sk-...`。
4. 运行（`pip install openai`）：

```python
import os
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:18080/v1", api_key=os.environ["NEWAPI_KEY"])
stream = client.chat.completions.create(
    model="qwen3.5:9b",
    messages=[{"role": "user", "content": "用一句话介绍一下杭州。"}],
    stream=True,
    stream_options={"include_usage": True},
    max_tokens=200,
)
for chunk in stream:
    for choice in chunk.choices:
        print(choice.delta.content or "", end="", flush=True)
        if choice.finish_reason:
            print(f"\n[finish_reason={choice.finish_reason}]")
    if chunk.usage:
        print(f"[usage prompt={chunk.usage.prompt_tokens} completion={chunk.usage.completion_tokens}]")
```

```bash
export NEWAPI_KEY='sk-...'   # 只在本机终端设置，不要写进代码或提交
python stream_demo.py
```

### 手动核对

- **应扣额度** = (prompt_tokens + completion_tokens × 2) × 5（`qwen3.5:9b` 的演示价格，分组倍率 1）；
  500,000 额度 = $1。
- 该用户的 **使用日志**：一行 `qwen3.5:9b`，Token 列 `输入 / 输出` 应与 SDK 打印的 usage 相同，费用 = 应扣额度 ÷ 500,000。
- 该用户的 **钱包**：余额减少同样金额。管理员在 **使用日志** 的“全部”里也能看到这一行，日志详情里 `usage_billing_path: upstream` 表示用量来自 Ollama 返回的计数而非本地估算。
- `e2e/local-mvp/ollama.sh status`：`PROCESSOR 100% GPU`、`CONTEXT 8192`。

2026-12-21 实测（一次调用）：33 个内容事件、首字 2.25 s（包含模型冷加载）、最后内容 2.62 s、`finish_reason=stop`、无思考内容；
usage 17 / 33（来自 Ollama 上游计数，日志 `usage_billing_path: upstream`）→ 应扣 (17 + 33 × 2) × 5 = 415，日志 415，用户余额减少 415；管理员余额不变。
测试用户的额度来源：注册所得 0；为测试手工补充 50,000（直接写库，不产生日志），调用后把未用掉的 49,585 收回，
净补充 = 实际消耗 415，余额回到 0。补充和收回都没有日志记录，只有消费那一行。

## 9. 客户生命周期验证（一次性隔离实例）

在一套**同配置、单独的**实例（compose 项目 `newapi-lifecycle`，端口 18082，独立数据卷）上，
用脚本自建测试管理员和两名普通客户，走完开户 → 零余额 → 兑换码充值 → 真实调用 → Key 限额 → 余额耗尽 → 再充值。
不碰 18080 上你的实例、账号、Key 和设置。所有用户名/密码/兑换码/Key 都在脚本内存里随机生成，不打印、不落盘。

```bash
cd e2e/local-mvp
MVP_INSTANCE=lifecycle MVP_PORT=18082 ./mvp.sh up && MVP_INSTANCE=lifecycle ./mvp.sh ollama
sleep 60                                   # 等 New API 加载 Ollama 渠道
MVP_INSTANCE=lifecycle python3 lifecycle.py http://127.0.0.1:18082 --claim-setup   # 需 pip install openai；本机 Ollama 已启动
MVP_INSTANCE=lifecycle ./mvp.sh destroy    # 删除这套实例和数据
```

脚本只对 `qwen3.5:9b` 发 1 次真实推理（`max_tokens=64`），其余用可预测的 `mock-chat`。
“上游是否收到”的证据：mock 的请求计数（`/_stats/chat`，仅 compose 内网可读）和 Ollama 访问日志里 `POST "/api/chat"` 的行数，
都在每次调用前后各读一次（假设期间没有别人使用它们）。原始结果写到 `lifecycle-result.json`（已被 git 忽略）。

计价（种子数据，分组倍率 1，500,000 额度 = $1）：`qwen3.5:9b` 应扣 = (输入 + 输出 × 2) × 5；`mock-chat` 应扣 = (输入 + 输出 × 2) × 500。
`mock-chat` 对固定输入“生命周期测试”总是返回 usage 3 / 25，即每次 26,500（$0.053）。

2026-12-21 实测结果：

| # | 场景 | 期望 | 实际 |
|---|---|---|---|
| 0 | 测试管理员确认合规条款 | 兑换码功能需先确认 | 成功（仅这套一次性实例的设置） |
| 1 | A、B 正常注册 | 普通用户，余额 0 | 均为 role 1、default 分组、余额 0、已用 0 |
| 2 | A 用有效 Key、余额 0 调用 qwen 和 mock | 拒绝，上游未收到 | 均 403 `Insufficient user quota … ＄0.000000`；Ollama /api/chat +0，mock +0；无消费日志，余额 0 |
| 3 | 管理员生成兑换码 | — | A：1 个 $1（500,000）；B：2 个 $0.10（50,000） |
| 4 | A 自己兑换 $1，再用同一码兑换 | 只到账一次 | 第 1 次 +500,000；第 2 次失败“Redemption failed, please try again later”，余额仍 500,000；充值日志只有 1 条 |
| 5 | A 用 SDK 流式调用 qwen3.5:9b（真实推理） | 应扣 = 日志 = 实扣 | 28 个内容事件，首字 1.56 s，末字 1.84 s，`finish_reason=stop`；usage 17 / 28（上游计数，`usage_billing_path: upstream`）；应扣 (17 + 56) × 5 = 365，日志 365，余额 500,000 → 499,635；Ollama /api/chat +1 |
| 6a | A 余额充足，Key 限额 1,000 | 拒绝，上游未收到 | 两次均 403 `token quota is not enough … remain ＄0.002, need ＄0.013`（预扣按输入估算 6,500）；mock +0；余额不变 |
| 6b | A 余额充足，Key 限额 10,000（低于单次实扣） | — | 第 1 次成功并实扣 26,500，Key 剩余变为 **−16,500**（透支一次）；第 2 次 401 `Invalid token`，mock +0 |
| 7 | B 兑换 $0.10 后用 mock 连续调用直到被拒 | 余额耗尽后拒绝 | 调用 1：−26,500 → 23,500；调用 2：预扣通过，实扣 26,500 → **−3,000（负余额）**；调用 3：403 `Insufficient user quota … ＄-0.006`，mock +0 |
| 8 | B 再兑换 $0.10，原 Key 立即调用 | 立即恢复 | 余额 −3,000 → 47,000，同一 Key 立即成功，实扣 26,500 → 20,500 |
| 9 | A、B 互相独立 | 余额、日志互不影响 | A：余额 473,135、已用 26,865，2 条消费日志合计 26,865；B：余额 20,500、已用 79,500，3 条合计 79,500；各自只看到自己的日志 |

观察到的业务行为（如实记录，未改代码）：

- **零余额、余额不足、负余额要区分**：余额为 0 或负时请求在调用上游前被拒；余额为正但不够一次实扣时，预扣只按输入估算，请求会放行并按上游用量结算，余额可以变成负数（本例 −3,000），下一次请求才被拒。
- **Key 限额同理**：限额低于预扣估算时直接拒绝；高于预扣估算但低于实扣时会透支一次（10,000 → −16,500）。透支后的 Key 返回 401 `Invalid token`，客户端看不出是“额度用完”还是“Key 错误”。
- 不限额的 Key 在列表里显示的“剩余”为负的已用量（如 −365），实际扣的是用户余额。
- 兑换码二次兑换只返回笼统的失败信息（按代码注释是有意不泄露原因），但 **New API 服务日志会记录被拒兑换码的完整内容**（`failed to redeem key <code> …`）。本次那个码已用过，且整套实例已销毁。
- 消费日志里的“首字时间”对 Ollama 流式调用记为 −1000（未记录），mock-chat 路径正常（约 84 ms）。
- 兑换充值在日志里是单独的“充值”类型，不计入消费日志合计。

未覆盖：并发请求同时扣费、长回复或中途断开时 Qwen 的扣费、兑换码过期和批量生成、在线支付、订阅、邀请奖励、
管理员手工调整额度的审计记录、真实多用户压力；“上游未收到”的证据依赖计数器和访问日志，未抓包。

## 10. 停止、重新启动、清理

```bash
e2e/local-mvp/mvp.sh status   # 容器状态 + 是否已初始化
e2e/local-mvp/mvp.sh logs     # 跟踪 New API 日志
e2e/local-mvp/mvp.sh stop     # 停止，保留数据
e2e/local-mvp/mvp.sh          # 重新启动（数据、账号、Key 都还在）
e2e/local-mvp/mvp.sh down     # 删除容器，保留数据卷和 .env.local-mvp
e2e/local-mvp/mvp.sh destroy  # 删除容器、数据卷和 .env.local-mvp，下次是全新实例
```

容器设置了 `restart: unless-stopped`：Docker Desktop 重启后会自动恢复，`stop` 后不会。
只操作 compose 项目 `newapi-local-mvp`，不影响 `e2e/sse-envoy` 基线或其它容器。可选删除镜像：
`docker image rm newapi-local-mvp/new-api:local`。

## 11. 可选：同一模型主备双上游（故障切换演示）

用 New API 自带的渠道优先级、模型映射和失败重试，让一个演示模型 `mock-failover` 由两个可区分、可控的本地模拟上游提供：

| 渠道 | 优先级 | 上游 | 模型映射 |
|---|---|---|---|
| 演示主渠道 mock-primary | 10 | `mock-primary` 容器 | `mock-failover` → `demo-primary-v1` |
| 演示备用渠道 mock-backup | 0 | `mock-backup` 容器 | `mock-failover` → `demo-backup-v1` |

- 回复开头写明由谁生成，例如“【mock-backup · 上游模型 demo-backup-v1】【模拟输出，非真实推理】…”。
- 演示模型只配置在这两个模拟渠道上，`mock-chat` 和 `qwen3.5:9b` 的路由不受影响，真实模型的请求不会回退到模拟上游。
- 两个渠道都关闭了自动禁用（`auto_ban=0`），注入故障不会把主渠道禁掉。
- **它会把全站“失败重试次数”`RetryTimes` 设为 1**（默认 0 时 New API 不重试），所以只能在单独的实例里开，`mvp.sh` 拒绝在 18080 的实例上执行。
- 按默认规则，New API 会对 500–503 换到下一优先级渠道重试；400 等错误不重试。
- 计价：`mock-failover` 与 `mock-chat` 相同，应扣 = (输入 + 输出 × 2) × 500。

### 自己试用（浏览器 + SDK）

```bash
cd e2e/local-mvp
MVP_INSTANCE=failover MVP_PORT=18083 ./mvp.sh up    # 单独实例，独立数据，仅 127.0.0.1:18083
MVP_INSTANCE=failover ./mvp.sh failover             # 只写入一次演示渠道、价格、RetryTimes=1；60 秒内生效
```

1. 打开 <http://127.0.0.1:18083/setup>，自己设置这个实例的管理员。它和 18080 是两套账号。
2. 用管理员登录，在 **游乐场** 选 `mock-failover` 发消息。正常情况下回复以“【mock-primary …】”开头。
3. 在终端注入故障，再发一次，回复变成“【mock-backup …】”：
   ```bash
   MVP_INSTANCE=failover ./mvp.sh fault primary 503   # 主渠道在输出前返回 503
   MVP_INSTANCE=failover ./mvp.sh fault primary ok    # 恢复，下一次又回到主渠道
   MVP_INSTANCE=failover ./mvp.sh fault backup 503    # 配合 primary 503 可看两边都失败
   ```
4. **使用日志** 里每次成功调用只有 1 条消费记录（渠道列显示实际服务的渠道）；主渠道失败会另有一条 0 费用的错误记录。
5. 用 SDK 试用时，按第 8 节的示例把 `base_url` 改成 `http://127.0.0.1:18083/v1`、`model` 改成 `mock-failover`。Key 在这个实例里创建。
6. 用完删除：`MVP_INSTANCE=failover ./mvp.sh destroy`（删容器、数据卷和这个实例的 `.env.failover`）。

### 可复现验证（维护者用）

`failover.py` 对**一次性**的 failover 实例做完整验证（会占用该实例的初始化）。它自建测试管理员和普通测试用户，
用管理员的“增加额度”给测试用户 500,000（$1）。之后用官方 OpenAI SDK 经 Envoy 流式调用，边调用边切换故障。
上游证据是两个 mock 的请求计数，渠道与扣费证据来自日志表。

```bash
MVP_INSTANCE=failover MVP_PORT=18083 ./mvp.sh up && MVP_INSTANCE=failover ./mvp.sh failover && sleep 65
MVP_INSTANCE=failover python3 failover.py http://127.0.0.1:18083 --claim-setup   # 需 pip install openai
MVP_INSTANCE=failover ./mvp.sh destroy
```

2026-12-21 实测（输入固定为“故障切换演示”，usage 3 / 34 或 3 / 33）：

| 场景 | 客户端看到 | 主 / 备收到请求 | 日志 | 扣费 |
|---|---|---|---|---|
| 1 两边正常（×3） | 主渠道内容，34 段，首字约 0.17 s，`stop` | 1 / 0 | 1 条消费，主渠道 | 每次 35,500 = (3 + 68) × 500 |
| 2 主渠道输出前 503（×2） | **只有**备用渠道内容，33 段，首字约 0.17 s，`stop`；没有报错，也没有主渠道的片段 | 1 / 1 | 主渠道 1 条错误（0 费用）+ 备用渠道 1 条消费，`use_channel` 为 [主, 备] | 每次 34,500，只扣一次 |
| 3 主渠道恢复（×2） | 立即回到主渠道内容 | 1 / 0 | 1 条消费，主渠道 | 每次 35,500 |
| 4 主渠道 400（不可重试） | HTTP 400 `*** injected fault 400` | 1 / 0 | 1 条错误 | 0 |
| 5 主备都 503 | HTTP 503 `*** injected fault 503` | 1 / 1 | 2 条错误 | 0 |

测试用户的余额共减少 246,500，与 7 条消费日志合计一致。
错误信息里的上游名被 New API 打码成 `***`。客户端从响应本身看不出是否发生过切换，演示里靠回复开头的上游名区分。

未覆盖：
- 主渠道在**已开始输出后**中断。预期 New API 不会再切到备用渠道，本次未验证；基线里上游中途断开时，客户端看到的是看似正常结束的流（见 `../sse-envoy/RESULTS.md`）。
- 超时、连接拒绝、429；同优先级多渠道的权重分配；渠道自动禁用及恢复；真实 Qwen 与备用上游的组合。

## 12. 可靠性：SSE 并发与原生限流（一次性隔离实例）

本节结果来自一次性实例 `concurrency`（127.0.0.1:18084），运行后已销毁，没有碰 18080、18083 或 Ollama。
测试使用模拟上游的脚本模式，可确定地控制首字延迟、段数和间隔，每次 usage 为 1000/500。全部请求经 Envoy 用 SSE 发出。
脚本会把这个实例上 `mock-chat` 的模型倍率临时改为 1，因此每次调用为 2,000 = (1000 + 500 × 2) × 1。
测试用户由管理员“增加额度”拿到 120,000（$0.24），低于 $10 的信任额度，因此仍按正常预扣路径计费。
这是小规模功能验证，不是压力测试。

复现（约 2.5 分钟，大部分时间在等待限流窗口）：

```bash
cd e2e/local-mvp
MVP_INSTANCE=concurrency MVP_PORT=18084 ./mvp.sh up
# 等约 65 秒，让渠道缓存加载
MVP_INSTANCE=concurrency python3 concurrency.py http://127.0.0.1:18084 --claim-setup   # 需要已安装 openai 包（复用 lifecycle.py 的辅助函数）
MVP_INSTANCE=concurrency ./mvp.sh destroy
```

脚本随机生成管理员和测试用户，不输出任何密码或 Key；结果写入 `concurrency-result.json`（已忽略，不入库）。

### 12.1 并发 SSE

| 组 | 流 | 同时性（实测） | 正常结束 | 内容完整 | 首个有效内容 | 最大中途停顿（设定间隔） | 时长 | 扣费 / 日志 |
|---|---|---|---|---|---|---|---|---|
| 单流基线 | 1 | — | 1/1 | 1/1 | 410 ms | 105 ms（100） | 2.25 s | 2,000 / 1 条 2,000 |
| 5 并发 | 5 | 共同窗口 2.23 s，全部重叠 | 5/5 | 5/5 | 407–409 ms | 104 ms（100） | 2.23 s | 10,000 / 5 条合计 10,000 |
| 10 并发长流 | 10 | 共同窗口 15.97 s，全部重叠 | 10/10 | 10/10 | 711–718 ms | 405 ms（400） | 15.98 s | 20,000 / 10 条合计 20,000 |

- **正常结束**指 HTTP 200，收到 `finish_reason=stop`、usage 和 `[DONE]`，且模拟上游记录为 `completed`。
- **内容完整**指 `tok0 … tokN` 的顺序和数量与上游实际发送的一致。
- 并发没有拉长首字时间或停顿：首字约等于上游首字延迟（300 ms）加一个间隔，这是基线中已记录的“New API 延后一个事件”。最大停顿只比设定间隔多 5 ms 左右。
- 10 条流同时持续近 16 秒，全部在 Envoy 下完整结束（路由超时为 0）。

### 12.2 原生限流

New API 自带的模型请求限流是**按用户、按时间窗口的请求次数**，有两个独立的计数：

- **总请求数**（`ModelRequestRateLimitCount`）：请求进入时计数，令牌桶逐步回补。
- **成功请求数**（`ModelRequestRateLimitSuccessCount`）：请求**结束且成功后**才计数。

这两个设置在 `系统设置 → 速率限制` 中修改，都是全站设置，所以只在一次性实例上改。New API **没有**“同时活跃流数量”的原生限制；全局 IP 限流（`GLOBAL_API_RATE_LIMIT`，默认 180 秒 360 次）也是频率限制。

| 场景 | 期望 | 实际 |
|---|---|---|
| 总数 4 次/分钟：同时发 4 条流（各 3 s），0.8 s 后在它们输出期间再发 2 条 | 前 4 条通过，后 2 条被拒 | 前 4 条 200，完整结束；后 2 条立即 **429** `You have reached the total request limit: maximum 4 requests in 1 minutes`。被拒请求**未到达模拟上游**，不扣费，无日志；在途的 4 条不受影响，扣费 8,000，有 4 条消费日志 |
| 恢复：被拒后 1 s / 16 s / 16.5 s 各发一次 | 令牌每 15 s 回补 1 次 | 429 / **200**（扣 2,000）/ 429，即按 60 s ÷ 4 逐次回补，不是一分钟后整体清零 |
| 成功数 3 次/分钟：同时发 5 条流（各 6 s），2 s 后再发第 6 条 | 计数在结束后才发生，因此不限制在途数量 | **6 条全部 200，完整结束**（同时在途 6 条，超过阈值 3），扣费 12,000，6 条日志 |
| 上述 6 条结束后立即再发 | 已有 ≥3 次成功，被拒 | **429** `You have reached the request limit: maximum 3 requests in 1 minutes`，未到达上游，不扣费 |
| 61 s 窗口过后再发 | 恢复 | 200，扣 2,000 |

整次测试共扣费 56,000，与 28 条消费日志合计一致。各阶段的余额变化与日志合计逐一相同，所有 429 都没有日志，也没有扣费。

结论：
- 在当前小规模下，并发 SSE 的结果都符合预期，没有发现新问题。
- 限流只限制“单位时间的请求次数”，被拒请求在 New API 处挡下，不会到达上游，也不扣费。
- 已在输出的流不会被限流中断。
- 用“成功请求数”不能限制同时进行的流，实测在途流数可超过阈值。如需限制并发，需要在 Envoy 或另外的组件实现，本次没有改动。

未覆盖：
- 更高并发或长时间压力；客户端取消和上游中断在并发下的表现（单流已见 `../sse-envoy/RESULTS.md`）。
- 真实 Qwen 的并发：Ollama 设为 `NUM_PARALLEL=1`，请求会排队，本次没有发出真实推理。
- 按分组的限流（`ModelRequestRateLimitGroup`）、Redis 不可用时退回内存限流、多实例部署。
- Envoy 层面的限流和连接数限制。

## 13. 站点品牌：cosmocai 首页与快速接入

18080 实例已应用 cosmocai 品牌：站点名、Logo 和首页。

只用了 New API 自带的三项站点设置，即 `SystemName`、`Logo`（SVG data URI）和 `HomePageContent`（HTML）。没有改前端或后端代码，也没有动账号、额度、Key、渠道、价格或 18083。

首页内容包括：
- cosmocai 字标和行星轨道图标；
- 注册、登录、「模型与价格」入口；
- 三步开始：注册登录 → 兑换演示额度 → 创建 Key；
- 可选中复制的 Python SDK 流式示例：`http://127.0.0.1:18080/v1`、`qwen3.5:9b`，Key 从环境变量 `COSMOCAI_API_KEY` 读取；
- 本站模型说明：qwen3.5:9b 为本机真实推理，mock-chat 为模拟输出；
- 额度说明：新用户余额为 0，演示额度是本地模拟额度，不涉及真实支付；
- 页脚保留“基于开源项目 New API（QuantumNous）构建”。

首页不写具体单价，以「模型与价格」页为准。示例中的环境变量名 `COSMOCAI_API_KEY` 只是命名，与第 8 节的 `NEWAPI_KEY` 用法相同。

```bash
cd e2e/local-mvp
python3 branding.py status    # 查看三项设置当前是默认、cosmocai 还是其他内容
python3 branding.py apply     # 应用或更新为 branding/ 下的最新版本，约 60 秒内生效，无需重启
python3 branding.py restore   # 恢复为第一次应用前的值，会重启 new-api 容器一次（几秒）
```

- **不覆盖你的内容**：
  - 三项设置中只要有一项是本脚本没写过的内容，`apply` 就整体停止，不做任何修改。
  - 如果你在控制台改过其中某项，`restore` 会保留你的修改，只恢复其余项。
- **备份**：第一次 `apply` 前的原值保存在 `.branding-backup.<实例>.json`（权限 600，不入库）。18080 应用前三项都是“未设置”，恢复后页面回到 New API 默认首页。
- **修改**：编辑 `branding/home.html` 或 `branding/logo.svg` 后再运行一次 `apply`。也可以在「系统设置 → 站点信息」里手动修改；手动改过之后，脚本不会再覆盖这些内容。
- **其他实例**：`MVP_INSTANCE=<实例名> python3 branding.py apply`。示例里的端口固定写 18080，其他端口的实例需要自行修改。

浏览器实测（无痕上下文，未登录，未发送任何模型请求；截图只保存在本机 `screenshots/`，不入库）：
- 桌面浅色和深色主题都正常。
- 390 px 宽的手机布局：按钮纵向排列；页面没有横向滚动，代码块在块内横向滚动。
- 「模型与价格」打开 `/pricing`，列出 qwen3.5:9b 和 mock-chat 两个模型。
- 「注册账号」「登录」分别打开 `/sign-up` 和 `/sign-in`。
- 「创建 Key」「打开钱包」「使用日志」在未登录时会跳到 `/sign-in?redirect=/keys` 这类地址，登录后回到原目标页。
- 页面没有控制台报错。

限制：
- New API 会过滤首页 HTML 中的脚本，所以示例没有“复制”按钮。代码块设为点一下即全选，再按 Cmd+C 复制。
- 自定义首页取代了 New API 默认首页（及其页脚）；顶部导航、登录页和控制台仍是 New API 原生界面，跟随浏览器语言。
- 浏览器标签的图标也会随 Logo 变为 cosmocai 图标（New API 原生行为）。
- 示例默认使用 qwen3.5:9b，需要本机 Ollama 正在运行；否则可以把模型改成 `mock-chat`。

## 文件

| 文件 | 作用 |
|---|---|
| `mvp.sh` | 生成本地密钥、构建并启动、首次写入演示数据、状态/停止/清理 |
| `docker-compose.yml` | New API（完整 `Dockerfile`）、PostgreSQL、Redis、模拟上游、Envoy；只发布 `127.0.0.1:18080` |
| `seed.sql` | 幂等：演示渠道、`mock-chat` 能力和演示价格；不建用户/Key |
| `seed-ollama.sql` / `ollama.sh` | 可选：本机 Ollama 渠道与价格（`mvp.sh ollama`）；原生 Ollama 的启动/停止/下载 |
| `selftest.py` | 对**一次性**实例做 API 自检（会占用该实例的初始化，勿对自己的实例运行） |
| `lifecycle.py` | 对**一次性**实例做客户生命周期验证（第 9 节），同样会占用初始化 |
| `seed-failover.sql` / `failover.py` | 可选主备演示（第 11 节）：两条演示渠道、价格、`RetryTimes=1`；一次性实例上的完整验证 |
| `concurrency.py` | 一次性实例上的 SSE 并发与原生限流验证（第 12 节），会占用初始化并修改全站限流设置 |
| `branding.py` / `branding/` | cosmocai 站点品牌（第 13 节）：应用、查看、恢复；首页 HTML 与 Logo SVG |
| `screenshots/` | 本机验证截图（已忽略，不入库） |

模拟上游和 Envoy 配置复用 `../sse-envoy/mock_upstream.py` 与 `../sse-envoy/envoy.yaml`（路由超时为 0，长流不会被 15 秒默认超时截断）。

## 自检（维护者用，不碰你的实例）

```bash
cd e2e/local-mvp
MVP_INSTANCE=selftest MVP_PORT=18081 ./mvp.sh up
SELFTEST_USER=<临时用户名> SELFTEST_PASS=<临时强密码> python3 selftest.py http://127.0.0.1:18081 --claim-setup
MVP_INSTANCE=selftest ./mvp.sh destroy
```

## 已知限制

- 仅本机 HTTP；未配置 HTTPS、安全 Cookie、邮件、OAuth 或支付。
- 登录、查看 Key 等敏感操作有 New API 自带限流（默认 20 分钟 20 次），频繁操作会返回 429，等待即可。
- 页面左上角显示“未知版本”，因为仓库根目录 `VERSION` 文件为空，不影响使用。
- 基线测得的 SSE 行为同样存在：New API 会把每个事件延后一个上游间隔再转发，上游中途断开时客户端仍看到正常结束（见 `../sse-envoy/RESULTS.md`）。本 MVP 未改动这些逻辑。

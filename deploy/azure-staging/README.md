# cosmocai Azure Staging（个人开发测试，非生产）

用 Bicep 在 Azure 上部署一套可重复、可整体删除的 cosmocai 测试环境：
- 单节点、按需启动；
- 只对你确认的来源 IP 开放 HTTPS；
- 只提供确定性的模拟模型 `mock-chat`，不接真实模型或支付，也不启用 Application Insights。

> 本目录已随开发分支 `e2e/sse-envoy-baseline` 推送到公开 fork；VM 会从该分支上的固定 commit 克隆。
> **已于 2026-12-22 部署到 eastus2**（源码 commit `9fea2c24`），VM 保持运行，初始化尚未完成，需要你自己操作（见第 6 节）。部署结果见第 10b 节。

## 1. 架构

```mermaid
flowchart LR
  C[你的电脑<br/>允许的 IPv4/32] -->|HTTPS 443| PIP[Standard 公网 IP<br/>+ DNS 名称]
  PIP --> LB[Standard L4 负载均衡]
  LB --> NSG{NSG：仅 443<br/>且来源在白名单}
  NSG --> E[VM：Envoy TLS]
  E --> A[New API]
  A --> P[(PostgreSQL)]
  A --> R[(Redis)]
  A --> M[mock-chat 模拟上游]
```

- **专用资源组**：所有资源都在 `rg-cosmocai-staging` 中，并带标签 `cosmocai-stage=true`。脚本的所有写操作都显式指定订阅和这个资源组；资源组没有该标签时，脚本拒绝操作。
- **VM**：Ubuntu 24.04 LTS，Trusted Launch。首次启动时，cloud-init 安装 Docker，从公开 fork 克隆**固定 commit** 的源码，在 VM 上用仓库的 `Dockerfile` 构建 New API，不推送任何镜像。之后用 `app/docker-compose.yml` 启动 Envoy、New API、PostgreSQL、Redis 和 mock。
- **网络暴露**：
  - 只有 Envoy 在 VM 网卡上发布 443；PostgreSQL、Redis 和 mock 只在 Docker 内部网络中。
  - Envoy 管理端口只绑定 VM 的 127.0.0.1。
  - NSG 不开放 SSH，运维通过 `az vm run-command` 进行。
- **出站**：VM 访问 apt、GitHub、Docker Hub，统一走负载均衡的出站规则。子网关闭了默认出站。

## 2. 资源与 SKU（估价用）

| 资源 | SKU / 规格 | 东部美国 2 零售价（2026-12 通过 Azure Retail Prices API 查询） |
|---|---|---|
| 虚拟机 `cosmocai-stg-vm` | **Standard_B2ms**（2 vCPU / 8 GiB，Linux） | $0.0832 / 小时，仅在运行时计费 |
| 负载均衡 `cosmocai-stg-lb` | **Standard**（1 条负载均衡规则 + 1 条出站规则） | $0.025 / 小时（前 5 条规则）+ 处理数据 $0.005 / GB |
| 公网 IP `cosmocai-stg-pip` | **Standard, Static, IPv4** | $0.005 / 小时 |
| 系统盘 | **Standard SSD E6 LRS**，64 GiB | $4.80 / 月 |
| 数据盘 `cosmocai-stg-data` | **Standard SSD E4 LRS**，32 GiB | $2.40 / 月 |
| 磁盘事务 | Standard SSD | $0.002 / 1 万次（测试量下很小） |
| 快照（可选） | 增量，Standard_LRS | $0.05 / GB·月（按已用量） |
| VNet、NSG、网卡、启动诊断 | — | 无单独费用或可忽略 |
| 出站流量 | — | 每月前 100 GB 免费（以 Azure 官方带宽定价为准） |

**估算**（按每月 730 小时；以 Azure 定价计算器和账单为准）：

| 用法 | 约每月 |
|---|---|
| 资源保留但 VM 停止（负载均衡 + IP + 两块盘） | **$29** |
| 资源保留，VM 每个工作日运行 8 小时（176 小时） | **$44** |
| 资源保留，VM 全天运行 | **$90** |
| 用完即 `destroy`，下次重新部署（例如每月 35 小时） | **约 $4–5** |

上述用法都在 VSE 每月 $150 额度之内。VSE 的 spending limit 保持不变，额度用尽后 Azure 会停用资源，不会产生额外扣款。最大的固定成本是负载均衡（每月约 $18），VM 停止后它仍在计费；长时间不用时请 `destroy`。

## 3. 安全设计

- **来源 IP**：`init --allow-my-ip` 通过 `api.ipify.org` 查询你当前的出口 IPv4，只放行这个 `/32`。比 `/24` 更宽的范围默认会被拒绝。IP 变化后运行 `./stage.sh allow-my-ip`。
- **密钥**：数据库密码、`SESSION_SECRET` 和 `CRYPTO_SECRET` 都在 VM 首次启动时生成，保存在数据盘的 `/data/cosmocai/secrets.env`（权限 600）。它们不写入 git、Bicep 参数、customData 或部署记录，脚本也不会打印。
- **TLS（没有域名时的私有测试证书）**：
  - 首次启动时，VM 生成一张一次性私有 CA，只用它为本机签发一张服务器证书（SAN 为 Azure 分配的 `*.eastus2.cloudapp.azure.com` 名称和公网 IP，有效期 397 天），签完**立即删除 CA 私钥**。
  - CA 证书带 name constraints，只能用于这一个名称和 IP。因此信任它不会让你信任其他任何站点。
- **初始化保护**：
  - `POST /api/setup` 默认被 Envoy 拦截，返回 403。已在本地验证 `//`、`/./`、`..`、大小写、`%73` 编码和 `%2F` 等写法都无法绕过。
  - 需要初始化时，由你用自己的 Azure 权限运行 `./stage.sh unlock-setup`，然后在浏览器中自己设置管理员用户名和密码。
  - 15 分钟后会自动重新锁定，Envoy 重启也会重新锁定。初始化完成后，New API 本身也会拒绝再次初始化。
- **不包含的内容**：本地 18080 / 18083 的数据、账号、Key、兑换码、Ollama 和 qwen 都不会带上云；云端只有空库加 mock-chat 演示渠道和 cosmocai 品牌。
- **始终关闭**：pprof、Application Insights、真实模型渠道、支付。

## 4. 部署前需要你做的事

1. 安装 Azure CLI（例如 `brew install azure-cli`），并在你自己的终端运行 `az login`。账号、租户和订阅 ID 不需要发到对话里。
2. 确认订阅（VSE）、区域（默认 `eastus2`）和上面的费用。
3. VM 只从公开 fork 克隆固定 commit。本目录已经推送；以后修改了本目录，要先提交并推送，再用 `release` 更新或重新部署。
4. 部署后，信任 CA 证书（见第 6 节），然后自己完成初始化。
5. **没有自动关机**（按你的选择，不注册 `Microsoft.DevTestLab`）。用完一定要运行 `./stage.sh stop` 释放 VM，否则 VM 会一直按小时计费（24/7 约 $90/月）。

## 5. 部署

```bash
cd deploy/azure-staging
./stage.sh init --subscription "<订阅名称或 ID>" --allow-my-ip   # 只写入 .local/stage.env（不入库）
./stage.sh preflight      # 只读：登录、资源提供程序、配额、VM 规格可用性、模板编译、what-if
./stage.sh deploy --yes   # 创建资源，并等待首次启动完成（安装 Docker 和构建镜像约 15 分钟）
./stage.sh cert           # 把 CA 证书保存到 .local/，并显示指纹
./stage.sh unlock-setup   # 允许初始化 15 分钟
```

`init` 默认使用当前 git HEAD 作为部署的源码 commit，也可以用 `--ref <commit>` 指定；这个 commit 必须已经推送到 origin。`preflight` 和 `deploy` 都会检查这一点。

## 6. 信任证书并访问

第一次访问的顺序：
1. `./stage.sh cert`：保存 CA 证书并核对指纹（见下）。
2. 按下面的方法信任证书（是否加入钥匙串由你决定）。
3. `./stage.sh unlock-setup`：放开初始化 15 分钟，到时自动重新锁定；也可以完成后马上运行 `./stage.sh lock-setup`。
4. 在浏览器打开 `https://<fqdn>/`，按向导创建管理员（用户名、强密码由你自己设定，不要写进文档或对话）。
5. `./stage.sh lock-setup`，确认 `./stage.sh status` 显示已初始化、已锁定。

`./stage.sh cert` 会显示两份 SHA-256 指纹：一份是从 VM 上读到的，一份是本地保存文件计算出的。两者一致后再信任。

```bash
CA=deploy/azure-staging/.local/cosmocai-staging-ca.pem
curl --cacert $CA https://<fqdn>/api/status                    # 命令行验证
export SSL_CERT_FILE=$CA                                       # Python / OpenAI SDK
security add-trusted-cert -r trustRoot -p ssl -k ~/Library/Keychains/login.keychain-db $CA   # 浏览器（macOS 会要求确认）
```

不再需要时，在「钥匙串访问」里删除这张证书。证书到期或重新签发后，需要重新信任。

完成初始化后，就可以像本地 MVP 一样使用：
- 在控制台创建兑换码和用户；
- 用户创建 Key；
- 首页示例的 `base_url` 是 `https://<fqdn>/v1`，模型是 `mock-chat`。

## 6a. 自有域名与公开受信证书（Let's Encrypt）

目前为自定义域名（下文写作 `<domain>`，实际值只保存在 `.local/`）使用 Let's Encrypt 证书，浏览器和 SDK 无需额外信任任何证书即可访问。原 Azure 名称和 IP 继续使用第 6 节的私有证书，作为备用入口。

**工作方式**
- **Envoy**：同一个 443 监听器按 SNI 选择证书。访问自有域名时使用公开证书；访问 Azure 名称、IP，或请求不带 SNI 时，使用私有证书。
- **证书热更新**：公开证书通过文件方式的 SDS 加载，替换后无需重启 Envoy。只有第一次加入新域名时，Envoy 会重启一次（初始化锁随之重新生效）。
- **私钥**：在 VM 上生成，权限为 400，属主为 Envoy 用户；从不离开 VM，也不经过本机或 run-command。
- **在本机和 run-command 之间传输的**：只有 CSR 和签发后的证书链，都是公开数据。
- **ACME 账号**：保存在本机 `.local/acme/`（不入库，权限 700）。注册时没有填写邮箱，所以不会收到到期提醒。
- **DNS 验证**：使用手动 DNS-01。`acme-dns-wait.sh` 把要添加的 TXT 记录写入 `.local/acme/txt-pending.txt`，然后等待，直到该域名的所有权威 DNS 都返回完全相同的值，才让 CA 去验证；最长等 3 小时。中断后重新运行即可：Let's Encrypt 会沿用尚未完成的验证，TXT 值不变。
- **未改动**：没有开放 80 端口，没有改 NSG、Cloudflare 或根域名记录。

**DNS（在 Cloudflare 中手动添加）**
- **`staging`**：CNAME，指向 Azure FQDN，设为 DNS only（灰云）。
- **`_acme-challenge.staging`**：每次签发时临时添加的 TXT 记录，验证完成后可以删除。

**签发或续期**（Let's Encrypt 证书有效期 90 天，建议到期前 30 天续期；每次都会生成新的私钥）：
```bash
cd deploy/azure-staging
./stage.sh public-csr <domain>               # 在 VM 上生成新私钥，CSR 保存到 .local/acme/
./stage.sh public-issue <domain>             # 在你自己的终端运行；按提示添加 TXT 记录后等待
./stage.sh public-install <domain>           # 本机校验（公钥与 CSR 一致、系统根证书信任）后安装，并验证
./stage.sh public-switch <domain>            # 只在首次需要：站点地址和首页示例改为该域名
```
第一次签发时，certbot 会询问是否同意 CA 的订阅协议，由你自己决定；脚本不会替你同意。安装后，`./stage.sh status` 会显示公开证书的到期时间。

**回滚**：`./stage.sh public-rollback`。站点地址和首页示例改回 Azure 名称，自有域名改用私有证书（同样无需重启 Envoy）。之后要恢复，重新运行 `public-install` 和 `public-switch`。

**`site-address` 的保护**：只有当前站点地址是脚本设置过的值（Azure 名称、已安装证书的域名、空值或 `http://localhost:3000`）时才会修改。首页内容只在与脚本生成的版本完全一致时才替换；在控制台改过的内容会保留。

## 7. 运维

| 命令 | 作用 |
|---|---|
| `./stage.sh status` | VM 电源状态、容器状态、源码 commit、初始化与锁定状态、证书到期时间 |
| `./stage.sh stop` / `start` | 停止并释放 VM（deallocate，停止计算计费），或重新启动。**没有自动关机**，用完要手动 stop |
| `./stage.sh release <commit>` | 在 VM 上切换到已推送的 commit 并滚动替换 New API（见第 8 节） |
| `./stage.sh backup` | 在 VM 上执行 `pg_dump`，保存到数据盘，保留最近 7 份 |
| `./stage.sh snapshot` | 为数据盘创建增量快照，放在同一资源组 |
| `./stage.sh logs [service]` | 查看容器日志 |
| `./stage.sh azure-metrics [--gate 最少积分 最高CPU%]` | 只读读取 Azure 平台指标：CPU、B 系列 CPU 积分、内存、网络，取最近 5 分钟平均值。加 `--gate` 时按阈值返回退出码，供基准门槛使用 |
| `./stage.sh allow-my-ip` | 把白名单改为你当前的 IPv4/32 |
| `./stage.sh destroy --confirm rg-cosmocai-staging` | 删除整个资源组（包括 VM、磁盘、快照、IP、负载均衡），不影响其他资源 |

**剩余费用边界**：`destroy` 之后，这个环境不再产生任何费用。只要资源组还在，即使 VM 已停止，每月仍有约 $29 的固定费用。

**恢复数据库**：在 VM 上运行 `cosmocai restore-db <dump> --yes`。期间 New API 会短暂停止。

**整盘恢复**：用快照新建磁盘，替换 `cosmocai-stg-data` 后重新部署。

### 7a. 私有监控（Prometheus + Grafana，可选）

- **组成**：`app/monitoring/` 是 `docker-compose.yml` 的附加编排，由 VM 上的 `cosmocai monitor up|down|status|snapshot [范围]` 管理：
  - Prometheus v3.1.0，15 秒抓取一次，保留 7 天，最多 1 GB；
  - node-exporter v1.8.2，只开启 CPU、内存、负载、网络、磁盘采集器；
  - Grafana OSS 11.4.0，预置看板 `cosmocai staging`。
- **资源**：共限制约 0.7 GB 内存和 1.2 个 CPU。
- **采集来源**：Envoy 管理口的 `/stats/prometheus`，加上 node-exporter。**不采集**请求和回复内容、Key、用户身份。New API 本身不导出指标。
- **看板**：CPU、内存、网络；Envoy 上正在进行的请求和 SSE 流；按状态码类别的响应速率；4xx、5xx 和上游重置；整条请求（即整条流）耗时的 p50、p95、p99；New API 副本健康数。
- **不在看板里的**：
  - TTFT、事件间隔和账务核对：来自 `e2e/sse-bench` 的结果；
  - B 系列 CPU 积分：用 `./stage.sh azure-metrics` 或 Azure 门户查看。
  - 流很短（约 2 秒）时，15 秒一次的抓取会漏掉大部分“进行中”峰值。
- **安全**：所有端口只绑定 VM 的 127.0.0.1（Prometheus 9090、Grafana 3300），不对公网开放。Grafana 关闭注册、匿名访问和一切外呼；登录密码在 VM 上生成，保存在 `$CC_DATA/grafana-admin-password`，权限 400，不打印。
- **查看方式**：目前的入站只有 443，VM 也没开 SSH。不开新端口的情况下，可以：
  - 运行 `stage.sh` 调用 `cosmocai monitor snapshot`，得到文字摘要（run-command 的输出上限约 4 KB）；
  - 在本机隔离栈上用同一套编排查看图形看板。
  
  在 VM 上直接看图形看板需要另外决定：要么在现有 443 上加一条带 Grafana 登录的 `/grafana/` 路由（需要重启 Envoy，并把 Grafana 暴露在 /32 白名单后面），要么使用付费的 Bastion。

## 8. SSE 与发布

- **Envoy**：
  - 路由超时为 0，没有缓冲或压缩过滤器；
  - 一个流在任何方向都没有数据超过 10 分钟才会被关闭；
  - 负载均衡的 TCP 空闲超时为 30 分钟，并启用 TCP reset。
- **重试**：Envoy 只在请求**尚未到达** New API 时重试（`connect-failure`、`refused-stream`、`reset-before-request`），所以同一次模型调用不会被发送两次。
- **发布（`release` / `roll`）**：
  1. 先构建新镜像，启动第二个 New API 副本；
  2. 等它通过健康检查，并被 Envoy 纳入转发；
  3. 再向旧副本发送 SIGTERM。New API 会停止接收新连接，在途 SSE 最多有 120 秒完成，之后旧副本被删除。
- **单节点的限制**：
  - VM 重启、停止、宿主机维护，以及 Envoy、PostgreSQL 配置变更（需要 `cosmocai restart-envoy` 或 `up`），都会中断在途流，并有短暂不可用。
  - 超过 120 秒的流在发布时会被截断。
  - 发布期间会短暂运行两个 New API 副本。
  - 负载均衡探针是 TCP 443，只能检测 Envoy 是否在监听。

## 9. 数据与备份；与以后双节点的差别

本版选择“同一台 VM 上的 PostgreSQL 15 和 Redis 7 容器，数据放在独立的 Standard SSD 数据盘上”：
- 成本最低，没有额外托管服务费，也没有额外的网络暴露面；
- 恢复手段有 `pg_dump`（逻辑备份）和数据盘增量快照（整盘）两种；
- 数据盘是独立资源，VM 重建后仍可挂回，密钥和证书也在上面；
- Redis 只作缓存，不持久化。

以后做双节点和 drain 演练时需要改为：
- 数据库：PostgreSQL 迁到 **Azure Database for PostgreSQL Flexible Server**（私有 VNet 接入，自带时间点恢复），用 `pg_dump` / `pg_restore` 迁移；
- 缓存：Redis 改为 **Azure Managed Redis**（私有终结点）；
- 密钥：从数据盘移到 **Key Vault**，两台 VM 通过托管身份读取；
- 证书：每台节点需要相同的证书；
- 发布：负载均衡后端池里放两台 VM，发布时先让一台的健康探针失败以排空流量，再替换。这些都会增加每月费用，本版没有启用。

## 10. 本地验证（已完成）

在本机用同一份 `app/docker-compose.yml`、`app/envoy.yaml` 和 `app/cosmocai` 起了一个隔离栈（HTTPS 127.0.0.1:18443），运行 `localtest.py`，测完已删除。结果：

| 检查 | 结果 |
|---|---|
| TLS | 用私有 CA 严格验证时 200；用系统公共根证书时被拒绝（证书链中有自签名证书）。CA 含 name constraints（只允许该名称和 IP），CA 私钥已删除 |
| 初始化锁 | 9 种路径写法提交**真实有效的**初始化数据：8 种返回 403，`/api%2Fsetup` 被重定向到 `/api/setup` 后同样被拦截；之后站点仍未初始化。`GET /api/setup` 保持开放 |
| 解锁后初始化 | 成功；重新锁定后 `POST /api/setup` 再次返回 403 |
| SDK 流式（`SSL_CERT_FILE` + 官方 openai SDK） | mock-chat 收到 26 段，首段 0.19 s，最后一段 2.16 s，`stop`，有 usage |
| 超过 15 秒的流 | 40 段，持续 17.8 s，内容完整，`stop` |
| 发布时的在途流 | 一个 40 段、持续 39.3 s 的流在发布期间**完整结束**；发布期间另外发出的 15 个请求全部成功；副本已替换；新增消费日志 16 条，与成功请求数相同，**没有重复计费** |
| 首次启动 | 生成密钥、签发证书、写入演示渠道和品牌后，New API 自动重启一次，mock-chat 立即可用 |
| 品牌 | 站点名为 cosmocai，Logo 为 data URI；首页示例为 `https://<fqdn>/v1`，只列出 mock-chat |
| 端口暴露 | 只有 Envoy 的 HTTPS 端口和仅限本机回环的管理端口；PostgreSQL、Redis、mock 都没有发布 |
| 备份与证书命令 | `backup` 生成 136 KB 的 dump；`cert` 输出 CA 证书、指纹和 SAN |
| Bicep | 官方 Bicep v0.50.24 `build` 和 `lint` 均无警告 |
| cloud-init | Ubuntu 24.04 官方 cloud-init 26.2 `schema` 校验通过；所需的 docker.io 29.1、docker-compose-v2 2.40 和 docker-buildx 0.30 都在 noble 软件源中 |

复现方法见 `localtest.py` 文件头部（会占用本地测试栈的初始化，只对一次性栈运行）。

## 10a. 部署前预检（只读，已完成）

在 eastus2 对用户确认的 VSE 订阅运行了 `./stage.sh init --allow-my-ip` 和 `./stage.sh preflight`。全程只读：没有创建资源，没有注册资源提供程序，也没有修改设置。账号、订阅、IP 等标识不记录。

| 检查 | 结果 |
|---|---|
| 订阅 | `quotaId` 为 Visual Studio 类型（`MSDN_2014-09-01`），spending limit 为 **On**，状态 Enabled |
| 资源提供程序 | Microsoft.Compute 和 Microsoft.Network 已注册；不需要 Microsoft.DevTestLab（已去掉自动关机），也没有注册它 |
| vCPU 配额 | 区域总 vCPU 0/20，BS 系列 0/20；B2ms 需要 2 个 |
| 网络配额 | 公网 IP 0/10，负载均衡 0/1000，VNet 0/1000 |
| B2ms 可用性 | 只在 **zone 3** 有 `NotAvailableForSubscription` 限制，没有区域级限制。模板不指定可用区，所以不受影响。B2ms 支持 Gen2 和 Trusted Launch；`ubuntu-24_04-lts/server` 镜像可用 |
| 资源组 | `rg-cosmocai-staging` 不存在 |
| 源码 commit | 已在 origin 上；模板编译通过 |
| ARM what-if | **8 个新增、0 个修改、0 个删除**：资源组、数据盘、VM、NSG、VNet、公网 IP、负载均衡、网卡（去掉自动关机之前为 9 个） |
| 关键属性 | NSG 只对你当前出口 IP 的 /32 开放 443；公网 IP 为 Standard 静态；负载均衡 443 空闲超时 30 分钟，出站端口 1024；子网 `defaultOutboundAccess=false` |
| 价格 | SKU 与第 2 节一致，没有偏差 |

## 10b. 实际部署（2026-12-22，eastus2）

部署前再次确认：spending limit 为 On；NSG 的来源与当前出口 IPv4 /32 一致；what-if 为 8 个新增、0 个修改、0 个删除。实际 IP、FQDN、订阅等只保存在本机 `.local/`，不入库。

| 检查 | 结果 |
|---|---|
| ARM 部署 | 成功，耗时 1 分 9 秒。资源组内有 8 个资源：计划中的 7 个，加上 VM 自带的 64 GB OS 盘。资源组外没有其他 cosmocai 资源；没有注册 DevTestLab，也没有做订阅级的其他改动 |
| 首次启动 | cloud-init、安装 Docker、在 B2ms 上构建镜像、播种，共约 9 分钟（03:57 部署完成，04:06:30Z bootstrap 结束）。5 个容器都在运行，new-api 和 postgres 为 healthy；数据盘已挂载（32 GB，已用 49 MB） |
| 证书 | 通过 run-command 从 VM 读到的 CA 指纹，与本地保存文件的指纹一致。经公网 TLS 握手取得的服务器证书指纹，与 VM 上报的一致；用该 CA 校验链为 `Verify return code: 0`，TLS 1.3。只用系统公共根证书时，curl 报错退出（60）。FQDN 和 IP SAN 都能通过校验 |
| HTTPS | `/api/status` 返回 200，`system_name=cosmocai`，`setup=false`；`/v1/models` 不带 Key 返回 401 |
| 初始化锁 | 9 种路径写法的 POST 都被拦截：8 种直接 403；`/api%2Fsetup` 先 307 重定向，跟随后同样是 403。`GET /api/setup` 显示 `status:false` |
| 界面 | 未初始化时，首页、`/login` 都跳转到 `/setup` 向导，标题和 Logo 均为 cosmocai |
| 端口 | 从允许的 IP 访问：443 可达；22、80、3000、5432、6379、8443、9901 都不可达 |
| Azure 配置 | NSG 只有 1 条入站允许规则：443，来源为 1 个 /32。负载均衡有 1 条规则（空闲超时 30 分钟）、1 条出站规则，没有入站 NAT |

**站点地址修复（2026-12-22）**：部署后发现 `/api/status` 中的 `server_address` 仍是内置默认值 `http://localhost:3000`。原因是播种只写了品牌，没写 `ServerAddress`。站点链接、OAuth 回调和 Passkey 域名都依赖这个值。

- **播种已修正**：`app/cosmocai` 的 `seed` 会写入外部 HTTPS 根地址，即 `https://<fqdn>`；本地测试时如果设置了非 443 端口，会带上端口。地址不带 `/v1` 等路径。只有这一项不存在、为空或等于 `http://localhost:3000` 时才写入，管理员后来自定义的值不会被覆盖。
- **已部署实例**：修复前 `ServerAddress` 这一项不存在，所以没有自定义值冲突。通过 run-command 只写入了这一项，没有重启，60 秒内由配置同步生效。
- **复核**：用测试 CA 校验时，`/api/status` 返回 200，`server_address` 为 `https://<fqdn>`；首页示例为 `https://<fqdn>/v1`。不用 CA 时 curl 仍报错退出（60）。初始化 POST 仍返回 403，容器未重启。

**自有域名与 Let's Encrypt（2026-12-22）**：
- **签发**：`<domain>` 的证书由 Let's Encrypt（YE1）签发，到期时间 2027-03-22 03:42:51 UTC。签发前确认 ACME 服务当前的协议版本就是你同意的 LE-SA v1.8。使用的是 VM 上生成的 EC P-256 私钥；证书公钥与 CSR 一致；用 macOS 系统根证书验证通过。
- **DNS 验证**：Cloudflare 的两台权威 DNS 都返回该 TXT 值后才继续，验证一次通过。`_acme-challenge.staging` 这条 TXT 记录现在可以删除。
- **VM 上的变更**：
  - 安装证书时，Envoy 为加入 SNI 证书链重启了一次，初始化锁仍然有效；其他容器没有重建。
  - 改动前的三个 app 文件已备份到 VM 的 `/data/cosmocai/rollback-<时间>/`。
  - 新版 `cosmocai`、`envoy.yaml`、`docker-compose.yml` 目前是**未提交的本地改动**，复制到了 VM 的源码目录。
  - 以后 `release` 时，必须指向包含这些改动的 commit。`release` 会强制检出这个 commit，覆盖手工复制的文件。如果指向不含这些改动的旧 commit，Envoy 重启后自有域名会失去证书。
- **验证结果**：

| 检查 | 结果 |
|---|---|
| `https://<domain>`，只用系统根证书 | macOS curl、OpenSSL、Python 严格校验均通过，TLS 1.3，HTTP/2 |
| Playwright Chromium（不忽略证书错误） | 状态 200，安全上下文；未初始化时跳转到 `/setup`；标题为 cosmocai |
| `/api/status` | `server_address=https://<domain>`；首页示例为 `https://<domain>/v1` |
| Azure 名称 | 用私有 CA 访问仍为 200；只用系统根证书时仍被拒绝 |
| 初始化 POST | 自有域名和 Azure 名称都返回 403 |
| `/v1/models` 不带 Key | 401 |
| HTTP 80 端口 | 连接超时（未开放） |

本次没有做（需要你完成初始化之后，或者需要别的来源 IP）：
- 解锁并初始化；
- 用 SDK 经公网对 mock-chat 发起流式请求和长流；
- 从非允许 IP 验证被拦截；
- 发布（`release`）；
- 15 分钟自动重新锁定。

## 10c. 初始化后的客户端到端验证（2026-12-22）

用户在浏览器里自己完成了初始化，初始化接口保持锁定。之后：
1. 用 `customer.py` 走正常注册流程，创建测试客户 `stgtest<随机后缀>`。它是普通用户，default 分组，初始余额 $0。
2. 站点管理员在后台给它增加了 $12 模拟额度。
3. 测试客户自己创建了一个限额 $11 的 Key。

密码和 Key 只保存在 `.local/test-customer.json`（权限 600）。没有使用管理员凭据。

官方 OpenAI Python SDK 调用一次 `mock-chat`，路径为 Mac → 公网 HTTPS → Azure LB → Envoy → New API → mock：

| 项目 | 结果 |
|---|---|
| 流式 | SDK 收到 32 个 chunk，其中 29 个内容事件。首段在 0.443 s，最后一段在 2.693 s，以 `stop` 结束。内容带“模拟输出，非真实推理”标记 |
| usage | 上游返回 11 个提示 token、29 个补全 token（`stream_options.include_usage`） |
| 扣费 | 应扣 (11 + 29×2) × 500 = 34,500；实际余额减少 34,500；Key 已用额度增加 34,500；消费日志 1 条，34,500，`is_stream=true` |

之后用 `e2e/sse-bench` 跑了 1 路（5 轮）和 10 路同时进行的流，全部成功、内容完整有序、扣费与日志一致，结果见 `e2e/sse-bench/README.md`。测试客户余额约 $10.4，Key 剩余约 $9.4。

**版本对齐**：只读比对显示，VM 上实际运行的 `app/cosmocai`、`app/docker-compose.yml` 和 `app/envoy.yaml` 与 36205ea9 完全一致（git 对象哈希相同）。差别只有 git checkout 停在 9fea2c24，以及只在本机使用的 `stage.sh`、`README.md`、`acme-dns-wait.sh`。发布时要区分两种目标：

- **只对齐到 36205ea9**：运行中的文件不变，行为不变。`release` 只切换 git checkout，并滚动替换一次 New API（在途流可完成）。自定义域名、证书、站点地址和数据都不受影响。
- **发布包含本轮新功能的 commit**（45ce2213，已推送并发布）：会改变运行行为。
  - `e2e/sse-envoy/mock_upstream.py` 的监听队列从 5 改为 256。mock 是从源码目录挂载进容器的，`release` 只会替换 New API，所以运行中的 mock 进程仍是旧代码。要生效，需要再重启 `mock-upstream` 容器，这会中断当时正在进行的 mock 流（只影响 mock-chat，几秒内恢复）。
  - `cosmocai` 新增 `monitor` 子命令。监控容器要另外运行 `cosmocai monitor up` 才会启动，会多用最多约 0.7 GB 内存、1.2 个 CPU；不影响现有容器。

TTFT 分段和长流改动已在 1ac8ffb9 推送并发布（见下文“已发布 1ac8ffb9”）：
- `app/envoy.yaml` 的访问日志加了逐请求计时字段和 `X-Bench-Id`，要执行 `restart-envoy` 才生效，会中断进行中的流；
- `app/docker-compose.yml` 给 mock 加了 `MOCK_TIMING`（默认 0）。mock 新增的 `[pace:…]` 长流模式和计时日志，要重启 mock 才生效：`cosmocai restart-mock 1` 开启计时，`cosmocai restart-mock 0` 关闭。这个开关不持久，之后执行 `cosmocai up` 时会恢复为关闭。

两种情况都建议先运行 `./stage.sh backup`。

**已发布 45ce2213**（2026-12-22 13:3x UTC）：
1. 回滚点为 36205ea9，其运行文件与发布前 VM 上实际运行的相同。
2. 先运行 `./stage.sh backup`，生成 140 KB 的 dump；用 `pg_restore -l` 能读出 users、options、tokens、logs、channels 五张表的数据。
3. 运行 `./stage.sh release 45ce2213…`：滚动替换 New API，耗时约 5.6 分钟（含镜像构建）。脚本提示 envoy.yaml 有变化，是因为它和旧 checkout 9fea2c24 比较；那些改动早已在运行，渲染后的配置与发布版本一致。
4. 确认 Envoy 下游没有进行中的请求后，重启 `mock-upstream`，队列修复生效。
5. 运行 `cosmocai monitor up`：Prometheus 在 127.0.0.1:9090，Grafana 在 127.0.0.1:3300，三个抓取目标都为 up，三个容器共约 80 MB 内存。

验证：
- 从 Mac 访问域名，只用系统根证书，`/api/status` 返回 200，`setup=true`，站点地址为该域名。
- 3 种路径写法的初始化 POST 都返回 403。
- 3300、9090、9901、22 端口从外部都不可达。
- NSG 仍只有 1 条规则：443，来源为 1 个 /32。
- 本机 `.local/stage.env` 中的 APP_REF 已改为 45ce2213。

25、50 路的结果见 `e2e/sse-bench/README.md` 的 B 节。

**已发布 1ac8ffb9**（2026-12-22 15:57–16:05 UTC）：
1. 回滚点为 45ce2213，即发布前运行的版本。
2. 先运行 `./stage.sh backup`，生成 144 KB 的 dump；用 `pg_restore -l` 能读出 users、options、tokens、logs、channels 五张表的数据。
3. 运行 `./stage.sh release 1ac8ffb9…`：滚动替换 New API，耗时约 5.1 分钟（含镜像构建）。
4. 在 VM 上读 Envoy 的 `http.cosmocai.downstream_rq_active`，确认没有进行中的请求（两次读数都为 0）后，运行 `cosmocai restart-envoy`；再确认为 0 后，运行 `cosmocai restart-mock 1`（开启计时）。
5. 复核：
   - 只用系统根证书访问 HTTPS，返回 200，`setup=true`；
   - 3 种路径写法的初始化 POST 都返回 403；
   - 3300、9090、9901、22 从外部都不可达；
   - Prometheus 的 3 个抓取目标都为 up；
   - mock 计时日志能与 Envoy 日志按请求对齐。
6. 本机 `.local/stage.env` 中的 APP_REF 已改为 1ac8ffb9。
7. mock 计时日志保持开启：每个流写一行时间戳和基准 ID，不记录提示词或内容。之后 `cosmocai up` 或 `cosmocai restart-mock 0` 会把它关闭。

逐请求分段的结果见 `e2e/sse-bench/README.md` 的 D 节。

## 11. 尚未验证

- 从其他来源 IP 访问是否被 NSG 拦截（只能从本机的允许 IP 测试）。
- `systemd-run` 15 分钟后自动重新锁定；`release` 的 git 拉取流程（滚动替换本身已在本地验证）；`backup` 和 `snapshot` 在云上的执行。
- 经过真实公网的长流和 30 分钟空闲超时；Staging 上 25 路及以上的并发（需要先发布修复后的 mock）；低余额用户（走预扣路径）的并发。

## 12. 文件

| 文件 | 作用 |
|---|---|
| `main.bicep` | 订阅级入口：创建带标签的专用资源组，并调用 `stage.bicep` |
| `stage.bicep` | NSG、VNet、公网 IP、负载均衡（含出站规则）、网卡、数据盘、VM |
| `cloud-init.yaml` | 首次启动：安装 Docker，克隆固定 commit，运行 `bootstrap.sh`；不含密钥 |
| `app/bootstrap.sh` | 挂载数据盘，安装 `cosmocai` 命令，启动服务 |
| `app/cosmocai` | VM 上的运维命令：up、status、release、roll、锁定与解锁初始化、cert、backup、restore-db、logs，以及 public-csr、public-install、public-rollback、site-address |
| `app/docker-compose.yml` / `app/envoy.yaml` | 应用栈与 Envoy（按 SNI 选择公开或私有证书、初始化锁、SSE 设置、安全重试、健康检查）。`envoy.yaml` 是模板，由 `cosmocai` 生成 `$CC_DATA/envoy.yaml` |
| `app/home.html` | staging 版首页（cosmocai 品牌，只有 mock-chat，说明如何信任私有 CA） |
| `stage.sh` | 本机运维脚本（需要 Azure CLI），用法见本文 |
| `acme-dns-wait.sh` | certbot 的手动 DNS-01 hook：写出要添加的 TXT 记录，等待所有权威 DNS 返回该值 |
| `localtest.py` | 本地验收测试 |
| `customer.py` | 测试客户：正常注册、创建限额 Key、SDK 流式调用并核对扣费；凭据只写入 `.local/` |
| `app/monitoring/` | 可选私有监控（第 7a 节）；`make_dashboard.py` 生成看板 JSON |
| `.local/`（不入库） | 订阅名或 ID、来源 IP、SSH 密钥、CA 证书副本；`acme/` 中有 ACME 账号、CSR 和已签发的证书链（公开证书的私钥只在 VM 上） |

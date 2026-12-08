# 会员空间平台 · 告警规则与通知路由

会员空间平台私有化部署的告警交付包：Prometheus 告警规则、Alertmanager 通知路由、
维护窗口静默流程、值班手册，以及一套**可在本地复现**的告警演练栈。

交付的重点不是“写了多少条规则”，而是三件事可验证：

1. 规则能被 Prometheus 接受（`promtool check rules` 通过，31 条）；
2. 人为制造故障后，告警能在 `for` + 分组等待的预算内**真的送达到 webhook**（有日志、有秒数）；
3. 通知地址与凭据全部来自环境变量，仓库里没有明文地址、没有内联令牌。

## 目录结构

```text
alerts/
  rules.yml               Prometheus 规则文件（31 条，10 个规则组）
  alertmanager.yml        路由/聚合/抑制/接收器（地址与凭据全部 ${VAR}）
  maintenance.md          维护窗口静默：申请、审批、到期自动恢复
  silence-schema.json     静默申请单 JSON Schema
docs/runbook/
  alerts.md               告警章节：分级、逐条规则、路由矩阵、聚合、静默、校验
  critical-first-5min.md  全部 P0 告警的首轮 5 分钟动作表
docker/
  prometheus.yml          生产抓取配置（file_sd，12 个 job）
  prometheus.local.yml    演练用抓取配置（5s 间隔，4 个 job）
  targets/                各 job 的 target 文件样例（file_sd）
tools/
  render_config.py        把 ${VAR} 渲染成运行时配置（缺变量即失败）
  run_local_test.py       一键拉起演练栈、制造两次故障、收证据
  stack_probe.py          栈内探针：等就绪、记 pending→firing、判送达时限
  webhook_sink.py         webhook 接收器（记录 JSONL + 人读日志）
  dummy_service.py        会员端探活替身（被停掉的那个服务）
  node_metrics_exporter.py 文件系统指标导出（真实 statvfs 数值）
  fill_disk.py            把 scratch 卷写到 ENOSPC（写满测试盘）
  silence_watch.py        导出 [mw] 静默的最早到期时间
  silence_check.py        静默申请单校验
  fetch_binaries.py       拉取官方 prometheus/promtool 二进制（镜像拉不动时的备选）
  sanitize_evidence.py    证据脱敏（去掉主机绝对路径与回环/内网地址）
tests/check_rules.py      规则/路由结构自检（无第三方依赖）
examples/maintenance-silence.json  静默申请单样例
evidence/                 演练证据（promtool 输出、告警状态、webhook 日志、汇总）
```

## 依赖

| 组件 | 版本 | 用途 |
| --- | --- | --- |
| Docker Engine / Desktop | 24 及以上（实测 29.10.1） | 跑演练栈与 `promtool` / `amtool` 容器 |
| Python | 3.11（实测 3.11.9） | 演练脚本、导出器、校验器；只用标准库 |
| Prometheus | v2.54.1（容器镜像，或同版本官方二进制） | 规则求值与 `promtool` |
| Alertmanager | v0.27.0（容器镜像） | 路由、聚合、静默 |

不需要额外的 pip 包：所有 Python 脚本只用标准库，校验器也不依赖 PyYAML。

## 环境变量

仓库里的配置只有 `${VAR}` 引用，启动前必须由 `tools/render_config.py` 渲染；**缺任何一个必需变量
都会直接失败退出**，不会回落到默认地址。

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `ALERT_WEBHOOK_URL` | 是 | 值班群机器人地址（critical/warning 主通道） |
| `ALERT_VOICE_WEBHOOK_URL` | 是 | 内部语音网关地址，critical 时按值班表呼叫当班负责人 |
| `ALERT_SECURITY_WEBHOOK_URL` | 是 | 安全值班群地址（登录失败突增等安全类告警） |
| `ALERT_DIGEST_WEBHOOK_URL` | 是 | 日报采集器地址（info 级与到期提醒汇总） |
| `ALERT_WEBHOOK_TOKEN` | 是 | 内部网关校验用的令牌，由渲染器写入文件，**不落仓库** |
| `ALERT_WEBHOOK_TOKEN_FILE` | 是 | 令牌文件路径（Alertmanager `credentials_file`），容器内为挂载路径 |
| `ALERTMANAGER_API_URL` | 静默/查询时 | Alertmanager v2 API 基址，`amtool`/`curl` 使用 |
| `SMTP_SMARTHOST` | 可选 | 客户内部邮件中继（降级通道，按变更单开启，默认路由不使用） |
| `SMTP_USERNAME` | 可选 | 内部邮件中继账号 |
| `SMTP_PASSWORD_FILE` | 可选 | 邮件口令文件路径，配合 `credentials_file` 语义使用 |
| `SMTP_FROM` | 可选 | 发信地址（内部域） |

演练脚本自己生成一组临时值（令牌用随机值），所以本地跑不需要手工准备这些变量；
生产接入时由部署方的密钥管理注入。

## 运行（生产接入）

1. 把 `docker/targets/*.json` 里的目标换成实际实例（file_sd，换环境只改这几个文件）；
2. 注入环境变量并渲染配置：

```bash
python tools/render_config.py \
  --pair alerts/alertmanager.yml runtime/alertmanager.yml \
  --secret ALERT_WEBHOOK_TOKEN:runtime/secrets/webhook_token
```

3. 用渲染产物启动 Prometheus 与 Alertmanager（容器或主机进程均可）：

```bash
docker run -d --name prometheus -p 9090:9090 \
  -v "$(pwd)/alerts:/etc/prometheus/alerts:ro" \
  -v "$(pwd)/docker:/etc/prometheus:ro" \
  prom/prometheus:v2.54.1 --config.file=/etc/prometheus/prometheus.yml

docker run -d --name alertmanager -p 9093:9093 \
  -v "$(pwd)/runtime/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro" \
  -v "$(pwd)/runtime/secrets:/etc/alertmanager/secrets:ro" \
  prom/alertmanager:v0.27.0 --config.file=/etc/alertmanager/alertmanager.yml
```

4. 在 Prometheus 上确认 `Status → Rules` 全部为 `OK`，`Status → Targets` 全部 `UP`。

## 测试

```bash
# 1) 规则语法与表达式校验
docker run --rm -v "$(pwd)":/w prom/prometheus:v2.54.1 promtool check rules /w/alerts/rules.yml

# 2) 结构自检：条数、必需标签/注解、11 类必备告警、P0 首轮动作、runbook 锚点、路由合规
python tests/check_rules.py

# 3) 静默申请单校验
python tools/silence_check.py examples/maintenance-silence.json

# 4) 端到端演练：拉起栈 → 停服务 → 写满测试盘 → 等告警送达 → 收证据
python tools/run_local_test.py --repo .
```

演练成功时 `evidence/trigger-summary.log` 会给出每条告警的 `action_at / expression_true_at /
firing_observed_at / delivered_at` 与三段耗时（动作→表达式为真、规则 `for`、路由 `group_wait`→送达），
并以 `PASS` 结尾；`evidence/webhook.log` 是 Alertmanager 实际投递到接收器的 JSONL 记录。

用的证据文件：

| 文件 | 内容 |
| --- | --- |
| `evidence/promtool-check.log` | `promtool check rules` 的命令与输出（含版本行） |
| `evidence/environment.log` | 镜像、引擎、`prometheus_mode` 等环境快照 |
| `evidence/targets.json` | 演练开始时 Prometheus 抓取目标状态 |
| `evidence/alert-state.log` | 每条告警 pending → firing 的状态变化与采样时刻 |
| `evidence/actions.log` | 两次人为故障的动作与时间 |
| `evidence/disk-fill.log` | 写满 scratch 卷的过程（字节数、ENOSPC） |
| `evidence/webhook.log` | 接收器记录的投递 JSONL（含 receiver、状态、告警名） |
| `evidence/silence-autoresolve.log` | 演示静默到期自动失效的时间线 |
| `evidence/verification.json` / `trigger-summary.log` | 判定结果与判定预算 |

失败时脚本以非 0 退出码结束并保留容器日志（`--keep` 可保留现场）。

### Prometheus 的运行方式

`run_local_test.py` 默认 `--prom-mode auto`：本地有 `prom/prometheus:v2.54.1` 镜像就直接用镜像；
镜像拉不动（内网镜像站卡在最后一层、registry 不可达等）时，回落到**同版本官方二进制**：

```bash
python tools/fetch_binaries.py --version v2.54.1   # 下载并解出 prometheus / promtool 到 runtime/bin
python tools/run_local_test.py --repo . --prom-mode bin
```

两种方式跑的是同一个 v2.54.1 二进制、同一份规则与配置，只有存放位置不同；`environment.log`
里会记录实际用的是哪一种（`prometheus_mode=image|bin`）。

## 规则清单

| 规则组 | 条数 | 代表告警 |
| --- | --- | --- |
| 服务可用性 | 4 | ServiceProbeDown / MemberWebProbeDown / ServiceProbeFlapping |
| 接口质量 | 5 | ApiServerErrorRateHigh / ApiLatencyP95High / ApiErrorBudgetBurn1h |
| 存储水位 | 3 | DiskUsageWarning(85%) / DiskUsageCritical(95%) / DiskInodeUsageHigh |
| 主机资源 | 2 | NodeCpuSaturationHigh / NodeMemoryAvailableLow |
| 数据库 | 4 | PostgresConnectionsHigh(80%) / PostgresReplicationLagHigh(60s) / PostgresLongTransactionHigh |
| 备份 | 2 | BackupJobFailed / BackupStale |
| 证书 | 2 | TlsCertificateExpiring(14d) / TlsCertificateExpiringCritical(3d) |
| 队列与异步 | 6 | QueueBacklogHigh(1000/10m) / AiReviewBacklogHigh(200) / QueueConsumerStalled |
| 账号安全 | 1 | LoginFailureSpike（转安全值班） |
| 告警链路 | 2 | AlertmanagerNotificationFailing / SilenceExpiringInOneHour |
| **合计** | **31** | critical 16 / warning 14 / info 1 |

每条规则的表达式、持续时间、级别、通知对象与首轮动作见 [`docs/runbook/alerts.md`](docs/runbook/alerts.md)；
P0 的 5 分钟动作单独成篇：[`docs/runbook/critical-first-5min.md`](docs/runbook/critical-first-5min.md)。

## 验收对照

| 验收项 | 位置 | 证据 |
| --- | --- | --- |
| 规则 ≥ 20 条、校验无语法错误 | `alerts/rules.yml`（31 条） | `evidence/promtool-check.log` |
| 停服务/写满盘两条告警在时限内送达 | `tools/run_local_test.py` | `evidence/webhook.log`、`evidence/trigger-summary.log` |
| 每条 P0 有首轮 5 分钟动作 | `rules.yml` 的 `first5m` | `docs/runbook/critical-first-5min.md`、`tests/check_rules.py` |
| 静默申请与到期自动恢复 | `alerts/maintenance.md` | `alerts/silence-schema.json`、`evidence/silence-autoresolve.log` |
| 地址与凭据只来自环境变量 | `alerts/alertmanager.yml` | `tools/render_config.py`（缺变量即失败） |

## 安全说明

- 仓库内**没有任何**明文 webhook 地址、令牌、密码或本机路径；`alerts/alertmanager.yml` 里只有 `${VAR}`。
- 令牌以独立文件（`0600`）形式提供，Alertmanager 通过 `credentials_file` 读取，配置里只有路径变量。
- `runtime/` 是渲染产物目录，已在 `.gitignore` 中；`evidence/` 里的日志在提交前会脱敏（去掉主机绝对路径与
  内网地址，只保留告警名、时间戳、状态与投递结果）。
- 通知只走客户自建或境内内部通讯工具（内部 IM 机器人 / 内部语音网关 / 内部邮件中继），不接入境外 SaaS。

# 告警与通知（运维手册 · 告警章节）

适用范围：会员空间平台私有化部署（客户自有云账号），覆盖会员数据中台 API、管理驾驶舱、
会员 Web 前台、PostgreSQL 16、Redis、异步任务与 AI 复核链路。本章与仓库内三个文件互为引用：

| 文件 | 作用 | 校验方式 |
| --- | --- | --- |
| `alerts/rules.yml` | Prometheus 告警规则（31 条） | `promtool check rules alerts/rules.yml` |
| `alerts/alertmanager.yml` | 通知路由、聚合、抑制、静默通道 | `amtool check-config alerts/alertmanager.yml`（需先渲染 `${VAR}`） |
| `alerts/silence-schema.json` | 维护窗口静默申请单结构 | `python tools/silence_check.py <申请.json>` |
| `alerts/maintenance.md` | 维护窗口静默的申请、审批与到期恢复流程 | 人工评审 |
| `docs/runbook/critical-first-5min.md` | 全部 P0 告警的首轮 5 分钟动作表 | 与 `rules.yml` 的 `first5m` 注解逐条比对 |

规则条数、级别分布、通知对象均由文件本身决定；本章的数字与 `rules.yml` 一一对应，
改动规则必须同步改本章，并在提交前跑一次第 7 节的校验命令。

---

## 1. 分级与响应时限

平台把运维告警分成三级，与 Prometheus 的 `severity` 标签、问题分级 P0/P1/P2 一一映射：

| 平台分级 | severity | 判定标准 | 首次响应时限 | 通知方式 | 升级规则 |
| --- | --- | --- | --- | --- | --- |
| P0 | `critical` | 用户可见不可用、数据写入失败或恢复点失守 | 15 分钟内有人接手 | 值班群 + 电话呼叫当班值班负责人 | 30 分钟未恢复升级到平台负责人；60 分钟未恢复启动应急与客户告知 |
| P1 | `warning` | 容量、延迟、错误率劣化，尚未影响主流程 | 当日 4 小时内处理 | 只发值班群 | 24 小时未闭环升级到周会跟踪 |
| P2 | `info` | 需要知会但不需要处置（维护窗口到期、日报类） | 次日报表跟踪 | 汇入日报 | 不单独升级 |

当前规则分布：**P0 16 条、P1 14 条、P2 1 条，合计 31 条**。

值班角色与通知对象：

| 角色 | 覆盖范围 | 接收级别 |
| --- | --- | --- |
| 平台值班（platform） | 会员端 API、前台、管理驾驶舱、队列与异步任务 | P0 / P1 |
| 基础设施值班（infra） | 主机、数据盘、PostgreSQL、Redis、证书、备份 | P0 / P1 |
| AI 运维值班（ai-ops） | AI 复核队列与模型服务 | P0 / P1 |
| 安全值班（security） | 登录失败突增、疑似撞库 | P0 |
| 平台负责人 | 全部 | 升级对象（P0 超时） |

## 2. 通知路由矩阵

`alerts/alertmanager.yml` 按“先安全、再按级别”的顺序匹配，命中即停；未命中任何子路由的告警
落到兜底路由 `duty-warning`（宁可多推，不可漏推）。

| 顺序 | 匹配条件 | 接收器 | 实际通道 | group_wait | group_interval | repeat_interval |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `team="security"` | `security-duty` | 安全值班群 + 电话呼叫安全值班 | 1m | 5m | 15m |
| 2 | `severity="critical"` | `duty-critical` | 值班群 + 电话呼叫当班值班负责人 | 5m | 5m | **15m** |
| 3 | `severity="warning"` | `duty-warning` | 值班群 | 5m | 5m | 4h |
| 4 | `severity="info"` | `daily-digest` | 日报采集器（次日 09:00 汇总） | 30s | 1h | 24h |
| 兜底 | 其余全部 | `duty-warning` | 值班群 | 5m | 5m | 4h |

电话呼叫不是 Alertmanager 直接拨号：critical 的接收器除了值班群 webhook，还并行投递一份到
**内部语音网关**（客户自建、境内部署），由网关按 `team` 标签查值班表并呼叫当班负责人角色。
网关地址同样来自环境变量 `${ALERT_VOICE_WEBHOOK_URL}`，配置文件中没有明文地址。
通知通道只用客户自建或境内内部通讯工具，不接境外 SaaS，也不引入任何向境外发送数据的第三方 SDK。

抑制规则（`inhibit_rules`，避免同一根因刷屏，共 6 条）：

| 抑制源（已触发） | 被抑制 | 相等标签 | 理由 |
| --- | --- | --- | --- |
| `DiskUsageCritical` | `DiskUsageWarning` | `instance` | 同一块盘只有打满这一个结论 |
| `ServiceProbeDown` | `Api*` 五个接口类规则 | `service` | 探活失败时错误率与延迟必然连带 |
| `QueueConsumerStalled` | `QueueBacklog*` | `service` | 停滞是因，积压是果 |
| `BackupJobFailed` | `BackupStale` | `service` | 失败已含“没有新备份”语义 |
| `TlsCertificateExpiringCritical` | `TlsCertificateExpiring` | `instance` | 3 天内的告警已覆盖 14 天窗口 |
| `severity="critical"` | `severity="info"` | `service` | 同服务有 P0 时不再用 P2 打扰 |

## 3. 聚合与重复提醒

- **分组键** `group_by: [alertname, service, severity]`：同一告警名、同一服务、同一级别视为同类。
- **合并窗口** `group_wait: 5m`：新告警组出现后等待 5 分钟，把这段时间内同组的告警合并成一条通知，
  满足“同类告警 5 分钟合并一次”的要求。
- **组内追加** `group_interval: 5m`：已经通知过的组，5 分钟内新增的成员合并到下一条通知，不逐条刷屏。
- **重复提醒** `repeat_interval: 15m`（critical）/ 4h（warning）/ 24h（info）：critical 每 15 分钟重复一次，
  直到告警恢复或进入静默；恢复时 `send_resolved: true` 会补一条恢复通知到值班群。
- 计算示例：14:00:00 数据盘越过 95% 阈值，`for: 2m` 后 14:02 进入 firing，group_wait 5 分钟后
  14:07 值班群收到第一条；若 14:10 仍未恢复，14:22 再提醒一次（15 分钟重复）；14:30 扩容完成、
  指标回落到 95% 以下，下一轮求值后发出恢复通知。

## 4. 维护窗口静默

维护窗口内允许“已知的、计划内的”告警不打扰值班，但必须留下申请、审批与到期时间。完整流程、
审批矩阵与申请单结构见 [`alerts/maintenance.md`](../../alerts/maintenance.md) 与
[`alerts/silence-schema.json`](../../alerts/silence-schema.json)。要点：

1. **谁申请**：变更执行人（申请人）在变更单里写静默申请，注释必须以 `[mw]` 开头并带变更单号，
   例如 `[mw] CHG-2026-1208 证书轮换`。没有 `[mw]` 前缀的静默不计入维护窗口统计。
2. **谁审批**：单条静默 ≤ 4 小时由值班负责人审批；> 4 小时或跨 critical 告警必须由平台负责人
   与安全负责人双签。审批在变更单留痕，不口头批准。
3. **如何生效**：审批通过后由申请人用 `amtool silence add` 或 Alertmanager v2 API 提交，
   `startsAt` 不得早于申请时间 5 分钟（提前生效等于绕过审批），`endsAt` 必须明确写死。
4. **到期自动恢复**：Alertmanager 的静默以 `endsAt` 为硬边界，到期即失效，不需要任何人“关闭”
   静默；静默失效后规则重新按原 `for` 计时，未修复的告警会重新进入值班群。因此**不得**用
   “无限期静默”或“静默后再手工延长”的方式压告警。
5. **到期前 1 小时提醒**：`SilenceExpiringInOneHour`（info）在静默剩余时间进入 1 小时窗口时触发，
   提示值班确认变更是否完成：完成则让静默自然到期；未完成则**新建**一条静默（新变更单号），
   而不是修改原记录。
6. **演练与审计**：每季度用一次 20 秒短静默验证“到期自动失效”，证据落在本仓库
   `evidence/silence-autoresolve.log`。

## 5. 规则清单

`alerts/rules.yml` 共 31 条规则，分为 10 个规则组。下表是索引，5.1 起逐条给出
表达式、持续时间、级别、通知对象与首轮 5 分钟动作。

| 告警 | 级别 | 服务 | for | 通知对象 |
| --- | --- | --- | --- | --- |
| [`ServiceProbeDown`](#rule-serviceprobedown) | P0 | member-api | 2m | 平台值班 |
| [`MemberWebProbeDown`](#rule-memberwebprobedown) | P0 | member-web | 2m | 平台值班 |
| [`AdminConsoleProbeDown`](#rule-adminconsoleprobedown) | P0 | admin-console | 3m | 平台值班 |
| [`ServiceProbeFlapping`](#rule-serviceprobeflapping) | P1 | member-api | 5m | 平台值班 |
| [`ApiServerErrorRateHigh`](#rule-apiservererrorratehigh) | P0 | member-api | 5m | 平台值班 |
| [`ApiLatencyP95High`](#rule-apilatencyp95high) | P1 | member-api | 10m | 平台值班 |
| [`ApiLatencyP95Critical`](#rule-apilatencyp95critical) | P0 | member-api | 5m | 平台值班 |
| [`ApiUpstreamTimeoutRateHigh`](#rule-apiupstreamtimeoutratehigh) | P1 | member-api | 5m | 平台值班 |
| [`ApiErrorBudgetBurn1h`](#rule-apierrorbudgetburn1h) | P0 | member-api | 10m | 平台值班 |
| [`DiskUsageWarning`](#rule-diskusagewarning) | P1 | data-platform | 10m | 基础设施值班 |
| [`DiskUsageCritical`](#rule-diskusagecritical) | P0 | data-platform | 2m | 基础设施值班 |
| [`DiskInodeUsageHigh`](#rule-diskinodeusagehigh) | P1 | data-platform | 15m | 基础设施值班 |
| [`NodeCpuSaturationHigh`](#rule-nodecpusaturationhigh) | P1 | node-exporter | 15m | 基础设施值班 |
| [`NodeMemoryAvailableLow`](#rule-nodememoryavailablelow) | P1 | node-exporter | 10m | 基础设施值班 |
| [`PostgresConnectionsHigh`](#rule-postgresconnectionshigh) | P0 | postgres | 5m | 基础设施值班 |
| [`PostgresReplicationLagHigh`](#rule-postgresreplicationlaghigh) | P0 | postgres | 2m | 基础设施值班 |
| [`PostgresDeadlockSurge`](#rule-postgresdeadlocksurge) | P1 | postgres | 5m | 基础设施值班 |
| [`PostgresLongTransactionHigh`](#rule-postgreslongtransactionhigh) | P1 | postgres | 5m | 基础设施值班 |
| [`BackupJobFailed`](#rule-backupjobfailed) | P0 | backup | 1m | 基础设施值班 |
| [`BackupStale`](#rule-backupstale) | P1 | backup | 15m | 基础设施值班 |
| [`TlsCertificateExpiring`](#rule-tlscertificateexpiring) | P1 | gateway | 1h | 基础设施值班 |
| [`TlsCertificateExpiringCritical`](#rule-tlscertificateexpiringcritical) | P0 | gateway | 30m | 基础设施值班 |
| [`QueueBacklogHigh`](#rule-queuebackloghigh) | P1 | worker | 10m | 平台值班 |
| [`QueueBacklogCritical`](#rule-queuebacklogcritical) | P0 | worker | 5m | 平台值班 |
| [`QueueConsumerStalled`](#rule-queueconsumerstalled) | P0 | worker | 10m | 平台值班 |
| [`AiReviewBacklogHigh`](#rule-aireviewbackloghigh) | P1 | ai-review | 10m | AI 运维值班 |
| [`AiReviewBacklogCritical`](#rule-aireviewbacklogcritical) | P0 | ai-review | 5m | AI 运维值班 |
| [`WorkerJobFailureRateHigh`](#rule-workerjobfailureratehigh) | P1 | worker | 10m | 平台值班 |
| [`LoginFailureSpike`](#rule-loginfailurespike) | P0 | identity | 3m | 安全值班 |
| [`AlertmanagerNotificationFailing`](#rule-alertmanagernotificationfailing) | P0 | alerting | 10m | 平台值班 |
| [`SilenceExpiringInOneHour`](#rule-silenceexpiringinonehour) | P2 | alerting | 1m | 平台值班 |

### 3.1 服务可用性（slp-availability）

<a id="rule-serviceprobedown"></a>
#### ServiceProbeDown · P0 / critical · member-api

- 表达式：`up{job="member-api"} == 0`
- 持续时间：`2m`
- 通知对象：平台值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：会员端 API 探活失败已持续 2 分钟。up=0，服务进程或监听端口不可达；触发后 2 分钟内必须有人接手。
- 首轮 5 分钟：0-1min 看 up 曲线与最近一次发布/配置变更；1-2min 查容器状态、端口监听与依赖就绪；2-3min 回滚最近发布或摘流避开故障实例；3-5min 通知平台值班负责人、在状态页登记，仍未恢复则升级 P0 应急。

<a id="rule-memberwebprobedown"></a>
#### MemberWebProbeDown · P0 / critical · member-web

- 表达式：`up{job="member-web"} == 0`
- 持续时间：`2m`
- 通知对象：平台值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：会员 Web 前台探活失败已持续 2 分钟。前台静态站/网关不可达，会员无法进入会员空间首页。
- 首轮 5 分钟：0-1min 确认是单节点还是全站；1-2min 查边缘网关与证书、DNS 解析；2-3min 切备用节点或回滚前端构建；3-5min 通告值班负责人与运营，评估是否启用维护页。

<a id="rule-adminconsoleprobedown"></a>
#### AdminConsoleProbeDown · P0 / critical · admin-console

- 表达式：`up{job="admin-console"} == 0`
- 持续时间：`3m`
- 通知对象：平台值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：管理驾驶舱探活失败已持续 3 分钟。内部管理端不可达，影响招商与运营当日作业。
- 首轮 5 分钟：0-1min 确认影响面（是否只影响内网访问）；1-2min 查网关鉴权与后端依赖；2-4min 恢复入口或切换备用入口；4-5min 通告运营负责人并给出临时替代方案。

<a id="rule-serviceprobeflapping"></a>
#### ServiceProbeFlapping · P1 / warning · member-api

- 表达式：`avg_over_time(up{job="member-api"}[15m]) < 0.9`
- 持续时间：`5m`
- 通知对象：平台值班；通道：值班群（不呼叫）
- 含义：会员端 API 15 分钟内可用率低于 90%。探活时通时断，多为资源打满、依赖抖动或重启循环。
- 首轮 5 分钟：5 分钟内确认抖动来源（OOM 重启记录、依赖超时、CPU/内存曲线），必要时摘掉异常实例。

### 3.2 接口质量（slp-api-quality）

<a id="rule-apiservererrorratehigh"></a>
#### ApiServerErrorRateHigh · P0 / critical · member-api

- 表达式：`sum(rate(http_requests_total{job="member-api",code=~"5.."}[5m])) / clamp_min(sum(rate(http_requests_total{job="member-api"}[5m])), 0.000001) > 0.05`
- 持续时间：`5m`
- 通知对象：平台值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：会员端 API 5xx 错误率 5 分钟内超过 5%。5 分钟错误占比连续超阈值，用户请求可见失败。
- 首轮 5 分钟：0-2min 按 code/路由拆分定位集中失败接口；2-3min 查该接口依赖（PG/Redis/AI 复核）与最近发布；3-4min 降级或回滚；4-5min 通告值班负责人，记录受影响接口清单。

<a id="rule-apilatencyp95high"></a>
#### ApiLatencyP95High · P1 / warning · member-api

- 表达式：`histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{job="member-api"}[10m]))) > 1.5`
- 持续时间：`10m`
- 通知对象：平台值班；通道：值班群（不呼叫）
- 含义：会员端 API P95 响应时间 10 分钟内超过 1.5 秒。尾延迟劣化，先于错误率暴露容量与慢查询问题。
- 首轮 5 分钟：5 分钟内按接口看 P95 排名与慢查询 TOP，确认是否由报表导出、检索或 AI 复核同步调用引起。

<a id="rule-apilatencyp95critical"></a>
#### ApiLatencyP95Critical · P0 / critical · member-api

- 表达式：`histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{job="member-api"}[5m]))) > 3`
- 持续时间：`5m`
- 通知对象：平台值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：会员端 API P95 响应时间超过 3 秒。尾延迟严重劣化，通常伴随超时与重试风暴。
- 首轮 5 分钟：0-2min 确认慢接口与线程/连接池水位；2-3min 限流或熔断最慢接口；3-4min 查数据库慢查询与锁等待；4-5min 通告值班负责人并预告可能的 5xx 放大。

<a id="rule-apiupstreamtimeoutratehigh"></a>
#### ApiUpstreamTimeoutRateHigh · P1 / warning · member-api

- 表达式：`sum(rate(upstream_timeout_total{job="member-api"}[5m])) > 0.1`
- 持续时间：`5m`
- 通知对象：平台值班；通道：值班群（不呼叫）
- 含义：上游调用超时速率超过每分钟 6 次。外部依赖（短信、对象存储、模型服务）超时增多。
- 首轮 5 分钟：5 分钟内定位超时的上游与目标地址，确认是否为对方限流，必要时切备用通道。

<a id="rule-apierrorbudgetburn1h"></a>
#### ApiErrorBudgetBurn1h · P0 / critical · member-api

- 表达式：`sum(rate(http_requests_total{job="member-api",code=~"5.."}[1h])) / clamp_min(sum(rate(http_requests_total{job="member-api"}[1h])), 0.000001) > 0.1`
- 持续时间：`10m`
- 通知对象：平台值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：会员端 API 1 小时错误占比超过 10%，错误预算快速消耗。短时尖峰未触发单点规则时的兜底，按 99.5% 可用性目标计算错误预算。
- 首轮 5 分钟：0-3min 复核 1 小时错误分布与影响用户数；3-5min 决策是否停止发布、是否启动应急与客户告知。

### 3.3 存储水位（slp-storage）

<a id="rule-diskusagewarning"></a>
#### DiskUsageWarning · P1 / warning · data-platform

- 表达式：`(1 - (node_filesystem_avail_bytes{mountpoint="/data"} / node_filesystem_size_bytes{mountpoint="/data"})) * 100 > 85`
- 持续时间：`10m`
- 通知对象：基础设施值班；通道：值班群（不呼叫）
- 含义：数据盘使用率超过 85%。数据盘 /data 水位偏高，按日均增长估算剩余可用天数。
- 首轮 5 分钟：5 分钟内确认增长来源（日志、备份、导入临时文件、大对象），清理可回收文件并登记容量风险。

<a id="rule-diskusagecritical"></a>
#### DiskUsageCritical · P0 / critical · data-platform

- 表达式：`(1 - (node_filesystem_avail_bytes{mountpoint="/data"} / node_filesystem_size_bytes{mountpoint="/data"})) * 100 > 95`
- 持续时间：`2m`
- 通知对象：基础设施值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：数据盘使用率超过 95%，写入随时失败。PG WAL、上传、备份写入会立刻失败，必须先腾出空间。
- 首轮 5 分钟：0-1min 停止非关键写入与备份任务；1-3min 清理已归档日志与可回收临时对象，或扩容挂载；3-4min 复核 PG 写入与 WAL 落盘；4-5min 通告值班负责人并记录清理清单。

<a id="rule-diskinodeusagehigh"></a>
#### DiskInodeUsageHigh · P1 / warning · data-platform

- 表达式：`(1 - (node_filesystem_files_free{mountpoint="/data"} / node_filesystem_files{mountpoint="/data"})) * 100 > 85`
- 持续时间：`15m`
- 通知对象：基础设施值班；通道：值班群（不呼叫）
- 含义：数据盘 inode 使用率超过 85%。小文件过多（会话缓存、上传分片、日志轮转碎片）导致 inode 耗尽。
- 首轮 5 分钟：5 分钟内按目录统计文件数 TOP，清理会话缓存与分片残留。

### 3.4 主机资源（slp-host）

<a id="rule-nodecpusaturationhigh"></a>
#### NodeCpuSaturationHigh · P1 / warning · node-exporter

- 表达式：`(1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m]))) * 100 > 85`
- 持续时间：`15m`
- 通知对象：基础设施值班；通道：值班群（不呼叫）
- 含义：主机 CPU 使用率持续 15 分钟超过 85%。CPU 长期高位，接口尾延迟与超时会随之放大。
- 首轮 5 分钟：5 分钟内找出占用进程或容器，判断是业务高峰还是死循环/批量任务。

<a id="rule-nodememoryavailablelow"></a>
#### NodeMemoryAvailableLow · P1 / warning · node-exporter

- 表达式：`(node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) < 0.1`
- 持续时间：`10m`
- 通知对象：基础设施值班；通道：值班群（不呼叫）
- 含义：主机可用内存低于 10%。触发交换或 OOM 的前兆，PG 与容器共享内存压力大。
- 首轮 5 分钟：5 分钟内确认是否 PG 共享缓冲或容器内存上限导致，必要时重启泄漏进程。

### 3.5 数据库（slp-postgres）

<a id="rule-postgresconnectionshigh"></a>
#### PostgresConnectionsHigh · P0 / critical · postgres

- 表达式：`sum by (instance) (pg_stat_activity_count) / on (instance) group_left max by (instance) (pg_settings_max_connections) > 0.8`
- 持续时间：`5m`
- 通知对象：基础设施值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：PostgreSQL 连接数超过上限的 80%。连接占用逼近 max_connections，新连接将被拒绝。
- 首轮 5 分钟：0-2min 按应用与 state 汇总连接，找出空闲事务与连接池配置；2-3min 终止长空闲事务，收紧池上限；3-4min 复核剩余连接；4-5min 通告值班负责人并预约参数调整窗口。

<a id="rule-postgresreplicationlaghigh"></a>
#### PostgresReplicationLagHigh · P0 / critical · postgres

- 表达式：`pg_replication_lag > 60`
- 持续时间：`2m`
- 通知对象：基础设施值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：PostgreSQL 复制延迟超过 60 秒。从库落后，读请求可能读到旧数据，故障切换会丢数据。
- 首轮 5 分钟：0-2min 查主库写入压力、WAL 生成速率与网络带宽；2-3min 暂停大批量导入，避免延迟继续放大；3-4min 复核延迟趋势；4-5min 通告值班负责人，切换预案就绪前禁止提升从库。

<a id="rule-postgresdeadlocksurge"></a>
#### PostgresDeadlockSurge · P1 / warning · postgres

- 表达式：`increase(pg_stat_database_deadlocks[15m]) > 3`
- 持续时间：`5m`
- 通知对象：基础设施值班；通道：值班群（不呼叫）
- 含义：PostgreSQL 15 分钟内死锁超过 3 次。并发事务加锁顺序不一致，重试放大接口延迟。
- 首轮 5 分钟：5 分钟内取死锁语句对，定位加锁顺序相反的写路径并登记修复。

<a id="rule-postgreslongtransactionhigh"></a>
#### PostgresLongTransactionHigh · P1 / warning · postgres

- 表达式：`pg_stat_activity_max_tx_duration{datname=~".+"} > 300`
- 持续时间：`5m`
- 通知对象：基础设施值班；通道：值班群（不呼叫）
- 含义：PostgreSQL 存在超过 5 分钟的长事务。长事务阻塞 vacuum 并持有锁，易引发膨胀与连接堆积。
- 首轮 5 分钟：5 分钟内定位会话与 SQL，确认是否人工导出或批量任务，评估能否安全终止。

### 3.6 备份（slp-backup）

<a id="rule-backupjobfailed"></a>
#### BackupJobFailed · P0 / critical · backup

- 表达式：`increase(backup_job_runs_total{result="failure"}[6h]) > 0`
- 持续时间：`1m`
- 通知对象：基础设施值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：备份任务失败。6 小时窗口内出现备份失败，恢复点目标（RPO 24h）存在风险。
- 首轮 5 分钟：0-2min 取失败任务的退出码与日志；2-3min 判断是空间、权限还是连接问题；3-4min 修复后手工重跑一次并确认产物；4-5min 通告值班负责人与数据责任人，登记未备份窗口。

<a id="rule-backupstale"></a>
#### BackupStale · P1 / warning · backup

- 表达式：`time() - backup_last_success_timestamp_seconds > 90000`
- 持续时间：`15m`
- 通知对象：基础设施值班；通道：值班群（不呼叫）
- 含义：距上次成功备份已超过 25 小时。备份链路静默失效（未报错但没产物），RPO 已突破。
- 首轮 5 分钟：5 分钟内确认定时任务是否被静默、存储是否可写，安排补备。

### 3.7 证书（slp-certificate）

<a id="rule-tlscertificateexpiring"></a>
#### TlsCertificateExpiring · P1 / warning · gateway

- 表达式：`(tls_certificate_expiry_timestamp_seconds - time()) / 86400 < 14`
- 持续时间：`1h`
- 通知对象：基础设施值班；通道：值班群（不呼叫）
- 含义：对外证书将在 14 天内过期。统一入口证书剩余有效期不足 14 天，需走换证窗口。
- 首轮 5 分钟：5 分钟内确认证书域名、签发方与续期方式（自动续期任务是否成功），预约维护窗口。

<a id="rule-tlscertificateexpiringcritical"></a>
#### TlsCertificateExpiringCritical · P0 / critical · gateway

- 表达式：`(tls_certificate_expiry_timestamp_seconds - time()) / 86400 < 3`
- 持续时间：`30m`
- 通知对象：基础设施值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：对外证书将在 3 天内过期。换证已进入紧急区间，过期即全站 TLS 失败。
- 首轮 5 分钟：0-2min 确认自动续期失败原因（挑战失败、配额、私钥权限）；2-3min 手工签发并装载；3-4min 复核握手与证书链；4-5min 通告值班负责人与安全责任人。

### 3.8 队列与异步（slp-queue）

<a id="rule-queuebackloghigh"></a>
#### QueueBacklogHigh · P1 / warning · worker

- 表达式：`sum(queue_messages_ready{queue=~"mail|notify|sync|export"}) > 1000`
- 持续时间：`10m`
- 通知对象：平台值班；通道：值班群（不呼叫）
- 含义：业务队列积压超过 1000 条并持续 10 分钟。消费能力低于生产速度，通知与同步延迟可见。
- 首轮 5 分钟：5 分钟内看消费速率、消费者实例数与最慢任务类型，必要时临时扩容消费者。

<a id="rule-queuebacklogcritical"></a>
#### QueueBacklogCritical · P0 / critical · worker

- 表达式：`sum(queue_messages_ready{queue=~"mail|notify|sync|export"}) > 5000`
- 持续时间：`5m`
- 通知对象：平台值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：业务队列积压超过 5000 条。任务延迟按小时计，通知类任务已失去时效。
- 首轮 5 分钟：0-2min 确认消费者是否存活与是否卡在单任务；2-4min 扩容消费者或暂停非关键生产端；4-5min 通告值班负责人，评估丢弃过期通知。

<a id="rule-queueconsumerstalled"></a>
#### QueueConsumerStalled · P0 / critical · worker

- 表达式：`sum(rate(queue_messages_consumed_total[10m])) == 0 and sum(queue_messages_ready) > 0`
- 持续时间：`10m`
- 通知对象：平台值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：队列有积压但 10 分钟内零消费。消费者全部停滞（部署卡死、连接断开、任务死锁）。
- 首轮 5 分钟：0-2min 查消费者容器与日志尾部；2-3min 重启消费者；3-4min 确认消费速率恢复；4-5min 通告值班负责人并登记丢失窗口。

<a id="rule-aireviewbackloghigh"></a>
#### AiReviewBacklogHigh · P1 / warning · ai-review

- 表达式：`ai_review_queue_pending > 200`
- 持续时间：`10m`
- 通知对象：AI 运维值班；通道：值班群（不呼叫）
- 含义：AI 复核队列待处理超过 200 条。复核延迟上升，人工终审会被前置阻塞。
- 首轮 5 分钟：5 分钟内确认模型服务 QPS 与失败率，必要时降级到轻量模型并放慢入队。

<a id="rule-aireviewbacklogcritical"></a>
#### AiReviewBacklogCritical · P0 / critical · ai-review

- 表达式：`ai_review_queue_pending > 500`
- 持续时间：`5m`
- 通知对象：AI 运维值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：AI 复核队列待处理超过 500 条。复核通道整体拥塞，业务答复时效无法保证。
- 首轮 5 分钟：0-2min 确认模型服务是否限流或超额；2-3min 扩容复核并发或切换备用模型；3-4min 复核入队速率；4-5min 通告 ai-ops 值班与业务负责人。

<a id="rule-workerjobfailureratehigh"></a>
#### WorkerJobFailureRateHigh · P1 / warning · worker

- 表达式：`sum(rate(worker_jobs_total{result="failure"}[10m])) / clamp_min(sum(rate(worker_jobs_total[10m])), 0.000001) > 0.2`
- 持续时间：`10m`
- 通知对象：平台值班；通道：值班群（不呼叫）
- 含义：后台任务失败率超过 20%。任务重试会放大队列压力，需先止血。
- 首轮 5 分钟：5 分钟内按任务类型看失败原因 TOP，判停重试风暴。

### 3.9 账号安全（slp-security）

<a id="rule-loginfailurespike"></a>
#### LoginFailureSpike · P0 / critical · identity

- 表达式：`sum(rate(auth_login_failures_total[5m])) > 0.2 and sum(rate(auth_login_failures_total[5m])) > 3 * sum(rate(auth_login_failures_total[1h] offset 5m))`
- 持续时间：`3m`
- 通知对象：安全值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：登录失败率突增，疑似撞库。5 分钟失败速率超过 1 小时基线的 3 倍，转安全值班。
- 首轮 5 分钟：0-2min 按来源地址与账号维度聚合，确认是否集中撞库；2-3min 对高失败来源限流/封禁并开启验证码；3-4min 检查是否有成功登录穿透；4-5min 交接安全值班并留证据清单（时间、来源、账号量级）。

### 3.10 告警链路与维护窗口（slp-alerting）

<a id="rule-alertmanagernotificationfailing"></a>
#### AlertmanagerNotificationFailing · P0 / critical · alerting

- 表达式：`rate(alertmanager_notifications_failed_total[10m]) > 0`
- 持续时间：`10m`
- 通知对象：平台值班；通道：值班群 + 电话呼叫当班值班负责人
- 含义：Alertmanager 通知持续投递失败。告警已触发但送不出去，链路本身失效。
- 首轮 5 分钟：0-2min 查 Alertmanager 日志中的目标地址与状态码；2-3min 校验 webhook 凭据与网络策略；3-5min 启用备用通道（短信/人工电话）并通告值班负责人。

<a id="rule-silenceexpiringinonehour"></a>
#### SilenceExpiringInOneHour · P2 / info · alerting

- 表达式：`(maintenance_window_expires_at_seconds - time() > 0) and (maintenance_window_expires_at_seconds - time() <= 3600)`
- 持续时间：`1m`
- 通知对象：平台值班；通道：日报采集器（次日 09:00 汇总）
- 含义：维护窗口静默将在 1 小时内到期。静默到期后告警自动恢复通知，提醒值班确认变更是否完成。
- 首轮 5 分钟：30 分钟内确认变更是否完成：完成则让静默自然到期，未完成则按流程申请续期（新静默，不修改原记录）。

## 6. P0 告警首轮 5 分钟动作表

下面 16 条 P0 告警每一条都有确定的“第一个动作”。动作表的作用是让接手的人在电话响起时
不需要先读规则定义：先做第一条，再按规则页面展开。完整逐条说明见 5.x 对应小节，
同表也单独成篇放在 [`critical-first-5min.md`](critical-first-5min.md)。

| 告警 | 服务 | 第一个动作（0–2 分钟） | 关键验证 |
| --- | --- | --- | --- |
| [`ServiceProbeDown`](#rule-serviceprobedown) | member-api | 0-1min 看 up 曲线与最近一次发布/配置变更 | 1-2min 查容器状态、端口监听与依赖就绪 |
| [`MemberWebProbeDown`](#rule-memberwebprobedown) | member-web | 0-1min 确认是单节点还是全站 | 1-2min 查边缘网关与证书、DNS 解析 |
| [`AdminConsoleProbeDown`](#rule-adminconsoleprobedown) | admin-console | 0-1min 确认影响面（是否只影响内网访问） | 1-2min 查网关鉴权与后端依赖 |
| [`ApiServerErrorRateHigh`](#rule-apiservererrorratehigh) | member-api | 0-2min 按 code/路由拆分定位集中失败接口 | 2-3min 查该接口依赖（PG/Redis/AI 复核）与最近发布 |
| [`ApiLatencyP95Critical`](#rule-apilatencyp95critical) | member-api | 0-2min 确认慢接口与线程/连接池水位 | 2-3min 限流或熔断最慢接口 |
| [`ApiErrorBudgetBurn1h`](#rule-apierrorbudgetburn1h) | member-api | 0-3min 复核 1 小时错误分布与影响用户数 | 3-5min 决策是否停止发布、是否启动应急与客户告知。 |
| [`DiskUsageCritical`](#rule-diskusagecritical) | data-platform | 0-1min 停止非关键写入与备份任务 | 1-3min 清理已归档日志与可回收临时对象，或扩容挂载 |
| [`PostgresConnectionsHigh`](#rule-postgresconnectionshigh) | postgres | 0-2min 按应用与 state 汇总连接，找出空闲事务与连接池配置 | 2-3min 终止长空闲事务，收紧池上限 |
| [`PostgresReplicationLagHigh`](#rule-postgresreplicationlaghigh) | postgres | 0-2min 查主库写入压力、WAL 生成速率与网络带宽 | 2-3min 暂停大批量导入，避免延迟继续放大 |
| [`BackupJobFailed`](#rule-backupjobfailed) | backup | 0-2min 取失败任务的退出码与日志 | 2-3min 判断是空间、权限还是连接问题 |
| [`TlsCertificateExpiringCritical`](#rule-tlscertificateexpiringcritical) | gateway | 0-2min 确认自动续期失败原因（挑战失败、配额、私钥权限） | 2-3min 手工签发并装载 |
| [`QueueBacklogCritical`](#rule-queuebacklogcritical) | worker | 0-2min 确认消费者是否存活与是否卡在单任务 | 2-4min 扩容消费者或暂停非关键生产端 |
| [`QueueConsumerStalled`](#rule-queueconsumerstalled) | worker | 0-2min 查消费者容器与日志尾部 | 2-3min 重启消费者 |
| [`AiReviewBacklogCritical`](#rule-aireviewbacklogcritical) | ai-review | 0-2min 确认模型服务是否限流或超额 | 2-3min 扩容复核并发或切换备用模型 |
| [`LoginFailureSpike`](#rule-loginfailurespike) | identity | 0-2min 按来源地址与账号维度聚合，确认是否集中撞库 | 2-3min 对高失败来源限流/封禁并开启验证码 |
| [`AlertmanagerNotificationFailing`](#rule-alertmanagernotificationfailing) | alerting | 0-2min 查 Alertmanager 日志中的目标地址与状态码 | 2-3min 校验 webhook 凭据与网络策略 |

值班纪律：

1. 电话响起到群里认领 ≤ 5 分钟；认领即回一句“`<告警名>` 已接手”，避免两人同时改。
2. 15 分钟内必须给出“已定位 / 未定位”的判断；未定位按动作表继续往下走，不要静默观察。
3. 30 分钟未恢复 → 升级平台负责人；60 分钟未恢复 → 启动应急流程并准备客户告知。
4. 处置完成后在群里补一条根因与影响面（含恢复时间），当天的复盘记录进变更单。

## 7. 校验与自检

改动规则或路由后，按顺序跑三条命令，全部通过才允许提交：

```bash
# 1) 规则语法与表达式校验（容器内跑，不依赖本机装 prometheus）
docker run --rm -v "$(pwd)":/w prom/prometheus:v2.54.1 promtool check rules /w/alerts/rules.yml

# 2) 路由配置校验（先渲染 ${VAR}，再校验）
python tools/render_config.py --pair alerts/alertmanager.yml runtime/alertmanager.yml \
  --secret ALERT_WEBHOOK_TOKEN:runtime/secrets/webhook_token
docker run --rm -v "$(pwd)":/w prom/alertmanager:v0.27.0 \
  amtool check-config /w/runtime/alertmanager.yml

# 3) 结构检查：条数、必需标签、first5m、runbook 锚点是否与本章一致
python tests/check_rules.py --rules alerts/rules.yml --runbook docs/runbook/alerts.md
```

端到端演练（每季度一次，也用于验收）：`python tools/run_local_test.py --repo .` 会拉起
prometheus + alertmanager + 探活替身 + 文件系统 exporter + webhook 接收器，制造“停服务”和
“写满测试盘”两次故障，并在 `evidence/trigger-summary.log` 里给出每条告警的触发与送达秒数。

告警链路本身也受监控：`AlertmanagerNotificationFailing`（critical）在 Alertmanager 自身
通知失败率上升时触发，防止“静默失效但没人知道”。

## 8. 新增或修改一条规则的固定流程

1. 先写 `expr`，用 `promtool check rules` 与一次真实指标的查询确认表达式能返回样本；
2. 定 `for`：P0 不超过 2m（探活类 2m、错误率类 5m），P1 一般 10m–15m；
3. 四个必需标签齐全：`severity` / `service` / `team` / `runbook`；
4. 四个必需注解齐全：`summary` / `description` / `runbook_url` / `first5m`（P0 必须写具体动作）；
5. 在本章 5.x 加一条同结构小节，锚点用 `rule-<小写告警名>`，否则 `runbook_url` 会 404；
6. 若属于新服务或新级别，同步改 `alerts/alertmanager.yml` 的路由与抑制；
7. 跑第 7 节三条命令 + `python tests/check_rules.py`，再提交。

## 9. 与验收标准的对应

| 验收项 | 落点 | 自证方式 |
| --- | --- | --- |
| 规则 ≥ 20 条且语法校验无错误 | `alerts/rules.yml`（31 条）、`evidence/promtool-check.log` | `promtool check rules` 输出 `SUCCESS: 31 rules found` |
| 停服务 + 写满盘两条告警在时限内送达测试 webhook | `tools/run_local_test.py`、`evidence/webhook.log`、`evidence/trigger-summary.log` | 日志中两条告警的 `delivered_at` 落在 `for` + `group_wait` 预算内 |
| 每条 P0 有首轮 5 分钟动作 | `rules.yml` 的 `first5m` 注解、本章第 6 节、`critical-first-5min.md` | `tests/check_rules.py` 逐条校验非空且含动作动词 |
| 维护窗口静默申请与到期自动恢复 | 本章第 4 节、`alerts/maintenance.md`、`alerts/silence-schema.json` | 演练日志 `evidence/silence-autoresolve.log` 显示静默到期自动失效 |
| 地址与凭据全部来自环境变量 | `alerts/alertmanager.yml` 只用 `${...}`、`tools/render_config.py` | `grep` 全仓库无明文地址、无内联令牌；渲染缺变量直接失败 |

---

维护：平台值班负责本章内容，规则改动随变更单提交；本章最后核对时间与 `rules.yml` 的
规则条数（31 条）保持一致即视为同步。

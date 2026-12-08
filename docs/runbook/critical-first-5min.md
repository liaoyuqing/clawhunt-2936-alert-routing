# P0 告警首轮 5 分钟动作表

这份表是值班的“手边卡”：P0 电话响起时，先按本表做前 5 分钟的动作，再回
[`alerts.md`](alerts.md) 看规则定义、影响面与长期修法。表内每一行都对应
`alerts/rules.yml` 中 `severity="critical"` 规则的同名 `first5m` 注解，两者由
`tests/check_rules.py` 逐条比对，不会出现“规则改了、卡片没改”的情况。

当前覆盖 **16 条 P0 规则**。

| 告警 | 服务 | 值班角色 |
| --- | --- | --- |
| [`ServiceProbeDown`](alerts.md#rule-serviceprobedown) | member-api | 平台值班 |
| [`MemberWebProbeDown`](alerts.md#rule-memberwebprobedown) | member-web | 平台值班 |
| [`AdminConsoleProbeDown`](alerts.md#rule-adminconsoleprobedown) | admin-console | 平台值班 |
| [`ApiServerErrorRateHigh`](alerts.md#rule-apiservererrorratehigh) | member-api | 平台值班 |
| [`ApiLatencyP95Critical`](alerts.md#rule-apilatencyp95critical) | member-api | 平台值班 |
| [`ApiErrorBudgetBurn1h`](alerts.md#rule-apierrorbudgetburn1h) | member-api | 平台值班 |
| [`DiskUsageCritical`](alerts.md#rule-diskusagecritical) | data-platform | 基础设施值班 |
| [`PostgresConnectionsHigh`](alerts.md#rule-postgresconnectionshigh) | postgres | 基础设施值班 |
| [`PostgresReplicationLagHigh`](alerts.md#rule-postgresreplicationlaghigh) | postgres | 基础设施值班 |
| [`BackupJobFailed`](alerts.md#rule-backupjobfailed) | backup | 基础设施值班 |
| [`TlsCertificateExpiringCritical`](alerts.md#rule-tlscertificateexpiringcritical) | gateway | 基础设施值班 |
| [`QueueBacklogCritical`](alerts.md#rule-queuebacklogcritical) | worker | 平台值班 |
| [`QueueConsumerStalled`](alerts.md#rule-queueconsumerstalled) | worker | 平台值班 |
| [`AiReviewBacklogCritical`](alerts.md#rule-aireviewbacklogcritical) | ai-review | AI 运维值班 |
| [`LoginFailureSpike`](alerts.md#rule-loginfailurespike) | identity | 安全值班 |
| [`AlertmanagerNotificationFailing`](alerts.md#rule-alertmanagernotificationfailing) | alerting | 平台值班 |

## 通用纪律（所有 P0 适用）

1. **5 分钟内认领**：在值班群回一句“`<告警名>` 已接手”，避免两人同时动手。
2. **先止血再定位**：优先恢复用户可用路径（回滚、切流、扩容），根因留到恢复后分析。
3. **15 分钟节点**：必须给出“已定位 / 未定位”判断；未定位就按动作表继续，不要静默观察。
4. **30 / 60 分钟升级**：30 分钟未恢复升级平台负责人，60 分钟未恢复启动应急与客户告知。
5. **留证**：处置期间的关键命令与输出留在变更单；恢复后补根因、影响面、恢复时间。
6. **不要靠静默**：P0 期间禁止新建静默掩盖告警；确需静默必须走 `alerts/maintenance.md` 的审批流程。

## 逐条动作

<a id="first5-serviceprobedown"></a>
### ServiceProbeDown（member-api · 平台值班）

触发条件：`up{job="member-api"} == 0`，持续 `2m`。

- 0-1min 看 up 曲线与最近一次发布/配置变更
- 1-2min 查容器状态、端口监听与依赖就绪
- 2-3min 回滚最近发布或摘流避开故障实例
- 3-5min 通知平台值班负责人、在状态页登记，仍未恢复则升级 P0 应急。

规则全文与抑制关系：[`alerts.md#rule-serviceprobedown`](alerts.md#rule-serviceprobedown)

<a id="first5-memberwebprobedown"></a>
### MemberWebProbeDown（member-web · 平台值班）

触发条件：`up{job="member-web"} == 0`，持续 `2m`。

- 0-1min 确认是单节点还是全站
- 1-2min 查边缘网关与证书、DNS 解析
- 2-3min 切备用节点或回滚前端构建
- 3-5min 通告值班负责人与运营，评估是否启用维护页。

规则全文与抑制关系：[`alerts.md#rule-memberwebprobedown`](alerts.md#rule-memberwebprobedown)

<a id="first5-adminconsoleprobedown"></a>
### AdminConsoleProbeDown（admin-console · 平台值班）

触发条件：`up{job="admin-console"} == 0`，持续 `3m`。

- 0-1min 确认影响面（是否只影响内网访问）
- 1-2min 查网关鉴权与后端依赖
- 2-4min 恢复入口或切换备用入口
- 4-5min 通告运营负责人并给出临时替代方案。

规则全文与抑制关系：[`alerts.md#rule-adminconsoleprobedown`](alerts.md#rule-adminconsoleprobedown)

<a id="first5-apiservererrorratehigh"></a>
### ApiServerErrorRateHigh（member-api · 平台值班）

触发条件：`sum(rate(http_requests_total{job="member-api",code=~"5.."}[5m])) / clamp_min(sum(rate(http_requests_total{job="member-api"}[5m])), 0.000001) > 0.05`，持续 `5m`。

- 0-2min 按 code/路由拆分定位集中失败接口
- 2-3min 查该接口依赖（PG/Redis/AI 复核）与最近发布
- 3-4min 降级或回滚
- 4-5min 通告值班负责人，记录受影响接口清单。

规则全文与抑制关系：[`alerts.md#rule-apiservererrorratehigh`](alerts.md#rule-apiservererrorratehigh)

<a id="first5-apilatencyp95critical"></a>
### ApiLatencyP95Critical（member-api · 平台值班）

触发条件：`histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{job="member-api"}[5m]))) > 3`，持续 `5m`。

- 0-2min 确认慢接口与线程/连接池水位
- 2-3min 限流或熔断最慢接口
- 3-4min 查数据库慢查询与锁等待
- 4-5min 通告值班负责人并预告可能的 5xx 放大。

规则全文与抑制关系：[`alerts.md#rule-apilatencyp95critical`](alerts.md#rule-apilatencyp95critical)

<a id="first5-apierrorbudgetburn1h"></a>
### ApiErrorBudgetBurn1h（member-api · 平台值班）

触发条件：`sum(rate(http_requests_total{job="member-api",code=~"5.."}[1h])) / clamp_min(sum(rate(http_requests_total{job="member-api"}[1h])), 0.000001) > 0.1`，持续 `10m`。

- 0-3min 复核 1 小时错误分布与影响用户数
- 3-5min 决策是否停止发布、是否启动应急与客户告知。

规则全文与抑制关系：[`alerts.md#rule-apierrorbudgetburn1h`](alerts.md#rule-apierrorbudgetburn1h)

<a id="first5-diskusagecritical"></a>
### DiskUsageCritical（data-platform · 基础设施值班）

触发条件：`(1 - (node_filesystem_avail_bytes{mountpoint="/data"} / node_filesystem_size_bytes{mountpoint="/data"})) * 100 > 95`，持续 `2m`。

- 0-1min 停止非关键写入与备份任务
- 1-3min 清理已归档日志与可回收临时对象，或扩容挂载
- 3-4min 复核 PG 写入与 WAL 落盘
- 4-5min 通告值班负责人并记录清理清单。

规则全文与抑制关系：[`alerts.md#rule-diskusagecritical`](alerts.md#rule-diskusagecritical)

<a id="first5-postgresconnectionshigh"></a>
### PostgresConnectionsHigh（postgres · 基础设施值班）

触发条件：`sum by (instance) (pg_stat_activity_count) / on (instance) group_left max by (instance) (pg_settings_max_connections) > 0.8`，持续 `5m`。

- 0-2min 按应用与 state 汇总连接，找出空闲事务与连接池配置
- 2-3min 终止长空闲事务，收紧池上限
- 3-4min 复核剩余连接
- 4-5min 通告值班负责人并预约参数调整窗口。

规则全文与抑制关系：[`alerts.md#rule-postgresconnectionshigh`](alerts.md#rule-postgresconnectionshigh)

<a id="first5-postgresreplicationlaghigh"></a>
### PostgresReplicationLagHigh（postgres · 基础设施值班）

触发条件：`pg_replication_lag > 60`，持续 `2m`。

- 0-2min 查主库写入压力、WAL 生成速率与网络带宽
- 2-3min 暂停大批量导入，避免延迟继续放大
- 3-4min 复核延迟趋势
- 4-5min 通告值班负责人，切换预案就绪前禁止提升从库。

规则全文与抑制关系：[`alerts.md#rule-postgresreplicationlaghigh`](alerts.md#rule-postgresreplicationlaghigh)

<a id="first5-backupjobfailed"></a>
### BackupJobFailed（backup · 基础设施值班）

触发条件：`increase(backup_job_runs_total{result="failure"}[6h]) > 0`，持续 `1m`。

- 0-2min 取失败任务的退出码与日志
- 2-3min 判断是空间、权限还是连接问题
- 3-4min 修复后手工重跑一次并确认产物
- 4-5min 通告值班负责人与数据责任人，登记未备份窗口。

规则全文与抑制关系：[`alerts.md#rule-backupjobfailed`](alerts.md#rule-backupjobfailed)

<a id="first5-tlscertificateexpiringcritical"></a>
### TlsCertificateExpiringCritical（gateway · 基础设施值班）

触发条件：`(tls_certificate_expiry_timestamp_seconds - time()) / 86400 < 3`，持续 `30m`。

- 0-2min 确认自动续期失败原因（挑战失败、配额、私钥权限）
- 2-3min 手工签发并装载
- 3-4min 复核握手与证书链
- 4-5min 通告值班负责人与安全责任人。

规则全文与抑制关系：[`alerts.md#rule-tlscertificateexpiringcritical`](alerts.md#rule-tlscertificateexpiringcritical)

<a id="first5-queuebacklogcritical"></a>
### QueueBacklogCritical（worker · 平台值班）

触发条件：`sum(queue_messages_ready{queue=~"mail|notify|sync|export"}) > 5000`，持续 `5m`。

- 0-2min 确认消费者是否存活与是否卡在单任务
- 2-4min 扩容消费者或暂停非关键生产端
- 4-5min 通告值班负责人，评估丢弃过期通知。

规则全文与抑制关系：[`alerts.md#rule-queuebacklogcritical`](alerts.md#rule-queuebacklogcritical)

<a id="first5-queueconsumerstalled"></a>
### QueueConsumerStalled（worker · 平台值班）

触发条件：`sum(rate(queue_messages_consumed_total[10m])) == 0 and sum(queue_messages_ready) > 0`，持续 `10m`。

- 0-2min 查消费者容器与日志尾部
- 2-3min 重启消费者
- 3-4min 确认消费速率恢复
- 4-5min 通告值班负责人并登记丢失窗口。

规则全文与抑制关系：[`alerts.md#rule-queueconsumerstalled`](alerts.md#rule-queueconsumerstalled)

<a id="first5-aireviewbacklogcritical"></a>
### AiReviewBacklogCritical（ai-review · AI 运维值班）

触发条件：`ai_review_queue_pending > 500`，持续 `5m`。

- 0-2min 确认模型服务是否限流或超额
- 2-3min 扩容复核并发或切换备用模型
- 3-4min 复核入队速率
- 4-5min 通告 ai-ops 值班与业务负责人。

规则全文与抑制关系：[`alerts.md#rule-aireviewbacklogcritical`](alerts.md#rule-aireviewbacklogcritical)

<a id="first5-loginfailurespike"></a>
### LoginFailureSpike（identity · 安全值班）

触发条件：`sum(rate(auth_login_failures_total[5m])) > 0.2 and sum(rate(auth_login_failures_total[5m])) > 3 * sum(rate(auth_login_failures_total[1h] offset 5m))`，持续 `3m`。

- 0-2min 按来源地址与账号维度聚合，确认是否集中撞库
- 2-3min 对高失败来源限流/封禁并开启验证码
- 3-4min 检查是否有成功登录穿透
- 4-5min 交接安全值班并留证据清单（时间、来源、账号量级）。

规则全文与抑制关系：[`alerts.md#rule-loginfailurespike`](alerts.md#rule-loginfailurespike)

<a id="first5-alertmanagernotificationfailing"></a>
### AlertmanagerNotificationFailing（alerting · 平台值班）

触发条件：`rate(alertmanager_notifications_failed_total[10m]) > 0`，持续 `10m`。

- 0-2min 查 Alertmanager 日志中的目标地址与状态码
- 2-3min 校验 webhook 凭据与网络策略
- 3-5min 启用备用通道（短信/人工电话）并通告值班负责人。

规则全文与抑制关系：[`alerts.md#rule-alertmanagernotificationfailing`](alerts.md#rule-alertmanagernotificationfailing)

---

维护：新增 P0 规则时必须同时补 `first5m` 注解与本表条目，条数由 `tests/check_rules.py` 校验
（当前 16 条）。

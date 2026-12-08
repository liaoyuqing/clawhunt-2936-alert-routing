# 维护窗口静默：申请、审批与到期自动恢复

本文规定“计划内维护期间如何让值班不被预期告警打扰”，以及“窗口结束后告警如何自动恢复”。
配套文件：

| 文件 | 作用 |
| --- | --- |
| `alerts/silence-schema.json` | 静默申请单的 JSON Schema（字段、枚举、时长上限） |
| `examples/maintenance-silence.json` | 一份填好的申请单样例（证书轮换窗口） |
| `tools/silence_check.py` | 申请单校验器：`python tools/silence_check.py <申请.json>` |
| `tools/silence_watch.py` | 把 `[mw]` 静默的最早到期时间导出为指标，供到期提醒规则使用 |
| `alerts/rules.yml` | `SilenceExpiringInOneHour`：到期前 1 小时提醒 |

## 1. 基本原则

1. **静默只用于计划内的已知影响**。故障处置期间不得新建静默掩盖告警；P0 处置中确需静默，
   必须由平台负责人当场批准并在变更单留痕。
2. **静默必须有终点**。Alertmanager 的静默以 `endsAt` 为硬边界，到期即失效，不存在“永久静默”。
   管理上同样禁止用“反复新建”把告警长期压住。
3. **静默的范围要最小**。优先用 `alertname` + `service` 精确匹配；禁止只用 `severity="critical"`
   这类宽匹配把整级告警全部静默。
4. **静默不等于免责**。窗口前后各 30 分钟不安排静默（除非窗口本身就在低峰期且已双签）。

## 2. 角色与审批矩阵

| 角色 | 谁担任 | 职责 |
| --- | --- | --- |
| 申请人（owner） | 本次变更的执行人 | 填写申请单、提交静默、窗口内盯盘、到期确认 |
| 一级审批（approver） | 当周值班负责人 | 单条 ≤ 4 小时、且不涉及 P0 规则的静默 |
| 二级审批（approver） | 平台负责人 + 安全负责人（双签） | > 4 小时，或静默范围覆盖任何 `severity="critical"` 规则，或涉及安全类告警 |
| 执行人 | 申请人本人 | 用 `amtool` / Alertmanager v2 API 提交，不留他人代提交 |

审批必须在变更单里留痕（审批人、时间、意见），口头批准无效。审批不通过的申请单不得提交静默。

## 3. 申请单字段

字段定义以 `alerts/silence-schema.json` 为准，摘要如下：

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `change_id` | string | `^CHG-[0-9]{4}-[0-9]{4}$` | 变更单号，必须先在变更系统立项 |
| `title` | string | 4–80 字 | 一句话说明窗口做什么 |
| `owner` | object | `name` + `role` | 申请人与角色 |
| `approvers` | array | ≥1 项，每项 `name`/`role`/`approved_at` | 审批留痕；覆盖 critical 时需 ≥2 项 |
| `environment` | enum | `prod` / `staging` | 生产窗口才需要本流程 |
| `matchers` | array | ≥1 项，每项 `name`/`value`/`isRegex` | 至少包含 `alertname` 或 `service` |
| `starts_at` / `ends_at` | string | RFC3339，`ends_at > starts_at` | 静默生效与失效时刻 |
| `duration_minutes` | integer | 5–240；>240 需双签且 ≤1440 | 窗口时长 |
| `comment` | string | 以 `[mw] ` 开头并含 `change_id` | Alertmanager 静默注释，`[mw]` 前缀是统计口径 |
| `severity_scope` | enum | `critical` / `warning` / `info` | 覆盖的最高级别，决定审批级别 |
| `silence_id` | string | 提交后回填 | Alertmanager 返回的静默 ID，用于审计与到期跟踪 |

样例（`examples/maintenance-silence.json`）：

```json
{
  "change_id": "CHG-2026-1208",
  "title": "会员端证书轮换：替换 443 证书并重启网关",
  "owner": { "name": "值班-林航", "role": "平台值班" },
  "approvers": [
    { "name": "值班负责人-周楷", "role": "值班负责人", "approved_at": "2026-12-08T12:10:00+08:00" }
  ],
  "environment": "prod",
  "matchers": [
    { "name": "alertname", "value": "TlsCertificateExpiring", "isRegex": false },
    { "name": "service", "value": "member-api", "isRegex": false }
  ],
  "starts_at": "2026-12-08T20:30:00+08:00",
  "ends_at": "2026-12-08T21:30:00+08:00",
  "duration_minutes": 60,
  "comment": "[mw] CHG-2026-1208 证书轮换窗口，预期探活抖动",
  "severity_scope": "warning",
  "silence_id": ""
}
```

校验：

```bash
python tools/silence_check.py examples/maintenance-silence.json
# 输出 OK 且退出码 0 才允许提交
```

## 4. 提交与生效

审批通过后由申请人在备份好原配置的前提下提交（`AM_URL` 等地址来自环境变量，不写进仓库）：

```bash
# 用 amtool 提交（推荐，字段名与申请单一一对应）
amtool --alertmanager.url="$ALERTMANAGER_API_URL" silence add \
  alertname="TlsCertificateExpiring" service="member-api" \
  --start="2026-12-08T20:30:00+08:00" --end="2026-12-08T21:30:00+08:00" \
  --author="值班-林航" --comment="[mw] CHG-2026-1208 证书轮换窗口，预期探活抖动"

# 或走 v2 API，把 silence-schema 里的字段直接映射为 matchers/startsAt/endsAt
curl -sS -X POST "$ALTERMANAGER_API_URL/api/v2/silences" \
  -H "Content-Type: application/json" --data @silence-payload.json
```

生效判定：`GET /api/v2/silences` 里出现该 ID 且 `status.state = "active"`，同时把 `silence_id`
回填到申请单。`startsAt` 不得早于审批时间 5 分钟——提前生效等于绕过审批。

## 5. 到期自动恢复规则

1. **失效是自动的**：Alertmanager 对每条静默按 `endsAt` 判定，到期后该静默立即不再参与抑制与
   通知过滤，不需要任何人“关闭静默”，也不需要重启进程。
2. **恢复后重新计时**：静默失效后，规则按自己的 `for` 重新累计。例如 `DiskUsageCritical`（`for: 2m`）
   在窗口结束的那一刻仍在阈值之上，则窗口结束后约 2 分钟重新进入 firing，再过 `group_wait`（5 分钟）
   合并成一条通知进值班群。
3. **不留尾巴**：窗口结束 10 分钟内值班要确认“恢复的告警是否是预期内的余波”。若告警在窗口后
   持续存在，按正常故障处理，不得再次静默。
4. **延长只能新建**：窗口内发现做不完，必须走同一流程申请**新**静默（新 `change_id` 或变更单续期记录），
   原静默保持原 `endsAt` 不动。这样审计能看到“真实窗口 = 两条静默的并集”，而不是一条被偷偷改长的记录。
5. **禁止项**：不得提交 `endsAt` 为空或远超窗口的静默；不得用 `service=~".*"` 这类全局匹配；
   不得由非申请人代提交；不得删除他人静默来“解除”告警。

## 6. 到期前 1 小时提醒

`tools/silence_watch.py` 每 10 秒轮询 `GET /api/v2/silences`，只挑出 `status.state = "active"` 且
`comment` 以 `[mw]` 开头的静默，把最早的那个到期时间导出为指标：

```text
# TYPE maintenance_window_expires_at_seconds gauge
maintenance_window_expires_at_seconds{window="CHG-2026-1208",owner="值班-林航"} 1796746200
```

`alerts/rules.yml` 中的 `SilenceExpiringInOneHour`（P2 / info，`for: 1m`）在剩余时间进入 1 小时窗口时触发：

```yaml
- alert: SilenceExpiringInOneHour
  expr: (maintenance_window_expires_at_seconds - time() > 0)
    and (maintenance_window_expires_at_seconds - time() <= 3600)
  for: 1m
```

提醒的处置动作（1 小时内完成）：

| 情况 | 动作 |
| --- | --- |
| 变更已完成、告警不会回来 | 什么都不做，让静默自然到期；到期后在变更单写“已自然结束” |
| 变更还要继续 | 重新走审批，申请新静默（新单号），旧静默保持原样 |
| 变更失败需要回滚 | 立即删除本窗口静默（申请人本人操作），让告警真实上报，再按故障流程处置 |
| 提醒发了但没人认领 | 到期后告警会真实进入值班群，按对应 P0/P1 动作表处理 |

## 7. 时间线示例

```text
20:00  申请人在变更单发起 CHG-2026-1208，填申请单，severity_scope=warning，60 分钟
20:10  值班负责人审批通过（≤4h，单签）
20:25  申请人 amtool silence add，startsAt=20:30 endsAt=21:30，回填 silence_id
20:30  静默生效：命中 member-api 的 TlsCertificateExpiring，值班群不再收到该条
21:30  到期自动失效（无需人工）；证书已换好，指标回落，无告警复现
21:40  值班确认无余波，变更单关闭
```

若窗口 60 分钟不够，21:00 前后会先收到 `SilenceExpiringInOneHour`，此时按第 6 节重新申请。

## 8. 审计与演练

- 每月导出一次 `[mw]` 静默清单（`GET /api/v2/silences?filter=comment=~".*\[mw\].*"`）与变更单对账：
  有静默无变更单、或超出审批时长的，记一次违规。
- 每季度做一次“短静默到期自动失效”演练：提交一条 20 秒静默，观察它从 active 变为 expired，
  并把抓到的 API 前后响应写进 `evidence/silence-autoresolve.log`（本地验收脚本会自动生成这份证据）。
- 到期提醒指标缺失（`maintenance_window_expires_at_seconds` 没有样本）本身也是问题：
  说明采集器挂了，按 `AlertmanagerNotificationFailing` 同级处理。

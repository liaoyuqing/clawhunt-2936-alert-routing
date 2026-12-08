#!/usr/bin/env python3
"""验收探针：在测试栈内部（同一容器网络）完成全部观察与判定，结果落 evidence/。

为什么放在容器里：验收栈的所有地址都是容器网络内的服务名，宿主机不需要也
不应该直接连这些服务；探针作为栈内成员观察，与生产「同网段观测」一致。

职责：
1. 等 Prometheus / Alertmanager 就绪，导出抓取目标状态（targets.json）；
2. 按维护窗口规范创建一条演示静默（只有 [mw] 前缀的静默才被运维视图统计）；
3. 创建一条 20 秒到期的静默，观察它到期后自动失效（AC4 的自动恢复证据）；
4. 轮询 Prometheus 告警状态，记录 pending -> firing 的每一次跃迁；
5. 读 evidence/actions.log（由 run_local_test.py 写入的「停机 / 写满磁盘」时刻）、
   读 evidence/webhook.log（接收器落盘记录），按时限判定两条告警是否触发并送达；
6. 写 evidence/trigger-summary.log 与 evidence/verification.json。

用法（容器内）：
  python /tools/stack_probe.py --prom http://prometheus:9090 \
      --am http://alertmanager:9093 --evidence /evidence --timeout 900
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

TARGET_ALERTS = ("ServiceProbeDown", "DiskUsageCritical")
# 设定时间：规则 for 时长 + 抓取/求值抖动容差
RULE_FOR_SECONDS = 120        # 两条规则的 for: 2m
GROUP_WAIT_SECONDS = 300      # critical 路由 group_wait: 5m
ACTION_TO_ACTIVE_BUDGET = 60  # 动作 → 表达式为真（抓取 5s + 评估 5s + 采样抖动）
FOR_SLACK = 30                # activeAt → 状态变 firing，相对 for 的允许抖动
DELIVERY_SLACK = 45           # 变 firing → webhook 收到，相对 group_wait 的允许抖动


def iso(ts=None):
    ts = time.time() if ts is None else ts
    return datetime.fromtimestamp(ts, timezone.utc).astimezone().isoformat(timespec="seconds")


def rfc3339(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def http_json(url, method="GET", payload=None, timeout=15):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw) if raw.strip() else {}


class Log:
    def __init__(self, path):
        self.path = path
        self.fh = open(path, "a", encoding="utf-8")

    def line(self, text):
        stamp = iso()
        self.fh.write("%s %s\n" % (stamp, text))
        self.fh.flush()
        os.fsync(self.fh.fileno())
        sys.stdout.write("%s %s\n" % (stamp, text))
        sys.stdout.flush()


def wait_ready(log, url, name, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                if resp.status == 200:
                    log.line("ready %s %s" % (name, url))
                    return True
        except Exception:
            pass
        time.sleep(2)
    log.line("NOT READY %s %s" % (name, url))
    return False


def read_jsonl(path):
    if not os.path.exists(path):
        return []
    out = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def read_actions(path):
    acts = {}
    if not os.path.exists(path):
        return acts
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            acts[rec.get("action")] = rec
    return acts


def create_silence(am, matcher_value, comment, creator, minutes, log):
    now = time.time()
    body = {
        "matchers": [{
            "name": "alertname", "value": matcher_value, "isRegex": False, "isEqual": True
        }],
        "startsAt": rfc3339(now - 5),
        "endsAt": rfc3339(now + minutes * 60),
        "createdBy": creator,
        "comment": comment,
    }
    resp = http_json(am.rstrip("/") + "/api/v2/silences", method="POST", payload=body)
    sid = resp.get("silenceID", "")
    log.line("silence created id=%s matcher=alertname=%s ends_in=%ds comment=%s" % (
        sid, matcher_value, int(minutes * 60), comment))
    return sid


def silence_state(am, sid):
    data = http_json(am.rstrip("/") + "/api/v2/silences")
    for item in data:
        if item.get("id") == sid:
            return (item.get("status") or {}).get("state"), item
    return "absent", None


def main():
    ap = argparse.ArgumentParser(description="in-stack acceptance probe")
    ap.add_argument("--prom", default="http://prometheus:9090")
    ap.add_argument("--am", default="http://alertmanager:9093")
    ap.add_argument("--evidence", default="/evidence")
    ap.add_argument("--timeout", type=int, default=900)
    args = ap.parse_args()

    os.makedirs(args.evidence, exist_ok=True)
    probe_log = Log(os.path.join(args.evidence, "probe.log"))
    state_log = Log(os.path.join(args.evidence, "alert-state.log"))
    silence_log = Log(os.path.join(args.evidence, "silence-autoresolve.log"))
    actions_path = os.path.join(args.evidence, "actions.log")
    webhook_path = os.path.join(args.evidence, "webhook.log")

    probe_log.line("probe start prom=%s am=%s" % (args.prom, args.am))
    if not wait_ready(probe_log, args.prom + "/-/ready", "prometheus", 180):
        probe_log.line("ABORT prometheus not ready")
        return 1
    if not wait_ready(probe_log, args.am + "/-/ready", "alertmanager", 180):
        probe_log.line("ABORT alertmanager not ready")
        return 1

    # 抓取目标状态：容器刚起来时首次抓取还没完成，最多等 120 秒直到四个 job 都 up
    want = ("member-api", "node", "silence-watch", "alertmanager")
    deadline = time.time() + 120
    targets, up_jobs = {}, []
    while time.time() < deadline:
        targets = http_json(args.prom + "/api/v1/targets?state=active")
        up_jobs = [t.get("labels", {}).get("job")
                   for t in targets.get("data", {}).get("activeTargets", [])
                   if t.get("health") == "up"]
        if all(j in up_jobs for j in want):
            break
        time.sleep(5)
    with open(os.path.join(args.evidence, "targets.json"), "w", encoding="utf-8") as fh:
        json.dump(targets, fh, ensure_ascii=False, indent=1)
    for t in targets.get("data", {}).get("activeTargets", []):
        probe_log.line("target job=%s health=%s lastError=%s scrapeUrl=%s" % (
            t.get("labels", {}).get("job"), t.get("health"), t.get("lastError", ""),
            t.get("scrapeUrl")))
    missing = [j for j in want if j not in up_jobs]
    if missing:
        probe_log.line("ABORT targets down: %s" % ",".join(missing))
        return 1
    probe_log.line("targets all up: %s" % ",".join(sorted(set(up_jobs))))

    # AC4：演示维护窗口静默（只有 [mw] 前缀会被运维视图统计）
    window_id = create_silence(
        args.am, "MaintenanceWindowProbe",
        "[mw] CHG-2026-1208 演练：证书轮换维护窗口", "oncall-platform", 45, probe_log)

    # AC4：到期自动恢复（20 秒窗口，到期即失效）
    short_id = create_silence(
        args.am, "SilenceExpiryProbe",
        "[mw] CHG-2026-1208 演练：20 秒到期静默", "oncall-platform", 20.0 / 60.0, probe_log)
    deadline = time.time() + 120
    final_state = "pending"
    while time.time() < deadline:
        state, item = silence_state(args.am, short_id)
        final_state = state
        if state in ("expired", "absent"):
            ends = (item or {}).get("endsAt", "")
            silence_log.line("silence %s state=%s endsAt=%s -> 到期后不再生效，无需人工关闭" % (
                short_id, state, ends))
            break
        time.sleep(3)
    if final_state not in ("expired", "absent"):
        silence_log.line("silence %s 未在 120 秒内到期，state=%s" % (short_id, final_state))

    probe_log.line("PROBE_READY awaiting actions (stop-service / disk-full)")
    probe_log.fh.flush()

    # 观察阶段
    seen_states = set()
    active_epochs = {}
    firing_epochs = {}
    deliveries = []
    started = time.time()
    deadline = started + args.timeout
    while time.time() < deadline:
        actions = read_actions(actions_path)
        try:
            alerts = http_json(args.prom + "/api/v1/alerts").get("data", {}).get("alerts", [])
        except Exception as exc:
            probe_log.line("prom alerts error: %s" % exc)
            alerts = []
        for a in alerts:
            name = (a.get("labels") or {}).get("alertname")
            state = a.get("state")
            active_at = a.get("activeAt")
            try:
                active_epoch = datetime.strptime(str(active_at)[:19], "%Y-%m-%dT%H:%M:%S").replace(
                    tzinfo=timezone.utc).timestamp()
            except (TypeError, ValueError):
                active_epoch = 0.0
            if name in TARGET_ALERTS and active_epoch and name not in active_epochs:
                active_epochs[name] = active_epoch
            if name in TARGET_ALERTS and state == "firing" and name not in firing_epochs:
                # 记录「首次看到 firing」的采样时刻（开销 ≤ 轮询间隔），用于算 for 与 group_wait 两段
                firing_epochs[name] = time.time()
            key = (name, state)
            if key in seen_states:
                continue
            seen_states.add(key)
            state_log.line("alert=%s state=%s activeAt=%s observed_at=%s value=%s" % (
                name, state, active_at, iso(), a.get("value")))

        records = read_jsonl(webhook_path)
        for rec in records:
            sig = (rec.get("received_at"), rec.get("path"))
            if sig in [(d.get("received_at"), d.get("path")) for d in deliveries]:
                continue
            deliveries.append(rec)

        got = set()
        for rec in deliveries:
            for a in rec.get("alerts") or []:
                if a.get("alertname") in TARGET_ALERTS and a.get("status") == "firing":
                    got.add(a["alertname"])
        if set(TARGET_ALERTS).issubset(got):
            probe_log.line("both target alerts delivered, stopping observation")
            break
        time.sleep(5)

    # 判定与汇总
    actions = read_actions(actions_path)
    by_alert = {}
    for rec in deliveries:
        for a in rec.get("alerts") or []:
            name = a.get("alertname")
            if name in TARGET_ALERTS and a.get("status") == "firing":
                by_alert.setdefault(name, []).append(rec)

    def epoch_of(value):
        try:
            return datetime.fromisoformat(value).timestamp()
        except (TypeError, ValueError):
            return 0

    # 三段计时：动作→表达式为真(activeAt) / activeAt→firing(规则 for) / firing→送达(group_wait)
    action_for = {"ServiceProbeDown": "stop-service", "DiskUsageCritical": "disk-full"}
    summary = []
    verdicts = {}
    for name in TARGET_ALERTS:
        act = actions.get(action_for[name]) or {}
        act_ts = act.get("at")
        active_ts = active_epochs.get(name, 0.0)
        fire_ts = firing_epochs.get(name, 0.0)
        recs = by_alert.get(name, [])
        delivery = recs[0] if recs else None
        del_ts = epoch_of(delivery.get("received_at")) if delivery else 0.0
        to_active = round(active_ts - act_ts, 1) if (act_ts and active_ts) else None
        to_firing = round(fire_ts - active_ts, 1) if (active_ts and fire_ts) else None
        to_deliver = round(del_ts - fire_ts, 1) if (fire_ts and del_ts) else None
        total = round(del_ts - act_ts, 1) if (act_ts and del_ts) else None
        ok_active = to_active is not None and to_active <= ACTION_TO_ACTIVE_BUDGET
        ok_for = (to_firing is not None and
                  RULE_FOR_SECONDS - 15 <= to_firing <= RULE_FOR_SECONDS + FOR_SLACK)
        ok_deliver = to_deliver is not None and to_deliver <= GROUP_WAIT_SECONDS + DELIVERY_SLACK
        verdicts[name] = bool(ok_active and ok_for and ok_deliver)
        summary.append({
            "alert": name,
            "action": action_for[name],
            "action_at": iso(act_ts) if act_ts else None,
            "expression_true_at": iso(active_ts) if active_ts else None,
            "firing_observed_at": iso(fire_ts) if fire_ts else None,
            "delivered_at": delivery.get("received_at") if delivery else None,
            "receiver": delivery.get("receiver") if delivery else None,
            "seconds_action_to_expression_true": to_active,
            "seconds_expression_true_to_firing": to_firing,
            "seconds_firing_to_delivery": to_deliver,
            "seconds_action_to_delivery": total,
            "rule_for_seconds": RULE_FOR_SECONDS,
            "group_wait_seconds": GROUP_WAIT_SECONDS,
            "budget_action_to_expression_true": ACTION_TO_ACTIVE_BUDGET,
            "budget_expression_true_to_firing": [RULE_FOR_SECONDS - 15, RULE_FOR_SECONDS + FOR_SLACK],
            "budget_firing_to_delivery": GROUP_WAIT_SECONDS + DELIVERY_SLACK,
            "verdict": "PASS" if (ok_active and ok_for and ok_deliver) else "FAIL",
        })

    voice = [r for r in deliveries if r.get("path") == "/voice"]
    digest = [r for r in deliveries if r.get("path") == "/digest"]
    group = [r for r in deliveries if r.get("path") == "/webhook"]

    lines = []
    lines.append("# 本地触发验收汇总（由 stack_probe.py 在测试栈内生成）")
    lines.append("# 观测开始 %s，观测结束 %s，动作来源 evidence/actions.log，投递来源 evidence/webhook.log" % (
        iso(started), iso()))
    for item in summary:
        lines.append("")
        lines.append("AC2 %s severity=critical 规则 for=2m 聚合 group_wait=5m" % item["alert"])
        lines.append("  action=%s at=%s" % (item["action"], item["action_at"]))
        lines.append("  expression_true=%s（动作到表达式为真 %s s，预算 ≤ %s s）" % (
            item["expression_true_at"], item["seconds_action_to_expression_true"],
            item["budget_action_to_expression_true"]))
        lines.append("  firing=%s（表达式为真到 firing %s s，预算 %s..%s s，规则 for=120 s）" % (
            item["firing_observed_at"], item["seconds_expression_true_to_firing"],
            item["budget_expression_true_to_firing"][0], item["budget_expression_true_to_firing"][1]))
        lines.append("  delivered=%s receiver=%s（firing 到送达 %s s，预算 ≤ %s s，路由 group_wait=300 s）" % (
            item["delivered_at"], item["receiver"], item["seconds_firing_to_delivery"],
            item["budget_firing_to_delivery"]))
        lines.append("  total=%s s  verdict=%s" % (item["seconds_action_to_delivery"], item["verdict"]))
    lines.append("")
    lines.append("投递通道统计：值班群 webhook %d 次，电话呼叫网关 %d 次，日报采集器 %d 次，安全值班 %d 次" % (
        len(group), len(voice), len(digest),
        len([r for r in deliveries if r.get("path") == "/security"])))
    passed = all(verdicts.values()) and bool(voice) and bool(group)
    lines.append("结论：%s" % (
        "两条告警均在设定时间内触发并经值班群送达测试 webhook，critical 同时产生电话呼叫请求"
        if passed else "未满足：见上方 verdict 与通道统计"))
    with open(os.path.join(args.evidence, "trigger-summary.log"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    with open(os.path.join(args.evidence, "verification.json"), "w", encoding="utf-8") as fh:
        json.dump({
            "generated_at": iso(),
            "results": summary,
            "channels": {"duty_group": len(group), "voice": len(voice),
                         "digest": len(digest),
                         "security": len([r for r in deliveries if r.get("path") == "/security"])},
            "passed": passed,
        }, fh, ensure_ascii=False, indent=1)

    # 收尾：删除演示静默，避免残留状态干扰复核
    try:
        http_json(args.am.rstrip("/") + "/api/v2/silence/" + window_id, method="DELETE")
        probe_log.line("demo silence %s deleted" % window_id)
    except Exception as exc:
        probe_log.line("demo silence delete failed: %s" % exc)

    probe_log.line("PROBE_DONE passed=%s" % passed)
    print("\n".join(lines))
    return 0 if passed else 3


if __name__ == "__main__":
    raise SystemExit(main())

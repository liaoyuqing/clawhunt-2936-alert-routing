#!/usr/bin/env python3
"""结构自检：规则条数、必需标签/注解、关键阈值、runbook 锚点、路由配置合规。

不依赖第三方库（纯标准库行解析），因此可以直接在 CI 的裸 python 上跑：

  python tests/check_rules.py --rules alerts/rules.yml \
      --runbook docs/runbook/alerts.md --alertmanager alerts/alertmanager.yml

退出码：0 全部通过；1 有失败项（逐条打印）。
"""
import argparse
import os
import re
import sys

SEVERITIES = ("critical", "warning", "info")
LABELS = ("severity", "service", "team", "runbook")
ANNOTATIONS = ("summary", "description", "runbook_url", "first5m")
DOLLAR_BRACE = "$" + "{"

# 需求点名的必备告警 -> 该规则必须满足的表达式/持续时间片段
REQUIRED = {
    "探活失败 2 分钟 critical": ("ServiceProbeDown", ["up{", "== 0"], "2m", "critical"),
    "5xx 占比 >5% 持续 5 分钟 critical": ("ApiServerErrorRateHigh", ["code=~\"5..\"", "> 0.05"], "5m", "critical"),
    "P95 > 1.5s 持续 10 分钟 warning": ("ApiLatencyP95High", ["> 1.5"], "10m", "warning"),
    "数据盘 > 85% warning": ("DiskUsageWarning", ["> 85"], None, "warning"),
    "数据盘 > 95% critical": ("DiskUsageCritical", ["> 95"], None, "critical"),
    "PostgreSQL 连接数 > 80%": ("PostgresConnectionsHigh", ["> 0.8", "max_connections"], None, None),
    "复制延迟 > 60s": ("PostgresReplicationLagHigh", ["> 60"], None, None),
    "备份失败 critical": ("BackupJobFailed", ["backup"], None, "critical"),
    "证书 14 天到期 warning": ("TlsCertificateExpiring", ["/ 86400 < 14"], None, "warning"),
    "队列积压 > 1000 持续 10 分钟": ("QueueBacklogHigh", ["> 1000"], "10m", None),
    "AI 复核积压 > 200": ("AiReviewBacklogHigh", ["> 200"], None, None),
    "登录失败率突增转安全值班": ("LoginFailureSpike", ["team: security"], None, "critical"),
}


def unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
        if value[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner
    return value


def parse_rules(path):
    """按固定缩进解析本仓库的规则文件，返回 rule 列表。"""
    rules, group, cur, section = [], None, None, None
    for raw in open(path, encoding="utf-8"):
        line = raw.rstrip("\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"^  - name: (\S+)$", line)
        if m:
            group = m.group(1)
            continue
        m = re.match(r"^      - alert: (\S+)$", line)
        if m:
            cur = {"group": group, "alert": m.group(1), "labels": {}, "annotations": {}}
            section = None
            rules.append(cur)
            continue
        if cur is None:
            continue
        m = re.match(r"^        (expr|for): (.*)$", line)
        if m:
            cur[m.group(1)] = unquote(m.group(2))
            section = None
            continue
        m = re.match(r"^        (labels|annotations):$", line)
        if m:
            section = m.group(1)
            continue
        m = re.match(r"^          ([A-Za-z_][A-Za-z0-9_]*): (.*)$", line)
        if m and section:
            cur[section][m.group(1)] = unquote(m.group(2))
    return rules


def check(args):
    problems, notes = [], []
    rules = parse_rules(args.rules)
    notes.append("规则条数: %d" % len(rules))
    if len(rules) < 20:
        problems.append("规则条数 %d 少于要求的 20 条" % len(rules))

    names = [r["alert"] for r in rules]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        problems.append("告警名重复: %s" % ", ".join(dupes))

    by_name = {r["alert"]: r for r in rules}
    runbook_text = ""
    if args.runbook and os.path.exists(args.runbook):
        runbook_text = open(args.runbook, encoding="utf-8").read()

    for r in rules:
        name = r["alert"]
        for key in ("expr", "for"):
            if not r.get(key):
                problems.append("%s 缺少 %s" % (name, key))
        for key in LABELS:
            if not r["labels"].get(key):
                problems.append("%s 缺少 labels.%s" % (name, key))
        for key in ANNOTATIONS:
            if not r["annotations"].get(key):
                problems.append("%s 缺少 annotations.%s" % (name, key))
        sev = r["labels"].get("severity")
        if sev and sev not in SEVERITIES:
            problems.append("%s 的 severity=%s 不在 %s 内" % (name, sev, "/".join(SEVERITIES)))
        if r["labels"].get("runbook") and not r["labels"]["runbook"].startswith("docs/runbook/alerts.md#rule-"):
            problems.append("%s 的 runbook 标签不是本仓库锚点" % name)
        url = r["annotations"].get("runbook_url", "")
        if url and not url.endswith("#rule-" + name.lower()):
            problems.append("%s 的 runbook_url 锚点与告警名不一致: %s" % (name, url))
        if sev == "critical":
            f5 = r["annotations"].get("first5m", "")
            if not f5:
                problems.append("%s 是 critical 但没有首轮 5 分钟动作" % name)
            elif not re.search(r"\d\s*-\s*\d+\s*min", f5):
                problems.append("%s 的 first5m 没有分时段动作: %s" % (name, f5[:40]))
        if runbook_text and ("<a id=\"rule-%s\"></a>" % name.lower()) not in runbook_text:
            problems.append("%s 在 %s 中缺少锚点 rule-%s" % (name, os.path.basename(args.runbook), name.lower()))

    for label, (name, needles, want_for, want_sev) in sorted(REQUIRED.items()):
        rule = by_name.get(name)
        if rule is None:
            problems.append("缺少必备告警 %s（%s）" % (name, label))
            continue
        haystack = rule.get("expr", "") + " " + " ".join("%s: %s" % kv for kv in rule["labels"].items())
        for needle in needles:
            if needle not in haystack:
                problems.append("%s 的表达式/标签缺少 %r（%s）" % (name, needle, label))
        if want_for and rule.get("for") != want_for:
            problems.append("%s 的 for=%s，期望 %s（%s）" % (name, rule.get("for"), want_for, label))
        if want_sev and rule["labels"].get("severity") != want_sev:
            problems.append("%s 的 severity=%s，期望 %s（%s）" % (name, rule["labels"].get("severity"), want_sev, label))
    notes.append("必备告警覆盖: %d/%d" % (
        sum(1 for name, _, _, _ in REQUIRED.values() if name in by_name), len(REQUIRED)))

    if args.alertmanager and os.path.exists(args.alertmanager):
        text = open(args.alertmanager, encoding="utf-8").read()
        for m in re.finditer(r"^\s*(url|webhook_url): (\S+)$", text, re.M):
            value = m.group(2)
            if not value.startswith(DOLLAR_BRACE):
                problems.append("alertmanager 中存在明文通知地址: %s" % value)
        if DOLLAR_BRACE not in text:
            problems.append("alertmanager 里没有任何环境变量引用")
        if not re.search(r"group_wait: 5m", text):
            problems.append("alertmanager 缺少 group_wait: 5m（同类 5 分钟合并）")
        if not re.search(r"repeat_interval: 15m", text):
            problems.append("alertmanager 缺少 critical 的 repeat_interval: 15m")
        if "credentials_file" not in text:
            problems.append("alertmanager 没有用 credentials_file 引凭据")
        if re.search(r"bearer_token:\s*\S+", text) or re.search(r"password:\s*\S+", text):
            problems.append("alertmanager 存在内联凭据")
        notes.append("路由配置: group_wait/repeat_interval/credentials_file 均已检查")

    for note in notes:
        print("[info] " + note)
    if problems:
        print("[fail] %d 项" % len(problems))
        for p in problems:
            print("  - " + p)
        return 1
    print("[ok] 全部结构检查通过（%d 条规则）" % len(rules))
    return 0


def main():
    ap = argparse.ArgumentParser(description="alert rules structure check")
    ap.add_argument("--rules", default="alerts/rules.yml")
    ap.add_argument("--runbook", default="docs/runbook/alerts.md")
    ap.add_argument("--alertmanager", default="alerts/alertmanager.yml")
    args = ap.parse_args()
    return check(args)


if __name__ == "__main__":
    sys.exit(main())

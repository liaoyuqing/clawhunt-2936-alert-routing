#!/usr/bin/env python3
"""校验维护窗口静默申请单（alerts/silence-schema.json 的可执行版本）。

纯标准库实现，规则与 schema 一一对应，额外做时间关系的语义检查：

  python tools/silence_check.py examples/maintenance-silence.json

退出码：0 通过；1 有不通过项；2 文件读取失败。
"""
import argparse
import datetime as dt
import json
import re
import sys

ROLES = ("平台值班", "基础设施值班", "AI 运维值班", "安全值班", "值班负责人", "平台负责人")
APPROVER_ROLES = ("值班负责人", "平台负责人", "安全负责人")
MATCHER_NAMES = ("alertname", "service", "team", "instance", "severity", "environment")
REQUIRED = ("change_id", "title", "owner", "approvers", "environment", "matchers",
            "starts_at", "ends_at", "duration_minutes", "comment", "severity_scope")
ALLOWED = set(REQUIRED) | {"silence_id", "notes"}
CHANGE_RE = re.compile(r"^CHG-\d{4}-\d{4}$")
SILENCE_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def parse_time(value, field, problems):
    try:
        return dt.datetime.fromisoformat(str(value))
    except ValueError:
        problems.append("%s 不是合法的 RFC3339 时间: %r" % (field, value))
        return None


def validate(doc):
    problems = []
    if not isinstance(doc, dict):
        return ["申请单顶层必须是 JSON 对象"]

    for key in REQUIRED:
        if key not in doc:
            problems.append("缺少必需字段 %s" % key)
    for key in doc:
        if key not in ALLOWED:
            problems.append("出现未定义字段 %s" % key)
    if problems:
        return problems

    if not CHANGE_RE.match(str(doc["change_id"])):
        problems.append("change_id 必须形如 CHG-YYYY-NNNN")
    title = str(doc["title"])
    if not 4 <= len(title) <= 80:
        problems.append("title 长度需在 4..80 字之间")

    owner = doc["owner"]
    if not isinstance(owner, dict) or not owner.get("name") or owner.get("role") not in ROLES:
        problems.append("owner 需要 name 与合法 role")
    elif not 2 <= len(str(owner["name"])) <= 40:
        problems.append("owner.name 长度需在 2..40 之间")

    approvers = doc["approvers"]
    if not isinstance(approvers, list) or not 1 <= len(approvers) <= 4:
        problems.append("approvers 需要 1..4 项")
        approvers = []
    for idx, item in enumerate(approvers):
        if not isinstance(item, dict):
            problems.append("approvers[%d] 必须是对象" % idx)
            continue
        if item.get("role") not in APPROVER_ROLES:
            problems.append("approvers[%d].role 必须是 %s 之一" % (idx, "/".join(APPROVER_ROLES)))
        if not item.get("name"):
            problems.append("approvers[%d] 缺少 name" % idx)
        parse_time(item.get("approved_at"), "approvers[%d].approved_at" % idx, problems)

    if doc["environment"] not in ("prod", "staging"):
        problems.append("environment 只能是 prod 或 staging")

    matchers = doc["matchers"]
    if not isinstance(matchers, list) or not 1 <= len(matchers) <= 8:
        problems.append("matchers 需要 1..8 项")
        matchers = []
    names = []
    for idx, item in enumerate(matchers):
        if not isinstance(item, dict):
            problems.append("matchers[%d] 必须是对象" % idx)
            continue
        name, value, is_regex = item.get("name"), item.get("value"), item.get("isRegex")
        if name not in MATCHER_NAMES:
            problems.append("matchers[%d].name 不在允许列表内: %r" % (idx, name))
        if not isinstance(value, str) or not value or len(value) > 120:
            problems.append("matchers[%d].value 需要非空字符串" % idx)
        if not isinstance(is_regex, bool):
            problems.append("matchers[%d].isRegex 必须是布尔值" % idx)
        if name == "severity" and value == "critical":
            problems.append("不允许用 severity=critical 静默整级 P0 告警，请用具体 alertname")
        if isinstance(value, str) and value.strip() in (".*", ".+", "") and is_regex:
            problems.append("matchers[%d] 是全局匹配，范围过大" % idx)
        names.append(name)
    if not any(n in ("alertname", "service") for n in names):
        problems.append("matchers 至少要包含 alertname 或 service，避免范围过大")

    starts = parse_time(doc["starts_at"], "starts_at", problems)
    ends = parse_time(doc["ends_at"], "ends_at", problems)
    duration = doc["duration_minutes"]
    if not isinstance(duration, int):
        problems.append("duration_minutes 必须是整数")
        duration = 0
    if not 5 <= duration <= 1440:
        problems.append("duration_minutes 需在 5..1440 之间")
    if starts and ends:
        if ends <= starts:
            problems.append("ends_at 必须晚于 starts_at")
        else:
            span = int((ends - starts).total_seconds() // 60)
            if abs(span - duration) > 1:
                problems.append("duration_minutes=%d 与 starts_at/ends_at 的跨度 %d 分钟不一致"
                                % (duration, span))

    comment = str(doc["comment"])
    if not comment.startswith("[mw] "):
        problems.append("comment 必须以 [mw] 空格开头，否则不计入维护窗口统计")
    if str(doc["change_id"]) not in comment:
        problems.append("comment 必须包含 change_id，便于与变更单对账")
    if len(comment) > 200:
        problems.append("comment 过长（>200 字）")

    scope = doc["severity_scope"]
    if scope not in ("critical", "warning", "info"):
        problems.append("severity_scope 只能是 critical/warning/info")

    needs_dual = scope == "critical" or duration > 240
    if needs_dual and len(approvers) < 2:
        problems.append("覆盖 critical 或时长超过 240 分钟时必须双签（approvers >= 2）")

    if approvers:
        approval_times = []
        for item in approvers:
            if isinstance(item, dict):
                t = parse_time(item.get("approved_at"), "approved_at", problems)
                if t:
                    approval_times.append(t)
        if approval_times and starts and max(approval_times) > starts:
            problems.append("审批时间晚于 starts_at：静默不能先生效后补批")
        if approval_times and starts and (starts - max(approval_times)) > dt.timedelta(hours=24):
            problems.append("申请时间与生效时间相差超过 24 小时，请确认窗口仍然有效")

    silence_id = doc.get("silence_id", "")
    if silence_id and not SILENCE_RE.match(str(silence_id)):
        problems.append("silence_id 必须是 Alertmanager 返回的 UUID 或留空")
    return problems


def main():
    ap = argparse.ArgumentParser(description="validate a maintenance window silence request")
    ap.add_argument("request", help="申请单 JSON 路径")
    ap.add_argument("--schema", default="alerts/silence-schema.json", help="schema 路径（读取失败只告警）")
    args = ap.parse_args()
    try:
        doc = json.load(open(args.request, encoding="utf-8"))
    except OSError as exc:
        print("read failed: %s" % exc, file=sys.stderr)
        return 2
    except json.JSONDecodeError as exc:
        print("invalid json: %s" % exc, file=sys.stderr)
        return 2

    try:
        json.load(open(args.schema, encoding="utf-8"))
        print("[info] schema ok: %s" % args.schema)
    except (OSError, json.JSONDecodeError) as exc:
        print("[warn] schema not readable (%s), continuing with built-in rules" % exc)

    problems = validate(doc)
    print("[info] change_id=%s duration=%s scope=%s approvers=%d" % (
        doc.get("change_id"), doc.get("duration_minutes"), doc.get("severity_scope"),
        len(doc.get("approvers") or [])))
    if problems:
        print("[fail] %d 项" % len(problems))
        for p in problems:
            print("  - " + p)
        return 1
    print("[ok] 申请单校验通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())

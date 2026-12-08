#!/usr/bin/env python3
"""本地告警验收用 webhook 接收器（标准库实现，无第三方依赖）。

职责：按 Alertmanager webhook 协议接收 POST，落两份日志：
  --log-jsonl  每行一条 JSON（机器可读，用于核对投递时间与告警内容）
  --log-text   每行一条人读记录（用于肉眼核对「送达」）
只记录鉴权方案名（Bearer/None），绝不记录令牌内容。

用法：
  python tools/webhook_sink.py --port 19100 --log-jsonl evidence/webhook.log \
      --log-text evidence/webhook-readable.log
"""
import argparse
import json
import os
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 路由用途 -> 接收方名称：与 docs/runbook/alerts.md 的路由矩阵一一对应
RECEIVER_BY_PATH = {
    "/webhook": "duty-group",      # 值班群机器人（P0/P1）
    "/voice": "voice-gateway",     # 内部语音网关：电话呼叫当班负责人（仅 P0）
    "/security": "security-duty",  # 安全值班通道（撞库类）
    "/digest": "daily-digest",     # 日报采集器（P2）
}

WRITE_LOCK = threading.Lock()


def now_local() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def summarize(alerts):
    parts = []
    for a in alerts:
        labels = a.get("labels") or {}
        parts.append(
            "%s(%s,%s)" % (
                labels.get("alertname"), labels.get("severity"), a.get("status"))
        )
    return " ".join(parts)


class Handler(BaseHTTPRequestHandler):
    server_version = "alert-webhook-sink/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静默默认访问日志，避免刷屏
        return

    def _reply(self, code: int, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0] == "/healthz":
            self._reply(200, b"sink-ok")
        else:
            self._reply(404, b"not-found")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        path = self.path.split("?")[0]
        auth = self.headers.get("Authorization") or ""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            payload = {"alerts": [], "status": "unparsable"}
        alerts = payload.get("alerts") or []
        record = {
            "received_at": now_local(),
            "path": path,
            "receiver": RECEIVER_BY_PATH.get(path, "unknown"),
            "status": payload.get("status"),
            "group_key": payload.get("groupKey"),
            "alert_count": len(alerts),
            "auth_scheme": auth.split(" ")[0] if auth else None,
            "alerts": [
                {
                    "alertname": (a.get("labels") or {}).get("alertname"),
                    "severity": (a.get("labels") or {}).get("severity"),
                    "service": (a.get("labels") or {}).get("service"),
                    "status": a.get("status"),
                    "starts_at": a.get("startsAt"),
                    "ends_at": a.get("endsAt"),
                }
                for a in alerts
            ],
        }
        line = json.dumps(record, ensure_ascii=False)
        text_line = "%s POST %s receiver=%s status=%s n=%d %s" % (
            record["received_at"], path, record["receiver"], record["status"],
            record["alert_count"], summarize(alerts))
        with WRITE_LOCK:
            for target, body in ((self.server.log_jsonl, line), (self.server.log_text, text_line)):
                if not target:
                    continue
                parent = os.path.dirname(os.path.abspath(target))
                if parent and not os.path.isdir(parent):
                    os.makedirs(parent, exist_ok=True)
                with open(target, "a", encoding="utf-8") as fh:
                    fh.write(body + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
        sys.stdout.write(text_line + "\n")
        sys.stdout.flush()
        self._reply(200, b"accepted")


def main() -> int:
    ap = argparse.ArgumentParser(description="Alertmanager webhook sink for local acceptance run")
    ap.add_argument("--port", type=int, default=int(os.environ.get("SINK_PORT", "19100")))
    ap.add_argument("--bind", default=os.environ.get("SINK_BIND", ""))
    ap.add_argument("--log-jsonl", default=os.environ.get("SINK_LOG_JSONL", "evidence/webhook.log"))
    ap.add_argument("--log-text", default=os.environ.get("SINK_LOG_TEXT", "evidence/webhook-readable.log"))
    args = ap.parse_args()

    server = ThreadingHTTPServer((args.bind, args.port), Handler)
    server.log_jsonl = args.log_jsonl
    server.log_text = args.log_text
    print("webhook sink listening on port %d, jsonl=%s text=%s" % (
        args.port, args.log_jsonl, args.log_text), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

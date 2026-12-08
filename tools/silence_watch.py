#!/usr/bin/env python3
"""把「维护窗口静默」的到期时间导出为指标，供「到期前 1 小时提醒」规则使用。

Alertmanager 没有逐条静默的到期指标，本 exporter 通过其 v2 API 读取当前生效
静默，只取 comment 以 [mw] 开头的维护窗口静默，输出：

  maintenance_window_expires_at_seconds{window="<id 前 8 位>",owner="<申请人>"} <epoch>

静默到期后 Alertmanager 自动不再返回该记录（silence 的 endsAt 到期即失效，
告警自动恢复通知），指标随之消失，因此不需要任何人工「关闭静默」动作。

用法：python tools/silence_watch.py --port 19103 --am-url http://alertmanager:9093
"""
import argparse
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = {"text": "# no maintenance silence observed yet\n", "updated_at": 0.0}
LOCK = threading.Lock()


def fetch_silences(am_url: str):
    url = am_url.rstrip("/") + "/api/v2/silences"
    with urllib.request.urlopen(url, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def collect(am_url: str) -> str:
    lines = [
        "# HELP maintenance_window_expires_at_seconds Expiry of active maintenance-window silences.",
        "# TYPE maintenance_window_expires_at_seconds gauge",
    ]
    now = time.time()
    try:
        silences = fetch_silences(am_url)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        lines.append("# alertmanager api error: %s" % exc)
        return "\n".join(lines) + "\n"
    count = 0
    for item in silences:
        status = (item.get("status") or {}).get("state")
        comment = (item.get("comment") or "")
        ends_at = item.get("endsAt") or ""
        if status != "active" or not comment.startswith("[mw]"):
            continue
        try:
            epoch = time.mktime(time.strptime(ends_at[:19], "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            continue
        if epoch <= now:
            continue
        count += 1
        lines.append('maintenance_window_expires_at_seconds{window="%s",owner="%s"} %.0f' % (
            str(item.get("id", ""))[:8], str(item.get("createdBy", "unknown")), epoch))
    lines.append("# active maintenance windows: %d" % count)
    return "\n".join(lines) + "\n"


def poller(am_url: str, interval: int):
    while True:
        text = collect(am_url)
        with LOCK:
            STATE["text"] = text
            STATE["updated_at"] = time.time()
        time.sleep(interval)


class Handler(BaseHTTPRequestHandler):
    server_version = "silence-watch/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/metrics":
            with LOCK:
                body = STATE["text"].encode("utf-8")
        elif path == "/healthz":
            body = b"ok"
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    ap = argparse.ArgumentParser(description="export maintenance-window silence expiry as a metric")
    ap.add_argument("--am-url", default=os.environ.get("ALERTMANAGER_API_URL", ""))
    ap.add_argument("--port", type=int, default=int(os.environ.get("WATCH_PORT", "19103")))
    ap.add_argument("--bind", default=os.environ.get("WATCH_BIND", ""))
    ap.add_argument("--interval", type=int, default=30)
    args = ap.parse_args()
    if not args.am_url:
        print("--am-url or ALERTMANAGER_API_URL is required", flush=True)
        return 2
    threading.Thread(target=poller, args=(args.am_url, args.interval), daemon=True).start()
    server = ThreadingHTTPServer((args.bind, args.port), Handler)
    print("silence watcher on port %d polling %s every %ds" % (args.port, args.am_url, args.interval),
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

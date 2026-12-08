#!/usr/bin/env python3
"""本地验收用「会员端 API」替身服务：暴露探活端点与最小指标端点。

Prometheus 按默认路径 /metrics 抓取本服务；容器停止后抓取失败，
up{job="member-api"} 立刻变 0，与生产探活失败的信号路径完全一致。
/healthz 保留给人工检查（返回 ok），不参与抓取。

用法：python tools/dummy_service.py --port 19101
"""
import argparse
import os
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    server_version = "member-api-stub/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _reply(self, code: int, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    METRICS = (
        "# HELP member_api_requests_total 会员端 API 请求计数（替身固定值）\n"
        "# TYPE member_api_requests_total counter\n"
        "member_api_requests_total{code=\"200\",method=\"GET\"} 1024\n"
        "member_api_requests_total{code=\"500\",method=\"GET\"} 3\n"
        "# HELP member_api_up 进程自检\n"
        "# TYPE member_api_up gauge\n"
        "member_api_up 1\n"
    ).encode("utf-8")

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/metrics":
            self._reply(200, self.METRICS)
        elif path in ("/healthz", "/readyz"):
            self._reply(200, b"ok")
        elif path == "/":
            self._reply(200, b"member-api-stub")
        else:
            self._reply(404, b"not-found")

    def do_HEAD(self):
        self._reply(200, b"")


def main() -> int:
    ap = argparse.ArgumentParser(description="member-api liveness stub")
    ap.add_argument("--port", type=int, default=int(os.environ.get("STUB_PORT", "19101")))
    ap.add_argument("--bind", default=os.environ.get("STUB_BIND", ""))
    args = ap.parse_args()
    server = ThreadingHTTPServer((args.bind, args.port), Handler)
    print("member-api stub listening on port %d at %s" % (
        args.port, datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

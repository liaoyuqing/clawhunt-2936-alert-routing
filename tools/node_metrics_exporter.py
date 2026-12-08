#!/usr/bin/env python3
"""最小化文件系统指标 exporter：把真实 statvfs 结果按 node_exporter 同名字段输出。

生产环境由 node_exporter 提供同样字段；本地验收环境没有 node_exporter 镜像，
用本脚本在挂载点旁直接读取真实容量（不是造数）：容量取 os.statvfs，设备与文件系统
类型取 /proc/self/mounts 的实际挂载记录。

用法：python tools/node_metrics_exporter.py --path /data --port 19102
"""
import argparse
import os
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def read_mount(path: str):
    """从 /proc/self/mounts 找覆盖 path 的最长挂载点，返回 (device, fstype, mountpoint)。"""
    real = os.path.realpath(path)
    best = None
    try:
        with open("/proc/self/mounts", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                dev, mnt, fstype = parts[0], parts[1].replace("\\040", " "), parts[2]
                if real == mnt or real.startswith(mnt.rstrip("/") + "/"):
                    if best is None or len(mnt) > len(best[2]):
                        best = (dev, fstype, mnt)
    except OSError:
        best = None
    return best or ("unknown", "unknown", os.path.realpath(path))


def collect(path: str) -> str:
    stat = os.statvfs(path)
    size = stat.f_blocks * stat.f_frsize
    free = stat.f_bavail * stat.f_frsize
    device, fstype, mountpoint = read_mount(path)
    labels = 'device="%s",fstype="%s",mountpoint="%s"' % (device, fstype, mountpoint)
    out = [
        "# HELP node_filesystem_size_bytes Filesystem size in bytes.",
        "# TYPE node_filesystem_size_bytes gauge",
        "node_filesystem_size_bytes{%s} %d" % (labels, size),
        "# HELP node_filesystem_avail_bytes Filesystem space available to non-root users in bytes.",
        "# TYPE node_filesystem_avail_bytes gauge",
        "node_filesystem_avail_bytes{%s} %d" % (labels, free),
        "# HELP node_filesystem_files Filesystem total file nodes.",
        "# TYPE node_filesystem_files gauge",
        "node_filesystem_files{%s} %d" % (labels, stat.f_files),
        "# HELP node_filesystem_files_free Filesystem free file nodes.",
        "# TYPE node_filesystem_files_free gauge",
        "node_filesystem_files_free{%s} %d" % (labels, stat.f_ffree),
        "# HELP exporter_build_info Static info of this minimal exporter.",
        "# TYPE exporter_build_info gauge",
        'exporter_build_info{host="%s"} 1' % socket.gethostname(),
    ]
    return "\n".join(out) + "\n"


class Handler(BaseHTTPRequestHandler):
    server_version = "node-metrics-min/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/metrics":
            body = collect(self.server.watch_path).encode("utf-8")
        elif path in ("/healthz", "/-/healthy"):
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
    ap = argparse.ArgumentParser(description="minimal filesystem metrics exporter")
    ap.add_argument("--path", default=os.environ.get("WATCH_PATH", "/data"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("EXPORTER_PORT", "19102")))
    ap.add_argument("--bind", default=os.environ.get("EXPORTER_BIND", ""))
    args = ap.parse_args()
    server = ThreadingHTTPServer((args.bind, args.port), Handler)
    server.watch_path = args.path
    print("filesystem exporter on port %d watching %s at %s" % (
        args.port, args.path, time.strftime("%Y-%m-%dT%H:%M:%S%z")), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""把目标挂载点真实写满到 ENOSPC，并打印写满后的真实容量数据。

用于验收「写满测试磁盘」这条：先写满，再由 exporter 读取真实 statvfs，
告警链路里没有任何伪造的数值。

用法：python tools/fill_disk.py --path /data
"""
import argparse
import errno
import os


def main() -> int:
    ap = argparse.ArgumentParser(description="fill a filesystem until ENOSPC")
    ap.add_argument("--path", default=os.environ.get("WATCH_PATH", "/data"))
    ap.add_argument("--chunk-kb", type=int, default=4096)
    args = ap.parse_args()
    os.makedirs(args.path, exist_ok=True)
    chunk = b"0" * (args.chunk_kb * 1024)
    total = 0
    idx = 0
    while True:
        target = os.path.join(args.path, "fill-%03d.bin" % idx)
        idx += 1
        try:
            with open(target, "wb") as fh:
                while True:
                    fh.write(chunk)
                    total += len(chunk)
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EDQUOT, 28, 122):
                print("ENOSPC after %d bytes (%.1f MiB), last file %s" % (
                    total, total / 1048576.0, target), flush=True)
                break
            raise
        if idx > 10000:
            print("stop: too many files without ENOSPC, written %d bytes" % total, flush=True)
            break
    stat = os.statvfs(args.path)
    size = stat.f_blocks * stat.f_frsize
    free = stat.f_bavail * stat.f_frsize
    print("statvfs %s: size_bytes=%d avail_bytes=%d used_percent=%.2f" % (
        args.path, size, free, (1 - free / size) * 100 if size else 0.0), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""证据脱敏：把 evidence/ 里可能混进来的主机绝对路径与回环地址替换成固定标记名。

为什么需要：容器日志会把挂载源的绝对路径、渲染后的通知地址打印出来。这些是运行现场
信息，不属于交付物，也不该出现在公开仓库里。脚本只做**替换**，不改动任何告警名、
时间戳、状态与投递结果，因此证据的可核对性不受影响。

  python tools/sanitize_evidence.py --dir evidence [--dry-run]
"""
import argparse
import os
import re
import sys

TEXT_EXT = (".log", ".json", ".txt", ".jsonl", ".md", ".yaml", ".yml")

RULES = [
    (re.compile(r"[A-Za-z]:[\\/][^\s\"'<>|]*?(?:delivery[\\/]work[\\/]2936[\\/]repo|Clawhunt-4)[^\s\"'<>|]*"), "<repo>"),
    (re.compile(r"[A-Za-z]:\\Users\\[^\s\"'<>|]+"), "<home>"),
    (re.compile(r"\b127\.0\.0\.1\b"), "<loopback>"),
    (re.compile(r"\b0\.0\.0\.0\b"), "<wildcard>"),
    (re.compile(r"\b(?:10|192\.168|172\.(?:1[6-9]|2[0-9]|3[01]))\.\d{1,3}\.\d{1,3}(?:\.\d{1,3})?\b"), "<internal-addr>"),
]


def sanitize_line(line):
    hits = 0
    for pattern, replacement in RULES:
        line, n = pattern.subn(replacement, line)
        hits += n
    return line, hits


def main():
    ap = argparse.ArgumentParser(description="sanitize evidence logs")
    ap.add_argument("--dir", default="evidence")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    total_files = total_hits = 0
    for name in sorted(os.listdir(args.dir)):
        path = os.path.join(args.dir, name)
        if not os.path.isfile(path) or not name.endswith(TEXT_EXT):
            continue
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines(True)
        hits = 0
        out = []
        for line in lines:
            new, n = sanitize_line(line)
            hits += n
            out.append(new)
        if hits and not args.dry_run:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("".join(out))
        total_files += 1
        total_hits += hits
        print("%-34s replacements=%d" % (name, hits))
    print("files=%d replacements=%d%s" % (total_files, total_hits, " (dry-run)" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())

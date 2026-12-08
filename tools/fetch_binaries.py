#!/usr/bin/env python3
"""下载官方 Prometheus 发布包并取出 prometheus / promtool 到 runtime/bin。

只在本地镜像站拉不下来 prom/prometheus 镜像时使用；版本与 docker/prometheus.yml
里声明的镜像版本保持一致（v2.54.1）。

  python tools/fetch_binaries.py --version v2.54.1
"""
import argparse
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request

GH = "https://github.com/prometheus/prometheus/releases/download"


def main():
    ap = argparse.ArgumentParser(description="download prometheus release binaries")
    ap.add_argument("--version", default=os.environ.get("PROM_VERSION", "v2.54.1"))
    ap.add_argument("--platform", default="linux-amd64")
    ap.add_argument("--dest", default=os.path.join("runtime", "bin"))
    args = ap.parse_args()

    stem = "prometheus-%s.%s" % (args.version, args.platform)
    url = "%s/%s/%s.tar.gz" % (GH, args.version, stem)
    os.makedirs(args.dest, exist_ok=True)
    archive = os.path.join(args.dest, stem + ".tar.gz")
    if not os.path.exists(archive):
        print("downloading %s" % url, flush=True)
        with urllib.request.urlopen(url, timeout=120) as resp, open(archive, "wb") as out:
            shutil.copyfileobj(resp, out)
    print("archive %s bytes=%d" % (archive, os.path.getsize(archive)))

    wanted = {"prometheus", "promtool"}
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            base = os.path.basename(member.name)
            if member.isfile() and base in wanted:
                member.name = base
                tar.extract(member, args.dest)
                os.chmod(os.path.join(args.dest, base), 0o755)
                print("extracted %s bytes=%d" % (base, member.size))
    missing = wanted - set(os.listdir(args.dest))
    if missing:
        print("missing binaries: %s" % ", ".join(sorted(missing)), file=sys.stderr)
        return 1
    cp = subprocess.run([sys.executable, "-c", "pass"], capture_output=True)
    print("ok: %s" % ", ".join(sorted(wanted)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

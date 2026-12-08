#!/usr/bin/env python3
"""一键拉起本地验收栈、制造两次真实故障、收证据。

流程：
1. 用 tools/render_config.py 把 alerts/alertmanager.yml 渲染进 runtime/（环境变量注入地址与令牌）；
2. 建容器网络，起 alertmanager / prometheus / 探活替身 / 文件系统 exporter /
   webhook 接收器 / 静默到期 exporter / 验收探针；
3. 等探针报 PROBE_READY，然后：(a) docker stop 会员端替身容器，(b) 在容器内把
   96 MiB 的 scratch 卷写到 ENOSPC；
4. 等探针报 PROBE_DONE（默认 20 分钟），收集容器日志与汇总；
5. 默认清理容器与网络，--keep 保留现场。

所有观察都发生在测试栈内部（容器网络），宿主机不直连任何服务地址。

用法：python tools/run_local_test.py --repo . [--keep] [--timeout 1200]
"""
import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone

# Windows 控制台默认 GBK，容器日志是 UTF-8：统一按 UTF-8 输出，避免编解码异常打断收尾
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

CONTAINERS = [
    "2936-alertmanager", "2936-prometheus", "2936-member-api",
    "2936-node-exporter", "2936-webhook", "2936-silence-watch", "2936-probe",
]
NET = "clawhunt2936"
SINK_PORT = 19100
STUB_PORT = 19101
EXPORTER_PORT = 19102
WATCH_PORT = 19103


def iso(ts=None):
    ts = time.time() if ts is None else ts
    return datetime.fromtimestamp(ts, timezone.utc).astimezone().isoformat(timespec="seconds")


class Console:
    def __init__(self, path):
        self.fh = open(path, "a", encoding="utf-8")

    def line(self, text):
        msg = "%s %s" % (iso(), text)
        self.fh.write(msg + "\n")
        self.fh.flush()
        os.fsync(self.fh.fileno())
        print(msg, flush=True)


def mount_path(p):
    return os.path.abspath(p).replace("\\", "/")


def promtool_check(repo, evidence, args, prom_mode, prom_bin_dir, log):
    """跑一次 promtool check rules，命令与输出写进 evidence/promtool-check.log。"""
    target = "/w/alerts/rules.yml"
    repo_mount = mount_path(repo) + ":/w:ro"
    if prom_mode == "image":
        cmd = ["docker", "run", "--rm", "-v", repo_mount, args.prom_image,
               "promtool", "check", "rules", target]
        version_cmd = ["docker", "run", "--rm", args.prom_image, "promtool", "--version"]
    else:
        bin_mount = mount_path(prom_bin_dir) + ":/opt/prometheus:ro"
        cmd = ["docker", "run", "--rm", "-v", repo_mount, "--entrypoint", "/opt/prometheus/promtool",
               "-v", bin_mount, args.py_image, "check", "rules", target]
        version_cmd = ["docker", "run", "--rm", "--entrypoint", "/opt/prometheus/promtool",
                       "-v", bin_mount, args.py_image, "--version"]
    version = subprocess.run(version_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    cp = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    with open(os.path.join(evidence, "promtool-check.log"), "w", encoding="utf-8") as fh:
        fh.write("generated_at=%s\n" % iso())
        fh.write("promtool_version=%s\n" % ((version.stdout + version.stderr).strip().splitlines() or [""])[0])
        fh.write("mode=%s\n" % prom_mode)
        fh.write("$ " + " ".join(cmd) + "\n")
        fh.write(cp.stdout)
        fh.write(cp.stderr)
        fh.write("exit=%d\n" % cp.returncode)
    log.line("promtool check rules exit=%d" % cp.returncode)
    if cp.returncode != 0:
        raise SystemExit("promtool check rules failed; see evidence/promtool-check.log")


def has_image(ref):
    cp = subprocess.run(["docker", "image", "inspect", ref], capture_output=True, text=True, encoding="utf-8", errors="replace")
    return cp.returncode == 0


def resolve_prom_mode(wanted, image, bin_dir, log):
    """决定 Prometheus 用官方镜像还是挂载官方二进制，并说明原因。"""
    image_ok = has_image(image)
    bin_ok = os.path.exists(os.path.join(bin_dir, "prometheus")) and os.path.exists(
        os.path.join(bin_dir, "promtool"))
    if wanted == "auto":
        if image_ok:
            mode = "image"
        elif bin_ok:
            mode = "bin"
        else:
            raise SystemExit(
                "既没有本地镜像 %s，也没有 %s/prometheus；\n"
                "先 docker pull %s，或 python tools/fetch_binaries.py" % (image, bin_dir, image))
    else:
        mode = wanted
        if mode == "image" and not image_ok:
            raise SystemExit("镜像 %s 不在本地，先 docker pull" % image)
        if mode == "bin" and not bin_ok:
            raise SystemExit("%s 里缺少 prometheus/promtool，先 python tools/fetch_binaries.py" % bin_dir)
    log.line("prometheus mode=%s (image_present=%s, binary_present=%s)"
             % (mode, image_ok, bin_ok))
    return mode


def docker(args, check=True, quiet=False):
    cp = subprocess.run(["docker"] + args, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if cp.returncode != 0 and check:
        raise SystemExit("docker %s failed (%d): %s" % (
            " ".join(args[:3]), cp.returncode, (cp.stderr or cp.stdout).strip()[:600]))
    if not quiet and cp.stdout.strip():
        return cp.stdout.strip()
    return cp.stdout.strip()


def main():
    ap = argparse.ArgumentParser(description="local acceptance run for alerting stack")
    ap.add_argument("--repo", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ap.add_argument("--timeout", type=int, default=1200)
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--prom-image", default=os.environ.get("PROM_IMAGE", "docker.1ms.run/prom/prometheus:v2.54.1"))
    ap.add_argument("--am-image", default=os.environ.get("AM_IMAGE", "docker.1ms.run/prom/alertmanager:v0.27.0"))
    ap.add_argument("--py-image", default=os.environ.get("PY_IMAGE", "python:3.11-slim"))
    ap.add_argument("--prom-mode", default=os.environ.get("PROM_MODE", "auto"),
                    choices=("auto", "image", "bin"),
                    help="Prometheus 运行方式：镜像 / 官方二进制挂载 / 自动选择")
    ap.add_argument("--prom-bin-dir", default=os.environ.get("PROM_BIN_DIR", "runtime/bin"),
                    help="--prom-mode bin 时 prometheus 与 promtool 所在目录")
    args = ap.parse_args()

    repo = os.path.abspath(args.repo)
    evidence = os.path.join(repo, "evidence")
    runtime = os.path.join(repo, "runtime")
    os.makedirs(evidence, exist_ok=True)
    os.makedirs(os.path.join(runtime, "secrets"), exist_ok=True)
    tools = os.path.join(repo, "tools")
    log = Console(os.path.join(evidence, "run-console.log"))

    for stale in ("actions.log", "webhook.log", "webhook-readable.log", "probe.log",
                  "alert-state.log", "trigger-summary.log", "silence-autoresolve.log"):
        path = os.path.join(evidence, stale)
        if os.path.exists(path):
            os.remove(path)

    # 1) 渲染配置：仓库里只有 ${VAR} 引用，地址与令牌来自环境变量
    env = dict(os.environ)
    sink_base = "http://webhook:%d" % SINK_PORT
    env.update({
        "ALERT_WEBHOOK_URL": sink_base + "/webhook",
        "ALERT_VOICE_WEBHOOK_URL": sink_base + "/voice",
        "ALERT_SECURITY_WEBHOOK_URL": sink_base + "/security",
        "ALERT_DIGEST_WEBHOOK_URL": sink_base + "/digest",
        "ALERT_WEBHOOK_TOKEN": secrets.token_hex(20),
        "ALERT_WEBHOOK_TOKEN_FILE": "/etc/alertmanager/secrets/webhook_token",
    })
    cp = subprocess.run(
        [sys.executable, os.path.join(tools, "render_config.py"),
         "--pair", os.path.join(repo, "alerts", "alertmanager.yml"),
         os.path.join(runtime, "alertmanager.yml"),
         "--secret", "ALERT_WEBHOOK_TOKEN:" + os.path.join(runtime, "secrets", "webhook_token")],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    if cp.returncode != 0:
        log.line("render failed: " + (cp.stdout + cp.stderr).strip())
        return 2
    log.line("render ok: " + cp.stdout.strip().replace("\n", " | "))

    prom_bin_dir = (args.prom_bin_dir if os.path.isabs(args.prom_bin_dir)
                    else os.path.join(repo, args.prom_bin_dir))
    prom_mode = resolve_prom_mode(args.prom_mode, args.prom_image, prom_bin_dir, log)
    promtool_check(repo, evidence, args, prom_mode, prom_bin_dir, log)

    # 环境记录
    with open(os.path.join(evidence, "environment.log"), "w", encoding="utf-8") as fh:
        fh.write("generated_at=%s\n" % iso())
        fh.write("host_python=%s\n" % sys.version.split()[0])
        fh.write("docker_client=%s\n" % docker(["version", "--format", "{{.Client.Version}}"]))
        fh.write("docker_server=%s\n" % docker(["version", "--format", "{{.Server.Version}}"]))
        fh.write("prometheus_mode=%s\n" % prom_mode)
        for name, image in (("prometheus", args.prom_image), ("alertmanager", args.am_image),
                            ("python", args.py_image)):
            try:
                img_id = docker(["image", "inspect", "--format", "{{index .RepoDigests 0}}", image])
            except SystemExit:
                img_id = "missing"
            fh.write("%s_image=%s ref=%s\n" % (name, image, img_id))

    # 2) 网络与容器
    docker(["rm", "-f"] + CONTAINERS, check=False, quiet=True)
    docker(["network", "rm", NET], check=False, quiet=True)
    docker(["network", "create", NET])
    log.line("network %s created" % NET)

    base_mounts = ["-v", tools.replace("\\", "/") + ":/tools:ro"]
    docker(["run", "-d", "--name", "2936-alertmanager", "--network", NET, "--network-alias", "alertmanager",
            "-v", os.path.join(runtime, "alertmanager.yml").replace("\\", "/") +
            ":/etc/alertmanager/runtime/alertmanager.yml:ro",
            "-v", os.path.join(runtime, "secrets").replace("\\", "/") +
            ":/etc/alertmanager/secrets:ro",
            args.am_image,
            "--config.file=/etc/alertmanager/runtime/alertmanager.yml",
            "--storage.path=/alertmanager", "--web.listen-address=:9093"])
    prom_args = ["--config.file=/etc/prometheus/prometheus.yml",
                 "--storage.tsdb.path=/prometheus", "--storage.tsdb.retention.time=2h",
                 "--web.listen-address=:9090"]
    prom_mounts = [
        "-v", os.path.join(repo, "alerts").replace("\\", "/") + ":/etc/prometheus/alerts:ro",
        "-v", os.path.join(repo, "docker", "prometheus.local.yml").replace("\\", "/") +
        ":/etc/prometheus/prometheus.yml:ro",
    ]
    if prom_mode == "image":
        docker(["run", "-d", "--name", "2936-prometheus", "--network", NET, "--network-alias", "prometheus"] + prom_mounts +
               [args.prom_image] + prom_args)
    else:
        docker(["run", "-d", "--name", "2936-prometheus", "--network", NET, "--network-alias", "prometheus",
                "--entrypoint", "/opt/prometheus/prometheus",
                "-v", os.path.abspath(prom_bin_dir).replace("\\", "/") +
                ":/opt/prometheus:ro"] + prom_mounts + [args.py_image] + prom_args)
    docker(["run", "-d", "--name", "2936-member-api", "--network", NET, "--network-alias", "member-api"] + base_mounts + [
        args.py_image, "python", "/tools/dummy_service.py", "--port", str(STUB_PORT)])
    docker(["run", "-d", "--name", "2936-node-exporter", "--network", NET, "--network-alias", "node-exporter",
            "--tmpfs", "/data:rw,size=96m"] + base_mounts + [
        args.py_image, "python", "/tools/node_metrics_exporter.py",
        "--path", "/data", "--port", str(EXPORTER_PORT)])
    docker(["run", "-d", "--name", "2936-webhook", "--network", NET, "--network-alias", "webhook"] + base_mounts + [
        "-v", evidence.replace("\\", "/") + ":/evidence",
        args.py_image, "python", "/tools/webhook_sink.py", "--port", str(SINK_PORT),
        "--log-jsonl", "/evidence/webhook.log", "--log-text", "/evidence/webhook-readable.log"])
    docker(["run", "-d", "--name", "2936-silence-watch", "--network", NET, "--network-alias", "silence-watch"] + base_mounts + [
        "-e", "ALERTMANAGER_API_URL=http://alertmanager:9093",
        args.py_image, "python", "/tools/silence_watch.py", "--port", str(WATCH_PORT),
        "--interval", "10"])
    docker(["run", "-d", "--name", "2936-probe", "--network", NET] + base_mounts + [
        "-v", evidence.replace("\\", "/") + ":/evidence",
        args.py_image, "python", "/tools/stack_probe.py",
        "--prom", "http://prometheus:9090", "--am", "http://alertmanager:9093",
        "--evidence", "/evidence", "--timeout", str(args.timeout)])
    log.line("containers started: %s" % ", ".join(CONTAINERS))

    # 3) 等探针就绪
    def wait_marker(marker, timeout):
        deadline = time.time() + timeout
        path = os.path.join(evidence, "probe.log")
        while time.time() < deadline:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    if marker in fh.read():
                        return True
            time.sleep(2)
        return False

    if not wait_marker("PROBE_READY", 300):
        log.line("probe not ready in 300s; dumping logs")
        dump_logs(repo, evidence, log)
        cleanup(args.keep, log, repo)
        return 3
    log.line("probe ready; starting fault injection")

    with open(os.path.join(evidence, "actions.log"), "a", encoding="utf-8") as fh:
        ts = time.time()
        docker(["stop", "2936-member-api"], quiet=True)
        fh.write(json.dumps({"action": "stop-service", "at": ts, "iso": iso(ts),
                             "detail": "docker stop 会员端探活替身"}) + "\n")
        fh.flush()
        log.line("ACTION stop-service at %s" % iso(ts))

        ts2 = time.time()
        out = docker(["exec", "2936-node-exporter", "python", "/tools/fill_disk.py", "--path", "/data"])
        # 写满后用容器内的 statvfs 与应用自身的 /metrics 复核（同一容器内按服务名寻址）
        statvfs_cmd = ("import json,os; s=os.statvfs('/data'); size=s.f_blocks*s.f_frsize; "
                       "avail=s.f_bavail*s.f_frsize; "
                       "print(json.dumps({'size_bytes': size, 'avail_bytes': avail, "
                       "'used_percent': round((1 - avail / size) * 100, 2)}))")
        df = docker(["exec", "2936-node-exporter", "python", "-c", statvfs_cmd], check=False)
        with open(os.path.join(evidence, "disk-fill.log"), "w", encoding="utf-8") as dfh:
            dfh.write("fill_started=%s\n" % iso(ts2))
            dfh.write(out + "\n")
            dfh.write("--- statvfs /data ---\n" + df + "\n")
            dfh.write("fill_finished=%s\n" % iso())
        probe_cmd = ("import urllib.request; "
                     "print(urllib.request.urlopen('http://node-exporter:%d/metrics', "
                     "timeout=5).read().decode())") % EXPORTER_PORT
        metrics = docker(["exec", "2936-node-exporter", "python", "-c", probe_cmd], check=False)
        with open(os.path.join(evidence, "disk-fill.log"), "a", encoding="utf-8") as dfh:
            dfh.write("--- /metrics (node_filesystem_*) ---\n")
            for line in metrics.splitlines():
                if "node_filesystem" in line:
                    dfh.write(line + "\n")
        fh.write(json.dumps({"action": "disk-full", "at": ts2, "iso": iso(ts2),
                             "detail": "容器内 /data scratch 卷写到 ENOSPC"}) + "\n")
        fh.flush()
        log.line("ACTION disk-full at %s (fill took %.1fs)" % (iso(ts2), time.time() - ts2))

    # 4) 等判定
    if not wait_marker("PROBE_DONE", args.timeout + 120):
        log.line("probe did not finish within budget")
    dump_logs(repo, evidence, log)

    summary_path = os.path.join(evidence, "trigger-summary.log")
    if os.path.exists(summary_path):
        with open(summary_path, "r", encoding="utf-8") as fh:
            print(fh.read())
    verification = os.path.join(evidence, "verification.json")
    passed = False
    if os.path.exists(verification):
        with open(verification, "r", encoding="utf-8") as fh:
            passed = bool(json.load(fh).get("passed"))

    log.line("run finished passed=%s" % passed)
    cleanup(args.keep, log, repo)
    return 0 if passed else 4


def dump_logs(repo, evidence, log):
    for name in ("2936-prometheus", "2936-alertmanager", "2936-probe",
                 "2936-silence-watch", "2936-webhook", "2936-node-exporter"):
        target = os.path.join(evidence, "container-%s.log" % name.replace("2936-", ""))
        try:
            cp = subprocess.run(["docker", "logs", "--tail", "400", name],
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
            with open(target, "w", encoding="utf-8", errors="replace") as fh:
                fh.write((cp.stdout or "") + "\n" + (cp.stderr or ""))
        except OSError as exc:
            log.line("dump %s failed: %s" % (name, exc))
    try:
        cp = subprocess.run(["docker", "ps", "-a", "--filter", "name=2936-",
                             "--format", "{{.Names}} {{.Status}}"],
                            capture_output=True, text=True, encoding="utf-8", errors="replace")
        with open(os.path.join(evidence, "docker-containers.log"), "w", encoding="utf-8") as fh:
            fh.write(cp.stdout)
        log.line("container status:\n" + cp.stdout)
    except OSError:
        pass


def cleanup(keep, log, repo):
    if keep:
        log.line("--keep: leaving stack running for inspection")
        return
    subprocess.run(["docker", "rm", "-f"] + CONTAINERS, capture_output=True, text=True, encoding="utf-8", errors="replace")
    subprocess.run(["docker", "network", "rm", NET], capture_output=True, text=True, encoding="utf-8", errors="replace")
    log.line("stack removed")


if __name__ == "__main__":
    raise SystemExit(main())
#!/usr/bin/env python3
"""把 ${VAR} 变量引用按环境变量渲染成运行时配置（相当于 envsubst，标准库实现）。

仓库里的 alerts/alertmanager.yml 与 docker/*.yml 只有 ${VAR} 变量引用，渲染产物
落在 runtime/（已 gitignore），因此仓库与镜像内都不存在明文地址与凭据。
缺少必需的变量时直接失败退出，绝不回落到可见的默认地址。

用法：
  python tools/render_config.py \
      --pair alerts/alertmanager.yml runtime/alertmanager.yml \
      --pair docker/prometheus.local.yml runtime/prometheus.yml \
      --secret ALERT_WEBHOOK_TOKEN:runtime/secrets/alert_webhook_token
"""
import argparse
import os
import re
import stat
import sys

VAR_REF = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")


def render(text: str, env: dict, used: set, missing: set) -> str:
    """逐行渲染；注释行（# 开头）原样保留，注释里的示例引用不会变成必需变量。"""
    def repl(match):
        name = match.group(1)
        if name in env and env[name] != "":
            used.add(name)
            return env[name]
        missing.add(name)
        return match.group(0)

    out = []
    for line in text.splitlines(True):
        if line.lstrip().startswith("#"):
            out.append(line)
        else:
            out.append(VAR_REF.sub(repl, line))
    return "".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description="render env variable references in config templates")
    ap.add_argument("--pair", nargs=2, action="append", metavar=("TEMPLATE", "OUTPUT"), required=True)
    ap.add_argument("--secret", action="append", default=[], metavar="VAR:PATH",
                    help="把变量值写入文件（权限 0600），供 Alertmanager credentials_file 使用")
    ap.add_argument("--check", action="store_true", help="只校验变量是否齐全，不写文件")
    args = ap.parse_args()

    env = dict(os.environ)
    used, missing = set(), set()
    rendered = []
    for template, output in args.pair:
        with open(template, "r", encoding="utf-8") as fh:
            text = fh.read()
        rendered.append((output, render(text, env, used, missing)))

    for spec in args.secret:
        if ":" not in spec:
            print("bad --secret spec, expected VAR:PATH", file=sys.stderr)
            return 2
        name, path = spec.split(":", 1)
        value = env.get(name)
        if not value:
            missing.add(name)
        else:
            used.add(name)
        if not args.check and value:
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(value.strip() + "\n")
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)

    if missing:
        print("missing environment variables: %s" % ", ".join(sorted(missing)), file=sys.stderr)
        return 1
    if args.check:
        print("checked %d template(s); variables resolved: %s" % (
            len(args.pair), ", ".join(sorted(used))))
        return 0
    for output, text in rendered:
        parent = os.path.dirname(os.path.abspath(output))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(output, "w", encoding="utf-8") as fh:
            fh.write(text)
        print("wrote %s (%d bytes)" % (output, len(text)))
    print("resolved variables: %s" % ", ".join(sorted(used)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
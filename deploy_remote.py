#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
远程部署与同步脚本（本地 Windows 使用系统 python + paramiko 运行）。
用法:
  python deploy_remote.py deploy [--sync-config]      # 上传代码到内网服务器（默认不覆盖线上账本和已存在的config）
  python deploy_remote.py init-secrets                # 首次初始化服务器 secrets.json（PushPlus token + 随机登录密码）
  python deploy_remote.py install-cron                # 备份并安装 crontab 标记块（保留服务器原有 crontab 任务）
  python deploy_remote.py start-web                   # 启动/守护 Web 服务
  python deploy_remote.py status                      # 查看服务器运行状态、端口与内网访问测试
  python deploy_remote.py run-tests                   # 在服务器上运行单元测试
  python deploy_remote.py setup-tencent-proxy         # 安全配置腾讯云 Nginx /dingtou/ 反代（带备份/检查/自动回滚）
  python deploy_remote.py verify-public               # 公网域名与生产回归验证

安全说明：
- 服务器 SSH 凭证运行时从环境变量或本地 .local/server.env 读取（已 gitignore）；
- 腾讯云密码运行时从本地 .local/tencent_ssh.local.json 读取；
- 本脚本不会把任何密码/token 写入服务器日志或上传到非 secrets.json 的文件。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import posixpath
import secrets as pysecrets
import stat
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from src.webapp import hash_password, make_password_entry

def get_remote_base() -> str:
    # 优先环境变量或 .local/server.env 中的 FUND_REMOTE_DIR，默认通用部署目录
    local_env = {}
    env_file = os.environ.get("FUND_SERVER_ENV", os.path.join(ROOT, ".local", "server.env"))
    if os.path.exists(env_file):
        with open(env_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    local_env[k.strip()] = v.strip().strip("'").strip('"')
    return os.environ.get("FUND_REMOTE_DIR") or local_env.get("FUND_REMOTE_DIR") or "/opt/fund-dingtou"
# 本地私密配置文件（已在 .gitignore 忽略，切勿提交到仓库）：
# 可用环境变量 FUND_SERVER_ENV 指定其他路径，默认读取项目 .local/server.env
DEPLOY_ENV_PATH = os.environ.get("FUND_SERVER_ENV", os.path.join(ROOT, ".local", "server.env"))
LOCAL_SECRETS_DIR = os.path.join(ROOT, ".local")
LOCAL_SECRETS_FILE = os.path.join(LOCAL_SECRETS_DIR, "secrets.local.json")
LOCAL_TENCENT_FILE = os.path.join(LOCAL_SECRETS_DIR, "tencent_ssh.local.json")

CRON_START = "# >>> fund-4pct-dingtou >>>"
CRON_END = "# <<< fund-4pct-dingtou <<<"


def load_inner_ssh_creds():
    env = dict(os.environ)
    if os.path.exists(DEPLOY_ENV_PATH):
        with open(DEPLOY_ENV_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("'").strip('"')
    missing = [k for k in ("DEPLOY_HOST", "DEPLOY_USER", "DEPLOY_PASS") if not env.get(k)]
    if missing:
        raise RuntimeError(f"缺少服务器连接配置 {missing}，请设置环境变量或在 {DEPLOY_ENV_PATH} 中配置 DEPLOY_HOST/DEPLOY_USER/DEPLOY_PASS")
    return env["DEPLOY_HOST"], env["DEPLOY_USER"], env["DEPLOY_PASS"]


def load_tencent_creds():
    with open(LOCAL_TENCENT_FILE, "r", encoding="utf-8") as f:
        d = json.load(f)
    return d["host"], d["user"], d["password"]


def ssh_connect(host, user, pw):
    import paramiko
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    cli.connect(host, port=22, username=user, password=pw, timeout=15, allow_agent=False, look_for_keys=False)
    return cli


def run_ssh(cli, cmd, timeout=120, check=True):
    stdin, stdout, stderr = cli.exec_command(cmd, timeout=timeout)
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    code = stdout.channel.recv_exit_status()
    if check and code != 0:
        raise RuntimeError(f"远程命令失败 (exit={code}): {cmd}\nstdout:\n{out}\nstderr:\n{err}")
    return code, out, err


def sftp_mkdirs(sftp, remote_dir):
    parts = remote_dir.strip("/").split("/")
    cur = ""
    for p in parts:
        cur += "/" + p
        try:
            sftp.stat(cur)
        except IOError:
            sftp.mkdir(cur)


def upload_file(sftp, local_path, remote_path, mode=None):
    # 对文本文件统一转为 LF 行尾，避免 Windows CRLF 导致服务器 shell/python 问题
    if local_path.endswith((".py", ".sh", ".html", ".js", ".css")):
        with open(local_path, "rb") as f:
            raw = f.read().replace(b"\r\n", b"\n")
        with sftp.open(remote_path, "w") as rf:
            rf.write(raw)
    else:
        sftp.put(local_path, remote_path)
    if mode is not None:
        sftp.chmod(remote_path, mode)


def get_or_create_local_secrets():
    os.makedirs(LOCAL_SECRETS_DIR, exist_ok=True)
    data = {}
    if os.path.exists(LOCAL_SECRETS_FILE):
        with open(LOCAL_SECRETS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    if not data.get("pushplus_token"):
        # 优先从环境变量读取，否则保持空值，由用户在网页端或本地 .local/secrets.local.json 填入
        data["pushplus_token"] = os.environ.get("PUSHPLUS_TOKEN", "")
    if not data.get("initial_password"):
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
        data["initial_password"] = "".join(pysecrets.choice(alphabet) for _ in range(12))
    with open(LOCAL_SECRETS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return data


def build_crontab_block(check_time: str = "14:30") -> str:
    REMOTE_BASE = get_remote_base()
    hh, mm = check_time.split(":")
    cron_lines = [
        CRON_START,
        f"{int(mm):02d} {int(hh):02d} * * 1-5 cd {REMOTE_BASE} && /usr/bin/python3 -m src.run_check --mode auto >> logs/check.log 2>&1",
        f"30 21 * * 1-5 cd {REMOTE_BASE} && /usr/bin/python3 -m src.run_check --settle-only >> logs/settle.log 2>&1",
        f"@reboot cd {REMOTE_BASE} && /bin/bash src/web_guard.sh start >/dev/null 2>&1",
        f"*/5 * * * * cd {REMOTE_BASE} && /bin/bash src/web_guard.sh ensure >/dev/null 2>&1",
        CRON_END,
    ]
    return "\n".join(cron_lines)


def deploy(sync_config=False):
    REMOTE_BASE = get_remote_base()
    host, user, pw = load_inner_ssh_creds()
    cli = ssh_connect(host, user, pw)
    sftp = cli.open_sftp()
    try:
        run_ssh(cli, f"mkdir -p {REMOTE_BASE}/data/backups {REMOTE_BASE}/logs {REMOTE_BASE}/reports")
        # 上传 src 下所有代码与静态文件（排除 __pycache__）
        uploaded = 0
        for dirpath, dirnames, filenames in os.walk(os.path.join(ROOT, "src")):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            rel_dir = os.path.relpath(dirpath, ROOT).replace("\\", "/")
            rdir = posixpath.join(REMOTE_BASE, rel_dir)
            sftp_mkdirs(sftp, rdir)
            for fn in filenames:
                if fn.endswith((".pyc", ".tmp")):
                    continue
                lp = os.path.join(dirpath, fn)
                rp = posixpath.join(rdir, fn)
                upload_file(sftp, lp, rp, 0o755 if fn.endswith(".sh") else 0o644)
                uploaded += 1
        # 上传测试到服务器 tests/ 用于服务器端验证
        tdir = posixpath.join(REMOTE_BASE, "tests")
        sftp_mkdirs(sftp, tdir)
        for fn in os.listdir(os.path.join(ROOT, "tests")):
            if fn.endswith(".py"):
                upload_file(sftp, os.path.join(ROOT, "tests", fn), posixpath.join(tdir, fn), 0o644)

        # config.json：首次上传，已存在且未指定 --sync-config 则跳过保留线上设置
        rc, out, _ = run_ssh(cli, f"test -f {REMOTE_BASE}/config.json && echo EXISTS || echo MISSING")
        has_cfg = "EXISTS" in out
        if not has_cfg or sync_config:
            upload_file(sftp, os.path.join(ROOT, "config.json"), posixpath.join(REMOTE_BASE, "config.json"), 0o644)
            print(f"[内网] 已上传 config.json ({'覆盖更新' if has_cfg else '首次写入'})")
        else:
            print("[内网] config.json 线上已存在，保留线上配置（如需覆盖请加 --sync-config）")
        print(f"[内网] 代码上传完成，共 {uploaded} 个文件到 {REMOTE_BASE}")
    finally:
        sftp.close()
        cli.close()


def init_secrets(force=False):
    REMOTE_BASE = get_remote_base()
    host, user, pw = load_inner_ssh_creds()
    local_s = get_or_create_local_secrets()
    cli = ssh_connect(host, user, pw)
    try:
        rc, out, _ = run_ssh(cli, f"test -f {REMOTE_BASE}/secrets.json && echo EXISTS || echo MISSING")
        if "EXISTS" in out and not force:
            print("[内网] secrets.json 已存在，保留不覆盖")
            return
        pw_plain = local_s["initial_password"]
        salt, ph = make_password_entry(pw_plain)
        secrets_payload = {
            "pushplus_token": local_s["pushplus_token"],
            "password_salt": salt,
            "password_hash": ph,
            "session_secret": pysecrets.token_hex(32),
        }
        import io
        content = json.dumps(secrets_payload, ensure_ascii=False, indent=2)
        sftp = cli.open_sftp()
        try:
            with sftp.open(posixpath.join(REMOTE_BASE, "secrets.json"), "w") as rf:
                rf.write(content.encode("utf-8"))
            sftp.chmod(posixpath.join(REMOTE_BASE, "secrets.json"), 0o600)
        finally:
            sftp.close()
        print(f"[内网] secrets.json 已生成（权限 0600），PushPlus token 已写入")
        print(f"[内网] 初始 Web 登录密码已保存到本地 .local/secrets.local.json")
    finally:
        cli.close()


def install_cron():
    REMOTE_BASE = get_remote_base()
    host, user, pw = load_inner_ssh_creds()
    cfg_path = os.path.join(ROOT, "config.json")
    check_time = "14:30"
    if os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            check_time = json.load(f).get("check_time", "14:30")
    cli = ssh_connect(host, user, pw)
    try:
        rc, old_cron, _ = run_ssh(cli, "crontab -l 2>/dev/null || true")
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        # 备份原 crontab 到服务器备份目录
        sftp = cli.open_sftp()
        try:
            bak_p = posixpath.join(REMOTE_BASE, f"data/backups/crontab_{ts}.bak")
            with sftp.open(bak_p, "w") as bf:
                bf.write(old_cron.encode("utf-8"))
        finally:
            sftp.close()

        # 去除旧标记块（若有）
        lines = old_cron.splitlines()
        filtered = []
        in_block = False
        for line in lines:
            if line.strip() == CRON_START:
                in_block = True
                continue
            if line.strip() == CRON_END:
                in_block = False
                continue
            if not in_block:
                filtered.append(line)
        while filtered and filtered[-1].strip() == "":
            filtered.pop()
        new_cron = "\n".join(filtered) + "\n\n" + build_crontab_block(check_time) + "\n"
        # 安全写入 crontab：通过 SFTP 上传临时文件，再 crontab 文件路径
        tmp_remote = posixpath.join(REMOTE_BASE, "data", f"crontab_new_{ts}.txt")
        sftp = cli.open_sftp()
        try:
            with sftp.open(tmp_remote, "w") as tf:
                tf.write(new_cron.encode("utf-8"))
        finally:
            sftp.close()
        run_ssh(cli, f"crontab {tmp_remote}")
        run_ssh(cli, f"rm -f {tmp_remote}")
        rc, check_out, _ = run_ssh(cli, "crontab -l")
        assert "0 2 * * *" in check_out and "backup.sh" in check_out, "服务器原有原数据库备份 crontab 丢失！"
        assert CRON_START in check_out, "定投 crontab 标记块未写入！"
        print("[内网] crontab 安装成功，服务器原有原有备份任务完好保留。当前 crontab：")
        print(check_out)
    finally:
        cli.close()


def start_web():
    REMOTE_BASE = get_remote_base()
    host, user, pw = load_inner_ssh_creds()
    cli = ssh_connect(host, user, pw)
    try:
        run_ssh(cli, f"chmod +x {REMOTE_BASE}/src/web_guard.sh && dos2unix -q {REMOTE_BASE}/src/web_guard.sh 2>/dev/null || true")
        run_ssh(cli, f"bash {REMOTE_BASE}/src/web_guard.sh start")
        time.sleep(2)
        code, out, err = run_ssh(cli, f"bash {REMOTE_BASE}/src/web_guard.sh status && curl -s -o /dev/null -w '%{{http_code}}' http://127.0.0.1:18080/ && echo '' && pgrep -af 'src.webapp'")
        print("[内网] Web 服务状态：")
        print(out)
    finally:
        cli.close()


def status():
    REMOTE_BASE = get_remote_base()
    host, user, pw = load_inner_ssh_creds()
    cli = ssh_connect(host, user, pw)
    try:
        code, out, _ = run_ssh(cli, f"cd {REMOTE_BASE} && bash src/web_guard.sh status || true; pgrep -af 'src.webapp' || true; curl -s -o /dev/null -w 'inner_http=%{{http_code}}\\n' http://127.0.0.1:18080/ ; ls -la {REMOTE_BASE}/secrets.json; crontab -l")
        print(out)
    finally:
        cli.close()


def run_tests():
    REMOTE_BASE = get_remote_base()
    host, user, pw = load_inner_ssh_creds()
    cli = ssh_connect(host, user, pw)
    try:
        # 服务器上跑核心与账本单测（web测试无需网络或 crontab，纯本地，也可跑）
        code, out, err = run_ssh(cli, f"cd {REMOTE_BASE} && /usr/bin/python3 -m unittest discover -s tests -v", timeout=120, check=False)
        print(out)
        print(err[-3000:] if len(err) > 3000 else err)
        if code != 0:
            raise RuntimeError("服务器单元测试未全部通过")
    finally:
        cli.close()


def load_tencent_options():
    opts = {}
    if os.path.exists(LOCAL_TENCENT_FILE):
        with open(LOCAL_TENCENT_FILE, "r", encoding="utf-8") as f:
            opts = json.load(f)
    for env_k, opt_k in (("TENCENT_NGINX_CONTAINER", "container"), ("TENCENT_CONF_PATH", "conf_path"), ("PUBLIC_BASE_URL", "public_base_url")):
        if os.environ.get(env_k):
            opts[opt_k] = os.environ[env_k]
    return opts


def setup_tencent_proxy():
    """安全配置目标 Nginx 容器的 location /dingtou/ 反代，带备份、语法检查、失败回滚、原地写保护 inode。"""
    host, user, pw = load_tencent_creds()
    opts = load_tencent_options()
    cli = ssh_connect(host, user, pw)
    conf_path = opts.get("conf_path") or "/etc/nginx/conf/nginx.conf"
    container = opts.get("container") or "nginx"
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    bak_path = f"/opt/nginx/conf/nginx.conf.bak_fund_{ts}"

    try:
        # 1. 基线检查：确认容器在跑、nginx -t 当前正常
        code, base_out, _ = run_ssh(cli, f"docker ps --format '{{{{.Names}}}}' | grep -x {container} && docker exec {container} nginx -t", timeout=20)
        print("[腾讯云] 当前 nginx 状态正常：", base_out.strip())

        # 2. 读取原配置
        rc, conf_text, _ = run_ssh(cli, f"cat {conf_path}", timeout=15)
        # 注意：run_ssh 的 stdout 经 decode 可能精确还原，但更稳妥用 SFTP 二进制下载原文件字节
        sftp = cli.open_sftp()
        try:
            with sftp.open(conf_path, "rb") as rf:
                raw_bytes = rf.read()
        finally:
            sftp.close()

        if b"location /dingtou/" in raw_bytes or b"location /dingtou" in raw_bytes:
            print("[腾讯云] 检测到已存在 location /dingtou 配置，跳过插入（如需更新请先手动确认）")
        else:
            # 找插入锚点：优先 location /pingyan/ 之前，其次 listen 443 或 location / 之前
            text = raw_bytes.decode("utf-8")
            newline = "\r\n" if "\r\n" in text else "\n"
            anchor_candidates = ["location /pingyan/", "location /conManage/", "location / {", "location /"]
            idx = -1
            for a in anchor_candidates:
                i = text.find(a)
                if i >= 0:
                    # 定位到该行行首
                    line_start = text.rfind("\n", 0, i) + 1
                    idx = line_start
                    break
            if idx < 0:
                raise RuntimeError("未找到安全的 location 插入锚点，放弃自动修改腾讯云 nginx 配置")

            proxy_target = opts.get("proxy_pass_url") or os.environ.get("PROXY_PASS_URL") or "http://127.0.0.1:18080"
            block = (
                f"        location /dingtou/ {{{newline}"
                f"            proxy_pass {proxy_target};{newline}"
                f"            proxy_set_header Host $host;{newline}"
                f"            proxy_set_header X-Real-IP $remote_addr;{newline}"
                f"            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;{newline}"
                f"            proxy_set_header X-Forwarded-Proto $scheme;{newline}"
                f"            proxy_read_timeout 60s;{newline}"
                f"        }}{newline}"
                f"{newline}"
            )
            new_text = text[:idx] + block + text[idx:]
            assert new_text[:idx] == text[:idx]
            assert new_text[idx + len(block):] == text[idx:]
            new_bytes = new_text.encode("utf-8")
            assert len(new_bytes) > len(raw_bytes)

            # 3. 备份原文件到独立文件名
            run_ssh(cli, f"cp -p {conf_path} {bak_path}")
            print(f"[腾讯云] 原配置已备份到 {bak_path}")

            # 4. 上传临时文件后【原地 cat 覆盖】（保护单文件 bind mount 的 inode 不变！）
            tmp_remote = f"/opt/nginx/conf/.nginx.conf.fundtmp_{ts}"
            sftp = cli.open_sftp()
            try:
                with sftp.open(tmp_remote, "wb") as tf:
                    tf.write(new_bytes)
                sftp.chmod(tmp_remote, 0o644)
            finally:
                sftp.close()
            run_ssh(cli, f"cat {tmp_remote} > {conf_path} && rm -f {tmp_remote}")

            # 5. 语法检查与 reload，失败自动回滚
            code, t_out, t_err = run_ssh(cli, f"docker exec {container} nginx -t", timeout=20, check=False)
            if code != 0:
                print(f"[腾讯云] nginx -t 失败！立即回滚原配置...\n{t_out}\n{t_err}")
                run_ssh(cli, f"cat {bak_path} > {conf_path}")
                run_ssh(cli, f"docker exec {container} nginx -t", timeout=20)
                raise RuntimeError("腾讯云 nginx 新配置语法错误，已自动回滚原配置")

            run_ssh(cli, f"docker exec {container} nginx -s reload", timeout=20)
            time.sleep(2)
            print("[腾讯云] 新配置 nginx -t 通过并已平滑 reload（nginx -s reload）")
    finally:
        cli.close()


def verify_public(base_url: str = ""):
    import urllib.request
    import ssl
    b = (base_url or load_tencent_options().get("public_base_url") or "http://127.0.0.1:18080").rstrip("/")
    # 若传入的是主域名，则验证其 /dingtou/ 子路径；若带完整路径则直接使用
    root = b if b.endswith("/dingtou") else (b + "/dingtou")
    urls = [
        root + "/",
        root + "/api/overview",
        root + "/app.js",
        b + "/",
    ]
    for u in urls:
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read(200)
                print(f"[外网] {u} -> HTTP {resp.status}, 预览: {body[:80]!r}")
        except urllib.error.HTTPError as e:
            print(f"[外网] {u} -> HTTP {e.code} (预期内 401 为鉴权保护生效)" if e.code == 401 else f"[外网] {u} -> HTTP 错误 {e.code}")
        except Exception as e:
            print(f"[外网] {u} -> 请求异常: {e}")


def main():
    p = argparse.ArgumentParser(description="定投系统远程部署工具")
    p.add_argument("cmd", choices=["deploy", "init-secrets", "install-cron", "start-web", "status", "run-tests", "setup-tencent-proxy", "verify-public"])
    p.add_argument("--sync-config", action="store_true")
    p.add_argument("--force", action="store_true")
    args = p.parse_args()

    if args.cmd == "deploy":
        deploy(sync_config=args.sync_config)
    elif args.cmd == "init-secrets":
        init_secrets(force=args.force)
    elif args.cmd == "install-cron":
        install_cron()
    elif args.cmd == "start-web":
        start_web()
    elif args.cmd == "status":
        status()
    elif args.cmd == "run-tests":
        run_tests()
    elif args.cmd == "setup-tencent-proxy":
        setup_tencent_proxy()
    elif args.cmd == "verify-public":
        verify_public(os.environ.get("PUBLIC_BASE_URL", ""))


if __name__ == "__main__":
    main()

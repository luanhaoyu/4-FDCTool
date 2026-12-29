#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
跨平台本地服务统一入口（Windows / macOS / Linux / Docker 通用，纯标准库零第三方依赖）：

    python run_local.py                          # 默认监听 127.0.0.1:18080，启动内置定时调度器
    python run_local.py --host 0.0.0.0 --port 8080
    python run_local.py --base-dir /path/to/data_dir   # 指定存放 config.json / data / secrets.json 的目录

支持环境变量（优先级高于本地文件，适合 Docker 传入）：
  PUSHPLUS_TOKEN         PushPlus 推送 token（无需实名外的配置，实名由 PushPlus 平台决定）
  FUND_ADMIN_PASSWORD    首次启动时使用的初始登录密码（不设则自动生成随机密码打印在控制台）
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.webapp import main as web_main


if __name__ == "__main__":
    # 默认参数：base-dir = 项目根目录、host = 127.0.0.1、port = 18080
    argv = list(sys.argv[1:])
    if "--base-dir" not in argv:
        argv += ["--base-dir", ROOT]
    if "--host" not in argv:
        argv += ["--host", os.environ.get("FUND_HOST", "127.0.0.1")]
    if "--port" not in argv:
        argv += ["--port", os.environ.get("FUND_PORT", "18080")]
    raise SystemExit(web_main(argv))

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""install_plugin.py — 可选辅助脚本：将 AGY QQ Bot 注册为全局 Antigravity 插件

注：本项目作为独立 Web 应用（python3 run_web.py）开箱即用，无需安装为插件；
若在 Antigravity 中将本目录设为活跃工作区，.agents/plugins/agy-qq-bot 也会被自动发现。
仅当你希望在任意其他工作区中全局使用本插件时，运行：
  python3 install_plugin.py
"""

import json
import os
import pathlib
import shutil


def main():
    repo_root = pathlib.Path(__file__).resolve().parent
    src_plugin = repo_root / ".agents" / "plugins" / "agy-qq-bot"
    dst_plugin = pathlib.Path.home() / ".gemini" / "config" / "plugins" / "agy-qq-bot"

    dst_plugin.mkdir(parents=True, exist_ok=True)
    for sub in ("plugin.json", "skills", "rules", "assets"):
        s = src_plugin / sub
        d = dst_plugin / sub
        if s.is_dir():
            if d.exists():
                shutil.rmtree(d)
            shutil.copytree(s, d)
        elif s.is_file():
            shutil.copy2(s, d)

    mcp_cfg = {
        "mcpServers": {
            "bot": {
                "command": "python3",
                "args": [str(repo_root / "scripts" / "qq_mcp_server.py")],
            }
        }
    }
    (dst_plugin / "mcp_config.json").write_text(
        json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("已安装全局 Antigravity 插件至：%s" % dst_plugin)


if __name__ == "__main__":
    main()

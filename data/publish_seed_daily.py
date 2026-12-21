# -*- coding: utf-8 -*-
"""每日种子包发布（2026-12-22，供 21:00 自动化在 NEED_PUSH=1 时调用）。

把 refresh_seed_daily.py 重建的种子包：
  1. 提交到主仓（config/data/seed 的新 zip）
  2. 用 mirror.py 同步到部署仓 → 提交 → push 到 ModelScope
  3. 触发云端重建（让新种子包进入容器；下次启动恢复时用最新数据）

token 从部署仓 git remote URL 内嵌的 oauth2:ms-xxx 提取，不硬编码。

用法：
  python -m data.publish_seed_daily            # 提交+推送+重建
  python -m data.publish_seed_daily --no-deploy  # 只推送不重建
"""
import sys
import os
import re
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = Path("C:/Users/张文颖/AppData/Local/Temp/msdeploy")
MIRROR = Path("C:/Users/张文颖/AppData/Local/Temp/mirror.py")
STUDIO = "zhangxiaofendou/zhangxiaofendou"


def run(cmd, cwd, capture=True):
    r = subprocess.run(cmd, cwd=str(cwd), shell=True, capture_output=capture,
                       text=True, encoding="utf-8", errors="replace")
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def main():
    no_deploy = "--no-deploy" in sys.argv
    # 1) 主仓提交种子包（先判断暂存区是否有变化，避免误报"提交完成"）
    run('git add data/seed/stock_data_part*.zip', ROOT)
    code, staged = run('git diff --cached --name-only', ROOT)
    if not staged.strip():
        print("主仓种子包无变化，跳过")
        return 0
    run('git commit -m "每日种子包保鲜(自动)"', ROOT)
    print("主仓提交完成")

    # 2) 同步到部署仓
    if not DEPLOY_DIR.exists() or not MIRROR.exists():
        print("部署仓/mirror.py 缺失，跳过发布")
        return 1
    py = sys.executable
    run('git fetch origin master && git reset -q origin/master', DEPLOY_DIR)
    run(f'"{py}" "{MIRROR}"', DEPLOY_DIR, capture=False)
    # 只提交种子包（避免带入无关临时文件）
    run('git add data/seed/stock_data_part*.zip', DEPLOY_DIR)
    _, staged2 = run('git diff --cached --name-only', DEPLOY_DIR)
    if staged2.strip():
        run('git commit -m "每日种子包保鲜(自动)"', DEPLOY_DIR)
    code, out = run('git push origin master', DEPLOY_DIR)
    if code != 0:
        print(f"推送失败: {out[:200]}")
        return 1
    print("部署仓推送完成")

    # 3) 触发重建
    if no_deploy:
        print("已跳过重建（--no-deploy）")
        return 0
    _, url = run('git remote get-url origin', DEPLOY_DIR)
    m = re.search(r"oauth2:(ms-[^@]+)@", url)
    if not m:
        print("无法从 remote 提取 token，跳过重建")
        return 1
    token = m.group(1)
    deploy_url = f"https://www.modelscope.cn/openapi/v1/studios/{STUDIO}/deploy"
    code, out = run(f'curl -s -m 60 -X POST -H "Authorization: Bearer {token}" "{deploy_url}"',
                    DEPLOY_DIR)
    print(f"重建触发: {out[:120]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

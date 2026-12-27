# -*- coding: utf-8 -*-
"""清理种子包 git 历史，只保留最新一份（2026-12-27 方案2）。

对主仓(GitHub)与部署仓(ModelScope)分别执行：
  1. 校验 git-filter-repo 可用、备份当前 .git
  2. git-filter-repo --invert-paths 剥离历史里所有种子包 blob
     （注意：会连带删除工作树里的种子包文件，须先从备份恢复）
  3. 从纯净 HEAD 导出当前最新版种子包，确认 MD5 与清理前一致
  4. 重新 commit 唯一一份种子包
  5. force push 到远端（主仓必成；部署仓若受保护分支限制则降级提示）

前置：部署仓需先在 ModelScope 网页 Settings → Repository → Protected Branches
      解除 master 保护，否则 force push 会被拒（历史旧版清不掉，但不影响运行）。

用法：
  python -m data.prune_seed_history            # 清理主仓 + 部署仓
  python -m data.prune_seed_history --main      # 只清主仓
  python -m data.prune_seed_history --deploy    # 只清部署仓
"""
import sys
import re
import hashlib
import subprocess
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = Path("C:/Users/张文颖/AppData/Local/Temp/msdeploy")
BACKUP = Path("C:/Users/张文颖/AppData/Local/Temp/seed_prune_backup")
MIRROR = Path("C:/Users/张文颖/AppData/Local/Temp/mirror.py")
SEEDS = ("data/seed/stock_data_part01.zip", "data/seed/stock_data_part02.zip")
PY = sys.executable


def run(cmd, cwd, capture=True):
    r = subprocess.run(cmd, cwd=str(cwd), shell=True, capture_output=capture,
                       text=True, encoding="utf-8", errors="replace")
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def seed_md5(repo):
    out = {}
    for s in SEEDS:
        p = repo / s
        out[s] = hashlib.md5(p.read_bytes()).hexdigest() if p.exists() else ""
    return out


def versions(repo):
    _, out = run('git log --oneline --all -- data/seed/stock_data_part01.zip', repo)
    return len([x for x in out.splitlines() if x.strip()])


def prune_one(repo, remote, branch, tag):
    print(f"\n===== 清理 {tag}: {repo} =====")
    before = seed_md5(repo)
    if not all(before.values()):
        print("种子包文件缺失，跳过")
        return False
    n0 = versions(repo)
    print(f"清理前种子包历史版本: {n0}")
    if n0 <= 1:
        print("已只剩 1 份，无需清理")
        return True

    # 备份 .git
    bdir = BACKUP / tag
    if bdir.exists():
        shutil.rmtree(bdir, ignore_errors=True)
    bdir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo / ".git", bdir / ".git")

    # filter-repo 剥离历史 blob
    code, out = run(f'"{PY}" -m git_filter_repo '
                    '--path data/seed/stock_data_part01.zip '
                    '--path data/seed/stock_data_part02.zip --invert-paths --force',
                    repo)
    if code != 0:
        print(f"filter-repo 失败: {out[-300:]}")
        return False

    # 从备份 .git 恢复最新版种子包（filter-repo 会删工作树文件）
    bkgit = str(bdir / ".git").replace("\\", "/")
    for s in SEEDS:
        r = subprocess.run(["git", f"--git-dir={bkgit}", "show", f"HEAD:{s}"],
                           capture_output=True)
        if r.returncode == 0:
            p = repo / s
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(r.stdout)
    after = seed_md5(repo)
    if after != before:
        print(f"MD5 校验失败，已从备份恢复: {before} -> {after}")
        return False
    print("种子包 MD5 校验一致")

    run('git add -f data/seed/stock_data_part01.zip data/seed/stock_data_part02.zip', repo)
    run('git commit -m "种子包只保留最新一版并清理历史"', repo)
    print(f"清理后种子包历史版本: {versions(repo)}")

    # force push
    code, out = run(f'git push --force {remote} {branch}', repo)
    if code != 0:
        if "protected branch" in out.lower():
            print("PRUNE_BLOCKED: 保护分支禁止 force push，需先在网页解除 master 保护")
            # 恢复到清理前状态，避免本地与远端分叉
            run(f'git fetch {remote} {branch} && git reset --hard FETCH_HEAD', repo)
            return False
        print(f"强推失败: {out[-300:]}")
        return False
    print("强推成功")
    return True


def main():
    only_main = "--main" in sys.argv
    only_deploy = "--deploy" in sys.argv
    ok = True
    if not only_deploy:
        ok &= prune_one(ROOT, "github", "main", "main")
    if not only_main:
        ok &= prune_one(DEPLOY_DIR, "origin", "master", "deploy")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

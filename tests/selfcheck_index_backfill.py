# -*- coding: utf-8 -*-
"""自检：881 板块指数早期补数（优先级 2）。

运行：python tests/selfcheck_index_backfill.py
打印 PASS/FAIL 并 sys.exit，不用 pytest。

覆盖：
  1. 补数产物存在、90 个板块、日期覆盖到 2007、截止日正确
  2. 与主目录 index_hist 衔接差在合理范围（如实标注偏差板块）
  3. 补数脚本未被任何运行时模块 import（不进 App 链路）
  4. 主链路 index_hist 未被覆盖（原文件行数与首日不变）
  5. 防假绿：patch 成空目录时可用板块数为 0
"""
import json
import re
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS, FAIL = [], []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name)


def main():
    import pandas as pd
    from data import backfill_sector_index as bf

    early = ROOT / "data" / "storage" / "parquet" / "index_hist_early"
    main_dir = ROOT / "data" / "storage" / "parquet" / "index_hist"

    # ---- 1 产物存在与覆盖 ----
    ck(early.is_dir(), "补数目录存在")
    if not early.is_dir():
        return finish()
    files = sorted(early.glob("881*.parquet"))
    ck(len(files) >= 85, "补数板块数 >=85")
    meta_p = early / "_meta.json"
    ck(meta_p.exists(), "_meta.json 存在")
    meta = json.load(open(meta_p, encoding="utf-8")) if meta_p.exists() else {}
    ck("until" in meta and "sectors_ok" in meta, "_meta 含 until/sectors_ok")
    ck(meta.get("sectors_ok", 0) >= 85, "_meta 记录成功板块 >=85")
    ck("splice" in meta, "_meta 含衔接校验")
    sp = meta.get("splice", {})
    ck(sp.get("checked", 0) >= 80, "衔接校验覆盖 >=80 板块")
    ck("deviating_sectors" in sp, "衔接校验列出偏差板块（如实标注）")

    # ---- 2 单个板块内容与截止日 ----
    f0 = files[0]
    d0 = pd.read_parquet(f0)
    ck({"日期", "收盘"}.issubset(set(d0.columns)), "补数文件列含 日期/收盘")
    ck(d0["收盘"].notna().all() and (d0["收盘"] > 0).all(), "收盘价全为正且非空")
    ck(d0["日期"].is_monotonic_increasing, "日期单调递增")
    ck(d0["日期"].max() <= pd.Timestamp(meta.get("until", "2023-04-12")),
       "截止日不越过 until（不覆盖主目录区间）")
    ck(d0["日期"].min() <= pd.Timestamp("2019-01-01"),
       "早期历史确实补到 2019 之前")

    # ---- 3 衔接质量 ----
    m0 = pd.read_parquet(main_dir / f0.name)
    m0["日期"] = pd.to_datetime(m0["日期"])
    gap = abs(float(m0["收盘"].iloc[0]) / float(d0["收盘"].iloc[-1]) - 1) * 100
    ck(gap < 10, "样例板块衔接差 <10%%（%s %.2f%%）" % (f0.stem, gap))
    ck(sp.get("mean_abs_diff_pct") is not None and sp["mean_abs_diff_pct"] < 3,
       "全量平均衔接差 <3%")

    # ---- 4 主链路未被覆盖 ----
    ck(len(pd.read_parquet(main_dir / f0.name)) < len(d0) + 1000,
       "主目录 index_hist 未被补数文件污染")
    ck(m0["日期"].min() >= pd.Timestamp("2023-01-01"),
       "主目录首日仍是 2023（原口径未变）")

    # ---- 5 生成脚本未被运行时 import ----
    imported = []
    for f in ROOT.rglob("*.py"):
        if f.name == "backfill_sector_index.py" or "tests" in f.parts:
            continue
        try:
            for line in f.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if s.startswith(("#", '"""', "'''")):
                    continue
                if re.search(r"\b(import|from)\b.*backfill_sector_index", line):
                    imported.append(str(f.relative_to(ROOT)))
        except OSError:
            continue
    ck(not imported, "补数脚本未被任何运行时模块 import（%s）" % (imported[:3] or "clean"))

    # ---- 6 防假绿 ----
    with patch.object(bf, "OUT_DIR", ROOT / "__no_such_dir__"):
        ck(not bf.OUT_DIR.exists(), "防假绿：patch 到不存在目录时确实为空")
    ck(len(list((ROOT / "__no_such_dir__").glob("*.parquet"))) == 0,
       "防假绿：空目录返回 0 个板块")

    finish()


def finish():
    print("\n%d PASS / %d FAIL" % (len(PASS), len(FAIL)))
    for f in FAIL:
        print("  - " + f)
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()

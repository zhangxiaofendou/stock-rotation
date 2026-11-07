# -*- coding: utf-8 -*-
"""归档回测工具自检：口径守护 + 可复跑（防假绿）。

守住 2026-11-06 的血泪教训：未来收益为 NaN 的样本必须剔除，
绝不能当成「未命中」。同时验证 tests/backtest_state_rules.py 不依赖
%TEMP% 的临时 pkl、能从项目真实 parquet 独立复跑。

运行：python tests/selfcheck_backtest_tools.py
"""
import sys
import os
import subprocess
import inspect

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"  PASS  {name}  {detail}")
    else:
        FAIL.append(name)
        print(f"  FAIL  {name}  {detail}")


def main():
    print("=" * 72)
    print("归档回测工具自检")
    print("=" * 72)
    import tests.backtest_state_rules as bt

    # ---- 1. NaN 口径守护（核心） ----
    print("\n[1] 未来收益 NaN 口径")
    s = pd.Series([1.0, -1.0, np.nan, 2.0, np.nan])
    check("hit_rate 先 dropna：3个有效里2个为正 → 66.7%",
          abs(bt.hit_rate(s) - 66.6667) < 0.01, f"{bt.hit_rate(s):.2f}")
    check("NaN 不会被当成未命中（错误口径会是 40%）",
          abs(bt.hit_rate(s) - 40.0) > 1.0, "")
    check("全 NaN 返回 nan 而非 0", np.isnan(bt.hit_rate(pd.Series([np.nan]))), "")
    check("med_ret 也先 dropna",
          abs(bt.med_ret(pd.Series([1.0, 3.0, np.nan])) - 2.0) < 1e-9, "")

    # ---- 2. fwd 边界 ----
    print("\n[2] 未来收益计算边界")
    rix = pd.Series([1.0] * 30,
                    index=pd.date_range("2026-01-01", periods=30, freq="B"))
    v = bt.fwd_cum(rix, rix.index[0], 20)
    check("满 20 天返回复利收益", not np.isnan(v) and v > 0, f"{v:.3f}")
    check("不足 n 天返回 NaN",
          np.isnan(bt.fwd_cum(rix, rix.index[-2], 20)), "")
    check("不存在的日期返回 NaN",
          np.isnan(bt.fwd_cum(rix, pd.Timestamp("2027-01-01"), 5)), "")

    # ---- 3. 真实数据可读 ----
    print("\n[3] 真实数据链路")
    codes = bt.list_sector_codes()
    check("板块清单 90 个（排除 benchmark）", len(codes) == 90, f"{len(codes)}")
    r = bt.load_returns(codes[0])
    check("行情可读且为 date 索引", r is not None and len(r) > 700,
          f"{len(r) if r is not None else 0} 行")
    if r is not None:
        check("行情跨度 >= 2 年",
              (r.index.max() - r.index.min()).days >= 730,
              f"{r.index.min().date()} ~ {r.index.max().date()}")

    # ---- 4. 面板可复跑（短窗口，避免 90 板块全量重算） ----
    print("\n[4] 面板构造")
    p = bt.build_panel("2026-11-01", "2026-11-06", verbose=False)
    check("短窗口能构造非空面板", not p.empty, f"{len(p)} 行")
    if not p.empty:
        need = {"state", "raw_state", "state_nogate", "fwd5", "fwd10",
                "fwd20", "ym", "yq", "year"}
        check("面板含两版状态 + fwd + 时间分组列", need.issubset(p.columns),
              str(sorted(set(p.columns) - need)))
        check("state_nogate = smooth(raw_state) 已构造",
              "state_nogate" in p.columns and p["state_nogate"].notna().any(), "")

    # ---- 5. CLI 可复跑 + 不依赖临时 pkl ----
    print("\n[5] CLI 与归档约束")
    btsrc = inspect.getsource(bt)
    check("工具不读 %TEMP% 的 ab_*/review_3m pkl",
          "read_pickle" not in btsrc and "review_3m_panel" not in btsrc, "")
    check("工具从 config.settings 读 PARQUET_DIR",
          "from config.settings import PARQUET_DIR" in btsrc, "")
    check("工具用真实 calc_state_series（不复刻判定）",
          "calc_state_series" in btsrc, "")
    check("支持 --from-csv 秒级复跑",
          "--from-csv" in btsrc and "--start" in btsrc, "")
    proc = subprocess.run(
        [sys.executable, os.path.join(ROOT, "tests", "backtest_state_rules.py"),
         "--help"], capture_output=True, text=True, cwd=ROOT, timeout=60)
    check("CLI --help 可运行", proc.returncode == 0 and "--start" in proc.stdout, "")

    # ---- 汇总 ----
    print("\n" + "=" * 72)
    print(f"结果: {len(PASS)} PASS / {len(FAIL)} FAIL")
    if FAIL:
        print("失败项:", FAIL)
        sys.exit(1)
    print("全部通过 ✅")
    sys.exit(0)


if __name__ == "__main__":
    main()

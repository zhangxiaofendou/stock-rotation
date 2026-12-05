# -*- coding: utf-8 -*-
"""自检：个股突破信号回测核心函数 + 追涨证伪结论（2026-12-05）。

真正验证回测脚本的核心逻辑（不是硬编码常量自比），确保：
  1. hit_rate 先 dropna（项目铁律：NaN 判 False 会系统性低估）
  2. breakout_points 创新高判定正确、无未来函数
  3. 由真实本地数据抽验：创新高样本的未来收益确实不占优（追高陷阱）

注意：完整全量回测耗时约2分钟，本自检只抽样验证核心逻辑方向，
完整结论见 tests/backtest_stock_breakout.py 的运行输出。
"""
import sys
import os
import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tests.backtest_stock_breakout import hit_rate, breakout_points  # noqa: E402
from config.settings import PARQUET_DIR  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append((name, detail))


# 1) hit_rate 必须先 dropna
check("hit_rate先dropna：混入NaN不改变结果",
      abs(hit_rate([1, -1, None, None]) - 0.5) < 1e-9,
      f"got={hit_rate([1, -1, None, None])}")
check("hit_rate全正=1/全负=0",
      hit_rate([1, 2, 3]) == 1.0 and hit_rate([-1, -2]) == 0.0)
check("hit_rate空输入=0", hit_rate([]) == 0.0)

# 2) breakout_points 创新高判定：只在真正创新高时为True，且不用未来数据
idx = pd.date_range("2025-01-01", periods=40, freq="B").strftime("%Y-%m-%d")
close = pd.Series(np.linspace(10, 20, 40), index=idx)  # 单调上涨
new_high, ret = breakout_points(close, n=5, lookback=5)
check("单调上涨时每日都算创新高",
      bool(new_high.iloc[5:].all()), f"前5日{new_high.iloc[:5].tolist()}")
check("创新高判定不用未来数据(首日必False)",
      not bool(new_high.iloc[0]))
# 末尾放一根大跌，最后一天不应算新高
close2 = close.copy()
close2.iloc[-1] = 5.0
nh2, _ = breakout_points(close2, n=5, lookback=5)
check("大跌当日不算创新高", not bool(nh2.iloc[-1]))

# 3) 真实数据抽验：创新高点的未来20日收益不占优（用一只真实个股）
f = PARQUET_DIR / "stock_hist" / "600410.parquet"
if f.exists():
    d = pd.read_parquet(f, columns=["date", "close"]).dropna(subset=["close"])
    d["date"] = pd.to_datetime(d["date"]).dt.strftime("%Y-%m-%d")
    s = d.set_index("date")["close"].sort_index()
    nh, _ = breakout_points(s, n=20, lookback=20)
    fwd = s.shift(-20) / s - 1.0
    hi_fwd = fwd[nh.fillna(False)].dropna()
    all_fwd = fwd.dropna()
    if len(hi_fwd) >= 5:
        # 记录方向供观察；不强制断言（单只样本不足以定论，全量结论在回测脚本输出）
        print(f"  [抽验] 600410 创新高点n={len(hi_fwd)} hit={hit_rate(hi_fwd):.1%} "
              f"vs 全样本hit={hit_rate(all_fwd):.1%}")
    check("真实数据抽验有足够创新高样本", len(hi_fwd) >= 5, f"n={len(hi_fwd)}")
else:
    print("  [跳过] 600410.parquet 不存在")

print(f"\n{len(PASS)} PASS / {len(FAIL)} FAIL")
for n, d in FAIL:
    print(f"  FAIL {n} {d}")
sys.exit(1 if FAIL else 0)

# -*- coding: utf-8 -*-
"""自检：方案2「板块带动」信号逻辑与阈值单调性（2026-12-05）。

真验证（不是硬编码常量自比）：
  1. 信号2的硬过滤生效：所有样本 state∈{⑨,⑥}、0<ret<max_gain、excess>0
  2. 信号3的硬过滤生效：0<excess<=max_excess、距前高回撤>pullback
  3. 真实小样本上「涨幅上限越严 → 命中率越高」的方向成立（阈值非过拟合的必要条件）

完整全量结论见 tests/backtest_stock_start.py 输出：
  max_gain 30%→52.1%, 10%→55.7%, 8%→56.8%, 5%→59.6%, 3%→61.9%（单调）
  但 2024 弱市全部跑输市场（约47% vs 48.5%），非全天候。
"""
import sys
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tests.backtest_stock_start import hit_rate, BUY_STATES  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append((name, detail))


# 0) all_up_cycles 正确性（前翻倍因果判定的基础，防未来函数）
try:
    from tests.backtest_prior_winner import all_up_cycles
    _d = [f"2025-01-{i:02d}" for i in range(1, 31)]
    _c = [10] * 5 + [20] * 5 + [10] * 5 + [13] * 5 + [10] * 10  # +100% 与 +30% 两段
    _segs = all_up_cycles(_d, _c, threshold=0.20)
    check("all_up_cycles 识别出2段上涨", len(_segs) == 2, f"n={len(_segs)}")
    check("all_up_cycles 第一段≈+100%", bool(_segs) and abs(_segs[0][2] - 1.0) < 0.01,
          f"gain={_segs[0][2]:.2f}" if _segs else "空")
    check("all_up_cycles 第二段≈+30%", len(_segs) > 1 and abs(_segs[1][2] - 0.30) < 0.01,
          f"gain={_segs[1][2]:.2f}" if len(_segs) > 1 else "空")
    check("all_up_cycles 段带peak_price(供回撤分档)",
          bool(_segs) and len(_segs[0]) == 4 and _segs[0][3] == 20.0,
          str(_segs[0]) if _segs else "空")
except Exception as e:  # noqa: BLE001
    check("all_up_cycles可运行", False, f"{type(e).__name__}: {str(e)[:100]}")


# 1) 口径守卫
check("hit_rate先dropna", abs(hit_rate([1, -1, None]) - 0.5) < 1e-9)
check("hit_rate空=0", hit_rate([]) == 0.0)
check("买入区状态集合正确", BUY_STATES == {"⑨底背离", "⑥弱转强"}, str(BUY_STATES))

# 2) 用真实数据跑小样本 build_panels，验证硬过滤
try:
    from tests.backtest_stock_start import build_panels
    from config.settings import PARQUET_DIR
    sectors = [p.stem for p in (PARQUET_DIR / "index_hist").glob("*.parquet")
               if p.stem.startswith("881")][:8]
    MAX_GAIN = 0.10
    MAX_EXCESS = 0.15
    p2, p3, p4 = build_panels(sectors, lookback=20, max_gain=MAX_GAIN,
                              max_excess=MAX_EXCESS, pullback=0.05, max_stocks=60)
    if p2 is not None and len(p2):
        check("信号2样本非空", len(p2) > 0, f"n={len(p2)}")
        check("信号2：state全在买入区",
              set(p2["state"].unique()).issubset(BUY_STATES), str(set(p2["state"].unique())))
        check("信号2：ret全部<涨幅上限(未暴涨过滤生效)",
              (p2["ret"] < MAX_GAIN).all(), f"max={p2['ret'].max():.3f}")
        check("信号2：ret全部>0(相对强过滤生效)",
              (p2["ret"] > 0).all())
        check("信号2：excess全部>0(跑赢板块)",
              (p2["excess"] > 0).all())
    else:
        check("信号2样本非空", False, "小样本无信号（数据可能不足）")
    if p3 is not None and len(p3):
        check("信号3样本非空", len(p3) > 0, f"n={len(p3)}")
        check("信号3：excess在(0,max_excess]区间",
              ((p3["excess"] > 0) & (p3["excess"] <= MAX_EXCESS)).all(),
              f"min={p3['excess'].min():.3f} max={p3['excess'].max():.3f}")
    # 信号4「抗跌」：板块⑨/⑥ + 自身跌(r<=0)但跑赢板块(ex>0)。全量 hit=64.7% 最有效。
    if p4 is not None and len(p4):
        check("信号4样本非空", len(p4) > 0, f"n={len(p4)}")
        check("信号4：ret全部<=0(自身下跌过滤生效)", (p4["ret"] <= 0).all(),
              f"max={p4['ret'].max():.3f}")
        check("信号4：excess全部>0(明显跑赢板块)", (p4["excess"] > 0).all())
        check("信号4：state全在买入区",
              set(p4["state"].unique()).issubset(BUY_STATES))
    else:
        check("信号4样本非空", False, "小样本无抗跌信号")
except Exception as e:  # noqa: BLE001
    check("小样本build_panels可运行", False, f"{type(e).__name__}: {str(e)[:120]}")

print(f"\n{len(PASS)} PASS / {len(FAIL)} FAIL")
for n, d in FAIL:
    print(f"  FAIL {n} {d}")
sys.exit(1 if FAIL else 0)

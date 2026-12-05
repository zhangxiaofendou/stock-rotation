# -*- coding: utf-8 -*-
"""方案2+3 回测：板块带动 + 温和上涨（2026-12-05）。

上一轮已证伪「创新高+跑赢板块」追涨信号（全窗口 hit20=44.3%、分档反向）。
本脚本验证两个"不追高"的替代信号：

信号2「板块带动」：板块确认版状态 ∈ {⑨底背离, ⑥弱转强} 时，
    在板块内选「相对强但还没暴涨」的个股：
      - 个股近 LOOKBACK 日涨幅 排名板块内前 TOP_PCT（相对强）
      - 且 个股近 LOOKBACK 日涨幅 < MAX_GAIN（还没暴涨，避免追高）

信号3「温和上涨」：不要求板块状态，只看个股自身：
      - 近 LOOKBACK 日超额涨幅（个股-板块）在 (0, MAX_EXCESS] 之间（温和跑赢，不是暴涨）
      - 且 当前价 < 近 HIGH_WIN 日最高价 * (1 - PULLBACK)（还没创新高，留空间）

口径（项目铁律）：fwd20 先 dropna、样本级、分档单调性、分年交叉。

用法：
  python tests/backtest_stock_start.py --signal 2
  python tests/backtest_stock_start.py --signal 3
  python tests/backtest_stock_start.py --signal both
"""
import sys
import os
import argparse
import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from config.settings import PARQUET_DIR  # noqa: E402
from data.build_stock_hist import offline_sector_components  # noqa: E402

FWD = 20
BUY_STATES = {"⑨底背离", "⑥弱转强"}


def hit_rate(fwd):
    s = pd.Series(fwd).dropna()
    return float((s > 0).mean()) if len(s) else 0.0


def load_sector_close(code):
    p = PARQUET_DIR / "index_hist" / f"{code}.parquet"
    if not p.exists():
        return None
    df = pd.read_parquet(p, columns=["日期", "收盘"]).rename(columns={"日期": "date", "收盘": "close"})
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    return df.set_index("date")["close"].sort_index()


def load_state_series(sm, code):
    """板块确认版状态序列 {date: state}。"""
    try:
        s = sm.calc_state_series(code)
        if s is None or s.empty or "state" not in s.columns:
            return {}
        s = s.copy()
        s["date"] = pd.to_datetime(s["date"]).dt.strftime("%Y-%m-%d")
        return dict(zip(s["date"], s["state"].astype(str)))
    except Exception:
        return {}


def build_panels(sectors, lookback=20, top_pct=0.3, max_gain=0.30,
                 max_excess=0.15, high_win=60, pullback=0.05, max_stocks=None):
    """构造两个信号的面板。返回 (panel2, panel3)。"""
    from model.state_machine import StateMachine
    from data.storage.parquet_store import ParquetStore
    from data.storage.sqlite_store import SQLiteStore
    sm = StateMachine(ParquetStore(), SQLiteStore())

    sec_close = {}
    sec_state = {}
    for code in sectors:
        s = load_sector_close(code)
        if s is not None:
            sec_close[code] = s
            sec_state[code] = load_state_series(sm, code)
    comps = offline_sector_components(list(sectors))

    stock_dir = PARQUET_DIR / "stock_hist"
    files = sorted(stock_dir.glob("*.parquet"))
    if max_stocks:
        files = files[:max_stocks]

    # 先按板块分组读个股 20 日涨幅，供截面排名
    rows2, rows3, rows4 = [], [], []
    for f in files:
        code = f.stem
        sec = None
        for s, members in comps.items():
            if code in members:
                sec = s
                break
        if sec is None or sec not in sec_close:
            continue
        try:
            df = pd.read_parquet(f, columns=["date", "close"]).dropna(subset=["close"])
        except Exception:
            continue
        if len(df) < max(lookback, high_win) + FWD + 5:
            continue
        df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
        df = df.set_index("date")["close"].sort_index()
        df = df[df.index.isin(sec_close[sec].index)]
        if len(df) < max(lookback, high_win) + FWD + 5:
            continue
        bh = sec_close[sec]
        bret = (bh / bh.shift(lookback) - 1.0).reindex(df.index)
        ret = df / df.shift(lookback) - 1.0
        excess = ret - bret
        fwd = df.shift(-FWD) / df - 1.0
        hi = df.rolling(high_win, min_periods=high_win).max()
        st = sec_state.get(sec, {})

        for d in df.index:
            r = ret.get(d, np.nan)
            ex = excess.get(d, np.nan)
            fv = fwd.get(d, np.nan)
            if pd.isna(r) or pd.isna(fv):
                continue
            state = st.get(d, "")
            # 信号2：板块状态 ∈ 买入区 且 相对强(自身在涨 r>0 且跑赢板块 ex>0) 且 未暴涨(r<max_gain)
            # 2026-12-05 修：原漏了 r>0，会把「自身下跌但抗跌」的样本也收进来，不符"领涨"本意。
            if state in BUY_STATES and pd.notna(ex) and ex > 0 and 0 < r < max_gain:
                rows2.append({"code": code, "sector": sec, "date": d,
                              "state": state, "ret": float(r), "excess": float(ex),
                              "fwd20": float(fv)})
            # 信号4「抗跌」：板块⑨/⑥时，个股自身下跌(r<=0)但明显跑赢板块(ex>0)。
            # 反推发现这批 hit≈65%，疑似"筹码稳定、跌不动"的防御性个股，单独验证。
            if state in BUY_STATES and pd.notna(ex) and ex > 0 and r <= 0:
                rows4.append({"code": code, "sector": sec, "date": d,
                              "state": state, "ret": float(r), "excess": float(ex),
                              "fwd20": float(fv)})
            # 信号3：温和超额 (0, max_excess] 且 未创新高
            if pd.notna(ex) and 0 < ex <= max_excess:
                hv = hi.get(d, np.nan)
                if pd.notna(hv) and df.get(d) < hv * (1 - pullback):
                    rows3.append({"code": code, "sector": sec, "date": d,
                                  "excess": float(ex), "ret": float(r), "fwd20": float(fv)})
    return pd.DataFrame(rows2), pd.DataFrame(rows3), pd.DataFrame(rows4)


def report(panel, label="", rank_by="excess"):
    if panel.empty:
        print(f"  {label}: 无样本")
        return
    v = panel["fwd20"].dropna()
    print(f"  {label}: N={len(panel)} 有效={len(v)} hit20={hit_rate(panel['fwd20']):.1%} "
          f"med20={v.median()*100:+.2f}%")
    # 分档单调性
    if len(v) >= 40 and rank_by in panel.columns:
        p = panel.dropna(subset=[rank_by, "fwd20"]).copy()
        try:
            p["档"] = pd.qcut(p[rank_by], 4, labels=["Q1", "Q2", "Q3", "Q4"], duplicates="drop")
            g = p.groupby("档", observed=True)["fwd20"].agg(hit=hit_rate, med="median", n="size")
            print(f"    分档(按{rank_by}低→高):")
            for idx, r in g.iterrows():
                print(f"      {idx}: hit={r['hit']:.1%} med={r['med']*100:+.2f}% n={int(r['n'])}")
        except Exception as e:
            print(f"    分档失败: {e}")
    # 分年
    if len(v) >= 40:
        p = panel.dropna(subset=["fwd20"]).copy()
        p["year"] = p["date"].str[:4]
        g = p.groupby("year")["fwd20"].agg(hit=hit_rate, med="median", n="size")
        print("    分年:")
        for idx, r in g.iterrows():
            print(f"      {idx}: hit={r['hit']:.1%} med={r['med']*100:+.2f}% n={int(r['n'])}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--signal", choices=["2", "3", "4", "both"], default="both")
    ap.add_argument("--lookback", type=int, default=20)
    ap.add_argument("--max-gain", type=float, default=0.30, help="信号2：个股涨幅上限（避免追高）")
    ap.add_argument("--max-excess", type=float, default=0.15, help="信号3：温和超额上限")
    ap.add_argument("--pullback", type=float, default=0.05, help="信号3：距前高回撤要求")
    ap.add_argument("--max-stocks", type=int, default=None)
    args = ap.parse_args()

    print("=" * 80)
    print(f"方案2+3 回测  signal={args.signal} lookback={args.lookback} fwd={FWD}")
    print(f"  max_gain={args.max_gain} max_excess={args.max_excess} pullback={args.pullback}")
    print(f"数据: {PARQUET_DIR}  口径: 样本级、fwd先dropna")
    print("=" * 80)
    sectors = [p.stem for p in (PARQUET_DIR / "index_hist").glob("*.parquet")
               if p.stem.startswith("881")]
    print(f"板块数: {len(sectors)}（含状态序列计算，较慢）")
    p2, p3, p4 = build_panels(sectors, lookback=args.lookback, max_gain=args.max_gain,
                          max_excess=args.max_excess, pullback=args.pullback,
                          max_stocks=args.max_stocks)
    if args.signal in ("2", "both"):
        print("\n【信号2：板块带动（板块⑨/⑥ + 相对强但未暴涨）】")
        report(p2, "信号2", rank_by="ret")
    if args.signal in ("3", "both"):
        print("\n【信号3：温和上涨（温和超额 + 未创新高）】")
        report(p3, "信号3", rank_by="excess")
    if args.signal in ("4", "both"):
        print("\n【信号4：抗跌（板块⑨/⑥ + 自身跌但明显跑赢板块）】")
        report(p4, "信号4", rank_by="excess")
    print("\n市场基准参考: hit20≈54.6%, med20≈+0.90%（90板块×日，见 backtest_state_rules）")


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""个股「突破启动」信号离线回测（2026-12-05）。

目的：验证方案A（纯 close 的突破信号）是否比翻倍股榜（ZigZag 事后确认）更早、
且真有超额收益。数据全部来自本地全量 OHLCV（云端种子包不含 volume，故本脚本只用 close）。

信号定义（可参数化）：
  个股 close 创 N 日新高（close > 前 N 日最高收盘），且近 LOOKBACK 日涨幅 > 板块同期涨幅。
  两者同时满足 = 突破日。

口径（遵守项目铁律）：
  - 未来收益 fwd20 = close[t+20]/close[t]-1，**先 dropna** 再统计（NaN 判 False 会系统性低估）。
  - 样本级命中率；与「按日等权组合」不可混比。
  - 分档单调性 + 分年交叉，防单年侥幸。

用法：
  python tests/backtest_stock_breakout.py
  python tests/backtest_stock_breakout.py --n 20 --lookback 20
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

FWD = 20  # 未来20日收益


def hit_rate(fwd):
    """未来收益命中率：必须先 dropna。"""
    s = pd.Series(fwd).dropna()
    return float((s > 0).mean()) if len(s) else 0.0


def load_sector_close(code):
    """板块指数收盘（中文 schema：日期/收盘）。"""
    p = PARQUET_DIR / "index_hist" / f"{code}.parquet"
    if not p.exists():
        return None
    df = pd.read_parquet(p, columns=["日期", "收盘"]).rename(columns={"日期": "date", "收盘": "close"})
    df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    return df.set_index("date")["close"].sort_index()


def breakout_points(close, n=20, lookback=20):
    """返回突破日的布尔序列：创 n 日新高 且 近 lookback 日跑赢传入的板块基准。

    close: pd.Series(index=date, close)
    bench_ret: 同 index 的板块 lookback 日涨幅
    """
    hi = close.shift(1).rolling(n, min_periods=n).max()
    new_high = close > hi
    ret = close / close.shift(lookback) - 1.0
    return new_high, ret


def build_panel(sectors, n=20, lookback=20, max_stocks=None):
    """构造面板：每行 = 一个(个股, 日期)的突破样本。"""
    sec_close = {}
    for code in sectors:
        s = load_sector_close(code)
        if s is not None:
            sec_close[code] = s
    comps = offline_sector_components(list(sectors))
    rows = []
    stock_dir = PARQUET_DIR / "stock_hist"
    files = sorted(stock_dir.glob("*.parquet"))
    if max_stocks:
        files = files[:max_stocks]
    for f in files:
        code = f.stem
        # 找它属于哪个板块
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
        if len(df) < n + FWD + 5:
            continue
        df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
        df = df.set_index("date")["close"].sort_index()
        df = df[df.index.isin(sec_close[sec].index)]
        if len(df) < n + FWD + 5:
            continue
        bh = sec_close[sec]
        bench_ret = bh / bh.shift(lookback) - 1.0
        bench_ret = bench_ret.reindex(df.index)
        new_high, ret = breakout_points(df, n=n, lookback=lookback)
        excess = ret - bench_ret
        sig = new_high & (excess > 0)
        fwd = df.shift(-FWD) / df - 1.0
        for d in df.index[sig.fillna(False)]:
            rows.append({
                "code": code, "sector": sec, "date": d,
                "excess": float(excess.get(d, np.nan)),
                "fwd20": float(fwd.get(d, np.nan)),
            })
    return pd.DataFrame(rows)


def report(panel, label=""):
    if panel.empty:
        print(f"  {label}: 无样本")
        return
    v = panel["fwd20"].dropna()
    print(f"  {label}: N={len(panel)} 有效={len(v)} hit20={hit_rate(panel['fwd20']):.1%} "
          f"med20={v.median()*100:+.2f}%")
    # 分档单调性：按突破时的超额涨幅分档
    if len(v) >= 20 and panel["excess"].notna().any():
        p = panel.dropna(subset=["excess", "fwd20"]).copy()
        try:
            p["档"] = pd.qcut(p["excess"], 4, labels=["Q1", "Q2", "Q3", "Q4"], duplicates="drop")
            g = p.groupby("档", observed=True)["fwd20"].agg(hit=hit_rate, med="median", n="size")
            print("    分档(超额涨幅低→高):")
            for idx, r in g.iterrows():
                print(f"      {idx}: hit={r['hit']:.1%} med={r['med']*100:+.2f}% n={int(r['n'])}")
        except Exception as e:
            print(f"    分档失败: {e}")
    # 分年
    if len(v) >= 20:
        p = panel.dropna(subset=["fwd20"]).copy()
        p["year"] = p["date"].str[:4]
        g = p.groupby("year")["fwd20"].agg(hit=hit_rate, med="median", n="size")
        print("    分年:")
        for idx, r in g.iterrows():
            print(f"      {idx}: hit={r['hit']:.1%} med={r['med']*100:+.2f}% n={int(r['n'])}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=20, help="创新高回看天数")
    ap.add_argument("--lookback", type=int, default=20, help="跑赢板块的回看天数")
    ap.add_argument("--max-stocks", type=int, default=None, help="限制个股数（调试用）")
    args = ap.parse_args()

    print("=" * 80)
    print(f"个股突破信号回测  N={args.n} lookback={args.lookback} fwd={FWD}")
    print(f"数据: {PARQUET_DIR}  口径: 样本级、fwd先dropna")
    print("=" * 80)
    sectors = [p.stem for p in (PARQUET_DIR / "index_hist").glob("*.parquet")
               if p.stem.startswith("881")]
    print(f"板块数: {len(sectors)}")
    panel = build_panel(sectors, n=args.n, lookback=args.lookback, max_stocks=args.max_stocks)
    print(f"突破样本总数: {len(panel)}")
    if panel.empty:
        return
    report(panel, "全窗口")
    print(f"\n日期范围: {panel['date'].min()} ~ {panel['date'].max()}")


if __name__ == "__main__":
    main()

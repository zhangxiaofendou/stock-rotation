# -*- coding: utf-8 -*-
"""聚焦回测：板块底背离后，「上一周期翻倍股」是否比全成分股更值得关注（2026-12-05）。

用户洞察（正确）：全市场验证样本大但噪音多——大量僵尸股的"抗跌/突破"毫无意义。
应把范围固化到「上一周期翻倍过的股票」（有资金记忆/妖股基因），样本更聚焦。

**防未来函数（关键）**：翻倍事实必须只用「信号日之前已走完的上涨段」判定。
  - 对每只股票，用 ZigZag 扫出全部 low→high 上涨段 (start,end,gain)。
  - 在信号日 t，只有当存在某段 end_date < t 且 gain >= 1.0，才认定该股"t 时有前科"。
  - 绝不能用「截至今天」的周期索引（含信号日之后的翻倍），那是未来函数。

对比设计（同一批板块⑨/⑥信号日）：
  池A 前翻倍股：该板块成分股中「t 前已翻倍过」的股票
  池B 全成分股：该板块所有成分股（对照，即之前全量口径）
  比较两者 fwd20 命中率/中位收益 → 看聚焦是否真的更优、更不随机。

用法：python tests/backtest_prior_winner.py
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
from tests.backtest_stock_start import (  # noqa: E402
    hit_rate, load_sector_close, load_state_series, BUY_STATES, FWD,
)
from model.swing_cycle import DEFAULT_THRESHOLD  # noqa: E402


def all_up_cycles(dates, closes, threshold=DEFAULT_THRESHOLD):
    """返回全部 low→high 上涨段 [(start_date, end_date, gain)]，因果无未来函数。

    复用 find_last_up_cycle 的 ZigZag 扫描，但收集所有 low→high 对。
    """
    n = min(len(dates), len(closes))
    d, c = list(dates)[:n], list(closes)[:n]
    seq = [(d[i], float(c[i])) for i in range(n)
           if c[i] is not None and float(c[i]) > 0 and float(c[i]) == float(c[i])]
    if len(seq) < 30:
        return []
    thr = max(0.01, float(threshold))
    pivots = []
    trend = None
    hi_i, hi_p = 0, seq[0][1]
    lo_i, lo_p = 0, seq[0][1]
    for i in range(1, len(seq)):
        p = seq[i][1]
        if trend is None:
            if p > hi_p:
                hi_i, hi_p = i, p
            if p < lo_p:
                lo_i, lo_p = i, p
            if lo_p > 0 and p >= lo_p * (1 + thr):
                pivots.append((lo_i, lo_p, "low"))
                trend, hi_i, hi_p = 1, i, p
                lo_i, lo_p = i, p
            elif hi_p > 0 and p <= hi_p * (1 - thr):
                pivots.append((hi_i, hi_p, "high"))
                trend, lo_i, lo_p = -1, i, p
                hi_i, hi_p = i, p
        elif trend == 1:
            if p > hi_p:
                hi_i, hi_p = i, p
            elif hi_p > 0 and p <= hi_p * (1 - thr):
                pivots.append((hi_i, hi_p, "high"))
                trend, lo_i, lo_p = -1, i, p
                hi_i, hi_p = i, p
        else:
            if p < lo_p:
                lo_i, lo_p = i, p
            elif lo_p > 0 and p >= lo_p * (1 + thr):
                pivots.append((lo_i, lo_p, "low"))
                trend, hi_i, hi_p = 1, i, p
                lo_i, lo_p = i, p
    # 收集所有 low→high 段 (start_date, end_date, gain, peak_price)
    out = []
    for k in range(1, len(pivots)):
        idx_h, p_h, kind_h = pivots[k]
        idx_l, p_l, kind_l = pivots[k - 1]
        if kind_h == "high" and kind_l == "low" and p_l > 0 and p_h > p_l:
            out.append((seq[idx_l][0], seq[idx_h][0], p_h / p_l - 1.0, float(p_h)))
    return out


def build_panel(sectors, min_prior_gain=1.0, max_stocks=None):
    """构造对比面板：每行 = (信号日, 个股, 是否前翻倍股, fwd20)。"""
    from model.state_machine import StateMachine
    from data.storage.parquet_store import ParquetStore
    from data.storage.sqlite_store import SQLiteStore
    sm = StateMachine(ParquetStore(), SQLiteStore())

    sec_close, sec_state = {}, {}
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

    rows = []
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
        if len(df) < 60:
            continue
        df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
        df = df.set_index("date")["close"].sort_index()
        df = df[df.index.isin(sec_close[sec].index)]
        if len(df) < 60:
            continue
        cycles = all_up_cycles(list(df.index), list(df.values))
        # 只保留"已走完"的翻倍段 (end_date, peak_price)，供因果判定与回撤分档
        double_list = sorted([(e, pk) for (s0, e, g, pk) in cycles if g >= min_prior_gain],
                             key=lambda x: x[0])
        fwd = df.shift(-FWD) / df - 1.0
        st = sec_state.get(sec, {})
        for d in df.index:
            if st.get(d, "") not in BUY_STATES:
                continue
            fv = fwd.get(d, np.nan)
            if pd.isna(fv):
                continue
            # 因果：信号日之前是否有已走完的翻倍段
            priors = [(e, pk) for (e, pk) in double_list if e < d]
            has_prior = bool(priors)
            # 距最近一次翻倍段高点的回撤（0=仍在高点，越大=回调越深）
            drawdown = np.nan
            if priors:
                last_peak = priors[-1][1]
                cur = float(df.get(d))
                if last_peak and last_peak > 0 and cur == cur:
                    drawdown = 1.0 - cur / last_peak
            rows.append({"code": code, "sector": sec, "date": d,
                         "prior_double": has_prior, "drawdown": drawdown,
                         "fwd20": float(fv)})
    return pd.DataFrame(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-prior-gain", type=float, default=1.0)
    ap.add_argument("--max-stocks", type=int, default=None)
    args = ap.parse_args()

    print("=" * 80)
    print(f"聚焦回测：板块⑨/⑥后「上一周期翻倍股」vs 全成分股  min_prior_gain={args.min_prior_gain}")
    print(f"数据: {PARQUET_DIR}  口径: 样本级、fwd先dropna、前翻倍只用信号日之前已走完的段")
    print("=" * 80)
    sectors = [p.stem for p in (PARQUET_DIR / "index_hist").glob("*.parquet")
               if p.stem.startswith("881")]
    panel = build_panel(sectors, min_prior_gain=args.min_prior_gain, max_stocks=args.max_stocks)
    if panel.empty:
        print("无样本")
        return
    print(f"总信号样本: {len(panel)}")

    for label, sub in [("池A 前翻倍股", panel[panel["prior_double"]]),
                       ("池B 全成分股(对照)", panel),
                       ("池C 非翻倍股", panel[~panel["prior_double"]])]:
        v = sub["fwd20"].dropna()
        if len(v) == 0:
            print(f"  {label}: 无样本")
            continue
        print(f"  {label}: N={len(v)} hit20={hit_rate(sub['fwd20']):.1%} med20={v.median()*100:+.2f}%")

    # 池A 按「距前翻倍高点回撤」分档：验证"前翻倍+已充分回调"是否才是有效子集
    pa = panel[panel["prior_double"]].dropna(subset=["drawdown", "fwd20"]).copy()
    if len(pa) >= 40:
        try:
            pa["回撤档"] = pd.qcut(pa["drawdown"], 4,
                                   labels=["Q1近高点", "Q2", "Q3", "Q4深回调"], duplicates="drop")
            g = pa.groupby("回撤档", observed=True)["fwd20"].agg(hit=hit_rate, med="median", n="size")
            print("  池A 按回撤分档（近高点→深回调）:")
            for idx, r in g.iterrows():
                print(f"    {idx}: hit={r['hit']:.1%} med={r['med']*100:+.2f}% n={int(r['n'])}")
        except Exception as e:
            print(f"  回撤分档失败: {e}")

    # 分年（池A vs 池B）
    for label, sub in [("池A前翻倍", panel[panel["prior_double"]]), ("池B全成分", panel)]:
        if len(sub) < 20:
            continue
        p = sub.dropna(subset=["fwd20"]).copy()
        p["year"] = p["date"].str[:4]
        g = p.groupby("year")["fwd20"].agg(hit=hit_rate, med="median", n="size")
        print(f"  分年·{label}:")
        for idx, r in g.iterrows():
            print(f"    {idx}: hit={r['hit']:.1%} med={r['med']*100:+.2f}% n={int(r['n'])}")
    print("\n市场基准参考: hit20≈54.6%, med20≈+0.90%")


if __name__ == "__main__":
    main()

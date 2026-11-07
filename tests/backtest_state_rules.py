# -*- coding: utf-8 -*-
"""九宫格规则回测工具（随仓库发布，可复跑，不依赖临时 pkl）。

把 2026-11-06 散落在 %TEMP% 的 review_3m.py / scan_gate9.py / review_ab.py
整理成一个入口。数据全部来自项目真实 parquet，用真实 ``calc_state_series``
（含 ⑨ 闸门与因果平滑），口径统一为「样本级、未来收益先 dropna」。

v5 之后状态机同时产出两版，本工具据此构造干净的 A/B：
  - state      确认版 = NINE_* 闸门 + 窗口3平滑
  - raw_state  机会版 = 零闸门、零平滑（用户 2026-11-07 要求，仅作对照）
  - state_nogate = smooth(raw_state, 3)  <- 与确认版**只差闸门**，用于验证 cap75

用法:
  python tests/backtest_state_rules.py                       # 默认全窗口 2023-05-10 ~ 最新
  python tests/backtest_state_rules.py --start 2026-08-05   # 复现 3 个月窗口
  python tests/backtest_state_rules.py --start 2024-01-01 --end 2025-12-31
  python tests/backtest_state_rules.py --dump-csv           # 明细存到系统临时目录

输出: 总览 / 分年 / 分季 / 分月稳健性 / cross 分档 / ⑨子集特征 / 待确认转正式率。
无 pytest 依赖；本模块的函数也可被 tests/selfcheck_backtest_tools.py 直接 import。
"""
import sys
import os
import argparse
import tempfile

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from config.settings import PARQUET_DIR  # noqa: E402
from model.state_machine import StateMachine  # noqa: E402
from data.storage.parquet_store import ParquetStore  # noqa: E402
from data.storage.sqlite_store import SQLiteStore  # noqa: E402

BUY_STATES = {"⑨底背离", "⑥弱转强"}


# ---------------------------------------------------------------------------
# 口径守护：未来收益为 NaN 的样本必须剔除，绝不能当成「未命中」
# ---------------------------------------------------------------------------
def hit_rate(fwd) -> float:
    """样本级命中率（%）。NaN 表示尚未到期，必须先剔除。"""
    s = pd.Series(fwd).dropna()
    return float((s > 0).mean() * 100) if len(s) else float("nan")


def med_ret(fwd) -> float:
    s = pd.Series(fwd, dtype="float64").dropna()
    return float(s.median()) if len(s) else float("nan")


def load_returns(code: str):
    """读板块真实日涨跌（中文 schema 日期/涨跌幅），返回以 date 为索引的 Series。"""
    p = os.path.join(str(PARQUET_DIR), "index_hist",
                     code.replace(".", "_") + ".parquet")
    if not os.path.exists(p):
        return None
    d = pd.read_parquet(p)
    if "日期" in d.columns:
        d = d.rename(columns={"日期": "date", "涨跌幅": "pct"})
    else:
        d["pct"] = d["close"].pct_change() * 100
    d["date"] = pd.to_datetime(d["date"])
    return (d[["date", "pct"]].sort_values("date")
            .reset_index(drop=True).set_index("date")["pct"])


def fwd_cum(rix, dt, n: int) -> float:
    """dt 之后 n 个交易日的复利收益（%）。不足 n 天返回 NaN。"""
    i = rix.index.get_indexer([pd.Timestamp(dt)])[0]
    if i < 0 or i + n >= len(rix):
        return np.nan
    sub = rix.iloc[i + 1:i + 1 + n]
    return float(((1 + sub / 100.0).prod() - 1) * 100.0) if len(sub) >= n else np.nan


def list_sector_codes() -> list:
    rs_dir = os.path.join(str(PARQUET_DIR), "indicators", "rs")
    return sorted(f.replace(".parquet", "").replace("_", ".")
                  for f in os.listdir(rs_dir) if f.endswith(".parquet"))


def build_panel(start=None, end=None, verbose=True) -> pd.DataFrame:
    """用真实状态序列构造「板块×日」面板（含两版状态 + fwd5/10/20）。"""
    sm = StateMachine(ParquetStore(), SQLiteStore())
    codes = list_sector_codes()
    start = pd.Timestamp(start) if start else pd.Timestamp("1900-01-01")
    end = pd.Timestamp(end) if end else pd.Timestamp("2100-01-01")
    rows = []
    for idx, code in enumerate(codes, 1):
        s = sm.calc_state_series(code)
        rix = load_returns(code)
        if s is None or s.empty or rix is None:
            continue
        # 零闸门对照组：对机会版原始判定套同一个平滑，与确认版只差闸门
        s = s.copy()
        if "raw_state" in s.columns:
            s["state_nogate"] = sm._smooth_states(s["raw_state"], window=3)
        for _, r in s.iterrows():
            dt = pd.Timestamp(r["date"])
            if dt < start or dt > end:
                continue
            rows.append({
                "code": code, "date": dt,
                "state": r["state"],
                "raw_state": r.get("raw_state"),
                "state_nogate": r.get("state_nogate"),
                "trend": r.get("trend"),
                "rs_pct": r.get("rs_momentum_percentile"),
                "rs_pos": r.get("rs_percentile"),
                "cross": r.get("rs_momentum_cross_pct"),
                "fwd5": fwd_cum(rix, dt, 5),
                "fwd10": fwd_cum(rix, dt, 10),
                "fwd20": fwd_cum(rix, dt, 20),
            })
        if verbose and idx % 30 == 0:
            print(f"  ... 已处理 {idx}/{len(codes)} 个板块", flush=True)
    df = pd.DataFrame(rows)
    if not df.empty:
        df["ym"] = df["date"].dt.to_period("M").astype(str)
        df["yq"] = df["date"].dt.to_period("Q").astype(str)
        df["year"] = df["date"].dt.year
    return df


def summarize(df: pd.DataFrame, mask, label: str) -> dict:
    sub = df[mask]
    f = sub["fwd20"].dropna()
    return {"label": label, "N": len(sub), "valid": len(f),
            "hit20": hit_rate(sub["fwd20"]), "med20": med_ret(sub["fwd20"])}


def print_overview(df: pd.DataFrame):
    print("\n" + "=" * 92)
    print("【总览】样本级、未来收益统一先 dropna；市场基准 = 全部板块×日")
    print("=" * 92)
    all_f = df["fwd20"].dropna()
    print(f"面板: {len(df)} 行  {df['code'].nunique()} 板块  "
          f"{df['date'].min().date()} ~ {df['date'].max().date()}  "
          f"fwd20有效 {len(all_f)} ({len(all_f)/max(len(df),1)*100:.1f}%)")
    print(f"市场基准: hit20={hit_rate(df['fwd20']):.1f}%  med20={med_ret(df['fwd20']):+.2f}")
    print()
    groups = [
        ("确认版⑨(cap75+平滑)", df["state"] == "⑨底背离"),
        ("零闸门⑨(仅平滑,对照)", df["state_nogate"] == "⑨底背离"),
        ("机会版⑨(零闸门零平滑)", df["raw_state"] == "⑨底背离"),
        ("确认版买入区⑥⑨", df["state"].isin(BUY_STATES)),
        ("机会版买入区⑥⑨", df["raw_state"].isin(BUY_STATES)),
    ]
    print(f"{'组':<28}{'N':>7}{'有效fwd20':>11}{'hit20':>9}{'med20':>9}{'超市':>8}")
    mh = hit_rate(df["fwd20"])
    for lab, m in groups:
        s = summarize(df, m, lab)
        print(f"{lab:<28}{s['N']:>7}{s['valid']:>11}"
              f"{s['hit20']:>8.1f}%{s['med20']:>+9.2f}{s['hit20']-mh:>+7.1f}")


def print_robustness(df: pd.DataFrame, key: str, title: str):
    """分年/季/月：⑨ 与**同期市场**对比，避免把行情好坏当成规则效果。"""
    print(f"\n--- {title}（确认版⑨ vs 同期市场）---")
    print(f"{'区间':<12}{'⑨N':>6}{'⑨有效':>8}{'⑨hit20':>9}{'市场hit20':>11}"
          f"{'差':>8}{'⑨med20':>9}{'市场med20':>11}")
    for k, g in df.groupby(key):
        n = g[g["state"] == "⑨底背离"]
        f, mf = n["fwd20"].dropna(), g["fwd20"].dropna()
        if len(f) < 5:
            print(f"{str(k):<12}{len(n):>6}{len(f):>8}   (有效样本<5，不判读)")
            continue
        h, mh = hit_rate(n["fwd20"]), hit_rate(g["fwd20"])
        print(f"{str(k):<12}{len(n):>6}{len(f):>8}{h:>8.1f}%{mh:>10.1f}%"
              f"{h-mh:>+7.1f}{med_ret(n['fwd20']):>+9.2f}{med_ret(g['fwd20']):>+11.2f}")


def print_cross_bands(df: pd.DataFrame):
    """确认版闸门方向的分档单调性（防止闸门加反）。"""
    print("\n--- cross 当日横截面百分位 分档（⑨候选，统一去NaN口径）---")
    cand = df[(df["raw_state"] == "⑨底背离")]
    print(f"{'cross档':<12}{'N':>6}{'有效':>7}{'hit20':>9}{'med20':>9}")
    for lo, hi, lab in [(0, 25, "0-25"), (25, 50, "25-50"),
                        (50, 75, "50-75"), (75, 101, "75-100")]:
        s = cand[(cand["cross"] >= lo) & (cand["cross"] < hi)]
        f = s["fwd20"].dropna()
        print(f"{lab:<12}{len(s):>6}{len(f):>7}"
              f"{hit_rate(s['fwd20']):>8.1f}%{med_ret(s['fwd20']):>+9.2f}")


def print_nine_features(df: pd.DataFrame):
    """⑨子集特征分档 —— 为「建仓动作条件化」找数据依据，不预设方向。"""
    print("\n--- 确认版⑨ 的特征分档（找哪些子集真的会涨）---")
    nine = df[df["state"] == "⑨底背离"]
    for col, bins, labels in [
        ("rs_pos", [0, 20, 40, 60, 80, 101], ["0-20", "20-40", "40-60", "60-80", "80-100"]),
        ("rs_pct", [0, 70, 80, 90, 101], ["<70", "70-80", "80-90", "90-100"]),
        ("cross", [0, 25, 50, 75, 101], ["0-25", "25-50", "50-75", "75-100"]),
    ]:
        if col not in nine.columns:
            continue
        print(f"  [{col}]")
        cut = pd.cut(nine[col], bins=bins, labels=labels, right=False)
        for lab, g in nine.groupby(cut, observed=True):
            f = g["fwd20"].dropna()
            if len(f) < 10:
                print(f"    {lab:<10}N={len(g):>4} 有效={len(f):>4}  (样本不足)")
                continue
            print(f"    {lab:<10}N={len(g):>4} 有效={len(f):>4} "
                  f"hit20={hit_rate(g['fwd20']):>5.1f}% med20={med_ret(g['fwd20']):>+6.2f}")


def print_feature_robustness(df: pd.DataFrame, col: str = "rs_pos"):
    """建仓条件候选特征的「分档 × 分年」稳健性。

    单看全窗口分档很容易过拟合（3 个月窗口的 cross 结论就是教训）。
    这里逐个年份检查方向是否一致，并给出「设阈值后保留/挡掉」的样本质量。
    """
    nine = df[df["state"] == "⑨底背离"].copy()
    bins = [0, 20, 40, 60, 80, 101]
    labels = ["0-20", "20-40", "40-60", "60-80", "80-100"]
    nine["_band"] = pd.cut(nine[col], bins=bins, labels=labels, right=False)
    print(f"\n--- 建仓条件候选 [{col}] 分档 × 分年 hit20（检验方向是否跨年稳定）---")
    years = sorted(nine["year"].unique())
    print(f"{'分档':<10}{'N':>6}{'全窗口':>9}" + "".join(f"{str(y):>9}" for y in years))
    for lab in labels:
        g = nine[nine["_band"] == lab]
        line = f"{lab:<10}{len(g):>6}{hit_rate(g['fwd20']):>8.1f}%"
        for y in years:
            gy = g[g["year"] == y]
            line += f"{hit_rate(gy['fwd20']):>8.1f}%" if len(gy["fwd20"].dropna()) >= 10 else f"{'—':>9}"
        print(line)
    print("\n  不同阈值的效果（确认版⑨，只作决策依据，不改变判定）：")
    print(f"  {'条件':<18}{'保留N':>7}{'保留hit20':>11}{'挡掉N':>7}{'挡掉hit20':>11}{'保留med20':>11}")
    for thr in (20, 40, 60, 80):
        keep = nine[nine[col] >= thr]
        drop = nine[nine[col] < thr]
        print(f"  {f'{col}>={thr}':<18}{len(keep):>7}{hit_rate(keep['fwd20']):>10.1f}%"
              f"{len(drop):>7}{hit_rate(drop['fwd20']):>10.1f}%{med_ret(keep['fwd20']):>+11.2f}")


def conversion_rate(df: pd.DataFrame) -> None:
    """待确认机会 3 天内转正式率（机会版零闸门后的新口径）。"""
    d = df.sort_values(["code", "date"]).reset_index(drop=True)
    d["raw_buy"] = d["raw_state"].isin(BUY_STATES)
    d["conf_buy"] = d["state"].isin(BUY_STATES)
    d["watch"] = d["raw_buy"] & ~d["conf_buy"]
    d["prev_watch"] = d.groupby("code")["watch"].shift(1).fillna(False).astype(bool)
    events = d[d["watch"] & ~d["prev_watch"]]
    turn = {1: 0, 2: 0, 3: 0}
    never = 0
    groups = {c: g.reset_index(drop=True) for c, g in d.groupby("code")}
    for _, r in events.iterrows():
        g = groups[r["code"]]
        i = int(r.name) if r.name in g.index else None
        pos = g.index[g["date"] == r["date"]]
        if len(pos) == 0:
            continue
        i = int(pos[0])
        ok = False
        for k in (1, 2, 3):
            if i + k < len(g) and bool(g.loc[i + k, "conf_buy"]):
                turn[k] += 1
                ok = True
                break
        if not ok:
            never += 1
    tot = sum(turn.values()) + never
    print("\n--- 待确认机会（新口径：机会版零闸门）---")
    print(f"  首次进入且未确认事件 {tot} 次: 1天内转正式 {turn[1]} / "
          f"2天内 {turn[2]} / 3天内 {turn[3]} / 未转 {never}")
    if tot:
        print(f"  3天内累计转正式率 = {(tot-never)/tot*100:.1f}%  "
              f"(旧口径 52.8% 基于含闸门的 raw_state，已失效)")
    w = d[d["watch"]]
    print(f"  观察池全部样本 N={len(w)}  hit20={hit_rate(w['fwd20']):.1f}%  "
          f"med20={med_ret(w['fwd20']):+.2f}  | 同期市场 hit20={hit_rate(d['fwd20']):.1f}%")


def main(argv=None):
    ap = argparse.ArgumentParser(description="九宫格规则长周期回测")
    ap.add_argument("--start", default="2023-05-10")
    ap.add_argument("--end", default=None)
    ap.add_argument("--dump-csv", action="store_true", help="明细存到系统临时目录")
    ap.add_argument("--from-csv", default=None,
                    help="从已导出的面板 CSV 读取（跳过 90 板块重算，秒级复跑）")
    args = ap.parse_args(argv)
    print("=" * 92)
    print(f"九宫格规则回测  start={args.start}  end={args.end or '最新'}")
    print(f"数据: {PARQUET_DIR}  |  口径: 样本级、fwd 先 dropna"
          + ("  |  来源: 缓存CSV" if args.from_csv else ""))
    print("=" * 92)
    if args.from_csv:
        df = pd.read_csv(args.from_csv, parse_dates=["date"])
        for c in ("fwd5", "fwd10", "fwd20", "rs_pct", "rs_pos", "cross"):
            if c in df.columns:
                df[c] = pd.to_numeric(df[c], errors="coerce")
    else:
        df = build_panel(args.start, args.end)
    if df.empty:
        print("面板为空，检查数据目录"); sys.exit(1)
    print_overview(df)
    print_robustness(df, "year", "分年")
    print_robustness(df, "yq", "分季")
    print_robustness(df, "ym", "分月")
    print_cross_bands(df)
    print_nine_features(df)
    print_feature_robustness(df)
    conversion_rate(df)
    if args.dump_csv:
        out = os.path.join(tempfile.gettempdir(), "backtest_state_rules_panel.csv")
        df.to_csv(out, index=False, encoding="utf-8-sig")
        print(f"\n明细已存: {out}")
    print("\n完成。")


if __name__ == "__main__":
    main()

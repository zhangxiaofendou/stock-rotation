# -*- coding: utf-8 -*-
"""底背离事件跟踪：板块出现⑨底背离后，持续跟踪其「前翻倍/涨80%+ 且深回调」个股走势，
直到板块出现顶部信号（①领涨减速 / ④强转弱）才结束（2026-12-05）。

用户需求（2026-12-05）：
  1. 每天出现的底背离都要留档——否则信号只出现一天就没了，无法持续关注。
  2. 跟踪对象：该板块里「上一周期涨幅≥80% 且 触发日回撤≥50%」的个股。
  3. 每日记录这些个股的走势，直到板块出现顶部信号。

设计：
  - 回溯生成全部历史事件（便于看历史表现），并标出仍在跟踪中的。
  - 防未来函数：前周期涨幅、回撤、结束日都只用「触发日/当日之前」的数据。
  - 输出 config/double_off_tracking.json，随仓库发布，云端零计算读取。

用法：
  python -m data.track_double_off            # 生成/刷新 JSON
  python -m data.track_double_off --summary  # 只打印摘要
"""
import json
import sys
import os
import argparse
from datetime import datetime

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from config.settings import PARQUET_DIR, PERSIST_DIR  # noqa: E402
from data.build_stock_hist import offline_sector_components, load_stock_names  # noqa: E402
from model.swing_cycle import DEFAULT_THRESHOLD  # noqa: E402

# 参数（可在页面/调用处调整）
TRIGGER_STATES = {"⑨底背离"}              # 触发：底背离
END_STATES = {"①领涨减速", "④强转弱"}       # 结束：顶部信号
MIN_PRIOR_GAIN = 0.80                       # 上一周期至少涨 80%
MIN_DRAWDOWN = 0.50                         # 触发日距前高回撤至少 50%
MAX_EPISODE_DAYS = 250                      # 单事件最多跟踪 250 个交易日（防无限膨胀）
STATIC_PATH = os.path.join(ROOT, "config", "double_off_tracking.json")  # 随仓库发布的静态兜底
# live 路径：每日管线写入持久卷（重启保留）；云端首次部署无 live 时用 STATIC_PATH 兜底
try:
    from config.settings import PERSIST_DIR as _PERSIST_DIR
    LIVE_PATH = os.path.join(str(_PERSIST_DIR), "double_off_tracking.json")
except Exception:  # noqa: BLE001
    LIVE_PATH = os.path.join(ROOT, ".persist", "double_off_tracking.json")


def all_up_cycles(dates, closes, threshold=DEFAULT_THRESHOLD):
    """返回全部 low→high 上涨段 [(start_date, end_date, gain, peak_price)]，因果。"""
    n = min(len(dates), len(closes))
    d, c = list(dates)[:n], list(closes)[:n]
    seq = [(d[i], float(c[i])) for i in range(n)
           if c[i] is not None and float(c[i]) > 0 and float(c[i]) == float(c[i])]
    if len(seq) < 30:
        return []
    thr = max(0.01, float(threshold))
    pivots, trend = [], None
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
                pivots.append((lo_i, lo_p, "low")); trend, hi_i, hi_p = 1, i, p; lo_i, lo_p = i, p
            elif hi_p > 0 and p <= hi_p * (1 - thr):
                pivots.append((hi_i, hi_p, "high")); trend, lo_i, lo_p = -1, i, p; hi_i, hi_p = i, p
        elif trend == 1:
            if p > hi_p:
                hi_i, hi_p = i, p
            elif hi_p > 0 and p <= hi_p * (1 - thr):
                pivots.append((hi_i, hi_p, "high")); trend, lo_i, lo_p = -1, i, p; hi_i, hi_p = i, p
        else:
            if p < lo_p:
                lo_i, lo_p = i, p
            elif lo_p > 0 and p >= lo_p * (1 + thr):
                pivots.append((lo_i, lo_p, "low")); trend, hi_i, hi_p = 1, i, p; lo_i, lo_p = i, p
    out = []
    for k in range(1, len(pivots)):
        idx_h, p_h, kind_h = pivots[k]
        idx_l, p_l, kind_l = pivots[k - 1]
        if kind_h == "high" and kind_l == "low" and p_l > 0 and p_h > p_l:
            out.append((seq[idx_l][0], seq[idx_h][0], p_h / p_l - 1.0, float(p_h)))
    return out


def load_state_series(sm, code):
    try:
        s = sm.calc_state_series(code)
        if s is None or s.empty or "state" not in s.columns:
            return None
        s = s.copy()
        s["date"] = pd.to_datetime(s["date"]).dt.strftime("%Y-%m-%d")
        return s[["date", "state"]].sort_values("date").reset_index(drop=True)
    except Exception:
        return None


def nine_trigger_dates(dates, states, start, end, trigger_states=None):
    """事件窗口内所有「底背离触发日」（每次从非触发态进入触发态的那一天）。

    纯函数便于自检。start/end 为索引区间（含 start、不含 end）。
    返回按日期升序的列表（含首次触发日 dates[start]）。
    """
    trigger_states = trigger_states or TRIGGER_STATES
    out = []
    prev_trigger = False
    for k in range(start, min(end, len(states))):
        is_trigger = states[k] in trigger_states
        if is_trigger and not prev_trigger:
            out.append(dates[k])
        prev_trigger = is_trigger
    return out


def build_tracking():
    from model.state_machine import StateMachine
    from data.storage.parquet_store import ParquetStore
    from data.storage.sqlite_store import SQLiteStore
    sm = StateMachine(ParquetStore(), SQLiteStore())
    names = load_stock_names()

    sectors = [p.stem for p in (PARQUET_DIR / "index_hist").glob("*.parquet")
               if p.stem.startswith("881")]
    comps = offline_sector_components(sectors)

    # 预读个股收盘（date->close）与全部周期段
    stock_close, stock_cycles = {}, {}
    for f in (PARQUET_DIR / "stock_hist").glob("*.parquet"):
        code = f.stem
        try:
            d = pd.read_parquet(f, columns=["date", "close"]).dropna(subset=["close"])
        except Exception:
            continue
        if len(d) < 60:
            continue
        d["date"] = pd.to_datetime(d["date"]).dt.strftime("%Y-%m-%d")
        s = d.set_index("date")["close"].sort_index()
        stock_close[code] = s
        stock_cycles[code] = all_up_cycles(list(s.index), list(s.values))

    # 2026-12-19 修复：跟踪中事件的 track_end 用「个股数据最新日」而非板块状态序列末日。
    # 板块状态序列(index_hist)可能落后于个股数据，导致刚触发的事件 daily 只有 1 个点、
    # 表格「触发至今」显示「—」、图只有一根竖线（用户截图的 bug）。
    stock_last_date = max((s.index.max() for s in stock_close.values() if len(s)), default="")

    episodes = []
    for sec in sectors:
        ss = load_state_series(sm, sec)
        if ss is None or ss.empty:
            continue
        dates = ss["date"].tolist()
        states = ss["state"].astype(str).tolist()
        members = comps.get(sec, [])
        # 找所有触发日，但**同一板块从首次底背离到顶背离之间只算一个事件**
        # （2026-12-05 修：原按天建档 → 938个重复事件、JSON膨胀。连续底背离应合并）
        i = 0
        n_dates = len(dates)
        while i < n_dates:
            if states[i] not in TRIGGER_STATES:
                i += 1
                continue
            dt = dates[i]
            # 找结束日：触发之后首个顶部信号
            end_idx, end_state = None, None
            for j in range(i + 1, min(i + 1 + MAX_EPISODE_DAYS, n_dates)):
                if states[j] in END_STATES:
                    end_idx, end_state = j, states[j]
                    break
            track_end = dates[end_idx] if end_idx is not None else stock_last_date
            status = "closed" if end_idx is not None else "tracking"
            # 2026-12-21：记录本事件窗口内**每一次**底背离触发日（含首次）。
            # 同一事件可能多次重回⑨（如汽车整车建档08-21后又12-09再触发），
            # 最近一次=最后一个，供页面标题/走势图竖线标记用。
            episode_end_idx = end_idx if end_idx is not None else n_dates
            nines = nine_trigger_dates(dates, states, i, episode_end_idx)
            last_nine = nines[-1] if nines else dt

            # 选股：触发日之前已有 ≥80% 周期，且当日回撤 ≥50%
            picks = []
            for code in members:
                s = stock_close.get(code)
                if s is None or dt not in s.index:
                    continue
                cyc = stock_cycles.get(code, [])
                priors = [(e, pk, g) for (s0, e, g, pk) in cyc if g >= MIN_PRIOR_GAIN and e < dt]
                if not priors:
                    continue
                last_e, last_pk, last_gain = sorted(priors, key=lambda x: x[0])[-1]
                cur = float(s.loc[dt])
                if last_pk <= 0:
                    continue
                dd = 1.0 - cur / last_pk
                if dd < MIN_DRAWDOWN:
                    continue
                # 记录触发日到结束日的每日收盘（只取 <= track_end）
                win = s[(s.index >= dt) & (s.index <= track_end)]
                daily = [{"date": str(dd_), "close": round(float(v), 3)}
                         for dd_, v in win.items()]
                # 每日涨跌幅
                prev = None
                for row in daily:
                    row["pct"] = None if prev is None else round((row["close"] / prev - 1) * 100, 2)
                    prev = row["close"]
                picks.append({
                    "code": code, "name": names.get(code, code),
                    "prior_gain": round(float(last_gain), 3),
                    "prior_peak_date": last_e, "prior_peak": round(last_pk, 3),
                    "drawdown_at_trigger": round(dd * 100, 1),
                    "daily": daily,
                })
            if picks:
                episodes.append({
                    "id": f"{sec}@{dt}",
                    "sector": sec,
                    "sector_name": _sector_name(sec),
                    "trigger_date": dt,
                    "trigger_state": states[i],
                    "nine_dates": nines,          # 本事件窗口内所有⑨触发日（升）
                    "last_nine_date": last_nine,  # 最近一次⑨触发日（图竖线/标题用）
                    "status": status,
                    "close_date": dates[end_idx] if end_idx is not None else None,
                    "close_state": end_state,
                    "track_end": track_end,
                    "stocks": picks,
                })
            # 推进：整个「底背离→顶部」区间已处理完，跳到结束后继续找下一轮；
            # 若未找到顶部信号（仍在跟踪），本板块扫描结束。
            i = (end_idx + 1) if end_idx is not None else n_dates

    payload = {
        "_meta": {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "schema_version": 2,  # v2(2026-12-21)：事件加 nine_dates/last_nine_date
            "data_end": stock_last_date,
            "params": {
                "trigger_states": sorted(TRIGGER_STATES),
                "end_states": sorted(END_STATES),
                "min_prior_gain": MIN_PRIOR_GAIN,
                "min_drawdown": MIN_DRAWDOWN,
                "max_episode_days": MAX_EPISODE_DAYS,
            },
            "episodes": len(episodes),
            "tracking": sum(1 for e in episodes if e["status"] == "tracking"),
            "note": "底背离触发；顶部信号(①领涨减速/④强转弱)结束。仅描述性跟踪，不构成买卖建议。",
        },
        "episodes": episodes,
    }
    return payload


def _sector_name(sec):
    try:
        u = json.load(open(os.path.join(ROOT, "config", "em_industry_universe.json"),
                           encoding="utf-8"))
        return u.get(sec, sec)
    except Exception:
        return sec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--summary", action="store_true")
    ap.add_argument("--static", action="store_true", help="写仓库静态基线（默认写持久卷 live）")
    args = ap.parse_args()
    payload = build_tracking()
    m = payload["_meta"]
    print(f"事件数: {m['episodes']}（跟踪中 {m['tracking']}） 数据截至 {m['data_end']}")
    if not args.summary:
        out = STATIC_PATH if args.static else LIVE_PATH
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        size = os.path.getsize(out) / 1024 / 1024
        print(f"已写入 {out}（{size:.2f} MB）")
    else:
        for e in payload["episodes"][-5:]:
            print(f"  {e['sector_name']}({e['sector']}) {e['trigger_date']} "
                  f"{e['status']} {len(e['stocks'])}只 结束={e['close_date']}({e['close_state']})")


if __name__ == "__main__":
    main()

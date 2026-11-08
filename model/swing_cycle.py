# -*- coding: utf-8 -*-
"""个股「上一轮上涨周期」识别（纯函数，无 IO / 无 UI 依赖）。

需求（2026-11-08）：页面要列出「个股自己上一轮上涨周期涨幅」超过 100% 的前 5 只股票。
「上一轮上涨周期」不是固定窗口涨幅，而是该股**最近一段真正走出来的上涨波段**（低点 → 高点）。

算法：ZigZag（阈值反转法），只用收盘价：
  - 从序列起点顺序扫描，价格从低点反向走出 >= threshold 才确认「低点」，
    从高点向下走出 >= threshold 才确认「高点」。
  - 小幅震荡被自动跳过，不会把噪音当成一段上涨。
  - **因果/无未来函数**：任何时点只用当日及以前的收盘价，适合直接用于线上展示。

返回最近一段「低点 → 高点」波段；若最后一段仍在上涨途中（尚未回落 threshold），
标记 ``ongoing=True``，峰值为当前最高价 —— 这样「正在进行中的上一轮上涨」也能被看到。
"""
from typing import Optional

DEFAULT_THRESHOLD = 0.20   # 20% 波动才构成一段（过滤横向噪音）
MIN_BARS = 30              # 少于 30 根日线不判读


def find_last_up_cycle(dates, closes, threshold: float = DEFAULT_THRESHOLD,
                       min_bars: int = MIN_BARS) -> Optional[dict]:
    """返回最近一段「谷→峰」上涨波段；无有效波段或样本不足时返回 None。

    Args:
        dates: 与 closes 等长的日期序列（list / pd.Series，元素可为 str 或 datetime）
        closes: 收盘价序列（list / pd.Series）
        threshold: 反转阈值（0.20 = 20%）
        min_bars: 最少样本根数

    Returns:
        dict(start_date, start_price, end_date, end_price, gain, ongoing, bars)
        gain 为区间涨幅（0.65 = +65%）；ongoing=True 表示该段尚未结束（仍在上行）。
    """
    if dates is None or closes is None:
        return None
    d = list(dates)
    c = list(closes)
    n = min(len(d), len(c))
    if n < max(2, int(min_bars)):
        return None
    d, c = d[:n], c[:n]

    # 清洗：跳过非正价格（停牌/缺失），保持日期对齐
    seq = [(d[i], float(c[i])) for i in range(n)
           if c[i] is not None and _is_positive(c[i])]
    if len(seq) < max(2, int(min_bars)):
        return None

    thr = max(0.01, float(threshold))
    pivots = []  # [(idx_in_seq, price, "low"/"high")]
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
        elif trend == 1:  # 上行中：跟踪最高，回撤超阈值则确认高点
            if p > hi_p:
                hi_i, hi_p = i, p
            elif hi_p > 0 and p <= hi_p * (1 - thr):
                pivots.append((hi_i, hi_p, "high"))
                trend, lo_i, lo_p = -1, i, p
                hi_i, hi_p = i, p
        else:             # 下行中：跟踪最低，反弹超阈值则确认低点
            if p < lo_p:
                lo_i, lo_p = i, p
            elif lo_p > 0 and p >= lo_p * (1 + thr):
                pivots.append((lo_i, lo_p, "low"))
                trend, hi_i, hi_p = 1, i, p
                lo_i, lo_p = i, p

    ongoing = False
    if trend == 1 and hi_i > 0:
        # 最后一段仍在上行：把当前最高点当作「进行中的峰」
        pivots.append((hi_i, hi_p, "high"))
        ongoing = True

    # 从后往前找最近一组 low → high
    for k in range(len(pivots) - 1, 0, -1):
        idx_h, p_h, kind_h = pivots[k]
        if kind_h != "high":
            continue
        idx_l, p_l, kind_l = pivots[k - 1]
        if kind_l != "low" or p_l <= 0 or p_h <= p_l:
            continue
        return {
            "start_date": seq[idx_l][0],
            "start_price": p_l,
            "end_date": seq[idx_h][0],
            "end_price": p_h,
            "gain": p_h / p_l - 1.0,
            "ongoing": bool(ongoing and k == len(pivots) - 1),
            "bars": len(seq),
        }
    return None


def _is_positive(v) -> bool:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return False
    return f > 0 and f == f  # 排除 NaN


def last_cycle_gain(dates, closes, threshold: float = DEFAULT_THRESHOLD,
                    min_bars: int = MIN_BARS) -> Optional[float]:
    """便捷函数：只取最近一段上涨周期的区间涨幅；无则 None。"""
    cyc = find_last_up_cycle(dates, closes, threshold=threshold, min_bars=min_bars)
    return None if cyc is None else float(cyc["gain"])


def format_cycle(cyc: dict) -> str:
    """列表/悬浮用的短描述：如「2026-01-05 → 2026-04-18 +126.3%（进行中）」。"""
    if not cyc:
        return "—"
    start = str(cyc.get("start_date"))[:10]
    end = str(cyc.get("end_date"))[:10]
    gain = cyc.get("gain") or 0.0
    tail = "（进行中）" if cyc.get("ongoing") else ""
    return f"{start} → {end} {gain * 100:+.1f}%{tail}"

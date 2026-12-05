# -*- coding: utf-8 -*-
"""底背离跟踪页（2026-12-05）。

板块出现⑨底背离后建档，跟踪其「上一周期涨幅≥80% 且 触发日回撤≥50%」的个股每日走势，
直到板块出现顶部信号（①领涨减速 / ④强转弱）才结束。

数据来自离线生成的 config/double_off_tracking.json（随仓库发布，云端零计算）。
**纯描述性跟踪，不构成买卖建议，不含预测含义。**
"""
import json
import os

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TRACK_PATH = os.path.join(ROOT, "config", "double_off_tracking.json")


@st.cache_data(ttl=1800, show_spinner=False)
def _load():
    try:
        with open(TRACK_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def _cum_pct(daily):
    """触发日至今累计涨跌幅（相对触发日收盘）。"""
    if not daily or len(daily) < 2:
        return None
    first = daily[0].get("close")
    last = daily[-1].get("close")
    if not first or not last:
        return None
    return (last / first - 1.0) * 100


def _mini_trend(daily, title, key):
    """迷你走势图：每日收盘。红涨绿跌（A股习惯）。"""
    if not daily:
        return
    dates = [d["date"] for d in daily]
    closes = [d["close"] for d in daily]
    up = closes[-1] >= closes[0] if len(closes) >= 2 else True
    color = "#b3261e" if up else "#1a7f3c"
    fig = go.Figure(go.Scatter(
        x=dates, y=closes, mode="lines",
        line=dict(color=color, width=1.8),
        hovertemplate="%{x}<br>收盘 %{y:.2f}<extra></extra>",
    ))
    fig.update_layout(height=110, margin=dict(l=8, r=8, t=8, b=8),
                      showlegend=False, title=None,
                      xaxis=dict(showticklabels=True, tickfont=dict(size=9), nticks=4),
                      yaxis=dict(tickfont=dict(size=9), nticks=3))
    st.plotly_chart(fig, width="stretch", key=key)


def _render_episode(ep):
    """单个事件卡片。"""
    status = ep.get("status")
    badge = "🟢 跟踪中" if status == "tracking" else "⚪ 已结束"
    close_info = ""
    if status == "closed":
        close_info = f" · 结束 {ep.get('close_date')}（{ep.get('close_state')}）"
    label = (f"{badge} | {ep.get('sector_name')}（{ep.get('sector')}）"
             f" · 触发 {ep.get('trigger_date')} {ep.get('trigger_state')}"
             f" · {len(ep.get('stocks', []))} 只{close_info}")
    with st.expander(label, expanded=(status == "tracking")):
        # 事件摘要：各股累计表现
        rows = []
        for s in ep.get("stocks", []):
            cum = _cum_pct(s.get("daily"))
            rows.append({
                "个股": f"{s.get('name')}（{s.get('code')}）",
                "上周期涨幅": f"{s.get('prior_gain', 0) * 100:.0f}%",
                "前高日": s.get("prior_peak_date"),
                "触发日回撤": f"{s.get('drawdown_at_trigger', 0):.0f}%",
                "触发至今": "—" if cum is None else f"{cum:+.1f}%",
            })
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        # 逐股迷你走势
        cols = st.columns(min(3, max(1, len(ep.get("stocks", [])))))
        for i, s in enumerate(ep.get("stocks", [])):
            with cols[i % len(cols)]:
                st.caption(f"**{s.get('name')}**（{s.get('code')}）"
                           f" · 上周期 +{s.get('prior_gain', 0) * 100:.0f}%"
                           f" · 回撤 {s.get('drawdown_at_trigger', 0):.0f}%")
                _mini_trend(s.get("daily"),
                            f"{s.get('name')}走势",
                            key=f"dotrend_{ep.get('id')}_{s.get('code')}")


def render():
    st.title("🔻 底背离跟踪")
    st.caption(
        "板块出现⑨底背离后建档，跟踪其「上一周期涨幅≥80% 且 触发日回撤≥50%」的个股每日走势，"
        "直到板块出现顶部信号（①领涨减速 / ④强转弱）才结束。"
    )
    payload = _load()
    meta = payload.get("_meta") or {}
    episodes = payload.get("episodes") or []
    if not episodes:
        st.info("跟踪数据尚未生成。每日管线会自动刷新；也可运行 "
                "`python -m data.track_double_off` 立即生成。")
        return
    st.caption(
        f"数据截至 {meta.get('data_end', '—')} · 生成 {meta.get('generated_at', '—')} · "
        f"共 {meta.get('episodes', len(episodes))} 个事件（跟踪中 {meta.get('tracking', 0)}）"
    )
    st.info("**纯描述性跟踪，不构成投资建议。** 信号有效性依赖市场环境，"
            "弱市中可能失效；本页只帮你持续观察，不含买卖含义。")

    c1, c2 = st.columns([1, 2])
    with c1:
        only_tracking = st.checkbox("只看跟踪中", value=True)
    with c2:
        sectors = sorted({e.get("sector_name") for e in episodes})
        pick = st.multiselect("板块筛选（空=全部）", sectors, default=[])

    show = [e for e in episodes if (not only_tracking or e.get("status") == "tracking")]
    if pick:
        show = [e for e in show if e.get("sector_name") in pick]
    # 跟踪中在前、触发日新→旧（稳定排序：先按日期降序，再按状态分组）
    show.sort(key=lambda e: e.get("trigger_date") or "", reverse=True)
    show.sort(key=lambda e: e.get("status") != "tracking")

    st.caption(f"显示 {len(show)} 个事件")
    if not show:
        st.info("当前筛选条件下没有事件。")
        return
    for ep in show:
        _render_episode(ep)

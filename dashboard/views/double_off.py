# -*- coding: utf-8 -*-
"""底背离跟踪页（2026-12-05）。

板块出现⑨底背离后建档，跟踪其「上一周期涨幅≥80% 且 触发日回撤≥50%」的个股每日走势，
直到板块出现顶部信号（①领涨减速 / ④强转弱）才结束。

数据来自离线生成的 config/double_off_tracking.json（随仓库发布，云端零计算）。
**纯描述性跟踪，不构成买卖建议，不含预测含义。**
"""
import json
import os
from datetime import datetime, timedelta

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from config.settings import PARQUET_DIR

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STATIC_PATH = os.path.join(ROOT, "config", "double_off_tracking.json")  # 静态兜底
STOCK_DIR = os.path.join(str(PARQUET_DIR), "stock_hist")
try:
    from config.settings import PERSIST_DIR as _PERSIST_DIR
    LIVE_PATH = os.path.join(str(_PERSIST_DIR), "double_off_tracking.json")
except Exception:  # noqa: BLE001
    LIVE_PATH = os.path.join(ROOT, ".persist", "double_off_tracking.json")
WINDOW_DAYS = 180  # 展示触发日之前 6 个月（自然日）起的走势

# 涨红跌绿（A股习惯）
C_UP = "#b3261e"
C_DOWN = "#1a7f3c"


@st.cache_data(ttl=3600, show_spinner=False)
def _stock_window(code, trigger_date, track_end):
    """读取个股「触发日前6个月 ~ 跟踪结束」的收盘序列。

    返回 (dates, closes)；读不到则返回空。云端种子包含 date/close 两列，足够绘制。
    """
    path = os.path.join(STOCK_DIR, f"{code}.parquet")
    if not os.path.exists(path):
        return [], []
    try:
        df = pd.read_parquet(path, columns=["date", "close"]).dropna(subset=["close"])
        df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
        start = (datetime.strptime(trigger_date, "%Y-%m-%d") - timedelta(days=WINDOW_DAYS)).strftime("%Y-%m-%d")
        df = df[(df["date"] >= start) & (df["date"] <= track_end)].sort_values("date")
        return df["date"].tolist(), [float(v) for v in df["close"]]
    except Exception:  # noqa: BLE001
        return [], []


@st.cache_data(ttl=600, show_spinner=False)
def _my_stock_codes(user_id=""):
    """当前用户持仓的个股代码集合，用于在事件表格里标出「我持有的那只」。"""
    try:
        from dashboard.views.portfolio import get_holdings_service
        pos = get_holdings_service(user_id).positions()
        if pos is None or pos.empty or "security_code" not in pos.columns:
            return set()
        return {str(c).strip() for c in pos["security_code"].dropna().astype(str) if c.strip()}
    except Exception:  # noqa: BLE001
        return set()


@st.cache_data(ttl=600, show_spinner=False)
def _my_holdings_by_sector(user_id=""):
    """{行业代码881xxx: [(个股代码, 名称), ...]}，在事件卡片里列出「我持有的该行业个股」。

    即使持仓股未进入跟踪名单（没翻倍/回撤不够），也让用户看到自己持有什么。
    """
    try:
        from dashboard.views.portfolio import get_holdings_service
        pos = get_holdings_service(user_id).positions()
        if pos is None or pos.empty or "security_code" not in pos.columns:
            return {}
        out = {}
        for _, r in pos.iterrows():
            sec = str(r.get("sector_code") or "").strip()
            if not sec or sec == "nan":
                continue
            out.setdefault(sec, []).append(
                (str(r["security_code"]).strip(), str(r.get("security_name") or "").strip()))
        return out
    except Exception:  # noqa: BLE001
        return {}


@st.cache_data(ttl=600, show_spinner=False)
def _my_sector_codes(user_id=""):
    """当前用户持仓涉及的行业代码集合（881xxx），用于把持仓行业排到最前。

    读持仓表 sector_code（东财口径，与底背离事件的 sector 同源）。失败返回空集，
    不影响页面正常展示。
    """
    try:
        from dashboard.views.portfolio import get_holdings_service
        svc = get_holdings_service(user_id)
        pos = svc.positions()
        if pos is None or pos.empty or "sector_code" not in pos.columns:
            return set()
        return {str(c).strip() for c in pos["sector_code"].dropna().astype(str) if c.strip()}
    except Exception:  # noqa: BLE001
        return set()


@st.cache_data(ttl=1800, show_spinner=False)
def _load():
    """在 live（持久卷）与 static（仓库）之间选**更新**的那份。

    2026-12-21 根因修复：云端持久卷残留旧 schema（v1，无 nine_dates），
    原逻辑「live 优先」会一直读旧数据，导致新字段/新标记永远不生效。
    改为按 (schema_version, generated_at) 选最新的：
      - 旧 live + 新 static → 用 static（新代码随仓库发布）
      - 新 live（每日管线已用新代码重建）→ 用 live（数据更新）
    """
    best, best_key = None, (-1, "")
    for path in (LIVE_PATH, STATIC_PATH):
        try:
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            if not d.get("episodes"):
                continue
            meta = d.get("_meta") or {}
            try:
                schema = int(meta.get("schema_version") or 1)
            except (TypeError, ValueError):
                schema = 1
            key = (schema, str(meta.get("generated_at") or ""))
            if key > best_key:
                best_key, best = key, d
        except Exception:  # noqa: BLE001
            continue
    return best or {}


@st.cache_data(ttl=600, show_spinner=False)
def enrich_daily_from_parquet(code, trigger_date, daily_json):
    """页面渲染兜底：JSON daily 落后/只有1点时，从个股 parquet 重算到最新收盘日。

    缓存 10 分钟：同一只股票只算一次（实测 303 只全量补全 4.2 秒，不缓存会每次交互重跑）。

    2026-12-19 根因：云端 live JSON 的 track_end 停在触发日，daily 只1点 →
    表格「触发至今」全「—」、图只有一根竖线。这里不依赖后台 JSON 是否刷新，
    直接从 parquet 现场补全，页面永远显示到最新。
    """
    try:
        daily = json.loads(daily_json) if daily_json else []
    except Exception:  # noqa: BLE001
        daily = []
    out = [dict(d) for d in daily if d.get("date") and d.get("close") is not None]
    json_last = max((str(d["date"])[:10] for d in out), default="")
    path = os.path.join(STOCK_DIR, f"{code}.parquet")
    if not os.path.exists(path):
        return out
    try:
        df = pd.read_parquet(path, columns=["date", "close"]).dropna(subset=["close"])
        df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
        df = df[(df["date"] >= trigger_date)].sort_values("date")
        pq_last = df["date"].iloc[-1] if not df.empty else ""
        if json_last and json_last >= pq_last:  # JSON 已覆盖到最新，不重复劳动
            return out
        closes = [float(v) for v in df["close"]]
        rebuilt = []
        for i, (_, r) in enumerate(df.iterrows()):
            close = float(r["close"])
            pct = None if i == 0 or not closes[i - 1] else (close / closes[i - 1] - 1) * 100
            rebuilt.append({"date": str(r["date"])[:10], "close": close, "pct": pct})
        return rebuilt
    except Exception:  # noqa: BLE001
        return out


def _cum_pct(daily):
    """触发日至今累计涨跌幅（相对触发日收盘）。"""
    if not daily or len(daily) < 2:
        return None
    first = daily[0].get("close")
    last = daily[-1].get("close")
    if not first or not last:
        return None
    return (last / first - 1.0) * 100


def split_trend_points(dates, closes, daily):
    """把走势拆成 (触发前灰线, 触发后红线)。红线以 JSON daily 为准（权威、到最新收盘日），
    parquet 落后时也不会让红线提前结束。纯函数便于自检。"""
    post = [(str(d["date"])[:10], float(d["close"])) for d in daily
            if d.get("date") and d.get("close") is not None]
    if not post:
        post = [(d, c) for d, c in zip(dates, closes)]
    pre = [(d, c) for d, c in zip(dates, closes) if d < (post[0][0] if post else "")]
    return pre, post


def _mini_trend(code, trigger_date, track_end, prior_peak_date, prior_peak, daily, key,
                mark_date=None):
    """展示触发日前6个月起的走势。

    - 灰线 = 触发前（回撤过程）；红/绿线 = 触发后（跟踪期）。
    - 小三角标出上周期高点，竖线标出最近一次底背离触发日（mark_date，缺省=建档触发日）。
    - 读不到个股文件时，退化为只画 daily（触发后那段）。
    """
    dates, closes = _stock_window(code, trigger_date, track_end)
    if not dates:
        dates = [d["date"] for d in daily]
        closes = [d["close"] for d in daily]
    if not dates:
        return

    # 2026-12-18 修复：红线以 JSON daily 为准（与表格同源、到最新收盘日），
    # parquet 落后也不会让跟踪段提前结束。触发前灰线仍用 parquet。
    pre, post = split_trend_points(dates, closes, daily)
    fig = go.Figure()
    if pre:
        fig.add_trace(go.Scatter(x=[x for x, _ in pre], y=[y for _, y in pre],
                                 mode="lines", line=dict(color="#B4B2A9", width=1.5),
                                 name="触发前", hovertemplate="%{x}<br>收盘 %{y:.2f}<extra></extra>"))
    if post:
        up = post[-1][1] >= post[0][1]
        color = C_UP if up else C_DOWN
        fig.add_trace(go.Scatter(x=[x for x, _ in post], y=[y for _, y in post],
                                 mode="lines", line=dict(color=color, width=2.0),
                                 name="跟踪期", hovertemplate="%{x}<br>收盘 %{y:.2f}<extra></extra>"))
    # 上周期高点标记
    if prior_peak_date and prior_peak and prior_peak_date in dates:
        fig.add_trace(go.Scatter(x=[prior_peak_date], y=[float(prior_peak)],
                                 mode="markers", marker=dict(symbol="triangle-down", size=8, color="#185FA5"),
                                 name="上周期高点", hovertemplate="上周期高点 %{y:.2f}<extra></extra>"))
    # 底背离竖线：标最近一次触发日（2026-12-21 用户要求）；缺省回退建档触发日
    mark = mark_date or trigger_date
    if mark in dates:
        fig.add_vline(x=mark, line_width=1, line_dash="dash", line_color="#E65100")
        fig.add_annotation(x=mark, y=max(closes), text="底背离", showarrow=False,
                           yshift=8, font=dict(size=9, color="#E65100"))

    fig.update_layout(height=150, margin=dict(l=8, r=8, t=16, b=8),
                      showlegend=False,
                      xaxis=dict(tickfont=dict(size=9), nticks=4),
                      yaxis=dict(tickfont=dict(size=9), nticks=3, autorange=True))
    st.plotly_chart(fig, width="stretch", key=key)


def sort_episodes(episodes, mine_codes):
    """事件排序：持仓行业最优先 → 跟踪中优先 → 触发日新→旧（稳定排序）。"""
    show = sorted(episodes, key=lambda e: e.get("trigger_date") or "", reverse=True)
    show.sort(key=lambda e: e.get("status") != "tracking")
    show.sort(key=lambda e: str(e.get("sector")) not in mine_codes)
    return show


def sort_stocks_by_drawdown(stocks):
    """事件内个股按「触发日回撤」从大到小排（2026-12-20 用户要求）。纯函数便于自检。"""
    def _dd(s):
        try:
            return float(s.get("drawdown_at_trigger") or 0)
        except (TypeError, ValueError):
            return 0.0
    return sorted(stocks, key=_dd, reverse=True)


def golden_cross_flag(dates, closes, lookback=20, ma_s=5, ma_m=10, ma_l=20):
    """检测序列末端 lookback 日内是否出现「金叉启动」（纯函数，便于自检）。

    金叉启动 = MA5 上穿 MA10，且此后 5 日内 MA5/MA10 都站上 MA20
    （与回测 backtest_ma_cross.py 的 cross20 口径一致）。
    返回 (确认日 YYYY-MM-DD, 距今交易日数) 或 None。
    """
    if not dates or not closes or len(dates) != len(closes) or len(closes) < ma_l + 2:
        return None
    s = pd.Series([float(x) for x in closes], dtype="float64")
    a = s.rolling(ma_s).mean()
    b = s.rolling(ma_m).mean()
    c = s.rolling(ma_l).mean()
    n = len(s)
    start = max(ma_l + 1, n - lookback)
    for j in range(start, n):
        if pd.isna(a.iloc[j]) or pd.isna(b.iloc[j]) or pd.isna(a.iloc[j - 1]) or pd.isna(b.iloc[j - 1]):
            continue
        if not (a.iloc[j] >= b.iloc[j] and a.iloc[j - 1] < b.iloc[j - 1]):
            continue
        for x in range(j, min(j + 6, n)):
            if pd.notna(c.iloc[x]) and a.iloc[x] > c.iloc[x] and b.iloc[x] > c.iloc[x]:
                return (str(dates[x])[:10], n - 1 - x)
    return None


@st.cache_data(ttl=600, show_spinner=False)
def _sector_golden(code):
    """板块金叉启动：读 881 板块 K 线最近状态（缓存 10 分钟）。"""
    try:
        f = os.path.join(str(PARQUET_DIR), "index_hist", f"{code}.parquet")
        if not os.path.exists(f):
            return None
        df = pd.read_parquet(f, columns=["日期", "收盘"]).dropna()
        df["日期"] = pd.to_datetime(df["日期"]).dt.strftime("%Y-%m-%d")
        df = df.sort_values("日期")
        return golden_cross_flag(df["日期"].tolist(), [float(v) for v in df["收盘"]])
    except Exception:  # noqa: BLE001
        return None


@st.cache_data(ttl=600, show_spinner=False)
def _stock_golden(code):
    """个股金叉启动：读个股 parquet 完整历史（不依赖 daily 起点，缓存 10 分钟）。"""
    try:
        path = os.path.join(STOCK_DIR, f"{code}.parquet")
        if not os.path.exists(path):
            return None
        df = pd.read_parquet(path, columns=["date", "close"]).dropna(subset=["close"])
        df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
        df = df.sort_values("date")
        return golden_cross_flag(df["date"].tolist(), [float(v) for v in df["close"]])
    except Exception:  # noqa: BLE001
        return None


def build_stock_rows(stocks, my_stocks, golden_map=None):
    """事件内个股表格：按触发日回撤降序，持仓股💼标记（不再强制置顶）。纯函数便于自检。

    golden_map: {code: (确认日, 距今天数)}，金叉启动的个股加「🔥金叉启动 日期」标记。
    """
    ordered = sort_stocks_by_drawdown(stocks)
    golden_map = golden_map or {}
    rows = []
    for s in ordered:
        held = str(s.get("code")) in my_stocks
        cum = _cum_pct(s.get("daily"))
        g = golden_map.get(str(s.get("code")))
        # 2026-12-21：个股金叉启动也标注确认日（与板块徽标一致）
        gold = f"🔥金叉启动 {str(g[0])[:10]}" if g else "—"
        rows.append({
            "个股": f"{'💼 ' if held else ''}{s.get('name')}（{s.get('code')}）",
            "上周期涨幅": f"{s.get('prior_gain', 0) * 100:.0f}%",
            "前高日": s.get("prior_peak_date"),
            "触发日回撤": f"{s.get('drawdown_at_trigger', 0):.0f}%",
            "触发至今": "—" if cum is None else f"{cum:+.1f}%",
            "金叉启动": gold,
        })
    return rows


def split_holdings_in_episode(ep_stocks, held_here):
    """把「我持有的该行业个股」分为 (在跟踪名单中, 不在名单中) 两组文案。纯函数便于自检。"""
    in_list = {str(s.get("code")) for s in ep_stocks}
    tracked, untracked = [], []
    for code, name in held_here:
        label = f"{code} {name}".strip()
        (tracked if code in in_list else untracked).append(label)
    return tracked, untracked


def sector_state_html(sector_code, states, golden=None):
    """板块当前九宫格状态徽标 HTML（确认版+机会版并排，2026-12-20 用户要求）。
    纯函数：states 由调用方传入（{code: {state,raw_state,trend,date}}），便于自检。
    golden: 金叉启动的 (确认日, 距今天数) 或 None；有则显示🔥金叉启动标记。
    """
    import html as _html
    row = (states or {}).get(str(sector_code)) or {}
    conf = str(row.get("state") or "—")
    raw = str(row.get("raw_state") or "—")
    trend = str(row.get("trend") or "—")
    sdate = str(row.get("date") or "—")
    try:
        from dashboard.components.state_card import STATE_COLORS, STATE_EMOJI, get_state_signal_color
    except Exception:  # noqa: BLE001
        STATE_COLORS, STATE_EMOJI = {}, {}
        def get_state_signal_color(_s):  # noqa: ANN001
            return "#9e9e9e"
    c_color = STATE_COLORS.get(conf, "#9E9E9E")
    r_color = STATE_COLORS.get(raw, "#9E9E9E")
    c_emoji = STATE_EMOJI.get(conf, "")
    r_emoji = STATE_EMOJI.get(raw, "")
    esc = _html.escape
    # 金叉启动标记（红底白字，A股涨红）
    gold_html = ""
    if golden:
        gdate = esc(str(golden[0])[:10])
        gold_html = (f"<span style='background:#c62828;color:#fff;border-radius:4px;"
                     f"padding:2px 8px;font-size:12px;font-weight:bold;margin-left:10px;'>"
                     f"🔥 金叉启动 {gdate}</span>")
    return (
        "<div style='border:1px solid #e0e0e0;border-radius:8px;padding:8px 12px;margin:6px 0;"
        "background:#fafafa;'>"
        f"<div style='font-size:12px;color:#666;margin-bottom:4px;'>"
        f"当前九宫格状态（数据截至 {esc(sdate)} · 趋势 {esc(trend)}）{gold_html}</div>"
        f"<div style='display:inline-block;margin-right:18px;'>"
        f"<span style='color:#888;font-size:11px;'>确认版</span> "
        f"<b style='color:{c_color};font-size:14px;'>{c_emoji} {esc(conf)}</b></div>"
        f"<div style='display:inline-block;'>"
        f"<span style='color:#888;font-size:11px;'>机会版(未防抖)</span> "
        f"<b style='color:{r_color};font-size:14px;'>{r_emoji} {esc(raw)}</b></div>"
        "</div>"
    )


def _sector_states_once():
    """取全部板块当前状态（news_mapping 自带 30 分钟缓存，避免每次 rerun 重算）。"""
    try:
        from dashboard.components.news_mapping import _sector_states
        return _sector_states()
    except Exception:  # noqa: BLE001
        return {}


def _render_episode(ep, is_mine=False, my_stocks=None, my_holdings_map=None):
    """单个事件卡片。is_mine=行业持仓；my_stocks=持仓个股；my_holdings_map={行业:[(代码,名)]}。"""
    my_stocks = my_stocks or set()
    my_holdings_map = my_holdings_map or {}
    # 2026-12-19：页面级兜底——每只股票的 daily 从 parquet 补全到最新，
    # 避免云端 JSON 未刷新时「触发至今」全「—」、图只有一根竖线。
    stocks = []
    for s in ep.get("stocks", []):
        s2 = dict(s)
        s2["daily"] = enrich_daily_from_parquet(
            s.get("code"), ep.get("trigger_date"), json.dumps(s.get("daily") or []))
        stocks.append(s2)
    ep = {**ep, "stocks": stocks}
    status = ep.get("status")
    badge = "🟢 跟踪中" if status == "tracking" else "⚪ 已结束"
    mine = "💼 " if is_mine else ""
    close_info = ""
    if status == "closed":
        close_info = f" · 结束 {ep.get('close_date')}（{ep.get('close_state')}）"
    # 2026-12-21：显示建档触发日 + 最近一次底背离日（若不同），图上竖线标最近一次
    last_nine = ep.get("last_nine_date") or ep.get("trigger_date")
    nine_dates = ep.get("nine_dates") or []
    if last_nine and last_nine != ep.get("trigger_date"):
        nine_info = f" · 触发 {ep.get('trigger_date')}（建档）→ 最近⑨ {last_nine}"
        if len(nine_dates) > 1:
            nine_info += f" · 共{len(nine_dates)}次"
    else:
        nine_info = f" · 触发 {ep.get('trigger_date')} {ep.get('trigger_state')}"
    label = (f"{mine}{badge} | {ep.get('sector_name')}（{ep.get('sector')}）"
             f"{nine_info} · {len(ep.get('stocks', []))} 只{close_info}")
    with st.expander(label, expanded=(status == "tracking")):
        # 2026-12-20：进入板块即显示该板块当前九宫格状态（确认版+机会版并排）
        # 2026-12-20 晚：加金叉启动标记（MA5上穿MA10且5/10站上MA20，回测验证通过）
        sector_gold = _sector_golden(ep.get("sector"))
        st.markdown(sector_state_html(ep.get("sector"), _sector_states_once(), sector_gold),
                    unsafe_allow_html=True)
        # 我持有的该行业个股：即使未进跟踪名单也明确列出，避免"标题有💼但表格没有"的困惑
        held_here = my_holdings_map.get(str(ep.get("sector")), [])
        if held_here:
            tracked, untracked = split_holdings_in_episode(ep.get("stocks", []), held_here)
            if tracked:
                st.success("💼 你持有的 **" + "、".join(tracked) + "** 在本跟踪名单中（表格已标记置顶）")
            if untracked:
                st.info("💼 你持有的 **" + "、".join(untracked) +
                        "** 不在此名单中（未满足「上周期涨幅≥80% 且触发日回撤≥50%」的筛选条件）")
        # 事件摘要：各股累计表现。我持仓的个股💼标记并排到表格最前（2026-12-06 用户要求）
        # 2026-12-20 晚：个股也加金叉启动标记
        stock_golden = {}
        for s in ep.get("stocks", []):
            g = _stock_golden(str(s.get("code")))
            if g:
                stock_golden[str(s.get("code"))] = g
        rows = build_stock_rows(ep.get("stocks", []), my_stocks, golden_map=stock_golden)
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        # 逐股迷你走势（持仓股也排前，与表格一致）
        draw_stocks = sort_stocks_by_drawdown(ep.get("stocks", []))
        cols = st.columns(min(3, max(1, len(draw_stocks))))
        for i, s in enumerate(draw_stocks):
            with cols[i % len(cols)]:
                held_mark = "💼 " if str(s.get("code")) in my_stocks else ""
                _daily = s.get("daily") or []
                _last = str(_daily[-1].get("date"))[:10] if _daily else "—"
                st.caption(f"{held_mark}**{s.get('name')}**（{s.get('code')}）"
                           f" · 上周期 +{s.get('prior_gain', 0) * 100:.0f}%"
                           f" · 回撤 {s.get('drawdown_at_trigger', 0):.0f}%"
                           f" · 数据至 {_last}")
                _mini_trend(s.get("code"), ep.get("trigger_date"), ep.get("track_end"),
                            s.get("prior_peak_date"), s.get("prior_peak"), s.get("daily"),
                            key=f"dotrend_{ep.get('id')}_{s.get('code')}",
                            mark_date=last_nine)


@st.cache_data(ttl=300, show_spinner=False)
def seed_diagnosis():
    """诊断角标：个股数据末日 / 种子包版本 / 已应用版本（2026-12-20 加，
    用于一眼确认云端究竟读到哪版数据，避免反复猜缓存/部署）。"""
    out = {"stock_end": "—", "seed_gen": "—", "applied_gen": "—", "n_files": 0,
           "track_schema": "—", "track_src": "—", "track_last9": 0,
           "fresh_cnt": 0, "fresh_total": 0}
    try:
        # 2026-12-21：跟踪JSON版本/来源诊断（确认云端是否读到含nine_dates的新版）
        _meta = (_load() or {}).get("_meta") or {}
        out["track_schema"] = str(_meta.get("schema_version") or 1)
        # 判断来源：live 与 static 谁被选中
        try:
            _lm = json.load(open(LIVE_PATH, encoding="utf-8")).get("_meta") or {} if os.path.exists(LIVE_PATH) else {}
            _sm = json.load(open(STATIC_PATH, encoding="utf-8")).get("_meta") or {} if os.path.exists(STATIC_PATH) else {}
            _lk = (int(_lm.get("schema_version") or 1), str(_lm.get("generated_at") or ""))
            _sk = (int(_sm.get("schema_version") or 1), str(_sm.get("generated_at") or ""))
            out["track_src"] = "live" if _lk >= _sk else "static"
        except Exception:  # noqa: BLE001
            pass
        _eps = (_load() or {}).get("episodes") or []
        out["track_last9"] = sum(1 for e in _eps if e.get("last_nine_date"))
    except Exception:  # noqa: BLE001
        pass
    try:
        import glob as _glob
        from data.seed_stock_data import _seed_manifest, _read_applied_manifest, _iter_seed_parts
        files = sorted(_glob.glob(os.path.join(STOCK_DIR, "*.parquet")))
        out["n_files"] = len(files)
        picks = files[::max(1, len(files) // 40)][:40]  # 抽样40只，约0.1秒
        ends = []
        for f in picks:
            try:
                d = pd.read_parquet(f, columns=["date"])
                if not d.empty:
                    ends.append(str(d["date"].max())[:10])
            except Exception:  # noqa: BLE001
                continue
        if ends:
            # 2026-12-22：用「众数日」而非最大值——最大值会被少数新数据掩盖多数落后
            from collections import Counter as _Counter
            latest = _Counter(ends).most_common(1)[0][0]
            out["stock_end"] = latest
            out["fresh_total"] = len(ends)
            out["fresh_cnt"] = sum(1 for e in ends if e >= latest)
        sm = _seed_manifest(_iter_seed_parts())
        out["seed_gen"] = str(sm.get("generated_at") or "—")
        out["applied_gen"] = str(_read_applied_manifest().get("generated_at") or "—")
    except Exception:  # noqa: BLE001
        pass
    return out


def render():
    st.title("🔻 底背离跟踪")
    _dg = seed_diagnosis()
    st.caption(f"🔧 数据诊断：个股数据至 **{_dg['stock_end']}**（抽样 "
               f"{_dg['fresh_cnt']}/{_dg['fresh_total']} 只到该日）· "
               f"种子包版本 {_dg['seed_gen']} · 已应用 {_dg['applied_gen']} · "
               f"个股文件 {_dg['n_files']} 只（若比例不满，说明部分个股日线未更新到最新）")
    st.caption(f"🔧 跟踪数据：schema v{_dg['track_schema']} · 来源 {_dg['track_src']} · "
               f"含最近⑨日期 {_dg['track_last9']} 个（若 schema<2 或来源=live 且含⑨=0，"
               f"说明持久卷残留旧数据，请清 `double_off_tracking.json` 后重启）")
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

    # 我持仓的行业（881xxx）——排到最前，并在标题加 💼 标记
    user_id = st.session_state.get("username", "")
    mine = _my_sector_codes(user_id)
    my_stocks = _my_stock_codes(user_id)  # 持仓个股代码，用于表内精确标记
    if mine:
        st.caption(f"💼 你的持仓涉及 {len(mine)} 个行业、{len(my_stocks)} 只个股，"
                   f"相关事件与个股已置顶并标记。")

    show = [e for e in episodes if (not only_tracking or e.get("status") == "tracking")]
    if pick:
        show = [e for e in show if e.get("sector_name") in pick]
    show = sort_episodes(show, mine)

    st.caption(f"显示 {len(show)} 个事件")
    if not show:
        st.info("当前筛选条件下没有事件。")
        return
    my_holdings_map = _my_holdings_by_sector(user_id)
    for ep in show:
        _render_episode(ep, is_mine=str(ep.get("sector")) in mine, my_stocks=my_stocks,
                        my_holdings_map=my_holdings_map)

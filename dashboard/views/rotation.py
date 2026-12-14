"""
板块轮动监控页面（核心页面）
===========================
内容：九宫格热力图（并排双版 + 点击格子按状态筛选）→ 买入/持有信号行业走势
→ 上一轮上涨周期涨幅 >100% 的前 5 只个股。
趋势验证页签已按用户要求删除（2026-11-08）。
"""

import streamlit as st
import pandas as pd
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from data.storage.parquet_store import ParquetStore
from data.storage.sqlite_store import SQLiteStore
from model.state_machine import StateMachine
from model.scoring import SectorScoring
from config.settings import PARQUET_DIR
from dashboard.components.state_card import (
    STATE_COLORS, STATE_EMOJI,
    get_state_signal, get_state_signal_color, get_signal_legend,
)
# 「按状态切换筛选」维度已整块移除（2026-11-08），本页不再需要 drill_pickers。
from dashboard.components.data_source_badge import render_src_badge
from dashboard.components.grid_version import dual_mode
from model.opportunity import build_state_list_text
from model.swing_cycle import find_last_up_cycle
from data.build_stock_hist import load_stock_names, offline_sector_components

# 状态颜色映射
STATE_BG_COLORS = {
    "①领涨减速": "background-color: #FFF3E0;",
    "②稳健上行": "background-color: #E8F5E9;",
    "③加速冲顶": "background-color: #FFFDE7;",
    "④强转弱":   "background-color: #FFF3E0;",
    "⑤中性震荡": "background-color: #F5F5F5;",
    "⑥弱转强":   "background-color: #E8F5E9;",
    "⑦持续杀跌": "background-color: #FFEBEE;",
    "⑧下跌中继": "background-color: #FFEBEE;",
    "⑨底背离":   "background-color: #E8F5E9;",
}

# ================================================================
# 综合评分维度（与 model/scoring.py 的 WEIGHTS 保持一致）
#   四维度分值 + 综合评分，所有展示分值的地方统一呈现
# ================================================================
SCORE_DIM_LABELS = [
    ("RS横截面",   "rs_cross_score",   0.30),
    ("动量横截面", "mom_cross_score",  0.30),
    ("RS时序分位", "rs_position_score", 0.20),
    ("动量时序分位", "rs_momentum_score", 0.20),
]
SCORE_WEIGHT_NOTE = (
    "综合评分 = 30%·RS横截面 + 30%·动量横截面 + 20%·RS时序分位 + 20%·动量时序分位"
    "（横截面为主负责横向选强，时序为辅负责过滤确认）"
)

# 缓存版本号：当评分逻辑或返回列结构发生变化时递增，
# 强制使 Streamlit 的缓存键失效，避免旧缓存返回缺列数据。
CACHE_VERSION = 2


@st.cache_resource
def get_stores():
    parquet_store = ParquetStore()
    sqlite_store = SQLiteStore()
    return parquet_store, sqlite_store


@st.cache_resource
def get_models(version: int = CACHE_VERSION):
    """初始化模型（version 仅用于缓存键失效，不接收外部传参）"""
    parquet_store, sqlite_store = get_stores()
    sm = StateMachine(parquet_store, sqlite_store)
    scoring = SectorScoring(parquet_store, sqlite_store, sm)
    return sm, scoring


@st.cache_data(ttl=86400)  # 每日凌晨更新一次，24h TTL
def load_state_df():
    """加载板块状态（独立缓存）"""
    sm, _ = get_models()
    return sm.calc_all_sectors_state()


@st.cache_data(ttl=86400)
def load_sector_kline(sector_code: str):
    """加载板块K线（标准化列名 + 均线），取最近250日由图表函数处理"""
    ps, _ = get_stores()
    df = ps.load_index_hist(sector_code)
    if df is None:
        return None

    col_map = {}
    for col in df.columns:
        if col in ["日期", "date", "trade_date"]:
            col_map[col] = "date"
        elif col in ["收盘", "close"]:
            col_map[col] = "close"
        elif col in ["开盘", "open"]:
            col_map[col] = "open"
        elif col in ["最高", "high"]:
            col_map[col] = "high"
        elif col in ["最低", "low"]:
            col_map[col] = "low"
        elif col in ["成交量", "volume", "vol"]:
            col_map[col] = "volume"
    if col_map:
        df = df.rename(columns=col_map)

    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"])
        df = df.sort_values("date").reset_index(drop=True)

    if "close" in df.columns:
        df["MA5"] = df["close"].rolling(5).mean()
        df["MA20"] = df["close"].rolling(20).mean()
        df["MA60"] = df["close"].rolling(60).mean()

    return df


# 2026-11-09 用户要求：九宫格每格下方的「查看 XX 板块」按钮全部移除，
# 连同整条「按状态筛选」链路（回调 / 选中高亮 / 已筛选提示 / 清除按钮）一并删除。
# 九宫格现在只做双版本分布对照展示，不再承担筛选入口。
def _heatmap_diff_states(state_df: pd.DataFrame):
    """两版计数不一致的格子集合（dual 差异高亮用）。"""
    if state_df is None or "raw_state" not in getattr(state_df, "columns", []):
        return set()
    a = state_df["state"].value_counts().to_dict()
    b = state_df["raw_state"].value_counts().to_dict()
    return {s for s in (set(a) | set(b)) if a.get(s, 0) != b.get(s, 0)}


def _render_single_heatmap(state_df: pd.DataFrame, col: str, title: str,
                           is_raw: bool, diff_states=None):
    """渲染单个版本的九宫格热力图（纯展示：计数 / 名单 / 差异边框 / 图例，无筛选按钮）。"""
    from html import escape as _esc  # 板块名进 HTML 前统一转义

    st.markdown(f"**{title}**", unsafe_allow_html=True)
    grid = [
        "①领涨减速", "②稳健上行", "③加速冲顶",
        "④强转弱", "⑤中性震荡", "⑥弱转强",
        "⑦持续杀跌", "⑧下跌中继", "⑨底背离",
    ]
    other_col = "state" if col == "raw_state" else "raw_state"
    has_other = other_col in state_df.columns
    other_counts = state_df[other_col].value_counts().to_dict() if has_other else {}

    for row_start in range(0, len(grid), 3):
        columns = st.columns(3)
        for column, state_label in zip(columns, grid[row_start:row_start + 3]):
            subset = state_df[state_df[col] == state_label]
            sectors = list(subset["sector_name"].values)
            count = len(subset)
            other = int(other_counts.get(state_label, count)) if has_other else count
            delta = other - count
            title_attr = build_state_list_text(sectors, line_break="\n")
            color = STATE_COLORS.get(state_label, "#9E9E9E")
            emoji = STATE_EMOJI.get(state_label, "")
            signal = get_state_signal(state_label)
            signal_color = get_state_signal_color(state_label)
            bg = STATE_BG_COLORS.get(state_label, "background-color:#F5F5F5;")
            diff_border = (f"border:3px solid #E65100;"
                           if (diff_states and state_label in diff_states) else "")
            border = "2px dashed #BA7517" if is_raw else "1px solid #e0e0e0"
            sector_lines = "<br>".join(_esc(str(s)) for s in sectors[:8])
            if len(sectors) > 8:
                sector_lines += f"<br>...等{len(sectors)}个"
            other_label = "已确认" if is_raw else "原始"
            other_html = (f'<div style="color:#999;font-size:10px;">{other_label} {other}</div>'
                          if has_other else "")
            sup = (f'<sup style="color:#BA7517;font-size:11px;">{delta:+d}</sup>'
                   if delta else "")

            with column:
                st.markdown(
                    f"""
                    <div title="{title_attr}" style="{bg} min-height:178px; padding:12px; {diff_border} border:{border}; border-radius:8px; text-align:center;">
                      <div style="color:{color}; font-weight:700; font-size:14px;">{emoji} {state_label}{sup}</div>
                      <span style="display:inline-block; margin:5px 0 6px; padding:1px 10px; border-radius:10px; color:#fff; font-size:12px; font-weight:700; background:{signal_color};">{signal}</span>
                      <div style="color:{color}; font-size:22px; font-weight:700;">{count}</div>
                      {other_html}
                      <div style="color:#666; font-size:11px; line-height:1.45;">{sector_lines or '-'}</div>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )

    legend_items = []
    for item in get_signal_legend():
        states = "、".join(s[1:] for s in item["states"])
        legend_items.append(
            f'<span style="display:inline-block;margin:6px 14px 6px 0;font-size:13px;color:#333;">'
            f'<span style="display:inline-block;padding:1px 9px;border-radius:10px;color:#fff;'
            f'font-weight:700;background-color:{item["color"]};">{item["signal"]}</span>'
            f' <span style="color:#666;">{item["desc"]}（{states}）</span></span>'
        )
    st.markdown("".join(legend_items), unsafe_allow_html=True)


def _render_heatmap_clickable(state_df: pd.DataFrame):
    """渲染九宫格热力图（纯展示，无任何筛选按钮）。

    并排对照（固定口径）：左「已确认」右「原始」两个热力图同时显示，差异格橙色边框高亮，
    一眼看出两版不同。2026-11-09 起按用户要求移除每格「查看 XX 板块」按钮及整条筛选链路。

    缺 raw_state 列（旧快照）时降级为单版「已确认」。
    板块详情与买卖信号始终固定用「已确认」口径（不随观察版变化）。
    """
    if state_df is None or state_df.empty:
        st.warning("暂无数据")
        return

    if dual_mode() and "raw_state" in state_df.columns:
        diff_states = _heatmap_diff_states(state_df)
        st.caption(
            "并排对照：左 = 已确认（平滑后，正式口径） ｜ 右 = 原始·未防抖（观察版，不是交易依据）"
            " ｜ 🟠 橙色边框格 = 两版计数不同 ｜ 板块详情与买卖信号固定用「已确认」口径"
        )
        c1, c2 = st.columns(2)
        with c1:
            _render_single_heatmap(state_df, "state", "✅ 已确认（平滑后）", False, diff_states)
        with c2:
            _render_single_heatmap(state_df, "raw_state", "🔶 原始 · 未防抖", True, diff_states)
        return

    # 降级路径：旧快照缺 raw_state 列时仅显示已确认单版
    _render_single_heatmap(state_df, "state", "已确认（平滑后）", False)


# ================================================================
# 买入/持有信号行业走势 + 上一轮上涨周期翻倍个股前 5（2026-11-08 新增）
# ================================================================
BUY_SIGNAL_STATES = ("⑥弱转强", "⑨底背离")
HOLD_SIGNAL_STATES = ("②稳健上行",)
SIGNAL_CHART_STATES = HOLD_SIGNAL_STATES + BUY_SIGNAL_STATES   # 持有在前，买入在后
SIGNAL_CHART_MAX_SECTORS = 40      # 平铺上限（正常约 30 个：确认版 + 仅原始版）
STOCK_CYCLE_MIN_GAIN = 1.0
STOCK_CYCLE_RELAX_GAIN = 0.8       # 翻倍股不足 5 只时，放宽到「涨幅 >= 80%」补足
STOCK_CYCLE_TOP_N = 5
TREND_WINDOW_DAYS = 60             # 小图窗口（近 60 个交易日收盘）


def format_cycle_dates(d0: str, d1: str) -> str:
    """翻倍股卡片的起止日期：起始日带完整年份；结束日同年省略、跨年则带年份。

    2026-12-14 用户要求标年份——原来两侧都截成 MM-DD，跨年周期会误读。
    """
    a, b = str(d0)[:10], str(d1)[:10]
    b_show = b[5:] if a[:4] == b[:4] else b
    return f"{a} → {b_show}"


@st.cache_data(ttl=1800)
def _load_stock_close_series(code: str):
    """读个股日线（本地 parquet 缓存），返回 DataFrame(date, close) 或 None。"""
    try:
        ps, _ = get_stores()
        df = ps.load_stock_hist(str(code))
        if df is None or df.empty or "close" not in df.columns:
            return None
        d = df.copy()
        d["date"] = d["date"].astype(str).str[:10]
        d = d.sort_values("date")[["date", "close"]].dropna()
        return d if not d.empty else None
    except Exception:  # noqa: BLE001
        return None


@st.cache_data(ttl=1800, show_spinner=False)
def _board_data_date() -> str:
    """板块行情数据日期（与顶部徽章同源，取自 freshness），供与个股日期对比标注。"""
    try:
        from data.storage.sqlite_store import SQLiteStore
        fresh = SQLiteStore().get_freshness_report()
        if fresh is None or fresh.empty:
            return ""
        ends = [str(x)[:10] for x in fresh["data_end_date"].dropna().tolist()
                if len(str(x)) >= 10 and str(x).lower() != "nan"]
        return max(ends) if ends else ""
    except Exception:  # noqa: BLE001
        return ""


@st.cache_data(ttl=1800)
def _scan_all_cycles():
    """读取「个股 → 上一轮上涨周期」索引，返回 ``({code: 周期信息}, coverage)``。

    全市场 5600 只逐只算 ZigZag 需 40–50 秒，因此后台管线预计算成
    ``cache/stock_cycles.parquet``，页面只读这一个文件（毫秒级）。
    仅当缓存文件很少（测试/首次少量数据）时才现场扫描，避免页面卡住。
    """
    dir_path = os.path.join(str(PARQUET_DIR), "stock_hist")
    files = []
    if os.path.isdir(dir_path):
        files = [os.path.join(dir_path, f) for f in os.listdir(dir_path)
                 if f.endswith(".parquet")]

    idx_path = os.path.join(str(PARQUET_DIR), "cache", "stock_cycles.parquet")
    if os.path.exists(idx_path):
        try:
            idx = pd.read_parquet(idx_path)
            cycles = {}
            for r in idx.to_dict("records"):
                cycles[str(r["code"])] = {
                    "gain": float(r["gain"]),
                    "start_date": r["start_date"], "end_date": r["end_date"],
                    "start_price": r["start_price"], "end_price": r["end_price"],
                    "ongoing": bool(r["ongoing"]),
                }
            latest = str(idx["latest_date"].max())[:10] if "latest_date" in idx.columns and not idx.empty else ""
            return cycles, {"files": len(files), "with_cycle": len(cycles),
                            "latest": latest, "index": True}
        except Exception:  # noqa: BLE001
            pass

    # 索引未就绪：文件多时不在请求里硬算（会卡 40s+），交给后台管线
    if len(files) > 200:
        return {}, {"files": len(files), "with_cycle": 0, "latest": "", "index": False}

    def _one(f):
        try:
            df = pd.read_parquet(f, columns=["date", "close"])
            if df is None or df.empty or "close" not in df.columns:
                return None
            df = df.dropna(subset=["close"])
            if df.empty:
                return None
            cyc = find_last_up_cycle(df["date"].tolist(), df["close"].tolist())
            return (os.path.basename(f).split(".")[0], cyc, str(df["date"].max())[:10])
        except Exception:  # noqa: BLE001
            return None

    cycles, latest = {}, ""
    if files:
        for f in files:
            r = _one(f)
            if not r:
                continue
            code, cyc, date = r
            latest = max(latest, date)
            if cyc:
                cycles[code] = cyc

    return cycles, {"files": len(files), "with_cycle": len(cycles),
                    "latest": latest, "index": True}


def _scan_cycle_gainers(min_gain: float = STOCK_CYCLE_MIN_GAIN,
                        top_n: int = STOCK_CYCLE_TOP_N):
    """兼容入口：全市场按周期涨幅取前 N（现主要用于自检）。"""
    cycles, coverage = _scan_all_cycles()
    rows = [{"code": c, **cyc} for c, cyc in cycles.items()
            if float(cyc["gain"]) >= float(min_gain)]
    rows.sort(key=lambda r: float(r.get("gain") or 0), reverse=True)
    return rows[:max(1, int(top_n))], coverage


def _signal_sector_rows(state_df: pd.DataFrame) -> list:
    """买入/持有信号行业清单：确认版 + 「原始版独有」（不与确认版重合）。

    用户 2026-11-08 要求：原始版（raw_state）里处于买入/持有信号、
    但确认版列表中没有的行业，也要一并展示，并明确标注「仅原始版」。
    """
    rows, seen = [], set()
    for _, r in state_df[state_df["state"].isin(SIGNAL_CHART_STATES)].iterrows():
        code = str(r["sector_code"])
        rows.append({"code": code, "name": str(r.get("sector_name") or code),
                     "state": str(r["state"]), "source": "confirmed"})
        seen.add(code)
    if "raw_state" in getattr(state_df, "columns", []):
        raw = state_df[state_df["raw_state"].isin(SIGNAL_CHART_STATES)]
        for _, r in raw.iterrows():
            code = str(r["sector_code"])
            if code in seen:
                continue
            rows.append({"code": code, "name": str(r.get("sector_name") or code),
                         "state": str(r["raw_state"]), "source": "raw_only"})
            seen.add(code)
    order = {s: i for i, s in enumerate(SIGNAL_CHART_STATES)}
    rows.sort(key=lambda x: (0 if x["source"] == "confirmed" else 1,
                             order.get(x["state"], 99), x["code"]))
    return rows


def _mini_trend_chart(dates, closes, color: str, height: int = 100):
    """极简收盘折线小图（隐藏坐标轴，用于多列平铺；点击「🔍 放大」看大图）。"""
    import plotly.graph_objects as go
    fig = go.Figure(go.Scatter(
        x=dates, y=closes, mode="lines",
        line={"color": color, "width": 1.6},
        hovertemplate="%{x}<br>收盘 %{y:.2f}<extra></extra>",
    ))
    fig.update_layout(
        height=height, margin={"l": 2, "r": 2, "t": 2, "b": 2},
        showlegend=False,
        xaxis={"visible": False, "fixedrange": True},
        yaxis={"visible": False, "fixedrange": True},
        plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
    )
    return fig


def _large_trend_chart(dates, closes, color: str, title: str, height: int = 420):
    """放大版：完整日期/价格坐标轴 + 网格 + MA20 + hover，可拖拽缩放。"""
    import plotly.graph_objects as go
    x = list(dates)
    y = [float(v) for v in closes]
    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=x, y=y, mode="lines", name="收盘",
        line={"color": color, "width": 2.2},
        hovertemplate="%{x}<br>收盘 %{y:.2f}<extra></extra>",
    ))
    if len(y) >= 20:
        import pandas as pd
        ma = pd.Series(y).rolling(20).mean()
        fig.add_trace(go.Scatter(
            x=x, y=ma, mode="lines", name="MA20",
            line={"color": "#1E88E5", "width": 1.3, "dash": "dot"},
            hovertemplate="%{x}<br>MA20 %{y:.2f}<extra></extra>",
        ))
    first, last = (y[0], y[-1]) if y else (0, 0)
    chg = (last / first - 1.0) * 100 if first else 0.0
    fig.update_layout(
        height=height, title={"text": f"{title}　·　区间 {chg:+.1f}%", "font": {"size": 15}},
        margin={"l": 48, "r": 16, "t": 44, "b": 40},
        hovermode="x unified", showlegend=True,
        legend={"orientation": "h", "y": 1.02, "x": 1, "xanchor": "right"},
        xaxis={"title": "日期", "showgrid": True, "gridcolor": "rgba(0,0,0,.06)"},
        yaxis={"title": "收盘价", "showgrid": True, "gridcolor": "rgba(0,0,0,.06)"},
        plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
        dragmode="zoom",
    )
    return fig


@st.dialog("走势图放大", width="large")
def _show_zoom_dialog(title: str, subtitle: str, small_dates, small_closes, color: str):
    """点击小图的「🔍 放大」后弹出：同一段数据的完整大图。"""
    st.markdown(f"**{title}**")
    if subtitle:
        st.caption(subtitle)
    st.plotly_chart(
        _large_trend_chart(small_dates, small_closes, color, title),
        width="stretch",
        config={"displayModeBar": True, "scrollZoom": True},
        key="zoom_dialog_chart",
    )
    st.caption("可滚轮缩放、拖拽平移；双击图表恢复全览，点右上角 ✕ 关闭。")


def _zoomable_chart(key: str, title: str, subtitle: str, dates, closes, color: str):
    """小图 + 「🔍 放大」按钮；按钮是一次性事件，弹窗关闭后不会重复弹出。"""
    st.plotly_chart(
        _mini_trend_chart(dates, closes, color),
        width="stretch", key=f"mini_{key}",
        config={"displayModeBar": False},
    )
    if st.button("🔍 放大", key=f"zoom_{key}", use_container_width=True,
                 help="点击弹出完整走势图（含日期/价格坐标、MA20、可缩放）"):
        _show_zoom_dialog(title, subtitle, list(dates), list(closes), color)


def _render_signal_trends(state_df: pd.DataFrame):
    """逐行业卡片：左「行业近 60 日迷你走势」+ 右「5 只个股的数据与迷你走势」。

    2026-11-08 用户要求演进：
      ① 行业走势与该行业的 5 只个股**放在同一张卡**里（不再分成两个区块）；
      ② 卡片内改为**左右分栏**：左边行业迷你走势，右边 5 只个股每只一格
         （数据在上、迷你走势在下），一行扫完一个行业。
    """
    if state_df is None or state_df.empty:
        return

    st.divider()
    sectors = _signal_sector_rows(state_df)[:SIGNAL_CHART_MAX_SECTORS]
    n_conf = sum(1 for s in sectors if s["source"] == "confirmed")
    n_raw = len(sectors) - n_conf

    st.subheader("📈 买入 / 持有信号行业走势 + 该行业前 5 只翻倍股")
    render_src_badge("ths", "derived", base=["ths_kline"])
    st.caption(
        f"已确认版 **{n_conf}** 个　+　🔶 仅原始版（不与确认版重合）**{n_raw}** 个　·　"
        f"买入 = ⑥弱转强/⑨底背离，持有 = ②稳健上行　·　"
        f"每张卡：**左侧**行业近 {TREND_WINDOW_DAYS} 日迷你走势，**右侧**该行业前 "
        f"{STOCK_CYCLE_TOP_N} 只「上一轮上涨周期涨幅 > {STOCK_CYCLE_MIN_GAIN:.0%}」个股"
        "（数据 + 迷你走势各占一格）；均为小图，点图下「🔍 放大」查看完整坐标、MA20 与可缩放大图。"
    )
    if not sectors:
        st.info("当前两版都没有处于「买入 / 持有」状态的行业。")
        return

    cycles, cover = _scan_all_cycles()
    names = load_stock_names()
    if not cover.get("files"):
        st.info(
            "个股日线数据尚未就绪：下方行业走势可正常查看，个股榜单等后台全市场抓取完成后出现"
            "（约 5–8 分钟）；也可点侧栏「🔄 手动刷新全部数据」立即触发。"
        )
    elif cover.get("index") is False:
        st.info(
            f"已抓到 **{cover['files']}** 只个股日线，周期索引还在后台生成中（约 1 分钟）；"
            "行业走势可正常查看，个股榜单稍后刷新本页即可。"
        )
    else:
        from data.build_stock_hist import full_market_universe
        total_codes = len(full_market_universe())
        # 2026-11-23：两个日期口径不同，明确标注避免误读——
        # 顶部徽章=板块行情日期；这里=个股日线日期。
        # 滞后判断用「抽样落后占比」而非索引里最新一只的日期：只要有少数个股补到最新，
        # latest_date.max() 就变成最新、会掩盖大部分个股仍停在旧日期的事实（用户反馈看不到提示）。
        stock_date = str(cover.get("latest") or "")[:10]
        board_date = _board_data_date()
        st.caption(
            f"已扫描个股日线 **{cover['files']}** / 全市场 **{total_codes}** 只 · "
            f"可判读周期 **{cover['with_cycle']}** 只 · "
            f"**个股数据**截至 **{stock_date or '—'}**（仅代表最新一只；上方徽章为板块行情日期，两者口径不同）"
        )
        # 滞后提示单独用 warning 醒目呈现（藏在 caption 里用户看不到）。
        # 用「抽样落后占比」判断，而非最新一只日期——后者只要一只补到最新就掩盖整体陈旧。
        try:
            from data.build_stock_hist import stock_hist_is_stale
            stale, ratio = stock_hist_is_stale()  # 抽样，进程内缓存，页面多次 rerun 成本极低
            if stale and ratio >= 0.1:
                st.warning(
                    f"⚠️ **个股数据整体滞后**：抽样约 **{ratio:.0%}** 的个股最新日期早于"
                    f"板块（{board_date or '目标交易日'}），翻倍股名单可能未反映最新行情，"
                    "后台正按交易日逐步补齐。"
                )
        except Exception:  # noqa: BLE001
            if stock_date and board_date and stock_date < board_date:
                st.warning(
                    f"⚠️ 个股数据（{stock_date}）比板块（{board_date}）滞后，名单可能未反映最新行情。"
                )

    mapping = offline_sector_components([s["code"] for s in sectors])
    for i, sec in enumerate(sectors):
        comps = mapping.get(sec["code"], [])
        # 先按「上一轮上涨周期涨幅 > 100%」（翻倍股）筛选
        hits = [(c, cycles[c]) for c in comps
                if c in cycles and float(cycles[c]["gain"]) >= STOCK_CYCLE_MIN_GAIN]
        hits.sort(key=lambda x: float(x[1]["gain"]), reverse=True)
        n_full = len(hits)
        # 2026-11-15 用户要求：不足 5 只时，涨幅超过 80% 的也补进来（凑满为止）
        if len(hits) < STOCK_CYCLE_TOP_N:
            picked = {c for c, _ in hits}
            relaxed = sorted(
                ((c, cycles[c]) for c in comps
                 if c in cycles and c not in picked
                 and float(cycles[c]["gain"]) >= STOCK_CYCLE_RELAX_GAIN),
                key=lambda x: float(x[1]["gain"]), reverse=True)
            hits += relaxed[:STOCK_CYCLE_TOP_N - len(hits)]
        hits = hits[:STOCK_CYCLE_TOP_N]
        n_relaxed = len(hits) - n_full
        scanned = sum(1 for c in comps if c in cycles)

        kline = load_sector_kline(sec["code"])
        win = None
        chg = 0.0
        if kline is not None and not kline.empty and "close" in kline.columns:
            win = kline.tail(TREND_WINDOW_DAYS)
            if float(win["close"].iloc[0]):
                chg = float(win["close"].iloc[-1]) / float(win["close"].iloc[0]) - 1.0

        tag = "🔶 仅原始版 · " if sec["source"] == "raw_only" else ""
        stock_label = f"翻倍股 {n_full} 只"
        if n_relaxed:
            stock_label += f" · 放宽 {n_relaxed} 只（{STOCK_CYCLE_RELAX_GAIN:.0%}+）"
        label = (f"{tag}{sec['name']} · {STATE_EMOJI.get(sec['state'], '')}{sec['state']} · "
                 f"近{TREND_WINDOW_DAYS}日 {chg * 100:+.1f}% · {stock_label}")

        with st.expander(label, expanded=(i < 3)):
            # 一行 (1 + STOCK_CYCLE_TOP_N) 列：左 1 列 = 行业迷你走势，右 N 列 = 各 1 只个股
            # 行业列略宽（1.35）以容纳标题/放大按钮，其余等宽；gap 收紧避免左右被推开
            cells = st.columns([1.35] + [1.0] * STOCK_CYCLE_TOP_N, gap="small")

            # ---------------- 左：行业自身迷你走势 ----------------
            with cells[0]:
                st.caption(f"**🏭 行业** · {sec['name']} · 近 {TREND_WINDOW_DAYS} 日收盘")
                if win is None:
                    st.caption("暂无行业K线")
                else:
                    _zoomable_chart(
                        key=sec["code"],
                        title=f"{sec['name']}（{sec['code']}）· 近 {TREND_WINDOW_DAYS} 个交易日",
                        subtitle=(f"{tag}{STATE_EMOJI.get(sec['state'], '')}{sec['state']} · "
                                  f"近{TREND_WINDOW_DAYS}日 {chg * 100:+.1f}% · 收盘折线 + MA20"),
                        dates=win["date"], closes=win["close"],
                        color="#E53935" if chg >= 0 else "#43A047",
                    )
                st.caption(f"近{TREND_WINDOW_DAYS}日 **{chg * 100:+.1f}%** · "
                           f"已扫描 {scanned}/{len(comps)} 只成分股")

            # ---------------- 右：N 只个股，每格「数据 + 迷你走势」 ----------------
            for j in range(STOCK_CYCLE_TOP_N):
                with cells[j + 1]:
                    if j >= len(hits):
                        if j == 0:
                            if not comps:
                                st.caption("该板块暂无离线成分股映射。")
                            elif cover.get("index") is False:
                                st.caption("周期索引还在后台生成中；稍后刷新本页即可看到榜单。")
                            else:
                                st.caption(
                                    f"已扫描的 {scanned} 只成分股中，暂无「上一轮上涨周期涨幅 "
                                    f"> {STOCK_CYCLE_MIN_GAIN:.0%}」的标的（数据已就绪）。"
                                )
                        continue

                    code, cyc = hits[j]
                    st.caption(f"**{names.get(code) or code}**（{code}）")
                    _relax = float(cyc["gain"]) < STOCK_CYCLE_MIN_GAIN
                    st.caption(f"周期 **{float(cyc['gain']) * 100:+.0f}%**"
                               f"{'（进行中）' if cyc.get('ongoing') else ''}"
                               f"{' · ' + format(STOCK_CYCLE_RELAX_GAIN, '.0%') + '+ 放宽' if _relax else ''}")
                    d0 = str(cyc["start_date"])[:10]
                    d1 = str(cyc["end_date"])[:10]
                    st.caption(format_cycle_dates(d0, d1))
                    df = _load_stock_close_series(code)
                    if df is None or df.empty:
                        st.caption("暂无日线")
                        continue
                    seg = df[(df["date"] >= d0) & (df["date"] <= d1)]
                    if seg.empty:
                        seg = df
                    if len(seg) > 250:
                        seg = seg.tail(250)
                    _zoomable_chart(
                        key=f"{sec['code']}_{code}",
                        title=f"{names.get(code) or code}（{code}）· 上一轮上涨周期",
                        subtitle=(
                            f"周期涨幅 {float(cyc['gain']) * 100:+.0f}% · "
                            f"{d0} → {d1} · {len(seg)} 个交易日"
                            f"{'（进行中）' if cyc.get('ongoing') else ''}"
                            f"{'（不足5只放宽纳入·80%+）' if float(cyc['gain']) < STOCK_CYCLE_MIN_GAIN else ''}"
                        ),
                        dates=seg["date"], closes=seg["close"],
                        color="#E53935" if float(cyc["gain"]) >= 0 else "#43A047",
                    )


def render():
    """渲染板块轮动监控页面（仅九宫格热力图；趋势验证页签已按用户要求删除）"""
    st.title("板块轮动监控")
    st.markdown("九宫格热力图")

    # 部署后首次渲染强制清除旧的失败缓存，避免 @st.cache_data 把历史 None 结果续命 24h
    if "rotation_cache_cleared_v84fbd5b" not in st.session_state:
        try:
            st.cache_data.clear()
        except Exception:
            pass
        st.session_state["rotation_cache_cleared_v84fbd5b"] = True

    with st.spinner("加载轮动数据..."):
        try:
            state_df = load_state_df()
        except Exception as e:
            import traceback
            st.error("板块状态加载失败（已捕获异常，非静默空白）：")
            st.code(traceback.format_exc(), language="text")
            st.info("请将以上报错文本贴给开发者，便于定位云端运行环境差异。")
            return

    if state_df is None or state_df.empty:
        st.warning("暂无数据：全量计算与快照缓存均未产出结果，请先运行数据更新流程")
        return


    def _render_heatmap_tab(state_df):
        """九宫格热力图页签（纯展示，无筛选交互）。

        2026-11-08：「按状态切换筛选」维度移除；2026-11-09：每格「查看 XX 板块」
        按钮与整条状态筛选链路一并移除。九宫格只负责展示两版状态分布。
        """
        st.subheader("九宫格板块分布热力图")
        render_src_badge("ths", "derived", base=["ths_kline"])
        st.caption("横轴：RS动量方向 | 纵轴：价格趋势方向　·　鼠标悬浮格子可看完整板块名单")
        _render_heatmap_clickable(state_df)

        # 2026-11-08 用户要求：本页签下方的行业下拉、板块详情、个股下钻全部删除。
        # 相关渲染函数已一并移除；如需恢复请从 git 历史（commit 6ce6909 之前）取回。

        # 新增（2026-11-08）：买入/持有信号行业走势 + 上一轮上涨周期翻倍个股前 5
        _render_signal_trends(state_df)

    # 页签只剩一个（趋势验证已删除），直接渲染九宫格热力图
    _render_heatmap_tab(state_df)


if __name__ == "__main__":
    render()

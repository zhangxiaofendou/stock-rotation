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
from dashboard.components.grid_version import state_column, version_label, dual_mode
from model.opportunity import build_state_list_text
from model.swing_cycle import find_last_up_cycle
from data.build_stock_hist import load_stock_names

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


def _select_heatmap_state(state_label: str):
    """九宫格状态按钮回调：在控件创建前同步筛选状态，避免会话状态写入异常。"""
    st.session_state["rotation_hm_state"] = state_label
    # 行业选择器已随「按状态切换筛选」一并移除（2026-11-08），旧 session 键顺手清掉。
    st.session_state.pop("merge_sector_picker", None)
    st.session_state.pop("rotation_merge_filter", None)


def _heatmap_diff_states(state_df: pd.DataFrame):
    """两版计数不一致的格子集合（dual 差异高亮用）。"""
    if state_df is None or "raw_state" not in getattr(state_df, "columns", []):
        return set()
    a = state_df["state"].value_counts().to_dict()
    b = state_df["raw_state"].value_counts().to_dict()
    return {s for s in (set(a) | set(b)) if a.get(s, 0) != b.get(s, 0)}


def _render_single_heatmap(state_df: pd.DataFrame, col: str, title: str,
                           is_raw: bool, selected_state=None, diff_states=None):
    """渲染单个版本的九宫格热力图（含筛选按钮）。"""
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
            is_selected = state_label == selected_state
            diff_border = (f"border:3px solid #E65100;"
                           if (diff_states and state_label in diff_states) else "")
            border = (f"3px solid {color}" if is_selected
                      else "2px dashed #BA7517" if is_raw else "1px solid #e0e0e0")
            shadow = f"box-shadow:0 0 0 3px {color}33;" if is_selected else ""
            selected_badge = (
                f'<span style="display:inline-block; margin-left:5px; padding:2px 7px; border-radius:9px; '
                f'background:{color}; color:#fff; font-size:10px; font-weight:700;">当前筛选</span>'
                if is_selected else ""
            )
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
                    <div title="{title_attr}" style="{bg} min-height:178px; padding:12px; {diff_border} border:{border}; border-radius:8px; text-align:center; {shadow}">
                      <div style="color:{color}; font-weight:700; font-size:14px;">{emoji} {state_label}{sup}{selected_badge}</div>
                      <span style="display:inline-block; margin:5px 0 6px; padding:1px 10px; border-radius:10px; color:#fff; font-size:12px; font-weight:700; background:{signal_color};">{signal}</span>
                      <div style="color:{color}; font-size:22px; font-weight:700;">{count}</div>
                      {other_html}
                      <div style="color:#666; font-size:11px; line-height:1.45;">{sector_lines or '-'}</div>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )
                st.button(
                    "✓ 当前已选" if is_selected else f"查看 {state_label} 板块",
                    key=f"rotation_hm_select_{col}_{state_label}",
                    type="primary" if is_selected else "secondary",
                    width="stretch",
                    disabled=is_selected,
                    on_click=_select_heatmap_state,
                    args=(state_label,),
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
    """渲染九宫格热力图及原生筛选按钮。

    并排对照（固定口径）：左「已确认」右「原始」两个热力图同时显示，差异格橙色边框高亮，
    一眼看出两版不同；两版共用同一筛选状态，点任一版按钮都筛选同一状态。

    缺 raw_state 列（旧快照）时降级为单版「已确认」。
    板块详情与买卖信号始终固定用「已确认」口径（不随观察版变化）。
    """
    if state_df is None or state_df.empty:
        st.warning("暂无数据")
        return

    selected_state = st.session_state.get("rotation_hm_state")

    if dual_mode() and "raw_state" in state_df.columns:
        diff_states = _heatmap_diff_states(state_df)
        st.caption(
            "并排对照：左 = 已确认（平滑后，正式口径） ｜ 右 = 原始·未防抖（观察版，不是交易依据）"
            " ｜ 🟠 橙色边框格 = 两版计数不同 ｜ 板块详情与买卖信号固定用「已确认」口径"
        )
        c1, c2 = st.columns(2)
        with c1:
            _render_single_heatmap(state_df, "state", "✅ 已确认（平滑后）", False, selected_state, diff_states)
        with c2:
            _render_single_heatmap(state_df, "raw_state", "🔶 原始 · 未防抖", True, selected_state, diff_states)
        return

    # 降级路径：旧快照缺 raw_state 列时仅显示已确认单版
    _render_single_heatmap(state_df, "state", "已确认（平滑后）", False, selected_state)


# ================================================================
# 买入/持有信号行业走势 + 上一轮上涨周期翻倍个股前 5（2026-11-08 新增）
# ================================================================
BUY_SIGNAL_STATES = ("⑥弱转强", "⑨底背离")
HOLD_SIGNAL_STATES = ("②稳健上行",)
SIGNAL_CHART_STATES = HOLD_SIGNAL_STATES + BUY_SIGNAL_STATES   # 持有在前，买入在后
SIGNAL_CHART_MAX_SECTORS = 24      # 平铺上限，超出用说明提示
STOCK_CYCLE_MIN_GAIN = 1.0         # 「涨幅超过 100%」= 区间涨幅 >= 100%
STOCK_CYCLE_TOP_N = 5
TREND_WINDOW_DAYS = 60             # 小图窗口（近 60 个交易日收盘）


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


@st.cache_data(ttl=1800)
def _scan_cycle_gainers(min_gain: float = STOCK_CYCLE_MIN_GAIN,
                        top_n: int = STOCK_CYCLE_TOP_N):
    """扫描个股日线缓存，按「上一轮上涨周期」涨幅排序。

    返回 ``(top_rows, coverage)``：
      - top_rows: [{"code","gain","start_date","end_date","ongoing",...}]，涨幅降序前 N
      - coverage: {"files","with_cycle","latest"}，供页面显示数据覆盖情况
    """
    dir_path = os.path.join(str(PARQUET_DIR), "stock_hist")
    files = []
    if os.path.isdir(dir_path):
        files = [os.path.join(dir_path, f) for f in os.listdir(dir_path)
                 if f.endswith(".parquet")]

    rows, latest, with_cycle = [], "", 0
    for f in files:
        try:
            df = pd.read_parquet(f, columns=["date", "close"])
        except Exception:  # noqa: BLE001
            continue
        if df is None or df.empty or "close" not in df.columns:
            continue
        df = df.dropna(subset=["close"])
        if df.empty:
            continue
        latest = max(latest, str(df["date"].max())[:10])
        cyc = find_last_up_cycle(df["date"].tolist(), df["close"].tolist())
        if not cyc:
            continue
        with_cycle += 1
        if float(cyc["gain"]) >= float(min_gain):
            code = os.path.basename(f).split(".")[0]
            rows.append({"code": code, **cyc})

    rows.sort(key=lambda r: float(r.get("gain") or 0), reverse=True)
    coverage = {"files": len(files), "with_cycle": with_cycle, "latest": latest}
    return rows[:max(1, int(top_n))], coverage


def _mini_trend_chart(dates, closes, color: str, height: int = 150):
    """极简收盘折线（隐藏坐标轴，用于多列平铺）。"""
    import plotly.graph_objects as go
    fig = go.Figure(go.Scatter(
        x=dates, y=closes, mode="lines",
        line={"color": color, "width": 1.8},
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


def _render_signal_trends(state_df: pd.DataFrame):
    """买入/持有信号行业走势（近 60 日）+ 上一轮上涨周期涨幅 >100% 的前 5 只个股。"""
    if state_df is None or state_df.empty:
        return

    _state_col = state_column(state_df)
    st.divider()

    # ---------------- A. 买入 / 持有信号行业 ----------------
    sig = state_df[state_df[_state_col].isin(SIGNAL_CHART_STATES)].copy()
    st.subheader("📈 买入 / 持有信号行业走势")
    render_src_badge("ths", "derived", base=["ths_kline"])
    _n_buy = int(sig[_state_col].isin(BUY_SIGNAL_STATES).sum()) if not sig.empty else 0
    _n_hold = int(sig[_state_col].isin(HOLD_SIGNAL_STATES).sum()) if not sig.empty else 0
    st.caption(
        f"买入 = ⑥弱转强 / ⑨底背离（{_n_buy} 个）　·　持有 = ②稳健上行（{_n_hold} 个）　·　"
        f"每图近 {TREND_WINDOW_DAYS} 个交易日收盘，红涨绿跌，均按「已确认」口径。"
    )

    if sig.empty:
        st.info("当前没有处于「买入 / 持有」状态的行业。")
    else:
        sig["_ord"] = sig[_state_col].map(
            {s: i for i, s in enumerate(SIGNAL_CHART_STATES)}).fillna(99)
        sig = sig.sort_values(["_ord", "sector_code"])
        shown = sig.head(SIGNAL_CHART_MAX_SECTORS)
        if len(sig) > len(shown):
            st.caption(f"（共 {len(sig)} 个，先展示前 {len(shown)} 个，其余请在九宫格中筛选查看）")

        for start in range(0, len(shown), 4):
            cols = st.columns(4)
            for col, (_, row) in zip(cols, shown.iloc[start:start + 4].iterrows()):
                code = str(row["sector_code"])
                name = str(row.get("sector_name") or code)
                state = str(row[_state_col])
                with col:
                    kline = load_sector_kline(code)
                    if kline is None or kline.empty or "close" not in kline.columns:
                        st.caption(f"**{name}** · {state}")
                        st.caption("暂无K线")
                        continue
                    win = kline.tail(TREND_WINDOW_DAYS)
                    chg = (float(win["close"].iloc[-1]) / float(win["close"].iloc[0]) - 1.0
                           if float(win["close"].iloc[0]) else 0.0)
                    color = "#E53935" if chg >= 0 else "#43A047"
                    st.caption(f"**{name}** · {STATE_EMOJI.get(state, '')}{state} · "
                               f"近{TREND_WINDOW_DAYS}日 **{chg * 100:+.1f}%**")
                    st.plotly_chart(
                        _mini_trend_chart(win["date"], win["close"], color),
                        width="stretch",
                        key=f"sigtrend_{code}",
                        config={"displayModeBar": False},
                    )

    # ---------------- B. 上一轮上涨周期涨幅 >100% 的前 5 只个股 ----------------
    st.divider()
    st.subheader(f"🚀 上一轮上涨周期涨幅 > {STOCK_CYCLE_MIN_GAIN:.0%} 的前 {STOCK_CYCLE_TOP_N} 只")
    st.caption(
        "「上一轮上涨周期」= 该股自己最近一段「低点 → 高点」的上涨波段（ZigZag，20% 阈值过滤震荡），"
        "不是固定窗口涨幅；仍在上涨中的波段标「进行中」。"
    )

    gainers, cover = _scan_cycle_gainers()
    names = load_stock_names()

    if not cover.get("files"):
        st.info(
            "个股日线数据尚未就绪（本地缓存为空）。\n\n"
            "请点侧栏「🔄 手动刷新全部数据」——管线末尾会增量抓取「买入/持有」信号行业的成分股日线"
            "（首次约 1–3 分钟，之后增量补齐），完成后再回到本页即可看到榜单。"
        )
        return

    st.caption(
        f"个股日线缓存：**{cover['files']}** 只（候选池 = 买入/持有信号行业的成分股）· "
        f"其中可判读周期 **{cover['with_cycle']}** 只 · 数据截至 **{cover['latest'] or '—'}**"
    )

    if not gainers:
        st.info(
            f"已缓存的个股中，暂时没有「上一轮上涨周期涨幅 ≥ {STOCK_CYCLE_MIN_GAIN:.0%}」的标的。"
            f"随着管线继续补齐更多个股（当前 {cover['files']} 只），榜单会自动更新。"
        )
        return

    for start in range(0, len(gainers), 5):
        cols = st.columns(5)
        for col, g in zip(cols, gainers[start:start + 5]):
            code = str(g["code"])
            name = names.get(code) or code
            with col:
                df = _load_stock_close_series(code)
                st.caption(f"**{name}**（{code}）")
                st.caption(f"周期涨幅 **{float(g['gain']) * 100:+.0f}%**"
                           f"{'（进行中）' if g.get('ongoing') else ''}")
                st.caption(f"{str(g['start_date'])[:10]} → {str(g['end_date'])[:10]}")
                if df is None or df.empty:
                    st.caption("暂无日线")
                    continue
                # 个股图直接画「该周期」区间（过长时取末 250 根），与标注的周期涨幅对应
                d0, d1 = str(g["start_date"])[:10], str(g["end_date"])[:10]
                seg = df[(df["date"] >= d0) & (df["date"] <= d1)]
                if seg.empty:
                    seg = df
                if len(seg) > 250:
                    seg = seg.tail(250)
                st.caption(f"区间 {len(seg)} 个交易日")
                st.plotly_chart(
                    _mini_trend_chart(seg["date"], seg["close"],
                                      "#E53935" if float(g["gain"]) >= 0 else "#43A047"),
                    width="stretch",
                    key=f"cyc_{code}",
                    config={"displayModeBar": False},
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
        """九宫格热力图页签。

        点击热力图方块即可按状态筛选板块（唯一筛选入口）。
        「按状态切换筛选」维度已按用户要求整块移除（2026-11-08）。
        """
        st.subheader("九宫格板块分布热力图")
        render_src_badge("ths", "derived", base=["ths_kline"])
        st.caption("横轴：RS动量方向 | 纵轴：价格趋势方向　·　点击方块按状态筛选板块")
        _render_heatmap_clickable(state_df)

        selected_state = st.session_state.get("rotation_hm_state")
        # 筛选列必须跟九宫格显示的版本一致，否则「看着A版筛出B版」
        _state_col = state_column(state_df)
        if selected_state:
            n = int((state_df[_state_col] == selected_state).sum())
            st.info(f"已按「{selected_state}」筛选 · 共 {n} 个板块（{version_label()}）")
            if n == 0:
                st.caption("该状态下暂无板块；点其它格子或下方按钮清除筛选。")
            if st.button("清除状态筛选", key="rotation_hm_clear"):
                st.session_state["rotation_hm_state"] = None
                st.rerun()

        # 2026-11-08 用户要求：本页签下方的行业下拉、板块详情、个股下钻全部删除。
        # 相关渲染函数已一并移除；如需恢复请从 git 历史（commit 6ce6909 之前）取回。

        # 新增（2026-11-08）：买入/持有信号行业走势 + 上一轮上涨周期翻倍个股前 5
        _render_signal_trends(state_df)

    # 页签只剩一个（趋势验证已删除），直接渲染九宫格热力图
    _render_heatmap_tab(state_df)


if __name__ == "__main__":
    render()

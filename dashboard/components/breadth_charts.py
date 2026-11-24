"""板块涨跌幅分布的纯描述性图表（不含任何打分、排序或买卖符号）。

三张图：
  - 1% 分箱热力图：横轴交易日、纵轴涨跌幅箱、颜色=该箱股票占比
  - 轨迹图：横截面中位数 / 右尾占比随时间的变化，叠加全市场基准
  - 形态迁移清单：把「分布重心 + 方向」做成中性的文字标签，不做强弱排名

设计约束（2026-11-15 长历史验证结论）：
  分布/广度类指标无稳定预测力，方向随市场环境切换。因此这里**只呈现过程**，
  不产生分数、不排序、不赋买卖含义，也不使用未来收益做任何分组。
"""
import numpy as np
import pandas as pd
import plotly.graph_objects as go

from dashboard.components import breadth_snapshot as snap

# 红涨绿跌（A 股习惯）：热力图纵轴按涨跌幅箱，用发散色标
HEAT_SCALE = [
    [0.00, "#1a7f3c"], [0.25, "#7cc79a"], [0.50, "#f5f5f0"],
    [0.75, "#e88a7d"], [1.00, "#b3261e"],
]


def _window(window, n_dates):
    """把窗口参数收敛成合法整数，异常输入（None/字符串/负数）退化为默认值。"""
    try:
        w = int(window)
    except (TypeError, ValueError):
        w = 60
    return max(1, min(w, n_dates)) if n_dates > 0 else 0


def _date_axis(dates):
    """把日期字符串转成 datetime.date，确保 Plotly 识别为日期轴。

    2026-11-24 修复：用户截图里 heatmap 横轴显示成「Jan 2000 … Jan 2001」且图空白。
    根因方向是 x 传字符串日期时 Plotly 6.x 未识别为日期轴、按 category 索引渲染出错。
    改成显式 date 对象 + xaxis.type="date"，消除对字符串推断的依赖。
    """
    out = []
    for d in dates:
        try:
            out.append(pd.Timestamp(d).date())
        except Exception:  # noqa: BLE001
            out.append(None)
    return out


def heatmap(code: str, window: int = 60):
    """1% 分箱热力图：颜色表示该涨跌幅箱内的股票占比。"""
    s = snap.get_sector(code)
    labels = snap.bin_labels()
    dates = snap.dates()
    if not s or not labels or not dates:
        return None
    hist = s.get("hist") or []
    if not hist:
        return None
    w = _window(window, len(dates))
    z = np.array(hist[-w:], dtype="float64").T  # 箱 × 日期
    x = _date_axis(dates[-w:])
    fig = go.Figure(data=go.Heatmap(
        z=z, x=x, y=labels, colorscale=HEAT_SCALE, zmin=0,
        zmax=float(np.nanmax(z)) if np.isfinite(z).any() else 1,
        colorbar=dict(title="占比", tickformat=".0%"),
        hovertemplate="%{x}<br>%{y}：%{z:.1%}<extra></extra>",
    ))
    fig.update_layout(
        title=f"{snap.sector_name(code)} · 成分股涨跌幅分布（1% 分箱，近 {w} 个交易日）",
        xaxis_title="交易日", yaxis_title="涨跌幅区间",
        height=430, margin=dict(l=80, r=40, t=60, b=40),
        xaxis=dict(type="date", tickformat="%Y-%m-%d"),
        yaxis=dict(tickmode="array", tickvals=labels[::3], ticktext=labels[::3]),
    )
    return fig


def trajectory(code: str, window: int = 120, show_market: bool = True):
    """横截面中位数 / 右尾占比轨迹 + 全市场基准（虚线）。"""
    s = snap.get_sector(code)
    dates = snap.dates()
    if not s or not dates:
        return None
    w = _window(window, len(dates))
    x = _date_axis(dates[-w:])
    mkt = snap.market_series()

    def tail(key, scale=1.0):
        v = (s.get(key) or [])[-w:]
        return [None if a is None else a * scale for a in v]

    fig = go.Figure()
    fig.add_trace(go.Scatter(x=x, y=tail("median", 100), name="板块中位数",
                             line=dict(color="#b3261e", width=2)))
    if show_market:
        mm = (mkt.get("median") or [])[-w:]
        fig.add_trace(go.Scatter(x=x, y=[None if a is None else a * 100 for a in mm],
                                 name="全市场中位数（基准）",
                                 line=dict(color="#888780", width=1.5, dash="dot")))
    fig.add_trace(go.Scatter(x=x, y=tail("p10", 100), name="P10",
                             line=dict(color="#7cc79a", width=1), visible="legendonly"))
    fig.add_trace(go.Scatter(x=x, y=tail("p90", 100), name="P90",
                             line=dict(color="#e88a7d", width=1), visible="legendonly"))
    fig.update_layout(
        title=f"{snap.sector_name(code)} · 成分股涨跌幅中位数轨迹（近 {w} 个交易日）",
        xaxis_title="交易日", yaxis_title="涨跌幅 (%)",
        height=360, margin=dict(l=60, r=40, t=60, b=40),
        xaxis=dict(type="date", tickformat="%Y-%m-%d"),
        hovermode="x unified",
    )
    fig.add_hline(y=0, line_color="#B4B2A9", line_width=1)
    return fig


def right_tail_chart(code: str, window: int = 120):
    """涨幅>2% 占比轨迹（右尾广度），叠加全市场同口径基准。"""
    s = snap.get_sector(code)
    dates = snap.dates()
    if not s or not dates:
        return None
    w = _window(window, len(dates))
    x = _date_axis(dates[-w:])
    mkt = snap.market_series()
    v = (s.get("r2") or [])[-w:]
    mv = (mkt.get("r2") or [])[-w:]
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=x, y=[None if a is None else a * 100 for a in v],
                             name="板块涨幅>2% 占比", line=dict(color="#b3261e", width=2),
                             fill="tozeroy", fillcolor="rgba(179,38,30,0.08)"))
    fig.add_trace(go.Scatter(x=x, y=[None if a is None else a * 100 for a in mv],
                             name="全市场占比（基准）",
                             line=dict(color="#888780", width=1.5, dash="dot")))
    fig.update_layout(
        title=f"{snap.sector_name(code)} · 涨幅>2% 个股占比（近 {w} 个交易日）",
        xaxis_title="交易日", yaxis_title="占比 (%)",
        height=300, margin=dict(l=60, r=40, t=60, b=40), hovermode="x unified",
        xaxis=dict(type="date", tickformat="%Y-%m-%d"),
    )
    return fig


def shape_transitions() -> pd.DataFrame:
    """形态迁移清单（中性描述，不含强弱排序、不含买卖含义）。

    用「当日横截面中位数相对自身近期区间的位置」+「近 3 日中位数变化方向」
    生成纯形态标签。只是帮使用者看见变化，**不是信号、不含预测含义**。
    """
    if not snap.available():
        return pd.DataFrame()
    rows = []
    for code in snap.sector_codes():
        s = snap.get_sector(code)
        med = [v for v in (s.get("median") or []) if v is not None]
        r2 = [v for v in (s.get("r2") or []) if v is not None]
        if len(med) < 25:
            continue
        arr = np.array(med[-60:], dtype="float64")
        cur = arr[-1]
        lo, hi = float(np.nanpercentile(arr, 20)), float(np.nanpercentile(arr, 80))
        pos = "低位" if cur <= lo else ("高位" if cur >= hi else "中位")
        delta = float(arr[-1] - arr[-4]) if len(arr) >= 4 else 0.0
        thr = max(float(np.nanstd(arr[-20:])) * 0.25, 1e-6)
        direction = "抬升" if delta > thr else ("回落" if delta < -thr else "走平")
        rows.append({
            "板块代码": code,
            "板块": s.get("name", code),
            "分布位置": pos,
            "近期方向": direction,
            "中位数(%)": round(cur * 100, 2),
            "3日变化(pct)": round(delta * 100, 2),
            "涨幅>2%占比(%)": round(r2[-1] * 100, 1) if r2 else None,
            "样本数": s.get("n"),
        })
    # 按板块名称排序是展示顺序，不是强弱排名
    return pd.DataFrame(rows)

"""板块生态观察：描述性分布视图 + 信号绩效后验跟踪（合并页）。

2026-11-15 改版：新增「分布热力 / 形态轨迹 / 形态迁移」三个描述性页签，
把板块内成分股当日涨跌幅的 1% 分箱分布呈现出来，供使用者观察变化过程。
**严格不排序、不打分、不给买卖符号、不写硬阈值**——三轮历史验证
（见 outputs/信号绩效改版验证/）表明分布/广度类指标无稳定预测力，
方向随市场环境切换，因此这里只呈现过程，不赋予预测含义。

原有 4 个页签（绩效总览 / 路径分析 / 信号明细 / 失效预警）保持不变，
数据仍来自已冻结的 signal_performance 账本，不重算状态机、不混入回测模拟收益。

描述性数据来自离线生成的 config/breadth_snapshot.json，云端零网络依赖。
"""

import pandas as pd
import streamlit as st

from data.storage.sqlite_store import SQLiteStore
from signal_tracker.performance import (
    PerformanceConfig,
    aggregate_overview,
    failure_alerts,
    path_analysis,
)
from dashboard.components.data_source_badge import render_src_badge
from dashboard.components import breadth_snapshot as snap
from dashboard.components import breadth_charts as charts
from dashboard.components import news_mapping as nmap


@st.cache_data(ttl=3600)
def load_perf_df() -> pd.DataFrame:
    """加载信号后续表现账本（内存缓存，1 小时）。"""
    return SQLiteStore().get_signal_performance()


def _fmt_pct(value, digits: int = 1) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return "—"
    return f"{value * 100:.{digits}f}%"


def _render_overview(perf: pd.DataFrame):
    window = st.radio("统计窗口", [30, 60, 90], index=2, horizontal=True,
                      format_func=lambda x: f"近 {x} 日")
    ov = aggregate_overview(window, perf_df=perf)
    if ov is None:
        st.info("所选窗口内暂无信号后续表现数据。")
        return
    st.caption(f"数据区间：{ov['anchor'].date()} ~ {ov['max_date'].date()}（共 {ov['n']} 个信号）")

    d = ov["direction"]
    cols = st.columns(4)
    for col, dir_name in zip(cols, ["BUY", "SELL", "HOLD", "AVOID"]):
        row = d[d["signal_direction"] == dir_name]
        if not row.empty:
            r = row.iloc[0]
            col.metric(
                dir_name,
                _fmt_pct(r["win_rate"]),
                f"样本 {int(r['samples'])} · 均20日 {_fmt_pct(r['avg_return_t20'])}",
            )

    st.subheader("按信号类型（进入状态）")
    render_src_badge("derived", base=["history"])
    to_tbl = ov["to_state"].copy()
    to_tbl["胜率"] = to_tbl["win_rate"].map(_fmt_pct)
    to_tbl["平均20日收益"] = to_tbl["avg_return_t20"].map(_fmt_pct)
    to_tbl["平均超额"] = to_tbl["avg_excess_t20"].map(_fmt_pct)
    to_tbl = to_tbl.rename(columns={
        "to_state": "信号类型", "samples": "样本", "success": "成功",
        "failure": "失败", "neutral": "中性",
    })
    st.dataframe(
        to_tbl[["信号类型", "样本", "成功", "失败", "中性", "胜率", "平均20日收益", "平均超额"]],
        hide_index=True, width="stretch",
        column_config={"胜率": st.column_config.TextColumn("胜率", width="small")},
    )

    st.subheader("按信号源（离开状态）")
    render_src_badge("derived", base=["history"])
    from_tbl = ov["from_state"].copy()
    from_tbl["胜率"] = from_tbl["win_rate"].map(_fmt_pct)
    from_tbl["平均20日收益"] = from_tbl["avg_return_t20"].map(_fmt_pct)
    from_tbl = from_tbl.rename(columns={
        "from_state": "信号源", "samples": "样本", "success": "成功",
        "failure": "失败", "neutral": "中性",
    })
    st.dataframe(
        from_tbl[["信号源", "样本", "成功", "失败", "中性", "胜率", "平均20日收益"]],
        hide_index=True, width="stretch",
    )


def _render_paths(perf: pd.DataFrame):
    st.subheader("关键路径后续表现")
    render_src_badge("derived", base=["history"])
    pa = path_analysis(perf_df=perf)
    if pa.empty:
        st.info("暂无路径数据。")
        return
    pa_disp = pa.copy()
    pa_disp["胜率"] = pa_disp["win_rate"].map(_fmt_pct)
    pa_disp["平均5日收益"] = pa_disp["avg_return_t5"].map(_fmt_pct)
    pa_disp["平均20日收益"] = pa_disp["avg_return_t20"].map(_fmt_pct)
    pa_disp["平均超额"] = pa_disp["avg_excess_t20"].map(_fmt_pct)
    pa_disp = pa_disp.rename(columns={
        "path": "路径", "samples": "样本", "success": "成功",
        "failure": "失败", "neutral": "中性",
    })
    st.dataframe(
        pa_disp[["路径", "样本", "成功", "失败", "中性", "胜率", "平均5日收益", "平均20日收益", "平均超额"]],
        hide_index=True, width="stretch",
    )
    chart = pa.dropna(subset=["win_rate"]).set_index("path")["win_rate"]
    if not chart.empty:
        st.bar_chart(chart, height=320)


def _render_detail(perf: pd.DataFrame):
    st.subheader("信号明细")
    render_src_badge("derived", base=["history"])
    col1, col2, col3 = st.columns(3)
    with col1:
        sector = st.text_input("板块代码/名称筛选", placeholder="如 801080 或 半导体")
    with col2:
        to_states = ["全部"] + sorted(perf["to_state"].dropna().unique().tolist())
        to_state = st.selectbox("进入状态", to_states)
    with col3:
        outcome = st.selectbox("判定", ["全部", "success", "failure", "neutral"])

    df = perf.copy()
    if sector:
        df = df[df["sector_code"].astype(str).str.contains(sector, na=False)
                | df["sector_name"].astype(str).str.contains(sector, na=False)]
    if to_state != "全部":
        df = df[df["to_state"] == to_state]
    if outcome != "全部":
        df = df[df["outcome"] == outcome]
    df = df.sort_values("event_date", ascending=False).head(1000)

    disp = df.copy()
    disp["信号日"] = disp["event_date"].dt.strftime("%Y-%m-%d")
    disp["路径"] = disp["from_state"].astype(str) + "→" + disp["to_state"].astype(str)
    disp["T+1基准"] = disp["base_price"].map(lambda x: f"{x:.2f}" if pd.notna(x) else "—")
    disp["T+5收益"] = disp["return_t5"].map(lambda x: f"{x * 100:+.1f}%" if pd.notna(x) else "—")
    disp["T+20收益"] = disp["return_t20"].map(lambda x: f"{x * 100:+.1f}%" if pd.notna(x) else "—")
    disp["T+20超额"] = disp["excess_t20"].map(lambda x: f"{x * 100:+.1f}%" if pd.notna(x) else "—")
    disp["判定"] = disp["outcome"].map({"success": "成功", "failure": "失败", "neutral": "中性"})
    disp = disp.rename(columns={
        "sector_name": "板块", "signal_direction": "方向",
        "state_t5": "T+5状态", "state_t20": "T+20状态",
    })
    st.caption(f"展示最近 {len(disp)} 条（最多 1000）")
    st.dataframe(
        disp[["信号日", "板块", "路径", "方向", "T+1基准", "T+5状态", "T+20状态",
              "T+5收益", "T+20收益", "T+20超额", "判定"]],
        hide_index=True, width="stretch",
        column_config={"T+5收益": st.column_config.TextColumn("T+5收益", width="small"),
                       "T+20收益": st.column_config.TextColumn("T+20收益", width="small"),
                       "T+20超额": st.column_config.TextColumn("T+20超额", width="small")},
    )


def _render_alerts(perf: pd.DataFrame):
    st.subheader("失效预警")
    render_src_badge("derived", base=["history"])
    c1, c2, c3 = st.columns(3)
    with c1:
        window = st.selectbox("统计窗口", [30, 60, 90, 180, 0],
                              index=2, format_func=lambda x: "全样本" if x == 0 else f"近 {x} 日")
    with c2:
        min_samples = st.number_input("最小样本量", min_value=5, max_value=500, value=30, step=5)
    with c3:
        fail_thr = st.number_input("失效胜率阈值 (%)", min_value=5, max_value=90, value=40, step=5)
    cfg = PerformanceConfig(min_samples=int(min_samples), fail_threshold=float(fail_thr) / 100)
    res = failure_alerts(config=cfg, perf_df=perf, window_days=window)

    if res.get("window") is not None:
        st.caption(f"窗口起点：{res['window'].date()}（仅统计此后发生的信号）")
    if res["alerts"].empty:
        st.success(f"当前无信号类型在样本≥{min_samples}且胜率<{fail_thr}%条件下触发失效预警。")
    else:
        st.warning(f"发现 {len(res['alerts'])} 个信号类型触发失效预警：")
        al = res["alerts"].copy()
        al["胜率"] = al["win_rate"].map(_fmt_pct)
        al["平均20日收益"] = al["avg_return_t20"].map(_fmt_pct)
        al = al.rename(columns={"to_state": "信号类型", "samples": "样本", "success": "成功", "failure": "失败"})
        st.dataframe(
            al[["信号类型", "样本", "成功", "失败", "胜率", "平均20日收益"]],
            hide_index=True, width="stretch",
        )

    st.subheader("全部信号类型表现（当前窗口）")
    render_src_badge("derived", base=["history"])
    allt = res["all"].copy()
    allt["胜率"] = allt["win_rate"].map(_fmt_pct)
    allt["平均20日收益"] = allt["avg_return_t20"].map(_fmt_pct)
    allt = allt.rename(columns={
        "to_state": "信号类型", "samples": "样本", "success": "成功",
        "failure": "失败", "neutral": "中性",
    })
    st.dataframe(
        allt[["信号类型", "样本", "成功", "失败", "中性", "胜率", "平均20日收益"]],
        hide_index=True, width="stretch",
    )


def _render_recon_result(r: dict):
    """对账结果统一渲染（live 抓取与手动粘贴共用）。"""
    if not r.get("matched") and not r.get("companies"):
        st.info("这段文本没有命中映射表里的行业词。映射表覆盖 150+ 新闻高频词，"
                "未命中不代表没有行业含义——可以换用更具体的行业词再试。")
        return
    if r.get("matched"):
        import pandas as pd
        rows = []
        for m in r["matched"]:
            news_list = m.get("news") or []
            # 命中新闻原句：每条一行，最多 5 条（build_recon 已截断）
            news_text = "\n".join("· " + s for s in news_list) if news_list else "—"
            rows.append({
                "板块": "%s（%s）" % (m["sector_name"], m["sector_code"] or "?"),
                "命中词": "、".join(m["words"]),
                "确认版状态": m["state"] or "—",
                "机会版状态": m["raw_state"] or "—",
                "趋势": m["trend"] or "—",
                "状态日期": r.get("states_date") or "—",
                "命中新闻": news_text,
            })
        df = pd.DataFrame(rows)
        st.markdown("**命中板块与当前九宫格状态**（确认版=闸门+平滑，机会版=纯原始判定）")
        st.dataframe(
            df, width="stretch", hide_index=True,
            column_config={
                "命中新闻": st.column_config.TextColumn(
                    "命中新闻", width="large",
                    help="包含该板块命中词的新闻原句（来自朝闻天下摘要）"),
            },
        )
        if not r.get("states_ok"):
            st.caption("九宫格状态暂不可用（板块指标数据未就绪），仅展示新闻词与板块的关联。")
        st.caption(
            "读法：新闻吹风的行业若处于⑨底背离/⑥弱转强，属于「低位被提及」；"
            "处于④强转弱等高位则属于「已涨后被人尽皆知」。这只是阶段描述，不含涨跌预测。"
        )
    if r.get("companies"):
        import pandas as pd
        rows = [{"代码": c["code"], "名称": c["name"], "所属板块": c["industry"] or "—"}
                for c in r["companies"]]
        st.markdown("**文本直接点名的公司**（子串匹配全市场股票简称，未受板块成分限制）")
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
        st.caption("点名公司按股票简称匹配（≥3 字），可能存在同名误命中；行业为东财分类经 881 桥接，"
                   "未桥接成功的显示东财原名并带「≈」。")


def _render_news_recon():
    """新闻对账 · 朝闻天下 → 板块 → 九宫格状态（纯描述性）。"""
    st.subheader("新闻对账 · 朝闻天下")
    render_src_badge("derived", base=["ths_kline"])
    st.caption(
        "把《朝闻天下》文字摘要（每日管线收盘后自动抓取）里的行业词映射到 881 板块，"
        "标注各板块当前九宫格状态：确认版+机会版并排、昨日与今日口径一致，"
        "不打分、不排序、不给买卖符号。"
    )
    st.info(
        "**纯描述性对账，不构成投资建议。**「低位被提及」不预示上涨，「高位被提及」"
        "也不预示下跌——历史验证表明新闻广度类信号无稳定预测力，本页只帮你把"
        "「叙事热点」放到「数据阶段」里对照着看。"
    )

    src = nmap.titles_source()
    if src == "live":
        titles = nmap.load_latest_titles()
        m = titles.get("_meta") or {}
        dates = [d.get("date") for d in titles.get("dates") or [] if d.get("date")]
        latest = max(dates) if dates else "—"
        gen_at = m.get("generated_at", "—")
        st.caption(
            "数据来源：央视网《朝闻天下》文字摘要（每日管线自动抓取）· "
            f"**覆盖 {len(dates)} 天，最新一期 {latest}** · "
            f"上次抓取于 {gen_at}（非实时；抓取时间只是执行时刻，数据日期看「最新一期」）"
        )
        r = nmap.build_recon()
        _render_recon_result(r)
    else:
        st.info(
            "尚未抓取到朝闻天下摘要。每日管线会在收盘后自动抓取并落盘；"
            "如需立即查看，可在下方粘贴任意新闻文本手动对账。"
        )

    with st.expander("✍️ 手动粘贴文本对账（兜底 / 即时查询）"):
        txt = st.text_area(
            "粘贴新闻文字稿或任意文本，每行一条新闻效果更好",
            key="news_recon_paste", height=120,
        )
        if st.button("对账这段文本", key="news_recon_run"):
            if txt and txt.strip():
                r = nmap.build_recon(text=txt)
                _render_recon_result(r)
            else:
                st.warning("文本为空，先粘贴一些内容。")


def _render_breadth_header():
    """描述性页签的统一口径说明（必须标注快照日、覆盖缺口、免责声明）。"""
    m = snap.meta()
    if not m:
        st.info("分布快照尚未生成。每日管线会在收盘后自动重算；如需立即生成，可运行 "
                "`python -m data.build_breadth_snapshot --stock-dir <个股日线目录>`。")
        return False
    src = snap.active_source()
    src_tag = "每日管线自动更新" if src == "live" else "随仓库发布的静态基线"
    st.caption(
        f"数据快照：{m.get('snapshot_start', '—')} ~ {m.get('snapshot_end', '—')} · "
        f"{m.get('trading_days', '—')} 个交易日 · {m.get('sectors', '—')} 个板块 · "
        f"{m.get('stocks', '—')} 只个股 · 来源：{src_tag}（收盘后更新，非实时）"
    )
    gen_at = m.get("generated_at", "")
    if gen_at:
        st.caption(f"本次生成：{gen_at}")
    st.caption(
        "口径：成分股当日涨跌幅按 1% 分箱等权统计；颜色/数值为该区间股票占比。"
        "成分股按当前名单回溯，存在幸存者偏差；个股日线未复权。"
    )
    st.info(
        "**纯描述性展示，不构成投资建议，也不含预测含义。** "
        "历史验证（分档单调性 / 超额中性化 / 分年交叉 / 市场环境分层 / 打乱检验 / 按日聚类）"
        "表明分布与广度类指标无稳定预测力，故本页不排序、不打分、不标注买卖。"
    )
    return True


def _render_breadth_heatmap():
    st.subheader("分布热力 · 1% 分箱")
    render_src_badge("derived", base=["ths_kline"])
    if not _render_breadth_header():
        return
    codes = snap.sector_codes()
    if not codes:
        st.info("快照中没有可用板块。")
        return
    c1, c2 = st.columns([3, 1])
    with c1:
        code = st.selectbox(
            "板块", codes, key="breadth_heat_sector",
            format_func=lambda c: f"{snap.sector_name(c)}（{c}）",
        )
    with c2:
        window = st.selectbox("窗口", [7, 40, 60, 120, 250], index=0,
                              format_func=lambda x: f"近 {x} 日", key="breadth_heat_window")
    fig = charts.heatmap(code, window)
    if fig is None:
        st.info("该板块暂无分布数据。")
        return
    st.plotly_chart(fig, width="stretch", key="breadth_heatmap")
    st.caption(
        "读法：颜色越深表示该涨跌幅区间里的股票越多；色带整体向上移动=普涨扩散，"
        "变宽=内部分化，向下移动=回落。涨用红、跌用绿（A 股习惯）。"
    )


def _render_breadth_trajectory():
    st.subheader("形态轨迹 · 中位数与右尾占比")
    render_src_badge("derived", base=["ths_kline"])
    if not _render_breadth_header():
        return
    codes = snap.sector_codes()
    if not codes:
        st.info("快照中没有可用板块。")
        return
    c1, c2 = st.columns([3, 1])
    with c1:
        code = st.selectbox(
            "板块", codes, key="breadth_traj_sector",
            format_func=lambda c: f"{snap.sector_name(c)}（{c}）",
        )
    with c2:
        window = st.selectbox("窗口", [7, 60, 120, 250], index=0,
                              format_func=lambda x: f"近 {x} 日", key="breadth_traj_window")
    fig = charts.trajectory(code, window)
    if fig:
        st.plotly_chart(fig, width="stretch", key="breadth_trajectory")
    fig2 = charts.right_tail_chart(code, window)
    if fig2:
        st.plotly_chart(fig2, width="stretch", key="breadth_right_tail")
    st.caption(
        "灰色虚线为全市场同口径基准，用来剥离大盘同步波动。"
        "P10 / P90 可点图例展开，看分布宽度（一致性）。"
    )


def _render_breadth_transitions():
    st.subheader("形态迁移 · 全板块清单")
    render_src_badge("derived", base=["ths_kline"])
    if not _render_breadth_header():
        return
    df = charts.shape_transitions()
    if df.empty:
        st.info("暂无形态数据（快照缺失或历史长度不足）。")
        return
    c1, c2 = st.columns(2)
    with c1:
        pos = st.multiselect("分布位置", ["低位", "中位", "高位"],
                             default=[], key="breadth_shape_pos")
    with c2:
        direction = st.multiselect("近期方向", ["抬升", "走平", "回落"],
                                   default=[], key="breadth_shape_dir")
    show = df.copy()
    if pos:
        show = show[show["分布位置"].isin(pos)]
    if direction:
        show = show[show["近期方向"].isin(direction)]
    st.caption(f"共 {len(show)} 个板块（按板块名称排序，非强弱排名）")
    st.dataframe(show, hide_index=True, width="stretch")
    st.caption(
        "形态标签仅由「中位数相对自身近期区间的位置」和「近 3 日变化方向」生成，"
        "是帮助看见变化的中性描述，不是信号、不含预测含义。"
    )


def _render_init_prompt():
    """账本为空（云端首次部署常见）时的自初始化引导。"""
    st.info(
        "信号后续表现数据尚未生成（云端首次部署时常见）。\n"
        "点击下方按钮，用**已提交的历史行情**在本地/云端重建账本"
        "（约 1–3 分钟，仅首次需要，重建后看板会立即刷新）。"
    )
    col1, col2 = st.columns(2)
    with col1:
        if st.button("▶ 开始初始化", key="init_signal_perf", type="primary"):
            _run_init(force=False)
    with col2:
        if st.button("🔄 强制重建", key="reinit_signal_perf"):
            _run_init(force=True)


def _run_init(force: bool = False):
    from data.runtime_init import ensure_signal_performance
    with st.spinner("正在从已提交的历史行情重建信号表现账本（首次约 1–3 分钟）..."):
        try:
            res = ensure_signal_performance(force=force)
        except Exception as e:  # noqa: BLE001
            st.exception(e)
            return
    if res["built"]:
        msg = f"初始化完成：写入 {res['perf']} 条信号表现、{res['events']} 条信号事件。"
        if not res["benchmark_ok"]:
            msg += "（基准下载失败，超额收益列暂为空；运行每日管线后可补全）"
        st.success(msg)
    else:
        st.info("数据已存在，无需重建。")
    try:
        load_perf_df.clear()
    except Exception:  # noqa: BLE001
        pass
    st.rerun()


def render():
    """板块生态观察主入口（描述性分布 + 信号绩效后验，合并页）。"""
    st.title("🔬 板块生态观察")
    st.caption(
        "左半：板块内成分股涨跌幅分布，纯描述性呈现变化过程，不排序、不打分、不含预测含义。"
        "右半：原有信号绩效，基于冻结账本后验跟踪（T+1 开盘基准、T+5/T+20 收益、超额与成败判定），"
        "与回测模拟收益严格区分。"
    )

    from dashboard.components.nav_state import persistent_tabs
    tabs = ["新闻对账", "分布热力", "形态轨迹", "形态迁移",
            "绩效总览", "路径分析", "信号明细", "失效预警"]
    active = persistent_tabs("signal_perf_tab", tabs)

    # 新闻对账：只读映射表 + 管线抓取摘要，不依赖账本
    if active == "新闻对账":
        _render_news_recon()
        return
    # 描述性页签只读静态快照，不依赖账本，账本为空也能正常展示
    if active == "分布热力":
        _render_breadth_heatmap()
        return
    if active == "形态轨迹":
        _render_breadth_trajectory()
        return
    if active == "形态迁移":
        _render_breadth_transitions()
        return

    perf = load_perf_df()
    if perf is None or perf.empty:
        _render_init_prompt()
        return
    perf["event_date"] = pd.to_datetime(perf["event_date"])

    if active == "绩效总览":
        _render_overview(perf)
    elif active == "路径分析":
        _render_paths(perf)
    elif active == "信号明细":
        _render_detail(perf)
    elif active == "失效预警":
        _render_alerts(perf)

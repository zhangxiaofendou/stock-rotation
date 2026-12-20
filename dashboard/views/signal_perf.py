"""板块生态观察：描述性分布视图 + 新闻对账。

2026-11-15 改版：新增「分布热力 / 形态轨迹 / 形态迁移」三个描述性页签，
把板块内成分股当日涨跌幅的 1% 分箱分布呈现出来，供使用者观察变化过程。
**严格不排序、不打分、不给买卖符号、不写硬阈值**——三轮历史验证
（见 outputs/信号绩效改版验证/）表明分布/广度类指标无稳定预测力，
方向随市场环境切换，因此这里只呈现过程，不赋予预测含义。

2026-11-22 用户要求：移除 4 个账本页签（绩效总览 / 路径分析 / 信号明细 /
失效预警）及其每日更新步骤。现仅保留「新闻对账 + 3 个描述性页签」。

描述性数据来自离线生成的 config/breadth_snapshot.json，云端零网络依赖。
"""

import pandas as pd
import streamlit as st

from dashboard.components.data_source_badge import render_src_badge
from dashboard.components import breadth_snapshot as snap
from dashboard.components import breadth_charts as charts
from dashboard.components import news_mapping as nmap


def news_table_html(matched: list, latest_date: str, states_date: str) -> str:
    """把命中板块渲染成单个 HTML 表格：命中新闻完整列出（<br> 换行），
    外层横向滚动。2026-12-20 用户要求「表格里显示完整、不要重复、覆盖过去一周」。"""
    import html as _html
    esc = _html.escape
    heads = ["板块", "命中词", "确认版状态", "机会版状态", "趋势", "新闻日期", "命中新闻"]
    parts = ["<div style='overflow-x:auto;width:100%;'>",
             "<table style='border-collapse:collapse;width:100%;font-size:13px;'>",
             "<thead><tr>"]
    for h in heads:
        parts.append(f"<th style='border:1px solid #ddd;padding:6px 8px;text-align:left;"
                     f"white-space:nowrap;background:#f5f5f5;'>{esc(h)}</th>")
    parts.append("</tr></thead><tbody>")
    for m in matched:
        news_list = m.get("news") or []
        news_html = "<br>".join("· " + esc(s) for s in news_list) if news_list else "—"
        cells = [
            f"{esc(m['sector_name'])}（{esc(str(m['sector_code'] or '?'))}）",
            esc("、".join(m["words"])),
            esc(m["state"] or "—"),
            esc(m["raw_state"] or "—"),
            esc(m["trend"] or "—"),
            esc(latest_date or "—"),
            news_html,
        ]
        parts.append("<tr>")
        for i, c in enumerate(cells):
            # 最后一列（命中新闻）给固定较宽宽度、允许换行，其余不换行
            style = ("border:1px solid #ddd;padding:6px 8px;vertical-align:top;min-width:520px;"
                     if i == len(cells) - 1 else
                     "border:1px solid #ddd;padding:6px 8px;vertical-align:top;white-space:nowrap;")
            parts.append(f"<td style='{style}'>{c}</td>")
        parts.append("</tr>")
    parts.append("</tbody></table></div>")
    return "".join(parts)


def _render_recon_result(r: dict):
    """对账结果统一渲染（live 抓取与手动粘贴共用）。"""
    if not r.get("matched") and not r.get("companies"):
        st.info("这段文本没有命中映射表里的行业词。映射表覆盖 150+ 新闻高频词，"
                "未命中不代表没有行业含义——可以换用更具体的行业词再试。")
        return
    if r.get("matched"):
        st.markdown("**命中板块与当前九宫格状态**（确认版=闸门+平滑，机会版=纯原始判定）")
        # 2026-12-20：单个 HTML 表格——命中新闻完整列出、横向可滚动，不再另开 expander 重复
        st.markdown(news_table_html(r["matched"], r.get("latest_date") or "",
                                    r.get("states_date") or ""),
                    unsafe_allow_html=True)
        if not r.get("states_ok"):
            st.caption("九宫格状态暂不可用（板块指标数据未就绪），仅展示新闻词与板块的关联。")
        st.caption(
            f"读法：新闻吹风的行业若处于⑨底背离/⑥弱转强，属于「低位被提及」；"
            f"处于④强转弱等高位则属于「已涨后被人尽皆知」。这只是阶段描述，不含涨跌预测。"
            f"（「新闻日期」= 新闻发布日；表内九宫格状态基于最近交易日 "
            f"{r.get('states_date') or '—'} 收盘行情计算，非新闻当日）"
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


def _render_breadth_heatmap(code=None, window=None, select=True, show_header=True):
    """分布热力。select=False 时用外部传入的 code/window（合并页共用一次选择）。"""
    st.subheader("分布热力 · 1% 分箱")
    if show_header:
        render_src_badge("derived", base=["ths_kline"])
        if not _render_breadth_header():
            return
    if select:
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


def _render_breadth_trajectory(code=None, window=None, select=True, show_header=True):
    """形态轨迹。select=False 时用外部传入的 code/window（合并页共用一次选择）。"""
    st.subheader("形态轨迹 · 中位数与右尾占比")
    if show_header:
        render_src_badge("derived", base=["ths_kline"])
        if not _render_breadth_header():
            return
    if select:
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


def _render_breadth_transitions(show_header=True):
    """形态迁移（全板块清单）。show_header=False 时由合并页统一显示口径说明。"""
    st.subheader("形态迁移 · 全板块清单")
    if show_header:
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


def _render_breadth_combined():
    """分布热力 + 形态轨迹 + 形态迁移 合并为一页（2026-11-25 用户要求）。

    痛点：原三个页签各有一个「板块」选择框，切换页签就要重新选板块，很烦。
    现在顶部只选一次板块/窗口，往下滚动依次看三块内容，不用切页签。
    """
    render_src_badge("derived", base=["ths_kline"])
    if not _render_breadth_header():
        return
    codes = snap.sector_codes()
    if not codes:
        st.info("快照中没有可用板块。")
        return
    # 共享一次选择：板块 + 窗口（三块内容共用）
    st.markdown("##### 选择板块与窗口（下方三块内容共用）")
    c1, c2 = st.columns([3, 1])
    with c1:
        code = st.selectbox(
            "板块", codes, key="breadth_combined_sector",
            format_func=lambda c: f"{snap.sector_name(c)}（{c}）",
        )
    with c2:
        window = st.selectbox("窗口", [7, 40, 60, 120, 250], index=0,
                              format_func=lambda x: f"近 {x} 日", key="breadth_combined_window")
    st.divider()
    # 三块内容依次纵向展示，各自图 key 不同（避免 DuplicateElementID）
    _render_breadth_heatmap(code=code, window=window, select=False, show_header=False)
    st.divider()
    _render_breadth_trajectory(code=code, window=window, select=False, show_header=False)
    st.divider()
    # 形态迁移是全板块清单，不依赖上面选的板块；保留自己的位置/方向筛选
    _render_breadth_transitions(show_header=False)


def render():
    """板块生态观察主入口（2026-11-25：描述性三页签合并为一页）。"""
    st.title("🔬 板块生态观察")
    st.caption(
        "板块内成分股涨跌幅分布，纯描述性呈现变化过程，不排序、不打分、不含预测含义。"
        "与回测模拟收益严格区分。"
    )

    from dashboard.components.nav_state import persistent_tabs
    # 2026-11-25 用户要求：分布热力/形态轨迹/形态迁移 三页签合并为一页
    # （共用一次板块选择，不用切来切去）。仅保留「新闻对账 + 分布与形态」两个页签。
    tabs = ["新闻对账", "分布与形态"]
    active = persistent_tabs("signal_perf_tab", tabs)

    # 页签访问埋点（2026-11-22）：每会话每页签只记一次
    try:
        from dashboard.components.page_visit_tracker import record_visit as _pv
        _seen = st.session_state.setdefault("_pv_seen", set())
        _key = "板块生态观察/" + active
        if _key not in _seen:
            _seen.add(_key)
            _pv(_key)
    except Exception:  # noqa: BLE001
        pass

    if active == "新闻对账":
        _render_news_recon()
        return
    if active == "分布与形态":
        _render_breadth_combined()
        return

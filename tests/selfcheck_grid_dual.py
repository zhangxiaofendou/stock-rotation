"""九宫格双版本 + hover 板块列表 自检（防假绿）。

覆盖 2026-11-06 深夜新增：
  - dashboard/components/grid_version.py 口径固定并排对照（2026-11-08 移除切换器）
  - drill_pickers.render_state_grid_visual 双版本 / title 板块列表 / 差异角标
  - render_state_picker 筛选列与网格版本一致（一致性坑）
  - state_machine.get_state_distribution(use_raw=)
  - market_temp 柱状图 hover 板块列表
  - portfolio 持仓页 raw_sector_state + 同格持仓 hover 清单
  - rotation 板块轮动主页面九宫格热力图双版本 / hover / 筛选联动
    （2026-11-07 补齐：上一轮遗漏的第 5 个九宫格视图）

运行：python tests/selfcheck_grid_dual.py
退出码 0 = 全 PASS，非 0 = 有 FAIL。无 pytest 依赖。
"""
import sys
import os
import inspect
from unittest.mock import MagicMock

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"  PASS  {name}  {detail}")
    else:
        FAIL.append(name)
        print(f"  FAIL  {name}  {detail}")


def make_states():
    """构造含双版本的横截面。防假绿时外部可替换为「无 raw_state 的旧快照」。"""
    return pd.DataFrame([
        {"sector_code": "881101", "sector_name": "半导体", "state": "⑨底背离",
         "raw_state": "⑨底背离", "trend": "下跌"},
        {"sector_code": "881102", "sector_name": "光伏设备", "state": "⑧下跌中继",
         "raw_state": "⑥弱转强", "trend": "下跌"},
        {"sector_code": "881103", "sector_name": "电力", "state": "⑤中性震荡",
         "raw_state": "⑨底背离", "trend": "横盘"},
        {"sector_code": "881104", "sector_name": "风电设备", "state": "⑦持续杀跌",
         "raw_state": "⑧下跌中继", "trend": "下跌"},
        {"sector_code": "881105", "sector_name": "白酒", "state": "②稳健上行",
         "raw_state": "②稳健上行", "trend": "上涨"},
    ])


def main():
    print("=" * 68)
    print("九宫格双版本 / hover 列表自检")
    print("=" * 68)

    from model.opportunity import build_state_list_text
    from dashboard.components import grid_version as gv
    from dashboard.components import drill_pickers as dp

    # ---- 1. hover 文本纯函数 ----
    print("\n[1] hover 列表文本")
    t = build_state_list_text(["半导体", "光伏", "电力"], per_line=2)
    check("按 per_line 换行", t.count("<br>") == 1, t)
    check("名称拼接进去", "半导体" in t and "光伏" in t, "")
    check("特殊字符被转义",
          "&lt;script&gt;" in build_state_list_text(["<script>"]) and
          "&quot;" in build_state_list_text(['A"B']), "")
    check("空列表返回 —", build_state_list_text([]) == "—", "")
    check("超长列表截断并标总数",
          "…等共 70 个" in build_state_list_text([f"X{i}" for i in range(70)],
                                                max_items=60), "")
    check("HTML title 模式支持换行",
          "\n" in build_state_list_text([f"X{i}" for i in range(10)],
                                        per_line=5, line_break="\n"), "")

    # ---- 2. 口径固定并排对照（切换器已移除，session 残留被忽略） ----
    print("\n[2] 口径固定并排对照")
    o_gv_st = gv.st
    gv.st = MagicMock()
    gv.st.session_state = {}
    try:
        check("恒为并排对照(dual)", gv.get_grid_mode() == gv.MODE_DUAL, "")
        check("dual_mode() 恒 True", gv.dual_mode() is True, "")
        check("use_raw_version() 恒 False", gv.use_raw_version() is False, "")
        df = make_states()
        check("state_columns 返回两版列", gv.state_columns(df) == ("state", "raw_state"), "")
        check("缺 raw_state 时 other 回退主列",
              gv.state_columns(df.drop(columns=["raw_state"])) == ("state", "state"), "")
        # 历史残留的 session 值必须被忽略（切换器已删除）
        gv.st.session_state[gv.KEY] = gv.RAW
        check("session 残留 RAW 被忽略", gv.get_grid_mode() == gv.MODE_DUAL, "")
        check("残留 RAW 不影响主列", gv.state_column(df) == "state", "")
        check("残留 RAW 不影响 use_raw", gv.use_raw_version() is False, "")
        gv.st.session_state[gv.KEY] = "invalid"
        check("session 非法值同样被忽略", gv.get_grid_mode() == gv.MODE_DUAL, "")
        check("切换器已移除", not hasattr(gv, "render_grid_version_picker"), "")
    finally:
        gv.st = o_gv_st

    # ---- 3. 网格渲染：hover 列表 / 双版本并排 / 差异高亮 ----
    print("\n[3] 网格渲染")
    states = make_states()
    o_dp_st = dp.st
    cols_calls = []

    def _mock_columns(n, **kw):
        cols_calls.append(n)
        return [MagicMock() for _ in range(n if isinstance(n, int) else len(n))]

    # 默认 dual 模式：并排两张 3×3
    md, cap = [], []
    dp.st = MagicMock()
    dp.st.columns.side_effect = _mock_columns
    dp.st.markdown.side_effect = lambda x, *a, **kw: md.append(str(x))
    dp.st.caption.side_effect = lambda x, *a, **kw: cap.append(str(x))
    try:
        dp.render_state_grid_visual(states)  # 默认 dual
        html_dual = "\n".join(md)
    finally:
        dp.st = o_dp_st

    check("并排对照触发两列布局", 2 in cols_calls, f"columns 调用: {cols_calls}")
    check("左版标注已确认", "已确认" in html_dual, "")
    check("右版标注原始", "原始" in html_dual, "")
    check("并排时差异提示出现（橙色边框图例）", "橙色边框" in "\n".join(cap), "")
    check("格子带 title 属性（hover 列表）", 'title="' in html_dual, "")
    check("hover 内容含真实板块名", "半导体" in html_dual or "光伏设备" in html_dual, "")

    # 强制单版（原始）仍不崩、标注观察版
    md.clear(); cap.clear(); cols_calls.clear()
    dp.st = MagicMock()
    dp.st.columns.side_effect = _mock_columns
    dp.st.markdown.side_effect = lambda x, *a, **kw: md.append(str(x))
    dp.st.caption.side_effect = lambda x, *a, **kw: cap.append(str(x))
    try:
        dp.render_state_grid_visual(states, use_raw=True)
        ok = True
    except Exception:
        ok = False
    finally:
        dp.st = o_dp_st
    check("强制单版（原始）渲染不崩", ok, "")
    check("单版原始标注观察版", "观察版" in "\n".join(cap), "")
    # 旧快照降级：无 raw_state 也不崩（dual 缺 raw_state 降级单版）
    md.clear(); cap.clear()
    dp.st = MagicMock()
    dp.st.columns.side_effect = lambda n, **kw: [MagicMock() for _ in range(n if isinstance(n, int) else len(n))]
    dp.st.markdown.side_effect = lambda x, *a, **kw: md.append(str(x))
    dp.st.caption.side_effect = lambda x, *a, **kw: cap.append(str(x))
    try:
        dp.render_state_grid_visual(states.drop(columns=["raw_state"]))
        ok = True
    except Exception:
        ok = False
    finally:
        dp.st = o_dp_st
    check("旧快照（无 raw_state）渲染不崩", ok, "")

    # ---- 4. 真实分布两版（数据截至运行时） ----
    print("\n[4] 状态分布两版")
    from model.state_machine import StateMachine
    from data.storage.parquet_store import ParquetStore
    from data.storage.sqlite_store import SQLiteStore
    sm = StateMachine(ParquetStore(), SQLiteStore())
    d1 = sm.get_state_distribution()
    d2 = sm.get_state_distribution(use_raw=True)
    n1 = sum(len(v) for v in d1.values())
    n2 = sum(len(v) for v in d2.values())
    codes1 = set().union(*d1.values()) if d1 else set()
    codes2 = set().union(*d2.values()) if d2 else set()
    check("两版覆盖板块集合一致", codes1 == codes2, f"{len(codes1)} vs {len(codes2)}")
    check("覆盖板块数合理(>=80, 容忍临时数据缺口)", len(codes1) >= 80, f"{len(codes1)}")
    check("两版分布确有差异", d1 != d2, "")
    check("get_state_distribution 支持 use_raw 参数",
          "use_raw" in inspect.signature(StateMachine.get_state_distribution).parameters, "")

    # ---- 5. 筛选联动一致性（口径固定后恒用已确认列） ----
    print("\n[5] 筛选联动一致性")
    metrics = []
    o_gv_st, o_dp_st = gv.st, dp.st
    gv.st = MagicMock(); gv.st.session_state = {}
    dp.st = MagicMock()
    dp.st.columns.side_effect = lambda n, **kw: [
        MagicMock() for _ in range(n if isinstance(n, int) else len(n))]
    dp.st.selectbox.return_value = "⑨底背离"
    dp.st.metric.side_effect = lambda label, value: metrics.append(str(value))
    dp.st.markdown.side_effect = lambda *a, **kw: None
    dp.st.caption.side_effect = lambda *a, **kw: None
    try:
        metrics.clear()
        _, matched = dp.render_state_picker(states, key="t_fixed")
        expect = int((states["state"] == "⑨底背离").sum())
        check("筛选结果恒与已确认网格列一致",
              len(matched) == expect and str(expect) in " ".join(metrics),
              f"筛出 {len(matched)} / 期望 {expect}")
    finally:
        gv.st, dp.st = o_gv_st, o_dp_st

    # ---- 6. 市场温度计 hover 与缓存参数 ----
    print("\n[6] 市场温度计")
    from dashboard.views import market_temp as mt
    src = inspect.getsource(mt.load_market_data)
    check("缓存函数带 use_raw 参数（切换不被旧缓存挡住）",
          "use_raw" in inspect.signature(mt.load_market_data).parameters
          and "get_state_distribution(use_raw=use_raw)" in src, "")
    mtsrc = inspect.getsource(mt)
    check("分布柱状图带板块列表 hover",
          "customdata=[[s] for s in dist_df" in mtsrc
          and "板块数：%{y}" in mtsrc, "")
    check("九宫格分布 dual 并排两版",
          "dual_mode()" in mtsrc
          and '_build_dist_from_state_df(state_df, "state", pct_map)' in mtsrc
          and '_build_dist_from_state_df(state_df, "raw_state", pct_map)' in mtsrc, "")
    check("柱状图/饼图 hover 标注最近交易日涨幅",
          mtsrc.count("行业（最近交易日涨幅）") >= 2, "")
    check("涨幅映射来自 breadth_lists（不额外读盘）",
          "pct_map = {}" in mtsrc and 'breadth_lists.get(_cat, [])' in mtsrc, "")
    check("悬浮列表复用 build_breadth_hover_text（名称+涨幅）",
          "build_breadth_hover_text(items, per_line=4)" in mtsrc, "")
    check("悬浮列表按涨幅排序（sort_items_by_pct）",
          "items = sort_items_by_pct(" in mtsrc
          and "def sort_items_by_pct(" in mtsrc, "")

    # ---- 7. 持仓页双版本 + 同格清单 ----
    print("\n[7] 持仓页")
    from dashboard.views import portfolio as pf
    psrc = inspect.getsource(pf._build_position_analysis)
    check("analysis 输出 raw_sector_state 列",
          '"raw_sector_state"' in psrc, "")
    gsrc = inspect.getsource(pf._render_portfolio_grid)
    check("九宫格 dual 并排两图",
          "dual_mode()" in gsrc
          and '_render_grid_scatter(analysis, "sector_state"' in gsrc
          and '_render_grid_scatter(analysis, "raw_sector_state"' in gsrc, "")
    gsc = inspect.getsource(pf._render_grid_scatter)
    check("hover 显示同格持仓清单（同格持仓 customdata[7]）",
          "同格持仓：%{customdata[7]}" in gsc and "cell_list_text" in gsc, "")

    # 真实渲染：mock plotly_chart 捕获 fig，验证 customdata 第 8 列有内容
    analysis = pd.DataFrame([
        {"security_code": "300459", "security_name": "汤姆猫", "sector_name": "传媒",
         "sector_code": "881164", "sector_state": "⑨底背离",
         "raw_sector_state": "⑧下跌中继", "market_value": 1000.0, "profit_pct": 5.0},
        {"security_code": "002472", "security_name": "双环传动", "sector_name": "汽车零部件",
         "sector_code": "881126", "sector_state": "⑨底背离",
         "raw_sector_state": "⑥弱转强", "market_value": 2000.0, "profit_pct": -2.0},
    ])
    figs = []
    o_pf_st, o_pf_raw = pf.st, pf.use_raw_version
    pf.st = MagicMock()
    pf.st.plotly_chart.side_effect = lambda fig, *a, **kw: figs.append(fig)
    pf.st.caption.side_effect = lambda *a, **kw: None
    # st.columns 必须返回可解包的容器列表（真实 Streamlit 返回 N 个容器），
    # 否则 c1, c2 = st.columns(2) 会因 MagicMock 不可解包而抛 ValueError（假红）。
    pf.st.columns.side_effect = (
        lambda n, **kw: [MagicMock() for _ in range(n if isinstance(n, int) else len(n))]
    )
    pf.use_raw_version = lambda: False
    rendered = True
    try:
        pf._render_portfolio_grid(analysis)
    except Exception as e:  # noqa: BLE001
        rendered = False
        print(f"       渲染异常: {type(e).__name__}: {e}")
    finally:
        pf.st, pf.use_raw_version = o_pf_st, o_pf_raw
    check("持仓九宫格渲染不抛异常", rendered, "")
    if figs:
        traces = [t for t in figs[0].data if getattr(t, "customdata", None) is not None]
        check("散点 customdata 含同格清单（第8列）",
              bool(traces) and len(traces[0].customdata[0]) >= 8,
              f"列数 {len(traces[0].customdata[0]) if traces else 0}")
        if traces:
            check("同格清单含两只持仓名",
                  "汤姆猫" in str(traces[0].customdata[0][7])
                  and "双环传动" in str(traces[0].customdata[0][7]), "")

    # ---- 8. 板块轮动主页面九宫格（上一轮遗漏的第 5 个视图） ----
    print("\n[8] 板块轮动页九宫格双版本")
    from dashboard.views import rotation as rot
    hsrc = inspect.getsource(rot._render_heatmap_clickable)
    check("轮动页热力图 dual 并排两版",
          "dual_mode()" in hsrc
          and '_render_single_heatmap(state_df, "state", "✅' in hsrc
          and '_render_single_heatmap(state_df, "raw_state", "🔶' in hsrc, "")
    # 以下三个不变量实际落在被调用的 _render_single_heatmap 里，单独审它的源码
    hsrc2 = inspect.getsource(rot._render_single_heatmap)
    check("轮动页热力图带 hover 完整名单",
          'title="{title_attr}"' in hsrc2 and "build_state_list_text" in hsrc2, "")
    check("轮动页热力图有差异高亮边框", "diff_border" in hsrc2, "")
    check("轮动页观察版有视觉区分", "2px dashed" in hsrc2, "")

    rsrc = inspect.getsource(rot)
    # 2026-11-09 用户要求：九宫格「查看 XX 板块」按钮及整条状态筛选链路全部移除。
    # 这里用源码串反向断言「确实删干净」，防止只删按钮、留下僵尸筛选状态。
    check("九宫格「查看 XX 板块」按钮及筛选链路已彻底移除",
          "查看 {state_label} 板块" not in rsrc
          and "_select_heatmap_state" not in rsrc
          and "rotation_hm_state" not in rsrc
          and "清除状态筛选" not in rsrc
          and "已按「" not in rsrc
          and "selected_state" not in rsrc
          and "当前筛选" not in rsrc, "")
    # 2026-11-08 用户要求：趋势验证页签整块删除（含 K线/RS图/评分过程/徽标）
    check("趋势验证页签已移除（无残留实现）",
          "_render_trend_tab" not in rsrc
          and "load_badge_map" not in rsrc
          and "make_subplots" not in rsrc
          and "ROTATION_TABS" not in rsrc, "")
    # 2026-11-08 用户要求：热力图页签「选择行业查看板块与个股详情」及其下内容全部删除
    check("行业选择/板块详情/个股下钻已从热力图页签移除",
          "选择行业查看板块与个股详情" not in rsrc
          and "render_sector_picker" not in rsrc
          and "render_stock_drill" not in rsrc, "")
    # 2026-11-08 用户要求：「按状态切换筛选」维度整块移除（热力图点格子为唯一筛选入口）
    check("「按状态切换筛选」维度已移除",
          "🔄 按状态切换筛选" not in rsrc
          and "render_transition_picker" not in rsrc
          and "merge_transition_picker" not in rsrc, "")

    def render_heatmap(frame):
        md2, cap2 = [], []
        o_st, o_gv_st = rot.st, gv.st
        rot.st = MagicMock()
        rot.st.session_state = {}
        rot.st.columns.side_effect = lambda n, **kw: [
            MagicMock() for _ in range(n if isinstance(n, int) else len(n))]
        rot.st.button.return_value = False  # 按钮类 mock 必须显式 False
        rot.st.markdown.side_effect = lambda x, *a, **kw: md2.append(str(x))
        rot.st.caption.side_effect = lambda x, *a, **kw: cap2.append(str(x))
        gv.st = MagicMock()
        gv.st.session_state = {}
        try:
            rot._render_heatmap_clickable(frame)
            ok = True
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"       渲染异常: {type(e).__name__}: {e}")
        finally:
            rot.st, gv.st = o_st, o_gv_st
        return ok, "\n".join(md2), "\n".join(cap2)

    # 口径固定 dual：恒渲染并排两图 + 橙色差异边框
    ok_d, html_d, cap_d = render_heatmap(states)
    check("轮动页并排对照渲染不抛异常", ok_d, "")
    check("轮动页并排触发两图（已确认+原始）",
          "已确认（平滑后）" in html_d and "原始 · 未防抖" in html_d, "")
    check("轮动页并排差异高亮边框", "3px solid #E65100" in html_d, "")
    check("轮动页格子带 title hover", "title=" in html_d, "")
    check("轮动页 hover 含真实板块名",
          "半导体" in html_d or "光伏设备" in html_d, "")

    # 单版渲染函数直接审（并排内部两列各调用一次）
    def render_single(col, title_prefix, frame, is_raw):
        md2 = []
        o_st = rot.st
        rot.st = MagicMock()
        rot.st.session_state = {}
        rot.st.columns.side_effect = lambda n, **kw: [
            MagicMock() for _ in range(n if isinstance(n, int) else len(n))]
        rot.st.button.return_value = False
        rot.st.markdown.side_effect = lambda x, *a, **kw: md2.append(str(x))
        try:
            rot._render_single_heatmap(frame, col, title_prefix, is_raw)
            ok = True
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"       渲染异常: {type(e).__name__}: {e}")
        finally:
            rot.st = o_st
        return ok, "\n".join(md2)

    ok_a, html_a2 = render_single("state", "✅ 已确认", states, False)
    ok_b, html_b2 = render_single("raw_state", "🔶 原始", states, True)
    check("轮动页单版渲染均不抛异常", ok_a and ok_b, "")
    check("轮动页单版格子带 title hover", "title=" in html_a2, "")
    check("轮动页两版 HTML 不同", html_a2 != html_b2, "")
    check("轮动页原始版虚线边框生效", "2px dashed" in html_b2, "")

    # 旧快照降级：无 raw_state 列也不崩（other 回退 main，渲染单版）
    ok_c, html_c, _cap_c = render_heatmap(states.drop(columns=["raw_state"]))
    check("轮动页旧快照（无 raw_state）不崩", ok_c, "")
    check("轮动页旧快照降级为单版", "原始 · 未防抖" not in html_c, "")

    # ---- 汇总 ----
    print("\n" + "=" * 68)
    print(f"结果: {len(PASS)} PASS / {len(FAIL)} FAIL")
    if FAIL:
        print("失败项:", FAIL)
        sys.exit(1)
    print("全部通过 ✅")
    sys.exit(0)


if __name__ == "__main__":
    main()

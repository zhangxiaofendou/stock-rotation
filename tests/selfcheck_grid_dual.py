"""九宫格双版本 + hover 板块列表 自检（防假绿）。

覆盖 2026-11-06 深夜新增：
  - dashboard/components/grid_version.py 全局口径切换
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

    # ---- 2. 全局模式切换（dual 并排对照为默认） ----
    print("\n[2] 全局模式切换")
    o_gv_st = gv.st
    gv.st = MagicMock()
    gv.st.session_state = {}
    try:
        check("默认并排对照(dual)", gv.get_grid_mode() == gv.MODE_DUAL, "")
        check("dual_mode() 默认 True", gv.dual_mode() is True, "")
        df = make_states()
        check("state_columns 返回两版列", gv.state_columns(df) == ("state", "raw_state"), "")
        check("缺 raw_state 时 other 回退主列",
              gv.state_columns(df.drop(columns=["raw_state"])) == ("state", "state"), "")
        gv.st.session_state[gv.KEY] = gv.RAW
        check("切到原始模式生效", gv.use_raw_version() is True, "")
        check("原始模式选 raw_state 列", gv.state_column(df) == "raw_state", "")
        gv.st.session_state[gv.KEY] = gv.CONFIRMED
        check("已确认模式选 state 列", gv.state_column(df) == "state", "")
        check("缺 raw_state 时优雅降级",
              gv.state_column(df.drop(columns=["raw_state"])) == "state", "")
        gv.st.session_state[gv.KEY] = "invalid"
        check("非法值回退并排对照", gv.get_grid_mode() == gv.MODE_DUAL, "")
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

    # ---- 5. 筛选联动一致性（最易漏的坑） ----
    print("\n[5] 筛选联动一致性")
    from dashboard.components.grid_version import KEY, RAW, CONFIRMED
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
        for ver, col in [(CONFIRMED, "state"), (RAW, "raw_state")]:
            gv.st.session_state[KEY] = ver
            metrics.clear()
            _, matched = dp.render_state_picker(states, key=f"t_{ver}")
            expect = int((states[col] == "⑨底背离").sum())
            check(f"{ver} 版筛选结果与网格列一致",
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
          and '_build_dist_from_state_df(state_df, "state")' in mtsrc
          and '_build_dist_from_state_df(state_df, "raw_state")' in mtsrc, "")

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
    check("热力图筛选联动跟版本（不再硬编码 state）",
          "_state_col = state_column(state_df)" in rsrc
          and "state_df[_state_col] == selected_state" in rsrc, "")
    check("st.pills 状态筛选跟版本",
          "state_df[state_column(state_df)] == sel_state" in rsrc, "")
    check("详情徽标状态跟版本", "srow[state_column(state_df)]" in rsrc, "")
    check("板块详情/买卖信号仍固定正式口径",
          "info['state']" in rsrc or 'info["state"]' in rsrc, "")

    def render_heatmap(ver, frame):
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
        gv.st.session_state = {gv.KEY: ver}
        try:
            rot._render_heatmap_clickable(frame)
            ok = True
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"       渲染异常: {type(e).__name__}: {e}")
        finally:
            rot.st, gv.st = o_st, o_gv_st
        return ok, "\n".join(md2), "\n".join(cap2)

    ok_a, html_a2, cap_a = render_heatmap(gv.CONFIRMED, states)
    ok_b, html_b2, cap_b = render_heatmap(gv.RAW, states)
    check("轮动页单版渲染均不抛异常", ok_a and ok_b, "")
    check("轮动页格子带 title hover", "title=" in html_a2, "")
    check("轮动页 hover 含真实板块名",
          "半导体" in html_a2 or "光伏设备" in html_a2, "")
    check("轮动页两版 HTML 不同", html_a2 != html_b2, "")
    check("轮动页已确认版标注口径", "已确认" in cap_a, "")
    check("轮动页原始版标注免责", "观察版" in cap_b and "不是交易依据" in cap_b, "")
    check("轮动页原始版虚线边框生效", "2px dashed" in html_b2, "")

    # 并排对照（dual 默认）渲染：两图 + 橙色差异边框
    ok_d, html_d, cap_d = render_heatmap(gv.MODE_DUAL, states)
    check("轮动页并排对照渲染不抛异常", ok_d, "")
    check("轮动页并排触发两图（已确认+原始）",
          "已确认（平滑后）" in html_d and "原始 · 未防抖" in html_d, "")
    check("轮动页并排差异高亮边框", "3px solid #E65100" in html_d, "")

    ok_c, _, _ = render_heatmap(gv.RAW, states.drop(columns=["raw_state"]))
    check("轮动页旧快照（无 raw_state）不崩", ok_c, "")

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

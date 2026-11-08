"""市场温度计环形图悬停行业列表 防假绿测试。

需求：鼠标悬浮九宫格状态分布饼图扇区时，显示该状态下的行业（板块）列表。

验证方式（内存 exec，不改工作区文件）：
1. 用「移除 custom_data/hovertemplate」的源码变体 = 修复前实现 ->
   饼图 trace 无 customdata，断言 FAIL（复现缺失）。
2. 用当前工作区源码 = 修复后实现 ->
   饼图 trace customdata 必须包含各状态全部行业名称（换行拼好的文本）。
"""
import os
import re
import sys
import types
from unittest.mock import MagicMock

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGET = os.path.join(ROOT, "dashboard", "views", "market_temp.py")

_STUB = None

# 修复时新增的段（用于构造"修复前"变体 / 校验锚点未过期）。
# 注意：market_temp 经 dual 重构后，行业列表由 _build_dist_from_state_df /
# _build_dist_from_dict 两个 helper 构建（返回含 "sectors" 的 dict），柱状图与饼图
# 共用，故"修复前"变体只剥离【饼图那行 customdata】（悬停功能本身），
# 绝不能剥离 sectors 构建块，否则柱状图 dist_df["sectors"] 会 KeyError。
# 2026-11-08：列表改为「行业名 + 最近交易日涨幅」，统一复用 build_breadth_hover_text，
# 并按涨幅降序排序（sort_items_by_pct）。
NEW_DIST_BLOCK = '''            items = sort_items_by_pct(
                [(get_sector_name(c), pct_map.get(str(c)), str(c)) for c in codes])
            sectors_text = build_breadth_hover_text(items, per_line=4) if items else "—"
'''
NEW_HOVER_BLOCK = '''            customdata=[[s] for s in pie_df["sectors"]],
'''


def install_streamlit_stub():
    st = MagicMock()
    st.cache_data = lambda *a, **k: (lambda f: f)
    st.cache_resource = lambda *a, **k: (lambda f: f)

    def columns(spec):
        n = spec if isinstance(spec, int) else len(spec)
        return [MagicMock() for _ in range(n)]

    st.columns = columns

    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    st.spinner = lambda *a, **k: _Ctx()
    st.expander = lambda *a, **k: _Ctx()
    sys.modules["streamlit"] = st
    return st


def load_variant(strip_hover=False):
    with open(TARGET, encoding="utf-8") as f:
        src = f.read()
    if strip_hover:
        assert NEW_DIST_BLOCK in src, "锚点1不存在，脚本过期"
        assert NEW_HOVER_BLOCK in src, "锚点2不存在，脚本过期"
        # 只剥离饼图那行 customdata（悬停功能本身）；保留 sectors 构建块供柱状图使用
        src = src.replace(NEW_HOVER_BLOCK, "", 1)
    mod = types.ModuleType("market_temp_hover_under_test")
    mod.__file__ = TARGET
    exec(compile(src, TARGET, "exec"), mod.__dict__)
    return mod


def pie_customdata(mod, with_pct=False):
    """跑 _render_market_overview，返回饼图 trace 的 customdata（无则 None）。

    with_pct=True 时 load_market_data 返回 8 元组（含 breadth_lists），
    以验证「行业列表附带最近交易日涨跌幅」。
    """
    state_df = pd.DataFrame(
        {"date": ["2026-10-31"] * 2, "sector_code": ["881101", "881102"]}
    )
    state_dist = {
        "⑦持续杀跌": ["881101", "881102", "881103"],
        "⑨底背离": ["881104"],
    }
    group_stats = {}
    common = ({"mode": "normal", "reason": "测试"}, state_df, state_dist,
              20, 10, 5, group_stats)
    if with_pct:
        breadth = {
            "上涨": [("行业881101", 1.23, "881101")],
            "横盘": [],
            "下跌": [("行业881102", -0.88, "881102"),
                     ("行业881103", -2.10, "881103"),
                     ("行业881104", -1.05, "881104")],
        }
        mod.load_market_data = lambda use_raw=False: common + (breadth,)
    else:
        mod.load_market_data = lambda use_raw=False: common
    mod.render_src_badge = lambda *a, **k: None
    mod.get_sector_name = lambda c: f"行业{c}"
    mod._render_market_overview()

    figs = [c.args[0] for c in _STUB.plotly_chart.call_args_list
            if c.args and hasattr(c.args[0], "data")]
    for fig in figs:
        for tr in fig.data:
            if tr.type == "pie":
                return getattr(tr, "customdata", None)
    return None


def main():
    global _STUB
    _STUB = install_streamlit_stub()
    fails = 0

    print("[1/4] 修复前变体（无 custom_data）悬停应不含行业名 ...")
    old_cd = pie_customdata(load_variant(strip_hover=True))
    old_text = "" if old_cd is None else " ".join(
        str(v) for row in old_cd for v in (row if hasattr(row, "__iter__") else [row])
    )
    # 用"已解析出的真实行业名"（如 行业881101）而非字面"行业"，
    # 因为修复前变体的饼图 hovertemplate 仍含字面"行业：%{customdata[0]}"，
    # 只有真正把板块名绑进 customdata 后，customdata 里才会出现 行业881101。
    if "行业881101" not in old_text:
        print("      OK: 复现成功 -> 旧实现饼图悬停无行业列表")
    else:
        print("      FAIL: 修复前居然已含行业名，测试无效")
        fails += 1

    print("[2/4] 当前实现：悬停 customdata 应含全部行业名称 ...")
    _STUB.reset_mock()  # 清掉第1步的调用记录，避免捞到旧变体的饼图
    cd = pie_customdata(load_variant())
    if cd is None:
        print("      FAIL: 饼图 trace 无 customdata")
        fails += 1
    else:
        # customdata 每行可能是 [行业列表, 标签] 多列，取含"行业"前缀的那列
        joined = " ".join(str(v) for row in cd for v in (row if hasattr(row, "__iter__") else [row]))
        need = ["行业881101", "行业881102", "行业881103", "行业881104"]
        missing = [n for n in need if n not in joined]
        if missing:
            print(f"      FAIL: customdata 缺少行业名: {missing}")
            fails += 1
        else:
            print(f"      OK: 通过，{len(cd)} 个扇区均携带行业列表（换行文本）")

    print("[3/4] 悬停列表应逐行业显示「最近一个交易日涨幅」 ...")
    _STUB.reset_mock()
    cd3 = pie_customdata(load_variant(), with_pct=True)
    txt3 = "" if cd3 is None else " ".join(
        str(v) for row in cd3 for v in (row if hasattr(row, "__iter__") else [row])
    )
    need_pct = ["行业881101 +1.23%", "行业881102 -0.88%", "行业881103 -2.10%"]
    missing3 = [s for s in need_pct if s not in txt3]
    if missing3:
        print(f"      FAIL: 悬停文本缺少行业涨幅: {missing3}")
        fails += 1
    else:
        print("      OK: 通过，行业名后均带当日涨跌幅百分比")

    print("[4/4] 悬停列表应按涨幅降序、缺数据排末尾 ...")
    mod4 = load_variant()
    items = [("A", -1.5, "1"), ("B", 2.4, "2"), ("C", None, "3"),
             ("D", 0.0, "4"), ("E", float("nan"), "5"), ("F", -3.2, "6")]
    ordered = [it[0] for it in mod4.sort_items_by_pct(items)]
    if ordered != ["B", "D", "A", "F", "C", "E"]:
        print(f"      FAIL: 排序结果错误 -> {ordered}")
        fails += 1
    else:
        print("      OK: 通过，涨幅降序且 None/NaN 排最后（原列表未被修改）")
        if [it[0] for it in items] != ["A", "B", "C", "D", "E", "F"]:
            print("      FAIL: sort_items_by_pct 修改了入参列表")
            fails += 1

    print("结果：全部通过" if fails == 0 else f"结果：{4 - fails} 通过 / {fails} 失败")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

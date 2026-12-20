# -*- coding: utf-8 -*-
"""自检：板块涨跌幅分布快照 + 描述性页签（离线查找维度模式）。

运行：python tests/selfcheck_breadth_snapshot.py
打印 PASS/FAIL 并 sys.exit，不用 pytest。

覆盖：
  1. 快照文件存在、结构、_meta、序列长度一致、分箱占比和≈1
  2. 查表层惰性加载、未命中/异常代码不抛错、主链路 sector_code 未被污染
  3. 生成脚本没有被任何模块 import（铁律）
  4. 三张图表能生成、形态迁移表列完整且**不含打分/排序/买卖字段**
  5. 页面源码包含新页签与改名，且保留原 4 个绩效页签
  6. 防假绿：把查表层 patch 成空数据，关键断言必须 FAIL；正常实现 0 FAIL
"""
import json
import os
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS, FAIL = [], []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name)


def main():
    from dashboard.components import breadth_snapshot as snap
    from dashboard.components import breadth_charts as charts

    # ---- 1 快照结构与完整性 ----
    p = ROOT / "config" / "breadth_snapshot.json"
    ck(p.exists(), "快照文件存在")
    if not p.exists():
        return finish()
    d = json.load(open(p, encoding="utf-8"))
    m = d.get("_meta", {})
    ck(all(k in m for k in ("generated_at", "snapshot_start", "snapshot_end",
                            "trading_days", "sectors", "coverage_note", "disclaimer")),
       "_meta 含快照日/覆盖缺口/免责声明")
    ck("无稳定预测力" in m.get("disclaimer", ""), "免责声明写明无稳定预测力")
    nd, nb = len(d["dates"]), len(d["bin_labels"])
    ck(nd > 100 and nb >= 20, "日期与分箱数量合理")
    ck(len(d["sectors"]) >= 80, "板块覆盖 >=80")
    sec = d["sectors"]
    k0 = next(iter(sec))
    s0 = sec[k0]
    ck(len(s0["hist"]) == nd, "hist 行数与日期数一致")
    ck(all(len(r) == nb for r in s0["hist"]), "每行分箱数与 bin_labels 一致")
    import numpy as np
    sums = [float(np.nansum(r)) for r in s0["hist"]]
    ck(all(abs(v - 1.0) < 0.02 or v == 0 for v in sums), "分箱占比逐行和≈1")
    ck(all(len(s0[key]) == nd for key in
           ("median", "exc_median", "r2", "exc_r2", "p10", "p90")),
       "各序列长度与日期数一致")
    ck(len(d["market_median"]) == nd and len(d["market_r2"]) == nd,
       "全市场基准序列长度一致")

    # ---- 2 查表层 ----
    # 2026-12-05 修复：live 优先后查表层读 .persist/live 快照（板块数会随每日管线变化，
    # 如 11-19 基线85个 → 12-04 live86个）。旧断言拿 config 静态基线的 sec 数比 live，
    # 必然 FAIL。改成「查表层自洽性」：meta.sectors == 自身 sector_codes 数 == 自身 sectors 字典数。
    snap.clear_cache()
    ck(snap.available(), "查表层 available() 为真")
    _meta_sec = int(snap.meta().get("sectors") or 0)
    _codes = snap.sector_codes()
    ck(_meta_sec == len(_codes) and _meta_sec > 0, "查表层 meta 与板块代码列表自洽")
    ck(len(_codes) >= 80, "板块代码列表完整(>=80)")
    ck(snap.sector_name(k0) == s0["name"], "板块名称解析正确")
    ck(snap.get_sector("NOT_A_CODE") == {}, "未命中代码返回空 dict")
    ck(snap.get_sector(None) == {}, "None 代码不抛错")
    ck(isinstance(snap.dates(), list) and isinstance(snap.bin_labels(), list),
       "dates / bin_labels 返回 list")

    # 主链路体系未被污染：快照里的板块代码仍是 881xxx
    ck(all(str(c).startswith("881") for c in sec.keys()),
       "主链路 sector_code 仍为 881xxx（未被新维度污染）")

    # 容错：动态 + 静态两份文件都缺失不抛异常
    real_static = snap.STATIC_PATH
    real_live = snap._live_path
    missing = ROOT / "config" / "__definitely_missing__.json"
    try:
        snap.STATIC_PATH = missing
        snap._live_path = lambda: missing
        snap.clear_cache()
        ck(not snap.available(), "两份快照都缺失时 available() 为 False")
        ck(snap.get_sector(k0) == {}, "两份快照都缺失时查表返回空")
        ck(snap.active_source() == "none", "两份都缺失时数据源标记为 none")
    finally:
        snap.STATIC_PATH = real_static
        snap._live_path = real_live
        snap.clear_cache()

    # ---- 3 生成脚本 import 铁律：只允许每日管线合法 import，页面渲染路径禁止 ----
    imported = []
    for f in ROOT.rglob("*.py"):
        if f.name == "build_breadth_snapshot.py" or "tests" in f.parts:
            continue
        try:
            txt = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        # 只看真实 import 语句，忽略注释/文档字符串里的提及
        for line in txt.splitlines():
            st = line.strip()
            if st.startswith("#") or st.startswith('"""') or st.startswith("'''"):
                continue
            if re.search(r"\b(import|from)\b.*build_breadth_snapshot", line):
                imported.append(str(f.relative_to(ROOT)))
    # 2026-11-19：breadth_snapshot_auto_refresh 是后台保鲜模块（由 app 后台任务调用），
    # 与 daily_pipeline 同属「允许 import 生成脚本」的后台侧，不是页面渲染路径。
    allowed = {
        "data\\daily_pipeline.py", "data/daily_pipeline.py",
        "dashboard\\components\\breadth_snapshot_auto_refresh.py",
        "dashboard/components/breadth_snapshot_auto_refresh.py",
    }
    illegal = [f for f in imported if f not in allowed]
    ck(not illegal, "页面渲染路径未 import 生成脚本（非法调用方 %s）" % (illegal[:3] or "clean"))
    ck(any(f in " ".join(allowed) and f in imported for f in allowed),
       "每日管线/后台保鲜确实 import 了生成脚本（自动更新的接线证据）")
    # 真正的渲染路径必须零 import（放宽 allowlist 不能丢掉这条防线）
    for rel in ("dashboard/components/breadth_snapshot.py",
                "dashboard/views/signal_perf.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        hits = [ln for ln in src.splitlines()
                if re.search(r"\b(import|from)\b.*build_breadth_snapshot", ln)
                and not ln.strip().startswith("#")]
        ck(not hits, "渲染路径 %s 不 import 生成脚本" % rel)

    # ---- 4 图表与形态迁移 ----
    fig = charts.heatmap(k0, 60)
    ck(fig is not None and len(fig.data) == 1, "热力图可生成")
    ck(fig is not None and fig.data[0].z.shape[0] == nb, "热力图纵轴=分箱数")
    ck(charts.trajectory(k0, 120) is not None, "中位数轨迹可生成")
    ck(charts.right_tail_chart(k0, 120) is not None, "右尾占比图可生成")
    # 2026-11-24 修复：横轴曾错显成 2000 年（字符串日期被 Plotly 6.x 误判）。
    # 三张图的 x 必须是 date 对象、xaxis.type=date，杜绝日期轴推断出错。
    for _fn, _name in ((lambda: charts.heatmap(k0, 7), "热力图"),
                       (lambda: charts.trajectory(k0, 7), "中位数轨迹"),
                       (lambda: charts.right_tail_chart(k0, 7), "右尾图")):
        _f = _fn()
        _j = _f.to_plotly_json() if _f is not None else {}
        _x = (_j.get("data") or [{}])[0].get("x") or []
        _ok = (bool(_x) and hasattr(_x[0], "year")
               and (_j.get("layout", {}).get("xaxis", {}).get("type") == "date"))
        ck(_ok, f"{_name}横轴为date类型（防2000年错乱）")
    # plotly 必须钉在 5.x（6.x 与该渲染路径不兼容）
    _req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    ck("<6.0.0" in _req and "plotly" in _req, "requirements钉plotly<6")
    tdf = charts.shape_transitions()
    need = {"板块代码", "板块", "分布位置", "近期方向", "中位数(%)",
            "3日变化(pct)", "涨幅>2%占比(%)", "样本数"}
    ck(not tdf.empty and need.issubset(set(tdf.columns)), "形态迁移表列完整")
    banned = {"强度分", "得分", "评分", "排名", "建议", "买入", "卖出", "信号方向", "预测"}
    ck(not (banned & set(tdf.columns)), "形态迁移表不含打分/排序/买卖字段")
    ck(set(tdf["分布位置"]).issubset({"低位", "中位", "高位"}), "分布位置取值受限")
    ck(set(tdf["近期方向"]).issubset({"抬升", "走平", "回落"}), "近期方向取值受限")

    # ---- 5 页面源码 ----
    page = (ROOT / "dashboard" / "views" / "signal_perf.py").read_text(encoding="utf-8")
    for t in ["新闻对账", "分布与形态"]:
        ck(f'"{t}"' in page, "页面含页签 %s" % t)
    # 2026-11-22：4 个账本页签已移除。解析 tabs 实际列表 + 检查分发判断。
    import re as _re
    m = _re.search(r"tabs\s*=\s*\[([^\]]*)\]", page)
    active_tabs = m.group(1) if m else ""
    dispatch = [ln for ln in page.splitlines()
                if _re.search(r'active\s*==\s*"(绩效总览|路径分析|信号明细|失效预警)"', ln)]
    for t in ["绩效总览", "路径分析", "信号明细", "失效预警"]:
        ck(f'"{t}"' not in active_tabs, "账本页签 %s 不在 tabs 列表" % t)
    ck(not dispatch, "无账本页签分发判断")
    ck("板块生态观察" in page, "页面标题仍在（视图文件保留供后台组件复用）")
    ck("不排序、不打分" in page, "页面声明不排序不打分")
    app = (ROOT / "dashboard" / "app.py").read_text(encoding="utf-8")
    # 2026-12-20 用户要求删除「板块生态观察」页面入口（视图文件保留）
    nav_line = next((ln for ln in app.splitlines() if "市场温度计" in ln and "[" in ln), "")
    ck('"板块生态观察"' not in nav_line, "app.py 导航已移除板块生态观察")
    ck('elif page in ("板块生态观察", "信号绩效")' not in app, "app.py 路由已移除板块生态观察")

    # ---- 6 防假绿：patch 成空数据后关键断言必须 FAIL ----
    with patch.object(snap, "available", return_value=False), \
         patch.object(snap, "get_sector", return_value={}), \
         patch.object(snap, "dates", return_value=[]), \
         patch.object(snap, "bin_labels", return_value=[]), \
         patch.object(snap, "sector_codes", return_value=[]):
        degraded = (charts.heatmap(k0, 60) is None
                    and charts.trajectory(k0, 120) is None
                    and charts.shape_transitions().empty)
    ck(degraded, "防假绿：查表层为空时图表/清单确实降级（否则自检是假绿）")

    # ---- 7 mock 真实页面渲染（比只测函数更强，能抓列名拼错/组件调用错） ----
    from dashboard.views import signal_perf as view
    seen = {"charts": [], "dfs": [], "captions": [], "infos": []}

    def fake_columns(spec, **kw):
        n = spec if isinstance(spec, int) else len(spec)
        return [MagicMock() for _ in range(n)]

    def fake_plotly(fig, **kw):
        seen["charts"].append(fig)

    def fake_dataframe(df, **kw):
        seen["dfs"].append(df)

    stm = MagicMock()
    stm.columns.side_effect = fake_columns
    stm.plotly_chart.side_effect = fake_plotly
    stm.dataframe.side_effect = fake_dataframe
    stm.caption.side_effect = lambda s, **kw: seen["captions"].append(str(s))
    # selectbox 有两个：板块(返回代码) 与 窗口(返回整数)；按 label 区分，
    # 避免 MagicMock 默认真值/字符串把 window 变成非整数（测试替身要贴近真实）
    def fake_selectbox(label, options=None, **kw):
        if "窗口" in str(label):
            return 60
        return k0

    stm.selectbox.side_effect = fake_selectbox
    stm.multiselect.return_value = []
    stm.info.side_effect = lambda s, **kw: seen["infos"].append(str(s))
    stm.subheader.return_value = None

    with patch.object(view, "st", stm), \
         patch.object(view, "render_src_badge", lambda *a, **kw: None):
        view._render_breadth_heatmap()
        view._render_breadth_trajectory()
        view._render_breadth_transitions()

    ck(len(seen["charts"]) >= 3, "mock 渲染：热力/轨迹/右尾三张图均调用 plotly_chart")
    ck(all(f is not None and len(f.data) > 0 for f in seen["charts"]),
       "mock 渲染：三张图均含实际数据 trace")
    ck(len(seen["dfs"]) >= 1, "mock 渲染：形态迁移调用了 st.dataframe")
    if seen["dfs"]:
        cols = set(seen["dfs"][0].columns)
        ck("板块" in cols and "分布位置" in cols and "近期方向" in cols,
           "mock 渲染：形态迁移表列名正确")
        ck(not ({"买入", "卖出", "强度分", "排名"} & cols),
           "mock 渲染：表内无买卖/打分列")
    ck(any("不构成投资建议" in c for c in seen["captions"] + seen["infos"]),
       "mock 渲染：页面展示免责口径")

    finish()


def finish():
    print("\n%d PASS / %d FAIL" % (len(PASS), len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("  - " + f)
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()

"""申万行业「未收录标的兜底规则」自检（防假绿）。

验证 2026-11-06 晚间新增的兜底：
  - config/em_to_sw_industry.json 由已命中样本的真实共现关系统计生成
  - 官方分类优先、不被覆盖；未收录标的推算并带 ≈ 标记
  - 低置信二级不给；ETF 仍显示 —
  - 主链路 sector_code 仍为 881xxx

运行：python tests/selfcheck_sw_fallback.py
退出码 0 = 全 PASS，非 0 = 有 FAIL。无 pytest 依赖。
"""
import sys
import os
import json
import random
from collections import defaultdict, Counter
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


def _build_map(rows):
    by = defaultdict(list)
    for c, ename, s in rows:
        by[ename].append(s)
    out = {}
    for name, ss in by.items():
        n = len(ss)
        item = {"n": n}
        c1 = Counter(s.get("l1") for s in ss if s.get("l1"))
        c2 = Counter(s.get("l2") for s in ss if s.get("l2"))
        if c1:
            v, k = c1.most_common(1)[0]
            item.update(l1=v, c1=k / n)
        if c2:
            v, k = c2.most_common(1)[0]
            item.update(l2=v, c2=k / n)
        out[name] = item
    return out


def main():
    print("=" * 66)
    print("申万兜底规则自检")
    print("=" * 66)

    cfg = os.path.join(ROOT, "config", "em_to_sw_industry.json")
    em = json.load(open(os.path.join(ROOT, "config", "stock_industry_em.json"), encoding="utf-8"))
    sw_all = json.load(open(os.path.join(ROOT, "config", "stock_industry_sw.json"), encoding="utf-8"))
    sw = {k: v for k, v in sw_all.items() if not k.startswith("_")}

    # ---- 1. 兜底表 ----
    print("\n[1] 兜底映射表")
    check("em_to_sw_industry.json 存在", os.path.exists(cfg), cfg)
    if not os.path.exists(cfg):
        sys.exit(1)
    fb_all = json.load(open(cfg, encoding="utf-8"))
    meta = fb_all.get("_meta", {})
    fb = {k: v for k, v in fb_all.items() if not k.startswith("_")}
    check("含 _meta 与验证说明", "validation" in meta, str(meta.get("validation"))[:60])
    check("东财行业名 >= 70 个", len(fb) >= 70, f"{len(fb)} 个")
    check("所有置信度在 [0,1] 且样本数 > 0",
          all(0 <= v.get("c1", 0) <= 1 and 0 <= v.get("c2", 0) <= 1 and v.get("n", 0) > 0
              for v in fb.values()), "")
    th = float(meta.get("conf_threshold", 0.8))
    check("阈值 = 0.8", abs(th - 0.8) < 1e-9, str(th))
    check("存在高置信二级类别", sum(v.get("c2", 0) >= th for v in fb.values()) >= 50, "")
    check("存在低置信二级类别(验证闸门有意义)",
          sum(v.get("c2", 0) < th for v in fb.values()) >= 1, "")

    # ---- 2. 真实准确率（8:2 训练/测试，非读字符串）----
    print("\n[2] 兜底准确率（80% 建表 / 20% 假装未收录）")
    hit = [(c, em[c], sw[c]) for c in em if c in sw]
    random.seed(7)
    random.shuffle(hit)
    cut = int(len(hit) * 0.8)
    mp = _build_map(hit[:cut])
    n1 = ok1 = n2 = ok2 = 0
    for c, ename, s in hit[cut:]:
        m = mp.get(ename)
        if not m:
            continue
        if m.get("c1", 0) >= th:
            n1 += 1
            ok1 += (m.get("l1") == s.get("l1"))
        if m.get("c2", 0) >= th:
            n2 += 1
            ok2 += (m.get("l2") == s.get("l2"))
    a1 = ok1 / max(n1, 1) * 100
    a2 = ok2 / max(n2, 1) * 100
    print(f"       一级 {ok1}/{n1} = {a1:.1f}%   二级(高置信) {ok2}/{n2} = {a2:.1f}%")
    check("一级准确率 >= 95%", a1 >= 95, f"{a1:.1f}%")
    check("二级准确率 >= 93%", a2 >= 93, f"{a2:.1f}%")

    # ---- 3. 查表行为 ----
    print("\n[3] 查表行为")
    from portfolio import industry_resolver as ir
    off = ir.resolve_sw_industry("300459")
    check("官方分类优先且 inferred=False",
          bool(off) and off.get("inferred") is False and off.get("l1") == "传媒", str(off))
    check("官方分类展示不带 ≈",
          ir.format_sw_industry("300459") == "传媒 / 游戏Ⅱ",
          ir.format_sw_industry("300459"))

    # 未收录样例：B股 / 北交所 / 新股
    samples = ["200011", "920000", "001381"]
    for c in samples:
        if c not in em or c in sw:
            continue
        r = ir.resolve_sw_industry(c)
        shown = ir.format_sw_industry(c)
        check(f"未收录 {c}({em.get(c)}) 能推算且带 ≈",
              bool(r) and r.get("inferred") is True and shown.startswith("≈"),
              f"{shown}  via={r.get('via') if r else None}")

    # 低置信二级不给：找一个东财名属于低置信类别的未收录股票
    low_names = {k for k, v in fb.items() if v.get("c2", 0) < th}
    low_code = next((c for c in em if c not in sw and em[c] in low_names), None)
    if low_code:
        r = ir.resolve_sw_industry(low_code)
        check(f"低置信二级不显示 ({low_code}/{em[low_code]})",
              bool(r) and r.get("l2") is None and "/" not in ir.format_sw_industry(low_code),
              ir.format_sw_industry(low_code))
    else:
        check("低置信二级不显示 (无样例)", True, "无样例，跳过")

    check("ETF 159766 仍显示 —", ir.format_sw_industry("159766") == "—",
          ir.format_sw_industry("159766"))
    for bad in ["", None, "abc", "999999"]:
        check(f"异常代码 {bad!r} 不抛错", ir.resolve_sw_industry(bad) is None, "")

    # ---- 4. 主链路未被污染 ----
    print("\n[4] 约束")
    name, code881 = ir.resolve_stock_industry("300459", online_fallback=False)
    check("sector_code 仍是 881xxx", str(code881).startswith("881"), str(code881))
    check("em_to_sw.json 仍全是 881", all(
        str(v).startswith("881") for v in json.load(
            open(os.path.join(ROOT, "config", "em_to_sw.json"), encoding="utf-8")).values()), "")

    # ---- 5. 页面渲染（未收录标的真的显示 ≈）----
    print("\n[5] 持仓页渲染")
    from dashboard.views import portfolio as pf
    rows = [
        ("300459", "汤姆猫", "stock", "传媒"),
        ("200011", "深物业B", "stock", "房地产开发"),
        ("159766", "旅游ETF", "etf", "旅游"),
    ]
    positions = pd.DataFrame([
        {"security_code": c, "security_name": n, "asset_type": t, "sector_name": sn,
         "quantity": 100.0, "avg_cost": 5.0, "cost_amount": 500.0,
         "target_weight": 0.33, "stop_loss": 4.0, "opened_date": "2026-01-01", "note": ""}
        for c, n, t, sn in rows])
    quotes = pd.DataFrame([
        {"security_code": c, "market_price": 5.5, "quote_name": n,
         "quote_sector_name": sn, "quote_pct": 0.5, "quote_source": "test"}
        for c, n, t, sn in rows])
    service = MagicMock()
    service.summary.return_value = {"position_count": 3, "sector_count": 3}
    service.positions.return_value = positions
    seen = {}
    st_mock = MagicMock()
    st_mock.columns.side_effect = lambda n, **kw: [
        MagicMock() for _ in range(n if isinstance(n, int) else len(n))]
    st_mock.form_submit_button.return_value = False
    st_mock.selectbox.return_value = "300459"
    st_mock.session_state = {}
    st_mock.dataframe.side_effect = lambda df, **kw: seen.setdefault("df", df)
    o_st, o_badge, o_q = pf.st, pf.render_src_badge, pf.load_live_quotes_for_portfolio
    rendered = True
    try:
        pf.st = st_mock
        pf.render_src_badge = lambda *a, **k: None
        pf.load_live_quotes_for_portfolio = lambda codes: quotes
        pf._render_positions(service)
    except Exception as e:  # noqa: BLE001
        rendered = False
        print(f"       渲染异常: {type(e).__name__}: {e}")
    finally:
        pf.st, pf.render_src_badge, pf.load_live_quotes_for_portfolio = o_st, o_badge, o_q
    check("_render_positions 不抛异常", rendered, "")
    df = seen.get("df")
    if df is not None and "申万行业" in df.columns:
        vals = df["申万行业"].tolist()
        check("官方行无 ≈", "传媒 / 游戏Ⅱ" in vals, str(vals))
        check("推算行带 ≈", any(str(v).startswith("≈") for v in vals), str(vals))
        check("ETF 行显示 —", "—" in vals, str(vals))
    else:
        check("表格含申万行业列", False, "")

    # ---- 汇总 ----
    print("\n" + "=" * 66)
    print(f"结果: {len(PASS)} PASS / {len(FAIL)} FAIL")
    if FAIL:
        print("失败项:", FAIL)
        sys.exit(1)
    print("全部通过 ✅")
    sys.exit(0)


if __name__ == "__main__":
    main()

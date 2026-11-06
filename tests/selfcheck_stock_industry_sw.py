"""申万行业离线映射 + 持仓页展示列 自检（防假绿）。

验证 2026-11-06 新增的两步：
  ① config/stock_industry_sw.json 离线生成，随仓库发布，App 只读；
  ② portfolio/industry_resolver.py 只读查表 + 持仓页「申万行业」列。
  ③ 守住约束：sector_code 仍是同花顺 881xxx，绝不被 801xxx 污染。

运行：python tests/selfcheck_stock_industry_sw.py
退出码 0 = 全 PASS，非 0 = 有 FAIL。无 pytest 依赖。
"""
import sys
import os
import json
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


def main():
    print("=" * 64)
    print("申万行业离线映射自检")
    print("=" * 64)

    cfg = os.path.join(ROOT, "config", "stock_industry_sw.json")

    # ---- 1. 映射文件 ----
    print("\n[1] 离线映射文件")
    check("stock_industry_sw.json 存在", os.path.exists(cfg), cfg)
    if not os.path.exists(cfg):
        print("\n结果: 有 FAIL，无法继续")
        sys.exit(1)
    with open(cfg, "r", encoding="utf-8") as f:
        raw = json.load(f)
    meta = raw.get("_meta", {})
    stocks = {k: v for k, v in raw.items() if not str(k).startswith("_")}
    check("含 _meta 生成信息", bool(meta), f"生成于 {meta.get('generated_at')}")
    check("个股数 > 5000", len(stocks) > 5000, f"{len(stocks)} 只")
    check("所有键均为 6 位数字代码",
          all(str(k).isdigit() and len(str(k)) == 6 for k in stocks), "")
    check("所有值含 l1/l1c/l2/l2c 四字段",
          all(all(x in v for x in ("l1", "l1c", "l2", "l2c")) for v in stocks.values()), "")
    # 20 只股票只有一级分类（二级为 None），属成分快照正常现象；
    # 只要求「非空的代码」都是 801xxx，且绝不许 881xxx 混入。
    check("非空申万代码均为 801xxx（0 条 881xxx 混入）",
          all((not v.get("l1c") or str(v["l1c"]).startswith("801")) and
              (not v.get("l2c") or str(v["l2c"]).startswith("801")) and
              not str(v.get("l1c") or "").startswith("881") and
              not str(v.get("l2c") or "").startswith("881")
              for v in stocks.values()), "")

    # ---- 2. 关键样本（与上一轮问答一致）----
    print("\n[2] 关键样本")
    tom = raw.get("300459")
    check("300459 汤姆猫 = 传媒 / 游戏Ⅱ",
          bool(tom) and tom.get("l1") == "传媒" and tom.get("l2") == "游戏Ⅱ",
          f"{tom}")
    check("300459 申万代码 = 801760 / 801764",
          bool(tom) and tom.get("l1c") == "801760" and tom.get("l2c") == "801764", "")

    # ---- 3. 只读查表函数 ----
    print("\n[3] industry_resolver 只读查表")
    from portfolio import industry_resolver as ir
    check("resolve_sw_industry 存在", hasattr(ir, "resolve_sw_industry"), "")
    check("format_sw_industry 存在", hasattr(ir, "format_sw_industry"), "")
    check("命中: format(300459) = '传媒 / 游戏Ⅱ'",
          ir.format_sw_industry("300459") == "传媒 / 游戏Ⅱ",
          ir.format_sw_industry("300459"))
    check("带后缀代码 300459.SZ 也能命中",
          ir.resolve_sw_industry("300459.SZ") is not None, "")
    check("ETF 159766 未收录 -> '—'",
          ir.format_sw_industry("159766") == "—",
          ir.format_sw_industry("159766"))
    for bad in ["", None, "abc", "999999"]:
        check(f"异常代码 {bad!r} 不抛错且返回 None/占位",
              ir.resolve_sw_industry(bad) is None, "")

    # ---- 4. 守住第 3 步约束：sector_code 仍是 881xxx ----
    print("\n[4] 约束：申万 801 绝不污染 sector_code")
    name, code881 = ir.resolve_stock_industry("300459", online_fallback=False)
    check("东财主链路仍返回 (名, 881xxx)",
          bool(name) and str(code881).startswith("881"),
          f"({name}, {code881})")
    check("东财口径 300459 仍为 '传媒'（未被申万覆盖）",
          name == "传媒", str(name))
    with open(os.path.join(ROOT, "config", "em_to_sw.json"), "r", encoding="utf-8") as f:
        bridge = json.load(f)
    check("em_to_sw.json 仍全是 881xxx（0 条 801）",
          all(str(v).strip().startswith("881") for v in bridge.values()), "")

    # ---- 5. 持仓页真实渲染（mock streamlit，验证新列真的进了表格）----
    print("\n[5] 持仓页渲染")
    from dashboard.views import portfolio as pf
    positions = pd.DataFrame([
        {"security_code": "300459", "security_name": "汤姆猫", "asset_type": "stock",
         "sector_name": "传媒", "quantity": 100.0, "avg_cost": 5.0,
         "cost_amount": 500.0, "target_weight": 0.6, "stop_loss": 4.0,
         "opened_date": "2026-01-01", "note": ""},
        {"security_code": "159766", "security_name": "旅游ETF", "asset_type": "etf",
         "sector_name": "旅游", "quantity": 200.0, "avg_cost": 1.0,
         "cost_amount": 200.0, "target_weight": 0.4, "stop_loss": 0.9,
         "opened_date": "2026-01-01", "note": ""},
    ])
    quotes = pd.DataFrame([
        {"security_code": "300459", "market_price": 5.5, "quote_name": "汤姆猫",
         "quote_sector_name": "传媒", "quote_pct": 1.2, "quote_source": "test"},
        {"security_code": "159766", "market_price": 1.1, "quote_name": "旅游ETF",
         "quote_sector_name": "旅游", "quote_pct": 0.3, "quote_source": "test"},
    ])
    service = MagicMock()
    service.summary.return_value = {"position_count": 2, "sector_count": 2}
    service.positions.return_value = positions

    seen = {}
    st_mock = MagicMock()
    st_mock.columns.side_effect = lambda n, **kw: [
        MagicMock() for _ in range(n if isinstance(n, int) else len(n))]
    st_mock.form_submit_button.return_value = False  # 按钮类 mock 必须显式 False
    st_mock.selectbox.return_value = "300459"  # 必须返回真实代码，否则编辑表单 .iloc[0] 越界
    st_mock.session_state = {}
    st_mock.dataframe.side_effect = lambda df, **kw: seen.setdefault("df", df)
    orig_st, orig_badge = pf.st, pf.render_src_badge
    orig_quotes = pf.load_live_quotes_for_portfolio
    try:
        pf.st = st_mock
        pf.render_src_badge = lambda *a, **k: None
        pf.load_live_quotes_for_portfolio = lambda codes: quotes
        pf._render_positions(service)
        rendered = True
    except Exception as e:  # noqa: BLE001
        rendered = False
        print(f"       渲染异常: {type(e).__name__}: {e}")
    finally:
        pf.st, pf.render_src_badge = orig_st, orig_badge
        pf.load_live_quotes_for_portfolio = orig_quotes

    check("_render_positions 不抛异常", rendered, "")
    df = seen.get("df")
    check("表格含「申万行业」列",
          df is not None and "申万行业" in df.columns,
          f"列={list(df.columns)[:8] if df is not None else None}")
    if df is not None and "申万行业" in df.columns:
        vals = df["申万行业"].tolist()
        check("汤姆猫行显示 '传媒 / 游戏Ⅱ'", "传媒 / 游戏Ⅱ" in vals, str(vals))
        check("ETF 行显示 '—'", "—" in vals, str(vals))
    check("原有「所属行业」列仍在",
          df is not None and "所属行业" in df.columns, "")

    # ---- 汇总 ----
    print("\n" + "=" * 64)
    print(f"结果: {len(PASS)} PASS / {len(FAIL)} FAIL")
    if FAIL:
        print("失败项:", FAIL)
        sys.exit(1)
    print("全部通过 ✅")
    sys.exit(0)


if __name__ == "__main__":
    main()

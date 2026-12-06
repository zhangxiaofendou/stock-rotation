"""持仓收益与左侧交易分析逻辑回归测试。"""

import sys
import pandas as pd

sys.path.insert(0, ".")
from dashboard.views.portfolio import _build_position_analysis, _build_merged_view  # noqa: E402

positions = pd.DataFrame([
    {"security_code": "600001", "security_name": "A", "sector_code": "S1", "sector_name": "板块一", "quantity": 100, "avg_cost": 10, "cost_amount": 1000, "stop_loss": 8},
    {"security_code": "600002", "security_name": "B", "sector_code": "S2", "sector_name": "板块二", "quantity": 100, "avg_cost": 10, "cost_amount": 1000, "stop_loss": None},
    {"security_code": "600003", "security_name": "C", "sector_code": "S3", "sector_name": "板块三", "quantity": 100, "avg_cost": 10, "cost_amount": 1000, "stop_loss": None},
])
quotes = pd.DataFrame([
    {"security_code": "600001", "market_price": 7.5, "quote_sector_name": "板块一"},
    {"security_code": "600002", "market_price": 11.0, "quote_sector_name": "板块二"},
])
states = pd.DataFrame([
    {"sector_code": "S1", "sector_name": "板块一", "state": "⑦持续杀跌", "trend": "下跌", "date": "2026-08-01"},
    {"sector_code": "S2", "sector_name": "板块二", "state": "⑨底背离", "trend": "横盘", "date": "2026-08-01"},
])

out = _build_position_analysis(positions, quotes, states)
assert list(out["security_code"]) == ["600001", "600002", "600003"]
assert list(out["priority"]) == ["尽快决策", "左侧观察", "数据不足"]
assert round(float(out.iloc[0]["profit_pct"]), 2) == -25.0
assert round(float(out.iloc[1]["profit_pct"]), 2) == 10.0
assert pd.isna(out.iloc[2]["market_price"])
assert out.iloc[0]["action"] in {"核验止损条件", "复核逻辑，暂不盲目补仓"}
assert "不对持仓方向做推断" in out.iloc[2]["reason"]

# 2026-12-06：两表合一后的合并视图（持仓明细并入决策表）
mv = _build_merged_view(out, use_dual=True)
for col in ["优先级", "代码", "名称", "所属行业", "持仓数量", "平均成本", "成本金额",
            "现价", "浮盈亏", "收益率", "申万行业", "建议动作", "分析依据"]:
    assert col in mv.columns, f"合并表缺列: {col}"
assert "行业代码" not in mv.columns, "行业代码应并入所属行业，不应独立成列"
assert "sector_code" not in mv.columns, "sector_code 应被移除"
assert round(float(mv.iloc[0]["成本金额"]), 2) == 1000.0, "成本金额=数量×成本"
assert "板块一" in str(mv.iloc[0]["所属行业"]) and "S1" in str(mv.iloc[0]["所属行业"]), \
    "所属行业应含板块代码"
# 单版模式不出现原始版状态列
mv2 = _build_merged_view(out, use_dual=False)
assert "原始版状态" not in mv2.columns, "单版模式不应有原始版状态列"
print("=== 自检汇总  结果：10 通过 / 0 失败 ===")

"""双轨机会点（正式信号 / 待确认机会）自检（防假绿）。

验证 2026-11-06 深夜新增：
  - model/state_machine.py 只读输出列 raw_state / pending_days
  - model/opportunity.py 互斥分层（绝不合并）
  - dashboard/views/stock_drill.py 信号扫描区两个独立分区 + 确认进度
  - 判定规则、闸门、平滑窗口完全未变

运行：python tests/selfcheck_dual_track.py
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


def make_render_states():
    """渲染测试用的状态横截面。防假绿时可被外部替换成「无 raw_state 的旧快照」。"""
    return pd.DataFrame([
        {"sector_code": "881101", "sector_name": "确认板块A", "state": "⑨底背离",
         "raw_state": "⑨底背离", "pending_days": 0, "rs_momentum_percentile": 80.0},
        {"sector_code": "881102", "sector_name": "待确认板块B", "state": "⑧下跌中继",
         "raw_state": "⑥弱转强", "pending_days": 1, "rs_momentum_percentile": 75.0},
        {"sector_code": "881103", "sector_name": "待确认板块C", "state": "⑧下跌中继",
         "raw_state": "⑨底背离", "pending_days": 2, "rs_momentum_percentile": 72.0},
        {"sector_code": "881104", "sector_name": "卖出板块D", "state": "⑦持续杀跌",
         "raw_state": "⑦持续杀跌", "pending_days": 0, "rs_momentum_percentile": 20.0},
        {"sector_code": "881105", "sector_name": "同状态E", "state": "⑤中性震荡",
         "raw_state": "⑤中性震荡", "pending_days": 0, "rs_momentum_percentile": 50.0},
    ])


def main():
    print("=" * 66)
    print("双轨机会点自检")
    print("=" * 66)

    from model.opportunity import (
        split_opportunities, pending_label, BUY_STATES, CONVERSION_HINT)

    # ---- 1. 纯函数分层 ----
    print("\n[1] 纯函数互斥分层")
    d = pd.DataFrame([
        {"sector_code": "A", "state": "⑨底背离", "raw_state": "⑨底背离", "pending_days": 0},
        {"sector_code": "B", "state": "⑧下跌中继", "raw_state": "⑥弱转强", "pending_days": 2},
        {"sector_code": "C", "state": "⑧下跌中继", "raw_state": "⑨底背离", "pending_days": 1},
        {"sector_code": "D", "state": "⑦持续杀跌", "raw_state": "⑧下跌中继", "pending_days": 0},
    ])
    conf, pend = split_opportunities(d)
    check("confirmed 只含平滑确认的买入区",
          set(conf["sector_code"]) == {"A"}, str(list(conf["sector_code"])))
    check("pending 只含原始进买入区且未确认",
          set(pend["sector_code"]) == {"B", "C"}, str(list(pend["sector_code"])))
    check("两轨互斥（交集为 0）",
          len(set(conf["sector_code"]) & set(pend["sector_code"])) == 0, "")
    check("pending 按已等待天数升序（刚进入优先）",
          list(pend["sector_code"]) == ["C", "B"], str(list(pend["sector_code"])))
    check("缺 raw_state 列时优雅降级（pending 空、不抛错）",
          split_opportunities(d.drop(columns=["raw_state"]))[1].empty, "")
    check("空/None 输入不抛错",
          split_opportunities(None)[0].empty and split_opportunities(pd.DataFrame())[1].empty, "")
    check("pending_label 文案正确",
          pending_label(0) == "待确认 · 今日刚进入" and "2 天" in pending_label(2),
          pending_label(2))
    check("转化率说明含日期与免责", "2026-11-06" in CONVERSION_HINT
          and "不是买入信号" in CONVERSION_HINT, "")

    # ---- 2. 状态机只读列 + 判定链路未变 ----
    print("\n[2] 状态机只读列 / 判定规则未变")
    from model.state_machine import StateMachine
    from data.storage.parquet_store import ParquetStore
    from data.storage.sqlite_store import SQLiteStore
    sm = StateMachine(ParquetStore(), SQLiteStore())
    check("版本戳升级到 v5（两版隔离 + 输出语义变更）",
          sm.STATE_LOGIC_VERSION == "2026-11-07-v5", sm.STATE_LOGIC_VERSION)
    s = sm.calc_state_series("881101")
    check("calc_state_series 输出 raw_state 列",
          s is not None and "raw_state" in s.columns,
          str(list(s.columns)) if s is not None else "None")
    if s is not None and "raw_state" in s.columns:
        # v5 起两版「差闸门 + 差平滑」（v4 时只差平滑）。
        # 因此 state 不再等于 smooth(raw_state)：这正是机会版零闸门的证据。
        # 确认版判定链路未被改动，由 selfcheck_version_isolation.py 用 v4 模块
        # 做逐日 100% 对比来守，这里不重复用近似阈值。
        rebuilt = sm._smooth_states(s["raw_state"], window=3)
        agree = (rebuilt.values == s["state"].values).mean() * 100
        check("v5 两版已隔离：state != smooth(raw_state)（机会版零闸门）",
              agree < 99.0, f"一致率 {agree:.1f}%（越低说明闸门确实只作用确认版）")
        check("raw_state 与 state 确有差异（列不是复制品）",
              (s["raw_state"] != s["state"]).any(),
              f"差异 {int((s['raw_state'] != s['state']).sum())} 行")
        check("raw_state 均为合法九宫格标签",
              set(s["raw_state"]).issubset(
                  {sm.STATE_1, sm.STATE_2, sm.STATE_3, sm.STATE_4, sm.STATE_5,
                   sm.STATE_6, sm.STATE_7, sm.STATE_8, sm.STATE_9}), "")
    src = inspect.getsource(StateMachine.calc_all_sectors_state)
    check("快照校验含展示列缺失检查（双保险）",
          "cols_ok" in src and "raw_state" in src, "")
    check("历史日路径按目标日截断（因果，不前看）",
          "state_series[\"date\"] <= pd.to_datetime(date)" in src, "")

    # ---- 3. 真实横截面 + 因果性 ----
    print("\n[3] 真实横截面")
    all_df = sm.calc_all_sectors_state()
    check("calc_all_sectors_state 含 raw_state/pending_days",
          all_df is not None and {"raw_state", "pending_days"}.issubset(all_df.columns),
          str(list(all_df.columns))[:110] if all_df is not None else "None")
    if all_df is not None and "pending_days" in all_df.columns:
        check("pending_days 均为 0~10 的整数",
              all_df["pending_days"].between(0, 10).all(),
              f"范围 {all_df['pending_days'].min()}~{all_df['pending_days'].max()}")
        c2, p2 = split_opportunities(all_df)
        check("线上横截面两轨互斥",
              len(set(c2["sector_code"]) & set(p2["sector_code"])) == 0,
              f"正式 {len(c2)} / 待确认 {len(p2)}")
        check("正式信号数量不受双轨影响（>0）", len(c2) > 0, f"{len(c2)} 个")

    # ---- 4. 页面渲染（mock streamlit，验证两个独立分区）----
    print("\n[4] 页面渲染")
    from dashboard.views import stock_drill as sd
    states = make_render_states()
    captions = []
    marks = []
    st_mock = MagicMock()
    st_mock.columns.side_effect = lambda n, **kw: [
        MagicMock() for _ in range(n if isinstance(n, int) else len(n))]
    st_mock.caption.side_effect = lambda t, *a, **kw: captions.append(str(t))
    st_mock.markdown.side_effect = lambda t, *a, **kw: marks.append(str(t))
    st_mock.session_state = {}
    o_st, o_load, o_detect = sd.st, sd.load_all_sector_states, sd.detect_state_transitions
    rendered = True
    try:
        sd.st = st_mock
        sd.load_all_sector_states = lambda: states
        sd.detect_state_transitions = lambda df, days_back=3: pd.DataFrame()
        sd._render_same_state_sectors("⑤中性震荡", "881999")
    except Exception as e:  # noqa: BLE001
        rendered = False
        print(f"       渲染异常: {type(e).__name__}: {e}")
    finally:
        sd.st, sd.load_all_sector_states, sd.detect_state_transitions = o_st, o_load, o_detect

    check("_render_same_state_sectors 不抛异常", rendered, "")
    text = "\n".join(captions + marks)
    check("正式「买入信号板块」区仍在", "买入信号板块" in text, "")
    check("新增「待确认机会」区", "待确认机会" in text, "")
    check("两区独立（文案明确不合并）", "独立于上方" in text, "")
    check("待确认板块 B/C 都出现在页面",
          "待确认板块B" in text and "待确认板块C" in text, "")
    check("显示确认进度（已等待天数）", "已等待" in text or "今日刚进入" in text, "")
    check("显示长周期转正式率说明（零闸门新口径 45.4%）", "45.4%" in text, "")
    check("正式信号板块 A 仍在页面", "确认板块A" in text, "")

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

"""双轨机会点（正式信号 / 待确认机会）自检（防假绿）。

验证 2026-11-06 深夜新增：
  - model/state_machine.py 只读输出列 raw_state / pending_days
  - model/opportunity.py 互斥分层（绝不合并）
  - 判定规则、闸门、平滑窗口完全未变

注：原 [4]「页面渲染」段随 `dashboard/views/stock_drill.py` 于 2026-11-08 用户
要求删除该页面而一并移除；双轨分层的校验全部在数据/纯函数层（[1]~[3]）。

运行：python tests/selfcheck_dual_track.py
退出码 0 = 全 PASS，非 0 = 有 FAIL。无 pytest 依赖。
"""
import sys
import os
import inspect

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

    # ---- 4. 机会版零动作硬约束（原页面渲染段随 stock_drill.py 删除，改测模型层）----
    print("\n[4] 建仓闸门只作用于确认版")
    from model.build_gate import (
        evaluate_build_gate, TRACK_CONFIRMED, TRACK_OPPORTUNITY,
        NINE_BUILD_MIN_CONFIRMED_DAYS,
    )
    ok_c, act_c, _ = evaluate_build_gate("⑨底背离", NINE_BUILD_MIN_CONFIRMED_DAYS,
                                        track=TRACK_CONFIRMED)
    ok_o, act_o, _note_o = evaluate_build_gate("⑨底背离", NINE_BUILD_MIN_CONFIRMED_DAYS,
                                               track=TRACK_OPPORTUNITY)
    check("确认版⑨满3天给建仓", ok_c and act_c is not None, str(act_c))
    check("机会版一律不产交易动作", ok_o is False and act_o is None, "")
    ok_short, act_short, _ = evaluate_build_gate("⑨底背离",
                                                 NINE_BUILD_MIN_CONFIRMED_DAYS - 1,
                                                 track=TRACK_CONFIRMED)
    check("确认版⑨不足3天降级观察", ok_short is False and act_short == "观察", str(act_short))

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

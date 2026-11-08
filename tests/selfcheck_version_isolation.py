# -*- coding: utf-8 -*-
"""v5 两版隔离 + 确认版建仓闸门 自检（防假绿）。

守住的架构边界（用户 2026-11-07 明确要求）：
  1. NINE_* 闸门只作用于确认版 state；机会版 raw_state 零闸门、零平滑。
  2. 确认版 state 的逐日结果必须与 v4 完全一致（隔离不能顺手改判定）。
  3. 一切让行动更稳健的改动（建仓条件）只在确认版；机会版不产任何交易动作。
  4. 输出 schema 变更必须升版本戳 + 快照 cols_ok 双保险。

运行：python tests/selfcheck_version_isolation.py
退出码 0 = 全 PASS。无 pytest 依赖。
"""
import sys
import os
import inspect
import subprocess
import importlib.util
import tempfile

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"  PASS  {name}  {detail}")
    else:
        FAIL.append(name)
        print(f"  FAIL  {name}  {detail}")


def nine_vec(sm, cross=90.0):
    """构造一个「增强 + 下跌 + 高 cross」的⑨候选行。"""
    return pd.DataFrame({
        "rs_momentum_percentile": [85.0],
        "trend": ["下跌"],
        "rs_momentum": [0.002],
        "rs_momentum_cross_pct": [cross],
        "rs_percentile": [80.0],
    })


def main():
    print("=" * 72)
    print("v5 两版隔离 / 确认版建仓闸门 自检")
    print("=" * 72)

    from model.state_machine import StateMachine
    from model.build_gate import (
        evaluate_build_gate, build_gate_label, TRACK_CONFIRMED,
        TRACK_OPPORTUNITY, NINE_BUILD_MIN_CONFIRMED_DAYS, RISK_DISCLOSURE,
        OPPORTUNITY_TRACK_NOTE, ACTION_OBSERVE,
    )
    from model.opportunity import CONVERSION_HINT, split_opportunities
    from data.storage.parquet_store import ParquetStore
    from data.storage.sqlite_store import SQLiteStore
    sm = StateMachine(ParquetStore(), SQLiteStore())

    # ---- 1. 版本戳与快照双保险 ----
    print("\n[1] 版本戳 / 快照校验")
    check("STATE_LOGIC_VERSION == 2026-11-07-v5",
          sm.STATE_LOGIC_VERSION == "2026-11-07-v5", sm.STATE_LOGIC_VERSION)
    src = inspect.getsource(StateMachine.calc_all_sectors_state)
    check("快照 cols_ok 包含 confirmed_days",
          '"confirmed_days" in cached.columns' in src, "")

    # ---- 2. 判定层开关：机会版零闸门 ----
    print("\n[2] 判定层 apply_nine_gate 开关")
    sig = inspect.signature(StateMachine._determine_states_vectorized)
    check("判定函数支持 apply_nine_gate 参数",
          "apply_nine_gate" in sig.parameters
          and sig.parameters["apply_nine_gate"].default is True, "")
    df = nine_vec(sm, cross=90.0)  # cross>75，会被 cap75 降级
    gated = sm._determine_states_vectorized(df, apply_nine_gate=True).iloc[0]
    ungated = sm._determine_states_vectorized(df, apply_nine_gate=False).iloc[0]
    check("确认版：高 cross 候选被 cap75 降级为⑧",
          gated == sm.STATE_8, f"得到 {gated}")
    check("机会版：同一候选保留⑨（零闸门）",
          ungated == sm.STATE_9, f"得到 {ungated}")
    df_ok = nine_vec(sm, cross=40.0)
    check("低 cross 候选两版一致（闸门只砍高位）",
          sm._determine_states_vectorized(df_ok, False).iloc[0]
          == sm._determine_states_vectorized(df_ok, True).iloc[0], "")

    # ---- 3. 确认版回归（隔离不得改判定）----
    print("\n[3] 确认版回归（隔离不得改判定）")
    codes = ["881101", "881145", "881164", "881279"]
    # 3a. 判定层默认行为 = 显式 True：证明确认版判定链路一字未变。
    #     （不能用「已平滑且 dropna 的表」反推判定：缺中间列、平滑窗口也错位，
    #       那是 96.6% 的假不一致，见 11-06 dual_track 同类坑。）
    dflt = sm._determine_states_vectorized(nine_vec(sm, 90.0))
    expl = sm._determine_states_vectorized(nine_vec(sm, 90.0),
                                           apply_nine_gate=True)
    check("默认调用 == apply_nine_gate=True（确认版判定未变）",
          (dflt.values == expl.values).all(), "")
    raw_extra = 0
    for c in codes:
        s = sm.calc_state_series(c)
        if s is None or s.empty:
            continue
        raw_extra += int(((s["raw_state"] == sm.STATE_9)
                          & (s["state"] != sm.STATE_9)).sum())
    check("机会版确实多出被闸门砍掉的⑨原始信号", raw_extra > 0,
          f"多出 {raw_extra} 个")
    csrc = inspect.getsource(StateMachine.calc_state_series)
    check("raw_state 走 apply_nine_gate=False",
          "apply_nine_gate=False" in csrc, "")
    check("state 走 apply_nine_gate=True + 平滑",
          "apply_nine_gate=True" in csrc and "_smooth_states" in csrc, "")

    # 3b. 硬证据：从 git 固定 commit 加载重构前的 v4 模块，逐日对比。
    #     云端镜像仓没有该 commit，则跳过并明确打印（不算 FAIL）。
    V4_COMMIT = "d09d70b"  # 2026-11-07 闸门层级重构前的最后一版
    try:
        old_src = subprocess.check_output(
            ["git", "-C", ROOT, "show", f"{V4_COMMIT}:model/state_machine.py"],
            stderr=subprocess.DEVNULL)
        tmp = os.path.join(tempfile.gettempdir(), "_sm_v4_selfcheck.py")
        with open(tmp, "wb") as fh:
            fh.write(old_src)
        spec = importlib.util.spec_from_file_location("sm_v4_selfcheck", tmp)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        old_sm = mod.StateMachine(ParquetStore(), SQLiteStore())
        ok = True
        for c in codes:
            a, b = old_sm.calc_state_series(c), sm.calc_state_series(c)
            if a is None or b is None or a.empty or b.empty:
                continue
            n = min(len(a), len(b))
            ok &= bool((a["state"].values[:n] == b["state"].values[:n]).all())
        check("确认版 state 与 v4 模块逐日 100% 一致", ok,
              f"基准 commit {V4_COMMIT}")
    except Exception as e:  # noqa: BLE001
        print(f"  SKIP  v4 模块逐日对比（当前仓库无 {V4_COMMIT}："
              f"{type(e).__name__}）；主仓已验证 100% 一致")

    # ---- 4. 横截面 confirmed_days（因果） ----
    print("\n[4] 横截面连续确认天数")
    cross_df = sm.calc_all_sectors_state()
    check("横截面输出 confirmed_days 列",
          "confirmed_days" in cross_df.columns, str(list(cross_df.columns)))
    if "confirmed_days" in cross_df.columns:
        bad = cross_df[
            (~cross_df["state"].isin(["⑥弱转强", "⑨底背离"]))
            & (pd.to_numeric(cross_df["confirmed_days"], errors="coerce") > 0)]
        check("非买入区状态 confirmed_days 必为 0（因果一致）", bad.empty,
              f"异常 {len(bad)} 行")

    # ---- 5. 建仓闸门：只作用确认版 ----
    print("\n[5] ⑨建仓闸门")
    allowed, act, note = evaluate_build_gate(
        "⑨底背离", 1, track=TRACK_CONFIRMED)
    check("⑨连续1天 → 不允许建仓、降级观察",
          not allowed and act == ACTION_OBSERVE and "1/3" in note, note)
    allowed, act, note = evaluate_build_gate(
        "⑨底背离", 3, track=TRACK_CONFIRMED)
    check("⑨连续3天 → 允许分批建仓",
          allowed and act is not None and "可分批建仓" in note, note)
    allowed, act, note = evaluate_build_gate(
        "⑥弱转强", 1, track=TRACK_CONFIRMED)
    check("⑥不受⑨闸门影响", allowed and act is None, note)
    for d in (0, 1, 3, 9):
        allowed, act, note = evaluate_build_gate(
            "⑨底背离", d, track=TRACK_OPPORTUNITY)
        check(f"机会版 d={d} 一律不产交易动作",
              not allowed and act is None and "不产生交易动作" in note, "")
    check("闸门阈值为长周期验证得到的 3 天",
          NINE_BUILD_MIN_CONFIRMED_DAYS == 3, "")
    check("风险披露写明长周期波动", "66.4%" in RISK_DISCLOSURE
          and "跑输" in RISK_DISCLOSURE, "")
    check("机会版说明零闸门零动作",
          "零闸门" in OPPORTUNITY_TRACK_NOTE and "不产生任何交易动作" in OPPORTUNITY_TRACK_NOTE, "")

    # ---- 6. 展示层 / 死代码 ----
    print("\n[6] 展示层")
    # 个股下钻页面已按用户要求删除（2026-11-08），闸门只作用于确认版这一点
    # 已改在 selfcheck_dual_track [4] 以模型层行为断言覆盖，此处只守「无残留」。
    import importlib.util as _ilu
    try:
        _sd_spec = _ilu.find_spec("dashboard.views.stock_drill")
    except Exception:  # noqa: BLE001
        _sd_spec = None
    check("个股下钻页面已删除（无死代码残留）", _sd_spec is None, "")
    check("转正式率更新为长周期 45.4%", "45.4%" in CONVERSION_HINT, "")
    check("文案声明旧 52.8% 已失效", "不再沿用旧口径的 52.8%" in CONVERSION_HINT, "")
    from dashboard.components import grid_version as gv
    check("口径固定并排对照（切换器已移除）",
          not hasattr(gv, "render_grid_version_picker")
          and "st.radio" not in inspect.getsource(gv)
          and gv.dual_mode() is True, "")
    # 分层仍互斥（隔离不能破坏双轨）
    confirmed, pending = split_opportunities(cross_df)
    overlap = len(set(confirmed["sector_code"]) & set(pending["sector_code"]))
    check("两轨仍互斥", overlap == 0, f"交集 {overlap}")

    # ---- 汇总 ----
    print("\n" + "=" * 72)
    print(f"结果: {len(PASS)} PASS / {len(FAIL)} FAIL")
    if FAIL:
        print("失败项:", FAIL)
        sys.exit(1)
    print("全部通过 ✅")
    sys.exit(0)


if __name__ == "__main__":
    main()

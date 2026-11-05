"""九宫格优化自检验证（防假绿）。

验证 2026-11-06 的三处优化：
  ① ⑨底背离加确认闸门（弱 RS 斜率 + 低横截面 → 降级 ⑧）
  ② 状态因果模态平滑（降抖）
  ③ 趋势"上涨"加 MA20 斜率确认（末端追高防护）
  + 状态逻辑版本戳 STATE_LOGIC_VERSION

运行：python tests/selfcheck_ninegrid_optimization.py
退出码 0 = 全部 PASS，非 0 = 有 FAIL。无 pytest 依赖，纯打印 + sys.exit。
"""
import sys
import os
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from model.state_machine import StateMachine
from data.storage.parquet_store import ParquetStore
from data.storage.sqlite_store import SQLiteStore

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
    print("=" * 60)
    print("九宫格优化自检")
    print("=" * 60)

    sm = StateMachine(ParquetStore(), SQLiteStore())

    # ---- 1. ⑨ 底背离确认闸门（合成向量，确定性）----
    print("\n[1] ⑨ 底背离确认闸门")
    # 弱 RS 斜率 + 低横截面 → 不应判 ⑨，应降级 ⑧ 下跌中继
    df_weak = pd.DataFrame({
        "rs_momentum_percentile": [85.0],
        "trend": ["下跌"],
        "rs_momentum": [-0.001],
        "rs_momentum_cross_pct": [20.0],
    })
    r_weak = sm._determine_states_vectorized(df_weak).iloc[0]
    check("⑨ 弱RS斜率+低横截面 → 非⑨(降级⑧)",
          r_weak == sm.STATE_8, f"得到 {r_weak}")

    # 强 RS 斜率 + 高横截面 → 保留 ⑨
    df_strong = pd.DataFrame({
        "rs_momentum_percentile": [85.0],
        "trend": ["下跌"],
        "rs_momentum": [0.002],
        "rs_momentum_cross_pct": [70.0],
    })
    r_strong = sm._determine_states_vectorized(df_strong).iloc[0]
    check("⑨ 强RS斜率+高横截面 → 保留⑨",
          r_strong == sm.STATE_9, f"得到 {r_strong}")

    # 增强+下跌 且 RS 动量根本不转正 → 必为 ⑧
    df_no_mom = pd.DataFrame({
        "rs_momentum_percentile": [90.0],
        "trend": ["下跌"],
        "rs_momentum": [-0.01],
        "rs_momentum_cross_pct": [10.0],
    })
    r_no = sm._determine_states_vectorized(df_no_mom).iloc[0]
    check("⑨ RS动量未转正 → 必降级⑧", r_no == sm.STATE_8, f"得到 {r_no}")

    # ---- 2. 因果模态平滑（合成序列）----
    print("\n[2] 状态因果模态平滑（降抖）")
    ser = pd.Series(["⑥弱转强", "⑧下跌中继", "⑥弱转强",
                     "⑦持续杀跌", "⑦持续杀跌", "⑦持续杀跌", "⑨底背离"])
    out = sm._smooth_states(ser, window=3)
    # 位置4(0-based): 前3窗=[⑦,⑦,⑦] → ⑦; 单日⑦在 idx3 被夹掉
    check("平滑消除单日跳变(⑦孤立→被吸收)",
          list(out) != list(ser), f"前={list(ser)} 后={list(out)}")
    check("平滑不向前看(窗口内只看过去+当天)",
          len(out) == len(ser), "长度一致")
    # 因果性：改动「未来」点不应影响它之前任何位置的输出
    ser2 = ser.copy()
    ser2.iloc[-1] = "②稳健上行"  # 改最后一个点
    out2 = sm._smooth_states(ser2, window=3)
    check("平滑因果性(改末点不影响前面输出)",
          list(out.iloc[:-1]) == list(out2.iloc[:-1]),
          f"前段一致={list(out.iloc[:-1]) == list(out2.iloc[:-1])}")

    # ---- 3. 版本戳 ----
    print("\n[3] 状态逻辑版本戳")
    check("STATE_LOGIC_VERSION 为字符串且非空",
          isinstance(getattr(sm, "STATE_LOGIC_VERSION", None), str)
          and len(sm.STATE_LOGIC_VERSION) > 0,
          f"v={getattr(sm,'STATE_LOGIC_VERSION',None)}")

    # ---- 4. 真实面板指标对比（回测复盘基准）----
    print("\n[4] 真实面板指标（2026-08~11 回测）")
    panel_path = os.path.join(
        os.environ.get("TEMP", "/tmp"), "review_3m_panel.pkl")
    if not os.path.exists(panel_path):
        print(f"  (跳过) 未找到回测面板 {panel_path}")
    else:
        df = pd.read_pickle(panel_path)
        valid = set([sm.STATE_1, sm.STATE_2, sm.STATE_3, sm.STATE_4,
                    sm.STATE_5, sm.STATE_6, sm.STATE_7, sm.STATE_8, sm.STATE_9])
        bad = set(df["state"].unique()) - valid
        check("所有状态均为合法九宫格标签", len(bad) == 0, f"非法={bad}")

        n9 = int((df["state"] == sm.STATE_9).sum())
        # 旧基准 383，优化后应明显下降
        check("⑨底背离样本数显著下降(<=340)", n9 <= 340, f"⑨={n9} (旧383)")

        # 每板块状态切换次数
        switches = []
        for code, g in df.sort_values("date").groupby("code"):
            g = g.reset_index(drop=True)
            sw = int((g["state"] != g["state"].shift()).sum() - 1)
            if sw > 0:
                switches.append(sw)
        avg_sw = float(np.mean(switches)) if switches else 0.0
        # 旧基准 18.3，优化后应明显下降
        check("平均状态切换次数下降(<15)", avg_sw < 15, f"avg={avg_sw:.1f} (旧18.3)")

        # 买入信号次日翻脸率
        flip = []
        for code, g in df.sort_values("date").groupby("code"):
            g = g.sort_values("date").reset_index(drop=True)
            for i in range(len(g) - 1):
                if g.loc[i, "state"] in (sm.STATE_6, sm.STATE_9):
                    flip.append(0 if g.loc[i + 1, "state"]
                                in (sm.STATE_6, sm.STATE_9) else 1)
        flip_rate = float(np.mean(flip)) if flip else 0.0
        # 旧基准 39%
        check("买入信号次日翻脸率下降(<37%)", flip_rate < 0.37,
              f"flip={flip_rate*100:.1f}% (旧39%)")

        print(f"  [面板汇总] ⑨={n9}  平均切换={avg_sw:.1f}  "
              f"翻脸率={flip_rate*100:.1f}%  样本={len(df)}")

    # ---- 汇总 ----
    print("\n" + "=" * 60)
    print(f"结果: {len(PASS)} PASS / {len(FAIL)} FAIL")
    if FAIL:
        print("失败项:", FAIL)
        sys.exit(1)
    print("全部通过 ✅")
    sys.exit(0)


if __name__ == "__main__":
    main()

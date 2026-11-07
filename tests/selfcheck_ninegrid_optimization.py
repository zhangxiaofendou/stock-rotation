"""九宫格优化自检验证（防假绿）。

覆盖的规则版本：STATE_LOGIC_VERSION = "2026-11-07-v5"
  （v5 把 NINE_* 闸门移到「仅确认版」链路，机会版 raw_state 改为零闸门原始判定；
   确认版 state 逐日结果与 v4 完全一致。每次升版需同步更新本文件的版本断言，
   这正是版本戳自检的意义。）
  ① ⑨底背离闸门（v3 修正）：撤销 cross>=50 下限，改为 cross<=75 上限
  ② 状态因果模态平滑（降抖，窗口 3）
  ③ 趋势「上涨」加 MA20 斜率确认（末端追高防护）
  ④ 状态逻辑版本戳（快照版本不符即全量重算）

v3 勘误（务必读）：11-05 版把「fwd20 缺失(NaN)样本」当成「未命中」，
得出⑨ 20日命中率仅 13% 的错误结论并据此加了 cross>=50 闸门。
同口径修正后 ⑨ hit20=37.1%、全市场=33.4%，且 cross 是强反向指标，
旧闸门反而保留最差样本。本文件 [4] 专门守护这个口径坑，防止再次误用。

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


def hit_rate(series):
    """统一回测口径：未来收益缺失(NaN)的样本必须剔除，不得当作「未命中」。

    2026-11-05 复盘正是漏了这一步，把⑨ 66% 的 fwd20 缺失算成失败，
    误判⑨为「净亏信号」。此函数供所有回测/自检复用。
    """
    s = pd.Series(series).dropna()
    return float((s > 0).mean()) * 100.0 if len(s) else float("nan")


def main():
    print("=" * 64)
    print("九宫格优化自检 (v3)")
    print("=" * 64)

    sm = StateMachine(ParquetStore(), SQLiteStore())

    # ---- 1. ⑨ 底背离确认闸门（合成向量，确定性）----
    print("\n[1] ⑨ 底背离确认闸门 (v3: 撤销下限、启用上限 75)")
    check("旧闸门已撤销: NINE_CROSS_FLOOR is None",
          sm.NINE_CROSS_FLOOR is None, f"floor={sm.NINE_CROSS_FLOOR}")
    check("新上限已启用: NINE_CROSS_CEIL == 75",
          sm.NINE_CROSS_CEIL == 75, f"ceil={sm.NINE_CROSS_CEIL}")

    def judge(rsm, cross):
        d = pd.DataFrame({
            "rs_momentum_percentile": [85.0], "trend": ["下跌"],
            "rs_momentum": [rsm], "rs_momentum_cross_pct": [cross],
        })
        return sm._determine_states_vectorized(d).iloc[0]

    check("⑨ RS动量未转正 → 降级⑧", judge(-0.01, 10.0) == sm.STATE_8,
          f"得到 {judge(-0.01, 10.0)}")
    check("⑨ 低横截面(cross=20) → 保留⑨(旧闸门会误砍)",
          judge(0.002, 20.0) == sm.STATE_9, f"得到 {judge(0.002, 20.0)}")
    check("⑨ 中位横截面(cross=70) → 保留⑨",
          judge(0.002, 70.0) == sm.STATE_9, f"得到 {judge(0.002, 70.0)}")
    check("⑨ 边界(cross=75) → 保留⑨(<=)",
          judge(0.002, 75.0) == sm.STATE_9, f"得到 {judge(0.002, 75.0)}")
    check("⑨ 高位反抽(cross=90) → 降级⑧",
          judge(0.002, 90.0) == sm.STATE_8, f"得到 {judge(0.002, 90.0)}")

    # ---- 2. 因果模态平滑（合成序列）----
    print("\n[2] 状态因果模态平滑（降抖）")
    ser = pd.Series(["⑥弱转强", "⑧下跌中继", "⑥弱转强",
                     "⑦持续杀跌", "⑦持续杀跌", "⑦持续杀跌", "⑨底背离"])
    out = sm._smooth_states(ser, window=3)
    check("平滑消除单日跳变", list(out) != list(ser),
          f"前={list(ser)} 后={list(out)}")
    check("平滑不向前看(长度一致)", len(out) == len(ser), "长度一致")
    ser2 = ser.copy()
    ser2.iloc[-1] = "②稳健上行"
    out2 = sm._smooth_states(ser2, window=3)
    check("平滑因果性(改末点不影响前面输出)",
          list(out.iloc[:-1]) == list(out2.iloc[:-1]),
          f"前段一致={list(out.iloc[:-1]) == list(out2.iloc[:-1])}")

    # ---- 3. 版本戳 ----
    print("\n[3] 状态逻辑版本戳")
    check("STATE_LOGIC_VERSION == 2026-11-07-v5",
          getattr(sm, "STATE_LOGIC_VERSION", None) == "2026-11-07-v5",
          f"v={getattr(sm, 'STATE_LOGIC_VERSION', None)}")

    # ---- 4. 回测口径守护（防假绿：NaN 不得当作未命中）----
    print("\n[4] 回测口径守护")
    fwd = pd.Series([1.0, -1.0, 2.0, np.nan, np.nan])
    naive = float((fwd > 0).mean()) * 100.0      # 40% —— 错误口径
    clean = hit_rate(fwd)                        # 66.7% —— 正确口径
    check("两种口径确实不同(证明该坑真实存在)", abs(naive - clean) > 1e-6,
          f"含NaN={naive:.1f}%  去NaN={clean:.1f}%")
    check("hit_rate() 采用去NaN口径", abs(clean - 200.0 / 3.0) < 1e-6,
          f"hit_rate={clean:.1f}%")
    check("全NaN序列返回 nan 而非 0%", np.isnan(hit_rate(pd.Series([np.nan]))),
          "nan")

    # ---- 5. 真实面板指标（3 个月回测，干净口径）----
    print("\n[5] 真实面板指标（2026-08~11，样本级去NaN口径）")
    temp = os.environ.get("TEMP", "/tmp")
    cap_path = os.path.join(temp, "ab_cap75.pkl")
    panel_path = cap_path if os.path.exists(cap_path) else os.path.join(
        temp, "review_3m_panel.pkl")
    if not os.path.exists(panel_path):
        print(f"  (跳过) 未找到回测面板 {panel_path}")
    else:
        df = pd.read_pickle(panel_path)
        valid = {sm.STATE_1, sm.STATE_2, sm.STATE_3, sm.STATE_4,
                 sm.STATE_5, sm.STATE_6, sm.STATE_7, sm.STATE_8, sm.STATE_9}
        bad = set(df["state"].unique()) - valid
        check("所有状态均为合法九宫格标签", len(bad) == 0, f"非法={bad}")

        n9 = int((df["state"] == sm.STATE_9).sum())
        mkt_hit = hit_rate(df["fwd20"])
        nine_hit = hit_rate(df.loc[df["state"] == sm.STATE_9, "fwd20"])
        print(f"  [面板] 样本={len(df)}  ⑨={n9}  "
              f"⑨hit20={nine_hit:.1f}%  市场hit20={mkt_hit:.1f}%")

        if os.path.exists(cap_path):
            # cap75 应把⑨砍到 ~92，且⑨命中率显著高于市场
            check("⑨数量被高位反抽闸门收敛(<=110)", n9 <= 110, f"⑨={n9}")
            check("⑨ hit20 显著高于市场(+8pct以上)",
                  nine_hit - mkt_hit >= 8,
                  f"⑨={nine_hit:.1f}% vs 市场={mkt_hit:.1f}%")

        switches = []
        for code, g in df.sort_values("date").groupby("code"):
            g = g.reset_index(drop=True)
            switches.append(int((g["state"] != g["state"].shift()).sum() - 1))
        avg_sw = float(np.mean(switches)) if switches else 0.0
        check("平均状态切换次数 < 15 (旧基准18.3)", avg_sw < 15,
              f"avg={avg_sw:.1f}")

        flip = []
        for code, g in df.sort_values("date").groupby("code"):
            g = g.sort_values("date").reset_index(drop=True)
            for i in range(len(g) - 1):
                if g.loc[i, "state"] in (sm.STATE_6, sm.STATE_9):
                    flip.append(0 if g.loc[i + 1, "state"]
                                in (sm.STATE_6, sm.STATE_9) else 1)
        flip_rate = float(np.mean(flip)) if flip else 0.0
        check("买入信号次日翻脸率 < 45% (旧基准39%)", flip_rate < 0.45,
              f"flip={flip_rate*100:.1f}%")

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

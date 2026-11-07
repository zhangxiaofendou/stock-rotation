# -*- coding: utf-8 -*-
"""确认版专属「⑨建仓闸门」（纯函数，无 UI / 无 IO 依赖）。

用户 2026-11-07 明确要求：
  - 一切让行动更稳健的改动**只放确认版**（state）；
  - 机会版（raw_state）零闸门、零动作，保留全部原始判定供对照决策。
因此本模块对 opportunity 轨道一律不产出交易动作。

数据依据（tests/backtest_state_rules.py，2024-05-21 ~ 2026-11-06，
90 板块 / 53813 板块×日，样本级、fwd20 先 dropna）：
  ⑨连续段内   第1天  hit20 63.1% / med20 +2.24
              第2天  62.1% / +2.56
              第3天  72.2% / +4.78
              第4-5天 75.0% / +6.34
              第6天+  85.7% / +6.99
  分年（第1天 vs 第3天+）：2024 45.7/46.2（持平）、
      2025 88.0/80.0（唯一反向，幅度小）、2026 61.9/82.7（+20.8pct）
  → 方向跨年基本稳定，且**不依赖任何数值特征阈值**（rs_pos / cross /
    市场环境的分档均出现过跨年反转，已证伪，不采用）。

这是「动作层」稳健化：不改九宫格判定、不改闸门参数、不改平滑窗口、
不改买入信号统计口径；机会版完全不受影响。
"""
TRACK_CONFIRMED = "confirmed"      # 确认版 state
TRACK_OPPORTUNITY = "opportunity"  # 机会版 raw_state（零闸门、零动作）

NINE_BUILD_MIN_CONFIRMED_DAYS = 3
ACTION_BUILD = "分批建仓（第一批）"
ACTION_OBSERVE = "观察"

RISK_DISCLOSURE = (
    "确认版⑨ 长周期（2024-05 ~ 2026-11）hit20 66.4%，同期市场 56.0%；"
    "但 2024 年跑输 4.7pct、个别月份可低至 0%。"
    "因此仅在连续确认满 3 天后给建仓，并建议试探仓 + 止损。"
)

OPPORTUNITY_TRACK_NOTE = (
    "机会版为零闸门、零平滑的原始判定，含全部高位反抽，"
    "**不产生任何交易动作**，仅供与确认版对照做决策。"
)


def evaluate_build_gate(state, confirmed_days, track=TRACK_CONFIRMED):
    """返回 ``(allowed, action, note)``。

    - ``track != confirmed``：一律 ``(False, None, ...)``，机会版不产动作（硬约束）。
    - 仅对 ⑨ 的建仓动作加「连续确认 >= 3 天」前提；⑥ 与其它状态不覆盖动作。
    - ``action=None`` 表示「沿用原动作表」，本模块只做降级，不新造动作。
    """
    if track != TRACK_CONFIRMED:
        return False, None, "机会版仅供对照，不产生交易动作"
    try:
        d = int(confirmed_days or 0)
    except (TypeError, ValueError):
        d = 0
    if state == "⑨底背离":
        if d >= NINE_BUILD_MIN_CONFIRMED_DAYS:
            return True, ACTION_BUILD, f"已连续确认 {d} 天 · 可分批建仓（试探仓）"
        return False, ACTION_OBSERVE, (
            f"⑨连续确认 {d}/{NINE_BUILD_MIN_CONFIRMED_DAYS} 天 · 暂观察")
    return True, None, "按原动作表（闸门仅约束⑨）"


def build_gate_label(state, confirmed_days, track=TRACK_CONFIRMED) -> str:
    """页面展示用短标签。"""
    allowed, _, note = evaluate_build_gate(state, confirmed_days, track)
    return ("✓ " if allowed else "⏳ ") + note

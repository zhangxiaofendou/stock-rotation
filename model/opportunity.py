# -*- coding: utf-8 -*-
"""双轨机会点分层（纯函数，无 UI 依赖，便于自检）。

背景：状态机用因果模态平滑（窗口3）降抖，把状态站不稳的单日信号压掉，
      导致看板上「买入信号」变少、用户看不到早期机会。
      数据表明：平滑确认后的信号 hit20 41.8%，被压掉的观察池 33.6%（≈市场 32.8%），
      两者互斥。因此正确做法是**分层展示**，而不是把两轨合并成一个列表
      （合并会把整体稀释到 38.6%，让正式信号失去可信度）。

  - 已确认 confirmed: state     ∈ {⑨底背离, ⑥弱转强}  （平滑确认，正式信号）
  - 待确认 pending   : raw_state ∈ 买入区 且 state ∉ 买入区（仅观察，不是买入信号）

判定规则、闸门、平滑窗口均不由本模块改动；raw_state / pending_days 由
model/state_machine.py 作为只读列输出。
"""
import pandas as pd

BUY_STATES = {"⑨底背离", "⑥弱转强"}  # 与 StateMachine.STATE_6 / STATE_9 一致

CONVERSION_HINT = (
    "参考：长周期回测（2024-05-21 ~ 2026-11-06，数据截至 2026-11-06）显示，"
    "这类「待确认」机会约 45.4% 会在 3 天内转成正式信号，其余不会。"
    "机会版已改为**零闸门**原始判定（不再沿用旧口径的 52.8%），"
    "不产生任何交易动作，仅供对照；此区**不是买入信号**。"
)


def split_opportunities(all_states):
    """把状态横截面拆成互斥的两轨，返回 (confirmed, pending)。

    - 缺 raw_state 列（旧快照/旧数据）时优雅降级：pending 返回空表，页面不崩。
    - pending 按「已等待天数」升序：刚进入的排前面（历史上等待越久越难转正）。
    """
    if all_states is None or getattr(all_states, "empty", True):
        empty = all_states.iloc[0:0].copy() if all_states is not None else pd.DataFrame()
        return empty, empty.copy()

    confirmed = all_states[all_states["state"].isin(BUY_STATES)].copy()

    if "raw_state" not in all_states.columns:
        return confirmed, all_states.iloc[0:0].copy()

    pending = all_states[
        all_states["raw_state"].isin(BUY_STATES)
        & ~all_states["state"].isin(BUY_STATES)
    ].copy()

    if "pending_days" in pending.columns:
        pending["_pd"] = pd.to_numeric(
            pending["pending_days"], errors="coerce").fillna(0)
        pending = pending.sort_values(
            ["_pd", "sector_code"]).drop(columns=["_pd"]).reset_index(drop=True)
    return confirmed, pending


def pending_label(days) -> str:
    """确认进度文案。等待越久越难转正，所以明确显示已等待天数。"""
    try:
        d = int(days or 0)
    except (TypeError, ValueError):
        d = 0
    return f"待确认 · 已等待 {d} 天" if d > 0 else "待确认 · 今日刚进入"


def _html_escape(text) -> str:
    return (str(text)
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#39;"))


def build_state_list_text(names, per_line: int = 6, line_break: str = "<br>",
                          max_items: int = 60) -> str:
    """把名称列表拼成 hover 用的文本（每行 per_line 个，避免 tooltip 过宽）。

    - Plotly hover 用 line_break="<br>"；HTML ``title`` 属性用 line_break="\\n"。
    - 名称统一 HTML 转义，防止特殊字符破坏 tooltip 或 HTML 属性。
    - 超出 max_items 时截断并标注总数，避免 90 个板块的长列表撑爆 tooltip。
    - 纯函数、无 UI 依赖，便于自检。
    """
    items = [n for n in (names or []) if n is not None and str(n).strip()]
    if not items:
        return "—"
    shown = items[:max_items]
    safe = [_html_escape(n) for n in shown]
    lines = ["、".join(safe[i:i + per_line])
             for i in range(0, len(safe), per_line)]
    out = line_break.join(lines)
    if len(items) > max_items:
        out += f"{line_break}…等共 {len(items)} 个"
    return out

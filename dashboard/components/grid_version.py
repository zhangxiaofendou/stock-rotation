# -*- coding: utf-8 -*-
"""九宫格「状态口径」全局切换（已确认 / 原始·未防抖）。

全站共用一个 session_state key：任一页面切换，其它页面的九宫格、分布图、
筛选器、持仓定位都会同步。默认「已确认」= 线上正式口径。

设计约束（与信号双轨一致）：
  - 两版绝不混成「同一事实」：一次只显示一版为主，另一版仅作对照数字。
  - 「原始」版是观察用，必须视觉标注，不能当交易依据。
  - 缺 raw_state 列（旧快照）时优雅降级回 state，页面不崩。
"""
import streamlit as st

KEY = "grid_version"
CONFIRMED = "confirmed"
RAW = "raw"
_LABELS = {CONFIRMED: "已确认（平滑后）", RAW: "原始 · 未防抖"}


def get_grid_version() -> str:
    """读取全局版本；无 Streamlit runtime / 值非法时安全回退到已确认。"""
    try:
        v = st.session_state.get(KEY, CONFIRMED)
    except Exception:  # noqa: BLE001
        return CONFIRMED
    return v if v in (CONFIRMED, RAW) else CONFIRMED


def use_raw_version() -> bool:
    return get_grid_version() == RAW


def state_column(df=None) -> str:
    """当前版本应使用的数据列名。缺 raw_state 时降级回 state。"""
    if use_raw_version() and df is not None:
        try:
            if "raw_state" in df.columns:
                return "raw_state"
        except Exception:  # noqa: BLE001
            pass
    return "state"


def version_label() -> str:
    return _LABELS[get_grid_version()]


def render_grid_version_picker():
    """渲染切换器并同步全局状态。每个页面调用一次即可。"""
    cur = get_grid_version()
    options = [CONFIRMED, RAW]
    picked = st.radio(
        "九宫格状态口径",
        options=options,
        index=options.index(cur),
        format_func=lambda v: _LABELS[v],
        horizontal=True,
    )
    st.session_state[KEY] = picked
    if picked == RAW:
        st.caption(
            "观察版：**零闸门、零平滑**的原始判定，含全部高位反抽，"
            "不产生任何交易动作，仅供对照，**不是交易依据**；"
            "一切确认闸门、防抖与建仓条件只作用于「已确认」版。"
        )
    return picked

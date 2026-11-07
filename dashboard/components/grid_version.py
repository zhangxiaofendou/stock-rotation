# -*- coding: utf-8 -*-
"""九宫格「状态口径」全局控制（并排对照 / 只看已确认 / 只看原始）。

核心需求（2026-11-07）：用户不想在「已确认 / 原始」之间来回切换，
要求**所有状态相关视图同时并排显示两版**做对照。

全站共用一个 session_state key：任一页面切换，其它页面的九宫格、分布图、
筛选器、持仓定位都会同步。默认 **MODE_DUAL（并排对照）**。

设计约束（与信号双轨一致）：
  - 两版绝不混成「同一事实」：dual 模式下同时渲染两版，差异高亮，但各自独立可信。
  - 「原始」版是观察用，必须视觉标注，不能当交易依据。
  - 缺 raw_state 列（旧快照）时优雅降级，页面不崩。

兼容旧 API：CONFIRMED/RAW 常量、get_grid_version()/use_raw_version()/state_column()
version_label() 全部保留原语义，仅新增 dual 概念与 state_columns()。
"""
import streamlit as st

KEY = "grid_mode"
CONFIRMED = "confirmed"
RAW = "raw"
MODE_DUAL = "dual"

_LABELS = {
    MODE_DUAL: "并排对照（已确认 + 原始）",
    CONFIRMED: "只看已确认（平滑后）",
    RAW: "只看原始 · 未防抖",
}


def get_grid_mode() -> str:
    """读取全局模式；无 Streamlit runtime / 值非法时安全回退到并排对照。"""
    try:
        v = st.session_state.get(KEY, MODE_DUAL)
    except Exception:  # noqa: BLE001
        return MODE_DUAL
    return v if v in (MODE_DUAL, CONFIRMED, RAW) else MODE_DUAL


def get_grid_version() -> str:
    """兼容别名：返回当前模式（confirmed/raw/dual）。"""
    return get_grid_mode()


def dual_mode() -> bool:
    """是否处于「并排对照」模式（默认）。"""
    return get_grid_mode() == MODE_DUAL


def use_raw_version() -> bool:
    """仅当模式为「只看原始」时返回 True（用于遗留单版分支）。"""
    return get_grid_mode() == RAW


def state_column(df=None) -> str:
    """当前主列名：dual / confirmed 模式主列=已确认版(state)；raw 模式=raw_state。
    缺 raw_state 时降级回 state。"""
    if use_raw_version() and df is not None:
        try:
            if "raw_state" in df.columns:
                return "raw_state"
        except Exception:  # noqa: BLE001
            pass
    return "state"


def state_columns(df=None) -> tuple:
    """返回 (main_col, other_col) 两版列名，供 dual 模式同时渲染。

    - dual 模式：main=确认版(state)，other=原始版(raw_state)。
    - 缺 raw_state 列（旧快照）时 other 回退为 main（单版降级，不渲染差异）。
    """
    main = state_column(df)
    has_other = (df is not None and "raw_state" in getattr(df, "columns", []))
    other = "raw_state" if has_other else main
    return main, other


def version_label() -> str:
    return _LABELS[get_grid_mode()]


def render_grid_version_picker():
    """渲染模式选择器并同步全局状态。每个页面调用一次即可。"""
    cur = get_grid_mode()
    options = [MODE_DUAL, CONFIRMED, RAW]
    picked = st.radio(
        "九宫格状态口径",
        options=options,
        index=options.index(cur),
        format_func=lambda v: _LABELS[v],
        horizontal=True,
    )
    st.session_state[KEY] = picked
    if picked == MODE_DUAL:
        st.caption(
            "并排对照：左/上为「已确认（平滑后）」正式口径，右/下为「原始 · 未防抖」观察版；"
            "两版同时显示，差异一目了然。观察版含全部高位反抽，不产生任何交易动作，仅供对照，**不是交易依据**。"
        )
    elif picked == RAW:
        st.caption(
            "观察版：**零闸门、零平滑**的原始判定，含全部高位反抽，"
            "不产生任何交易动作，仅供对照，**不是交易依据**；"
            "一切确认闸门、防抖与建仓条件只作用于「已确认」版。"
        )
    return picked

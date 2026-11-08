# -*- coding: utf-8 -*-
"""九宫格「状态口径」全局控制 —— 固定并排对照（已确认 + 原始）。

核心需求（2026-11-08 用户拍板）：不再提供任何切换器，
**所有状态相关视图一律同屏并排显示两版**做对照，无例外。

设计约束（与信号双轨一致）：
  - 两版绝不混成「同一事实」：并排同时渲染两版，差异高亮，但各自独立可信。
  - 「原始」版是观察用，必须视觉标注，不能当交易依据。
  - 缺 raw_state 列（旧快照）时优雅降级为单版，页面不崩。

兼容旧 API：CONFIRMED/RAW 常量、get_grid_version()/use_raw_version()/state_column()
version_label() 全部保留原语义；模式恒为并排对照，历史调用点无需改动。
"""
import streamlit as st

# 历史常量：仅保留供旧调用点 import 不报错，模式已固定为 dual，不再使用。
KEY = "grid_mode"
CONFIRMED = "confirmed"
RAW = "raw"
MODE_DUAL = "dual"

_LABEL = "并排对照（已确认 + 原始）"


def get_grid_mode() -> str:
    """模式已固定：恒返回并排对照（忽略任何历史 session_state 残留）。"""
    return MODE_DUAL


def get_grid_version() -> str:
    """兼容别名：返回当前模式（恒为 dual）。"""
    return MODE_DUAL


def dual_mode() -> bool:
    """是否处于「并排对照」模式（恒为 True）。"""
    return True


def use_raw_version() -> bool:
    """恒为 False：无「只看原始」模式，正式口径始终为已确认版。"""
    return False


def state_column(df=None) -> str:
    """主列名：恒为已确认版 state（无切换，不再读 raw 模式）。"""
    return "state"


def state_columns(df=None) -> tuple:
    """返回 (main_col, other_col) 两版列名，供并排同时渲染。

    - main=确认版(state)，other=原始版(raw_state)。
    - 缺 raw_state 列（旧快照）时 other 回退为 main（单版降级，不渲染差异）。
    """
    has_other = (df is not None and "raw_state" in getattr(df, "columns", []))
    other = "raw_state" if has_other else "state"
    return "state", other


def version_label() -> str:
    return _LABEL


def render_grid_version_note():
    """（可选）在页面顶部显示一句口径说明；不再提供任何切换控件。"""
    st.caption(
        "九宫格状态口径：所有状态相关视图均为**并排对照**——左/上为「已确认（平滑后）」正式口径，"
        "右/下为「原始 · 未防抖」观察版；观察版含全部高位反抽，不产生任何交易动作，仅供对照，**不是交易依据**。"
    )

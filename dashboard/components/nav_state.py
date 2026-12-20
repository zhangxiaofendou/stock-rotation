"""
导航状态持久化工具
==================
用 URL query 参数实现「刷新保留、关页重置」的受控 tab / 页面选择器。

设计要点：
  - 浏览器刷新（F5）：URL 不变，query 参数仍在 → 恢复到上次选中。
  - 关闭网页重新打开：新开的是干净 URL（无参数）→ 回到默认首项。
  - 不依赖 st.session_state（F5 会产生新会话、session_state 会丢失），
    因此以 query 参数为唯一真相来源。
"""

import streamlit as st


def persistent_tabs(key: str, tabs: list):
    """受控 tab 选择器（外观为水平单选，等价于可记忆的标签页）。

    参数:
        key:    query 参数名（同时作为 session 缓存键），须各页面唯一
        tabs:   tab 标签列表（字符串）

    返回:
        当前选中的 tab 标签
    """
    radio_key = f"{key}__radio"

    # 1) 从 URL query 参数读上次选中（F5 后仍在；新开为空 → 首个）
    qp = st.query_params.get(key, [None])[0]
    if qp not in tabs:
        qp = tabs[0]

    # 2) 会话内缓存（同一次会话保持稳定，避免重复查 query）
    if key not in st.session_state:
        st.session_state[key] = qp

    # 3) 渲染分段控件（外观即标签页，刷新保留）
    choice = st.segmented_control(
        "页签",
        tabs,
        default=st.session_state[key],
        key=radio_key,
        label_visibility="collapsed",
    )

    # 4) 选中变化则写回 URL（触发一次 rerun，之后 choice == 缓存值即不再写）
    if choice != st.session_state[key]:
        st.session_state[key] = choice
        st.query_params[key] = choice

    return choice


def persistent_radio(key: str, options: list, label: str = "导航菜单", default=None):
    """受控单选（用于顶层页面导航），同样具备刷新保留能力。

    参数:
        key:      query 参数名
        options:  选项列表
        label:    侧边栏显示文案
        default:  首选默认项（关闭网页重新打开时的首页）；不传则取 options[0]

    返回:
        当前选中的选项
    """
    qp = st.query_params.get(key, [None])[0]
    if qp not in options:
        qp = default if default in options else options[0]

    if key not in st.session_state:
        st.session_state[key] = qp

    # 2026-12-20：会话里残留已删除页面名（如旧书签的「板块生态观察」）时，
    # options.index 会抛 ValueError → 安全回退到默认值，避免整页崩溃。
    cur = st.session_state[key]
    if cur not in options:
        cur = default if default in options else options[0]
        st.session_state[key] = cur

    choice = st.radio(
        label,
        options,
        index=options.index(cur),
        key=f"{key}__radio",
    )

    if choice != st.session_state[key]:
        st.session_state[key] = choice
        st.query_params[key] = choice

    return choice

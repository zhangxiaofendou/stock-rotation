"""登录耗时明细：记录并展示「点登录 → 主页面可用」每一步各花了多少秒。

背景（2026-11-16 用户反馈）
---------------------------
用户之前反复抱怨「登录慢」「转圈」，我们做了一系列优化（云库横幅缓存、
连接池化、启动任务后台化）。优化做完，用户想知道：
**登录过程里每个任务到底各花了多少时间**——这样下次慢了能一眼看出是哪一步。

记录哪些阶段
------------
1. 账号密码校验（登录动作本身，主线程）
2. 恢复行情镜像（启动任务第 1 步，后台线程）
3. 恢复个股日线种子包（第 2 步）
4. 初始化行业清单（第 3 步）
5. 补全持仓行业（第 4 步）

设计要点
--------
- 主线程与后台线程都要能写 → 用**文件**通信（不是 st.session_state，
  后台线程没有 Streamlit 上下文）。
- 原子写 + 全 try/except：计时失败绝不能影响登录本身。
- pid 判据：进程重启后旧记录自动作废（沿用 runtime_status 的判据）。
- 展示：登录成功后在侧栏渲染明细表（任务 / 耗时 / 合计 / 最慢项）。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List

try:
    from config.settings import PERSIST_DIR
    _DIR = PERSIST_DIR
except Exception:  # noqa: BLE001
    import tempfile
    _DIR = os.path.join(tempfile.gettempdir(), "stock_rotation_login_timing")

FILE = os.path.join(_DIR, "login_timing.json")
_LOCK = threading.Lock()

# 超过这个时长的记录视为陈旧（秒）
MAX_AGE = 3600


def _now_iso() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


def _write(state: Dict[str, Any]) -> None:
    try:
        os.makedirs(_DIR, exist_ok=True)
        tmp = FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
        os.replace(tmp, FILE)   # 原子替换，避免读到半个 JSON
    except Exception:  # noqa: BLE001
        pass


def _read() -> Dict[str, Any]:
    try:
        if os.path.exists(FILE):
            with open(FILE, encoding="utf-8") as fh:
                return json.load(fh)
    except Exception:  # noqa: BLE001
        pass
    return {}


def _new_state() -> Dict[str, Any]:
    return {
        "session_id": int(time.time() * 1000),
        "pid": os.getpid(),
        "started_ts": time.time(),
        "started_at": _now_iso(),
        "phases": [],
        "startup_done": False,
    }


def begin_login() -> None:
    """点「登录」时调用：开启新一轮计时会话，清空上一次的记录。"""
    with _LOCK:
        _write(_new_state())


def record(name: str, seconds: float, note: str = "") -> None:
    """记录一个阶段的耗时（秒）。主线程 / 后台线程均可调用。

    若尚未 begin_login（例如直接走 URL token 登录），会自动补建一个会话，
    保证计时不会因为漏调 begin 而丢失。
    """
    try:
        secs = round(float(seconds), 3)
    except (TypeError, ValueError):
        secs = 0.0
    with _LOCK:
        state = _read()
        if not state or state.get("pid") != os.getpid():
            state = _new_state()
        phases = state.setdefault("phases", [])
        entry = {
            "name": str(name)[:60],
            "seconds": max(0.0, secs),
            "note": str(note)[:120],
        }
        # 同名步骤覆盖而非追加：防止同一会话内后台任务被重复触发时
        # 耗时明细重复累加（例如 AppTest 或异常 rerun 场景）。
        replaced = False
        for i, existing in enumerate(phases):
            if existing.get("name") == entry["name"]:
                phases[i] = entry
                replaced = True
                break
        if not replaced:
            phases.append(entry)
        _write(state)


def finish_startup() -> None:
    """标记后台启动任务全部完成。"""
    with _LOCK:
        state = _read()
        if not state:
            state = _new_state()
        state["startup_done"] = True
        state["finished_at"] = _now_iso()
        _write(state)


def get_report() -> Dict[str, Any]:
    """读取本次登录的耗时报告。

    陈旧（进程不同 / 超过 MAX_AGE）时返回空 dict，页面据此不展示。
    """
    state = _read()
    if not state:
        return {}
    if state.get("pid") != os.getpid():
        return {}
    try:
        if time.time() - float(state.get("started_ts", 0)) > MAX_AGE:
            return {}
    except (TypeError, ValueError):
        return {}
    return state


def render_login_timing(container=None, expanded: bool = True) -> None:
    """在页面上渲染「本次登录耗时明细」表格。

    登录成功后由主页面侧栏调用。若后台启动任务仍在进行，会在表格上方
    标注「后台准备中」，已完成项照常显示（页面靠运行状态的自动刷新更新）。
    """
    import streamlit as st

    report = get_report()
    phases: List[Dict[str, Any]] = report.get("phases", []) if report else []
    if not phases:
        return

    box = container if container is not None else st
    total = sum(float(p.get("seconds", 0)) for p in phases)
    done = bool(report.get("startup_done"))

    with box.expander("⏱️ 本次登录耗时明细", expanded=expanded):
        if not done:
            st.caption("后台准备仍在进行中，已完成步骤的耗时如下（完成后自动更新）…")

        # 用 markdown 表格，跨版本稳定、无需 column_config
        lines = ["| 任务 | 耗时 | 说明 |", "|---|---:|---|"]
        for p in phases:
            note = p.get("note") or "—"
            lines.append(
                "| %s | %.2f 秒 | %s |" % (
                    str(p.get("name", "")).replace("|", "\\|"),
                    float(p.get("seconds", 0)),
                    str(note).replace("|", "\\|"),
                )
            )
        lines.append("| **合计** | **%.2f 秒** | |" % total)
        st.markdown("\n".join(lines))

        # 最慢项提示：一眼定位瓶颈
        if phases:
            slowest = max(phases, key=lambda p: float(p.get("seconds", 0)))
            st.caption(
                "最慢：**%s（%.2f 秒）**，占总耗时 %.0f%%" % (
                    slowest.get("name", ""),
                    float(slowest.get("seconds", 0)),
                    (float(slowest.get("seconds", 0)) / total * 100) if total else 0,
                )
            )

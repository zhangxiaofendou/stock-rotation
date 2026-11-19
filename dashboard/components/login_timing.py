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
6. 更新全站数据（13 步数据管线，后台长任务，可能耗时十几分钟）

数据管线特殊之处（2026-11-19 用户要求纳入）：它是登录后自动触发的后台任务，
耗时远大于其它步骤，且可能在 begin_login 之前就已开始或完成。故单独存在
last_pipeline 字段，begin_login 会保留最近 30 分钟内完成的记录，
避免登录会话清空时丢失。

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
    """点「登录」时调用：开启新一轮计时会话，清空上一次的记录。

    但保留最近 30 分钟内完成的**数据管线耗时**（last_pipeline）——
    数据管线是后台长任务（可达十几分钟），常在本轮登录前就已完成，
    若一并清掉，用户就看不到这个最大的耗时项（2026-11-19 用户反馈）。
    """
    with _LOCK:
        old = _read()
        new = _new_state()
        lp = old.get("last_pipeline")
        if isinstance(lp, dict):
            try:
                if time.time() - float(lp.get("finished_ts", 0)) < 1800:
                    new["last_pipeline"] = lp
            except (TypeError, ValueError):
                pass
        _write(new)


def record_pipeline(seconds: float, note: str = "") -> None:
    """记录「更新全站数据（13 步）」耗时（后台数据管线结束时调用）。

    存在独立字段 last_pipeline 而非 phases，因为：
      * 数据管线与登录会话解耦，可能在 begin_login 之前就完成；
      * 独立字段让 begin_login 能选择性保留（见上）。

    用 finished_ts 标记完成时刻，供页面判断是否属于「最近这次」。
    """
    try:
        secs = round(float(seconds), 3)
    except (TypeError, ValueError):
        secs = 0.0
    with _LOCK:
        state = _read()
        if not state or state.get("pid") != os.getpid():
            state = _new_state()
        state["last_pipeline"] = {
            "seconds": max(0.0, secs),
            "note": str(note)[:120],
            "finished_ts": time.time(),
            "finished_at": _now_iso(),
        }
        _write(state)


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
    phases: List[Dict[str, Any]] = list(report.get("phases", [])) if report else []
    # 并入数据管线耗时（后台长任务，单独字段存储）——放在列表首位，
    # 因为它是登录后自动触发、通常耗时最长的一项。
    lp = report.get("last_pipeline") if report else None
    if isinstance(lp, dict) and float(lp.get("seconds", 0)) > 0:
        phases.insert(0, {
            "name": "更新全站数据（13步）",
            "seconds": float(lp.get("seconds", 0)),
            "note": lp.get("note") or "后台自动",
        })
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

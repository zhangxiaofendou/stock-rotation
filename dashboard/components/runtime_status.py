"""运行状态可视化：让「右上角 Stop 转圈」变成看得懂的进度条。

背景（2026-11-16 用户反馈）
---------------------------
用户在 ModelScope 创空间看到右上角一直转圈（Streamlit 的 Stop 按钮），
但**完全不知道后台在跑什么**、还要多久。Streamlit 自带的 Stop 按钮只表示
「本次脚本还没跑完」，不说明原因，用户只能干等。

本模块提供一套轻量「运行状态」机制：

  * ``status_begin(title, steps)`` / ``status_step(msg)`` / ``status_end()``
    —— 供后台任务（管线、启动任务、个股补齐…）上报当前阶段；
  * 状态落盘到 ``PERSIST_DIR/runtime_status.json``（跨线程、跨进程可读，
    落在持久卷上，重启后不丢）；
  * ``render_runtime_status()`` 在页面上渲染成**进度条 + 当前步骤 + 预计剩余**。

设计要点
--------
1. **不依赖 Streamlit 上下文**：后台线程里不能调 ``st.*``，所以只写文件；
   页面侧只读文件渲染，互不干扰。
2. **写入要轻**：每次只写一个小 JSON（几百字节），且全部包 try/except ——
   状态上报失败绝不能影响业务逻辑。
3. **心跳 + 进程号**：与管线进度文件同一套判据（pid 不同 = 上次运行遗留），
   避免进程被杀后状态永远停在「运行中」。
4. **同时只展示一个任务**：后台任务可能并发（管线 + 启动任务），
   以「最近更新」者为准，并在文案里标明来源，避免用户看到两个进度条。
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

# 状态文件：放在持久卷上（与日志同级），重启后仍在
try:
    from config.settings import PERSIST_DIR
    _STATUS_DIR = PERSIST_DIR
except Exception:  # noqa: BLE001
    import tempfile
    _STATUS_DIR = os.path.join(tempfile.gettempdir(), "stock_rotation_status")

STATUS_FILE = os.path.join(_STATUS_DIR, "runtime_status.json")

# 进程内锁：避免同进程多个后台任务同时写文件导致 JSON 损坏
_WRITE_LOCK = threading.Lock()

# 进程内缓存的当前任务（后台线程直接读，不用读文件）
_CURRENT: Dict[str, Any] = {}


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _write(state: Dict[str, Any]) -> None:
    """把状态写盘（任何失败都静默忽略——状态上报不能影响业务）。"""
    try:
        os.makedirs(_STATUS_DIR, exist_ok=True)
        tmp = STATUS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
        os.replace(tmp, STATUS_FILE)   # 原子替换，避免读到半个 JSON
    except Exception:  # noqa: BLE001
        pass


def _read() -> Dict[str, Any]:
    try:
        if os.path.exists(STATUS_FILE):
            with open(STATUS_FILE, encoding="utf-8") as fh:
                return json.load(fh)
    except Exception:  # noqa: BLE001
        pass
    return {}


def status_begin(title: str, steps: Optional[List[str]] = None, source: str = "") -> None:
    """声明一个新后台任务开始。

    title：给用户看的一句话，如「正在补齐个股日线」。
    steps：可选的步骤清单，用于算进度百分比。
    source：任务来源标识（pipeline / startup / bootstrap…），便于排查。
    """
    state = {
        "status": "running",
        "title": title,
        "steps": list(steps or []),
        "step_index": 0,
        "current_step": "",
        "source": source,
        "pid": os.getpid(),
        "started_at": _now_iso(),
        "last_heartbeat": _now_iso(),
        "started_ts": time.time(),
    }
    with _WRITE_LOCK:
        _CURRENT.clear()
        _CURRENT.update(state)
        _write(state)


def status_step(message: str, step_index: Optional[int] = None) -> None:
    """上报当前阶段（后台线程内调用）。"""
    with _WRITE_LOCK:
        if not _CURRENT:
            return
        state = dict(_CURRENT)
        state["current_step"] = str(message)[:300]
        state["last_heartbeat"] = _now_iso()
        if step_index is not None:
            state["step_index"] = int(step_index)
        _CURRENT.clear()
        _CURRENT.update(state)
        _write(state)


def status_end(message: str = "", ok: bool = True) -> None:
    """声明任务结束（后台线程内调用）。"""
    with _WRITE_LOCK:
        state = dict(_CURRENT) if _CURRENT else {}
        state["status"] = "done" if ok else "failed"
        state["current_step"] = str(message)[:300]
        state["finished_at"] = _now_iso()
        _CURRENT.clear()
        _CURRENT.update(state)
        _write(state)


def status_clear() -> None:
    """清除状态文件（页面侧在展示完成后调用，避免一直显示旧任务）。"""
    with _WRITE_LOCK:
        _CURRENT.clear()
        try:
            if os.path.exists(STATUS_FILE):
                os.remove(STATUS_FILE)
        except Exception:  # noqa: BLE001
            pass


def current_status() -> Dict[str, Any]:
    """读取当前运行状态（页面侧调用）。

    判为「陈旧」的两种情况（与管线进度文件同一套判据）：
      * 进程号不同 → 上次运行被重启/Reboot 杀掉，遗留状态；
      * 心跳超过 30 分钟 → 判定卡死。
    """
    state = _read()
    if not state:
        return {}
    if state.get("status") != "running":
        return state
    pid = state.get("pid")
    stale = False
    if pid is not None:
        try:
            stale = int(pid) != os.getpid()
        except (TypeError, ValueError):
            stale = True
    else:
        hb = state.get("last_heartbeat")
        if hb:
            try:
                dt = datetime.fromisoformat(hb)
                stale = (datetime.now() - dt).total_seconds() > 1800
            except Exception:  # noqa: BLE001
                stale = True
        else:
            stale = True
    if stale:
        state["status"] = "failed"
        state["error"] = "上次运行被重启中断（进程已不存在或心跳超时），已自动清理"
        state["finished_at"] = _now_iso()
        _write(state)
    return state


def elapsed_seconds(state: Dict[str, Any]) -> float:
    """已运行时长（秒）。"""
    ts = state.get("started_ts")
    if ts:
        try:
            return max(0.0, time.time() - float(ts))
        except (TypeError, ValueError):
            pass
    try:
        dt = datetime.fromisoformat(str(state.get("started_at")))
        return max(0.0, (datetime.now() - dt).total_seconds())
    except Exception:  # noqa: BLE001
        return 0.0


def render_runtime_status(st_container=None, auto_refresh: bool = False) -> None:
    """在页面上渲染运行状态（进度条 + 当前步骤 + 已耗时）。

    st_container：渲染容器，缺省用主区域。
    auto_refresh：True 时运行中每 5 秒自动刷新页面（用于后台任务页）。
    """
    import streamlit as st

    box = st_container if st_container is not None else st
    state = current_status()
    if not state:
        return

    status = state.get("status")
    title = state.get("title") or "后台任务"
    cur = state.get("current_step") or ""
    steps = state.get("steps") or []
    idx = int(state.get("step_index") or 0)
    secs = elapsed_seconds(state)

    if status == "running":
        head = f"⏳ **{title}**"
        if steps:
            head += f"（第 {min(idx + 1, len(steps))}/{len(steps)} 步）"
        box.info(head + (f"\n\n当前：{cur}" if cur else ""))
        if steps:
            pct = min(1.0, (idx + (0.5 if cur else 0)) / max(1, len(steps)))
            box.progress(pct, text=cur or steps[min(idx, len(steps) - 1)])
        else:
            # 无步骤清单时给一个不确定进度条（indeterminate）
            box.progress(0.0, text=cur or "处理中…")
        box.caption(f"已运行 {int(secs)} 秒 · 每 5 秒自动刷新 · 可关页，后台继续跑")
        # 2026-11-23 切页提速：原实现这里 time.sleep(5) + st.rerun() 阻塞主线程并
        # 整页重跑——后台管线运行期间（每天22:00起十几分钟），用户每次切页都会被
        # 这 5 秒 sleep 卡住，且 rerun 后再次命中，表现为「切页极慢/卡住」。
        # 改为由调用方的 @st.fragment(run_every="5s") 定时刷新，本函数只渲染当前状态，
        # 绝不 sleep / rerun（fragment 内也不允许 st.rerun()）。auto_refresh 参数保留兼容。
    elif status == "done":
        box.success(f"✅ **{title}** 已完成（耗时 {int(secs)} 秒）")
        if cur:
            box.caption(cur)
    elif status == "failed":
        box.error(f"❌ **{title}** 失败")
        if cur:
            box.caption(cur)
        if state.get("error"):
            box.caption(state["error"])


def render_runtime_status_fragment() -> None:
    """侧栏运行状态渲染入口（供 @st.fragment 包装）。

    本模块刻意不在顶层 import streamlit（后台线程也要能 import 它），所以 fragment
    装饰器由调用方 app.py 施加——见 app.py 的 _progress_fragment()。这里只负责渲染
    当前状态，绝不 sleep / rerun。
    """
    render_runtime_status()

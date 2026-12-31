# -*- coding: utf-8 -*-
"""云端常驻定时更新守护线程（2026-12-31，用户选方案 B）。

背景
----
本机 21:00 自动化要求「那个时刻电脑开着 + WorkBuddy 在运行」，一旦错过，
数据就停在旧交易日（如 12-28~12-31 全空，停在 12-25）。本模块让**云端
ModelScope Studio 常驻容器**自己定时把数据补到最新交易日：
  - 不依赖本机开机、不依赖用户几点打开、不依赖本机自动化是否触发；
  - 只要云端进程活着，就周期性检查判断类数据是否落后，落后则后台跑完整管线。

设计要点
--------
1. 进程级单例：模块级 `_LOCK` + `_STARTED` 守卫；Streamlit 每次 rerun 都会
   重跑主脚本，但本模块只 import 一次（sys.modules 缓存），故每个进程只启一个 daemon 线程。
2. 仅云端启用：PERSIST_DIR_SOURCE == "/mnt/workspace" 时自动启用；
   环境变量 CLOUD_AUTO_UPDATE=1 强制开 / =0 强制关（便于自检与本地调试）。
3. 与页面入口互斥：复用 dashboard.app 的 pipeline_progress.json（同 LOG_DIR），
   定时器跑管线时写 status="running"+pid+心跳，页面 _maybe_auto_refresh_on_stale /
   _reap_stale_pipeline 据此自动避让或清理遗留状态，绝不并发双跑。
4. 幂等与失败容忍：管线自带新鲜度守卫（已最新秒级跳过）；单次异常不杀线程，
   记入状态文件，下个周期自动重试。
5. 状态可观测：写 logs/cloud_scheduler.json（每次检查/运行结果），页面右侧与自检可见。
"""
import datetime
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict

from config.settings import LOG_DIR, PERSIST_DIR_SOURCE

logger = logging.getLogger(__name__)

PROGRESS_PATH = LOG_DIR / "pipeline_progress.json"
SCHEDULER_STATUS_PATH = LOG_DIR / "cloud_scheduler.json"
STALE_HEARTBEAT_SEC = 1800  # 心跳超过 30 分钟视为遗留状态

_LOCK = threading.Lock()
_STARTED = False
_THREAD = None
_STARTED_AT = None


# ============================================================
# 启用判定 / 配置
# ============================================================
def is_cloud() -> bool:
    """是否运行在云端持久卷环境。"""
    override = os.environ.get("CLOUD_AUTO_UPDATE", "").strip().lower()
    if override == "1":
        return True
    if override == "0":
        return False
    return str(PERSIST_DIR_SOURCE) == "/mnt/workspace"


def interval_seconds() -> float:
    """检查周期（秒），默认 15 分钟；环境变量 CLOUD_UPDATE_INTERVAL 可覆盖（分钟）。"""
    try:
        minutes = float(os.environ.get("CLOUD_UPDATE_INTERVAL", "15"))
        return max(60.0, minutes * 60.0)
    except (TypeError, ValueError):
        return 900.0


# ============================================================
# 进度文件读写（与 dashboard.app 共用同一路径，保证互斥）
# ============================================================
def _load_progress() -> Dict[str, Any]:
    try:
        if PROGRESS_PATH.exists():
            return json.loads(PROGRESS_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_progress(state: Dict[str, Any]) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        PROGRESS_PATH.write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:  # noqa: BLE001
        logger.warning("云端定时器写管线进度文件失败", exc_info=True)


def _save_status(**fields) -> None:
    """写定时器自身状态，便于观测「它是否真的在跑」。"""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        data = {
            "enabled": is_cloud(),
            "pid": os.getpid(),
            "started_at": _STARTED_AT,
            "interval_min": round(interval_seconds() / 60.0, 1),
            "last_check": datetime.datetime.now().isoformat(timespec="seconds"),
        }
        data.update(fields)
        SCHEDULER_STATUS_PATH.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:  # noqa: BLE001
        logger.warning("云端定时器写状态文件失败", exc_info=True)


def _is_stuck(state: Dict[str, Any]) -> bool:
    """判断进度文件是否为「上次运行遗留」（进程已换或心跳超时）。"""
    pid = state.get("pid")
    if pid is not None:
        try:
            return int(pid) != os.getpid()
        except (TypeError, ValueError):
            return True
    hb = state.get("last_heartbeat")
    if not hb:
        return True
    try:
        dt = datetime.datetime.fromisoformat(hb)
        return (datetime.datetime.now() - dt).total_seconds() > STALE_HEARTBEAT_SEC
    except Exception:  # noqa: BLE001
        return True


def _reap_stale() -> bool:
    state = _load_progress()
    if state.get("status") != "running" or not _is_stuck(state):
        return False
    state["status"] = "failed"
    state["error"] = "云端定时器清理遗留 running 状态（进程已换或心跳超时）"
    state["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    _save_progress(state)
    logger.warning("云端定时器清理遗留管线状态")
    return True


def _pipeline_running() -> bool:
    state = _load_progress()
    if state.get("status") != "running":
        return False
    if _is_stuck(state):
        _reap_stale()
        return False
    return True


# ============================================================
# 核心：单次检查 + 必要时跑一次完整管线
# ============================================================
class _ProgressHandler(logging.Handler):
    """把管线日志的关键进度回写到进度文件，供页面侧栏实时显示。"""

    def emit(self, record):
        try:
            state = _load_progress()
            if state.get("status") != "running":
                return
            msg = record.getMessage()
            state["current_step"] = msg[:160]
            state["last_heartbeat"] = datetime.datetime.now().isoformat(timespec="seconds")
            _save_progress(state)
        except Exception:  # noqa: BLE001
            pass


def _run_pipeline_once() -> str:
    """运行一次完整 daily_pipeline，并同步进度文件（与页面入口互斥）。"""
    now_iso = datetime.datetime.now().isoformat(timespec="seconds")
    _save_progress({
        "status": "running",
        "started_at": now_iso,
        "last_heartbeat": now_iso,
        "current_step": "云端定时器启动全站数据更新…",
        "error": None,
        "pid": os.getpid(),
        "source": "cloud_scheduler",
    })
    # 与 dashboard.app::_background_pipeline_run 一致：2vCPU 云端下把进程 nice 让出，
    # 避免定时器跑重管线时把 Streamlit 页面主线程饿死（用户感知为「卡死/登录慢」）。
    try:
        if hasattr(os, "nice"):
            os.nice(10)
    except Exception:  # noqa: BLE001
        pass
    handler = _ProgressHandler()
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        from data.daily_pipeline import main as run_pipeline
        run_pipeline()
        state = _load_progress()
        state["status"] = "done"
        state["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        state["current_step"] = "云端定时器更新完成"
        _save_progress(state)
        return "ok"
    except Exception as exc:  # noqa: BLE001
        logger.exception("云端定时器管线运行失败")
        state = _load_progress()
        state["status"] = "failed"
        state["error"] = str(exc)[:300]
        state["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        _save_progress(state)
        return f"error: {str(exc)[:160]}"
    finally:
        root.removeHandler(handler)


def tick(run_fn=None) -> str:
    """执行一次检查；落后且无其他管线在跑时才补跑。

    run_fn 仅供自检注入替身，默认调用 _run_pipeline_once。
    返回本次动作标记：already_current / pipeline_running / ok / error:... / disabled。
    """
    if not is_cloud():
        return "disabled"
    try:
        from data.daily_pipeline import latest_trading_day, data_is_current
        today = datetime.date.today().strftime("%Y-%m-%d")
        target = latest_trading_day(today)
    except Exception as exc:  # noqa: BLE001  检查阶段异常不抛出，下个周期自动重试
        logger.warning("云端定时器检查阶段异常: %s", exc)
        _save_status(result=f"check_error: {str(exc)[:120]}")
        return "check_error"
    if not target:
        _save_status(result="no_target", target="")
        return "no_target"

    # 先清理遗留状态，再看是否有本进程管线在跑
    _reap_stale()
    if _pipeline_running():
        _save_status(result="pipeline_running", target=target)
        return "pipeline_running"

    if data_is_current(target):
        _save_status(result="already_current", target=target, last_run=None)
        return "already_current"

    logger.info("云端定时器检测到判断类数据落后(target=%s)，自动补跑完整管线", target)
    _save_status(result="updating", target=target)
    result = (run_fn or _run_pipeline_once)()
    _save_status(result=result, target=target,
                 last_run=datetime.datetime.now().isoformat(timespec="seconds"))
    return result


# ============================================================
# 守护线程（进程级单例）
# ============================================================
def _loop():
    global _STARTED_AT
    _STARTED_AT = datetime.datetime.now().isoformat(timespec="seconds")
    _save_status(result="started")
    # 启动后先等一小段，避开登录时的启动任务；之后按固定周期检查
    time.sleep(min(90.0, interval_seconds()))
    while True:
        try:
            tick()
        except Exception:  # noqa: BLE001
            logger.exception("云端定时器单次检查异常（线程继续存活）")
            try:
                _save_status(result="tick_error")
            except Exception:  # noqa: BLE001
                pass
        time.sleep(interval_seconds())


def ensure_started() -> bool:
    """确保云端定时守护线程已启动（进程级单例，重复调用安全）。

    返回 True 表示本次调用启动了新线程；False 表示已启动或未在云端启用。
    """
    global _STARTED, _THREAD
    with _LOCK:
        if _STARTED:
            return False
        if not is_cloud():
            return False
        _STARTED = True
        _THREAD = threading.Thread(
            target=_loop, name="cloud-auto-update", daemon=True,
        )
        _THREAD.start()
        logger.info("云端常驻定时更新守护线程已启动（周期 %.0f 分钟）", interval_seconds() / 60.0)
        return True


def thread_alive() -> bool:
    return bool(_THREAD and _THREAD.is_alive())

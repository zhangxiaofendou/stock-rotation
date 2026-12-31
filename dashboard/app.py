"""
A股板块轮动分析系统 - P3看板层
==============================
Streamlit多页应用，侧边栏导航。
"""

import streamlit as st
import sys
import os
import time
import json
import threading
import datetime
import logging
import concurrent.futures
from typing import Dict, Any

# 确保项目根目录在 Python path 中
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd

from config.settings import LOG_DIR
from data.storage.sqlite_store import SQLiteStore
from config.logger import get_logger
from dashboard.components.data_source_badge import render_legend, render_src_badge

logger = get_logger(__name__)

# ============================================================
# 全局网络兜底超时（关键：防止登录后整页无限转圈）
# ------------------------------------------------------------
# 云端容器（ModelScope / Streamlit Cloud）访问外部数据源（同花顺 / 东方财富 /
# AkShare 等）时，若被墙或 DNS 不通，很多库（akshare 的 requests 调用）底层的
# socket 默认【没有超时】，会无限挂起。首页 ensure_universe() 拉行业清单、
# 默认页渲染拉行情都会卡死，表现就是「点登录后一直转」。
# 这里给所有 socket 操作一个 12 秒硬上限：任何没自带超时的联网调用都会在
# 12 秒内失败并走各处的降级逻辑（回退缓存 / 返回空），绝不阻断页面渲染。
# 注：数据库连接的 connect_timeout=5 已在 pg_store.connect() 单独设置，且查询
# 都很轻量，12s 上限不会误伤；此设置仅作最后防线。
import socket
socket.setdefaulttimeout(12)

# ============================================================
# 手动刷新：后台线程 + 进度轮询（避免 Streamlit 同步阻塞导致进程被杀）
# ============================================================
PIPELINE_PROGRESS_PATH = LOG_DIR / "pipeline_progress.json"

# 云端新部署时 logs/ 目录可能不存在，必须先创建，否则进度文件写入会静默失败
LOG_DIR.mkdir(parents=True, exist_ok=True)

# 云端常驻定时更新（2026-12-31 用户选方案 B）：进程级单例 daemon 线程，
# 仅 /mnt/workspace 云端环境启用；Streamlit 每次 rerun 重跑本脚本，靠模块级
# 守卫保证只启一个线程。不依赖用户打开页面或本机开机，云端自己把数据补到最新。
try:
    from data.cloud_scheduler import ensure_started as _ensure_cloud_scheduler
    _ensure_cloud_scheduler()
except Exception:  # noqa: BLE001  定时器失败绝不影响页面加载
    logger.warning("云端定时更新线程启动失败（不影响页面）", exc_info=True)


def _load_progress() -> Dict[str, Any]:
    try:
        if PIPELINE_PROGRESS_PATH.exists():
            return json.loads(PIPELINE_PROGRESS_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _save_progress(state: Dict[str, Any]):
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        PIPELINE_PROGRESS_PATH.write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:
        logger.exception("写入管线进度文件失败")


def _reap_stale_pipeline():
    """清理「重启/重建后被遗留的 running 状态」，避免三条触发入口被死锁挡住。

    后台管线是 daemon 线程：Studio 重建、Reboot、进程被杀都会让它凭空消失，
    而进度文件（落在持久卷）里 status 会永远停在 "running"。之后
    ``_maybe_auto_refresh_on_stale`` / ``_maybe_bootstrap_stock_hist`` /
    ``run_manual_data_update`` 全都因 "running" 直接 return，个股日线再也不会补齐，
    连用户手动点「刷新」都只回一句「正在运行中」。

    判定：进度文件记下启动进程号；当前进程号不同即认定为上次运行遗留（重建必换新进程）。
    旧文件没有 pid 时退回「心跳超过 30 分钟」判定，与侧栏卡死提示口径一致。
    """
    try:
        state = _load_progress()
        if state.get("status") != "running":
            return False
        pid = state.get("pid")
        stuck = False
        if pid is not None:
            try:
                stuck = int(pid) != os.getpid()
            except (TypeError, ValueError):
                stuck = True
        else:
            hb = state.get("last_heartbeat")
            if hb:
                try:
                    dt = datetime.datetime.fromisoformat(hb)
                    stuck = (datetime.datetime.now() - dt).total_seconds() > 1800
                except Exception:  # noqa: BLE001
                    stuck = True
            else:
                stuck = True
        if not stuck:
            return False
        state["status"] = "failed"
        state["error"] = "上次运行被重启中断（进程已不存在或心跳超时），已自动清理状态"
        state["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        _save_progress(state)
        logger.warning("清理遗留的 running 管线状态: %s", state["error"])
        return True
    except Exception:  # noqa: BLE001
        logger.warning("清理遗留管线状态失败", exc_info=True)
        return False


# 全局线程池：用于给联网调用套超时，避免云端网络慢/不通时卡死整个页面脚本
_TIMEOUT_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=2)


def _with_timeout(func, seconds: float = 8, default=None):
    """在线程中执行 func，超时（seconds 秒）则返回 default，避免联网阻塞主线程。"""
    fut = _TIMEOUT_EXECUTOR.submit(func)
    try:
        return fut.result(timeout=seconds)
    except Exception:
        return default


class _PipelineProgressHandler(logging.Handler):
    """把管线运行日志的最新一行写入进度文件，供前端轮询展示。"""

    def emit(self, record):
        try:
            state = _load_progress()
            if state.get("status") != "running":
                return
            msg = record.getMessage()[:300]
            state["current_step"] = msg
            state["last_heartbeat"] = datetime.datetime.now().isoformat()
            _save_progress(state)
            # 同步到通用运行状态（登录页也能看到进度）
            try:
                from dashboard.components.runtime_status import status_step
                status_step(msg)
            except Exception:
                pass
        except Exception:
            pass


def _lower_thread_priority():
    """降低当前进程的调度优先级（后台管线专用）。

    背景（2026-11-15）：CloudStudio 仅 2vCPU，后台管线（12 步：板块K线、90板块
    RS/Trend、全市场个股抓取、周期索引重建、分布快照等）CPU 密集，一跑起来
    Streamlit 页面请求就被饿死，用户感知为「全站卡死」。
    Linux（云端）下 os.nice(10) 让出调度优先级，页面交互可正常抢占 CPU；
    Windows/异常环境静默跳过。
    """
    try:
        if hasattr(os, "nice"):
            os.nice(10)
    except Exception:  # noqa: BLE001
        pass


def _background_pipeline_run():
    """后台线程入口：执行完整数据管线，实时更新进度文件。"""
    _lower_thread_priority()   # 低优先级跑管线，避免 2vCPU 下页面被饿死
    from dashboard.components.runtime_status import status_begin, status_end, status_step
    _pipe_t0 = time.time()   # 管线真实起始时刻，结束时记入登录耗时明细
    status_begin(
        "正在更新全站数据（14 个步骤）",
        steps=["板块行情", "基准指数", "RS/横截面指标", "价格趋势", "资金流",
               "板块组/镜像", "九宫格状态快照", "信号绩效账本", "新闻对账",
               "个股日线补齐", "周期索引重建", "分布快照重算", "板块生态预热",
               "底背离跟踪"],
        source="pipeline",
    )
    try:
        from dashboard.components.login_timing import record_pipeline
    except Exception:  # noqa: BLE001
        record_pipeline = None

    def _record_pipe(note):
        if record_pipeline is None:
            return
        try:
            record_pipeline(time.time() - _pipe_t0, note)
        except Exception:  # noqa: BLE001
            pass
    try:
        _save_progress({
            "status": "running",
            "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "last_heartbeat": datetime.datetime.now().isoformat(timespec="seconds"),
            "current_step": "管线启动中...",
            "error": None,
            "pid": os.getpid(),   # 供重启后识别「遗留的 running」状态
        })
        handler = _PipelineProgressHandler()
        logging.getLogger().addHandler(handler)  # 挂到 root，捕获所有子模块日志
        try:
            from data.daily_pipeline import main as run_pipeline
            run_pipeline()
            state = _load_progress()
            state["status"] = "done"
            state["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
            state["current_step"] = "管线执行完成"
            _save_progress(state)
            status_end("全部步骤完成")
            _record_pipe("13 步完成")
        finally:
            logging.getLogger().removeHandler(handler)
    except Exception as e:
        import traceback
        state = _load_progress()
        state["status"] = "failed"
        state["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        state["error"] = f"{e}\n{traceback.format_exc()[-1500:]}"
        _save_progress(state)
        status_end(f"失败：{e}", ok=False)
        _record_pipe("失败")


# ============================================================
# 数据状态与刷新
# ============================================================
@st.cache_data(ttl=3600, show_spinner=False)
def get_latest_source_date() -> str:
    """查询数据源最新交易日（取沪深300基准的最新日期）。

    返回空字符串表示查询失败，避免阻塞看板渲染。
    """
    def _do():
        from data.sources import get_data_source
        source = get_data_source()
        df = source.get_benchmark_hist(symbol="sh000300")
        if df is not None and not df.empty:
            for col in ["date", "日期"]:
                if col in df.columns:
                    latest = df[col].dropna().max()
                    return str(latest)[:10]
        return ""
    return _with_timeout(_do, seconds=8, default="")


@st.cache_data(ttl=60, show_spinner=False)
def get_local_data_status():
    """获取本地各数据类型的最新状态（缓存 60s，避免每次交互重查 SQLite）。

    返回:
        (latest_date: str, summary_df: pd.DataFrame)
    """
    store = SQLiteStore()
    fresh_df = store.get_freshness_report()

    latest_date = ""
    rows = []
    if fresh_df is not None and not fresh_df.empty:
        for dtype in fresh_df["data_type"].unique():
            sub = fresh_df[fresh_df["data_type"] == dtype]

            end_dates = sub["data_end_date"].dropna().astype(str).tolist()
            valid_ends = [
                d for d in end_dates
                if d and d.lower() not in ("nan", "none") and len(str(d)) == 10
            ]
            latest_end = max(valid_ends) if valid_ends else "—"

            last_update = sub["last_update"].dropna().max()
            total_records = sub["record_count"].sum()
            has_error = (sub["status"] == "error").any()

            if latest_end != "—" and (not latest_date or latest_end > latest_date):
                latest_date = latest_end

            rows.append({
                "数据类型": dtype,
                "最新数据日期": latest_end,
                "最后更新时间": str(last_update)[:19] if pd.notna(last_update) else "—",
                "记录数": int(total_records) if pd.notna(total_records) else "—",
                "状态": "异常" if has_error else "正常",
            })

    return latest_date, pd.DataFrame(rows)


# 内部 data_type -> 用户可读的来源中文名（标注在页面上的"数据来源"维度）
_SOURCE_LABELS = {
    "benchmark_hist": "基准指数(沪深300)",
    "indicators/rs": "RS相对强度",
    "indicators/trend": "趋势指标",
    "indicators/crowding": "拥挤度指标",
    "sector_hist": "板块行情K线",
    "sector_fund_flow": "板块资金流",
    "sector_divergence": "板块分化度",
    "signal_events": "信号事件",
}


@st.cache_data(ttl=120, show_spinner=False)
def get_source_date_summary() -> pd.DataFrame:
    """把内部 freshness 记录聚合成「用户可读的数据来源 + 最新日期 + 滞后天数」。

    返回 DataFrame: 来源 / 最新数据日期 / 滞后天数 / 状态。
    缺基准日期时滞后列显示「—」。
    """
    today = datetime.date.today()
    store = SQLiteStore()
    fresh_df = store.get_freshness_report()

    rows = []
    if fresh_df is not None and not fresh_df.empty:
        for dtype in fresh_df["data_type"].unique():
            label = _SOURCE_LABELS.get(dtype, dtype)
            sub = fresh_df[fresh_df["data_type"] == dtype]
            end_dates = [
                str(d)[:10] for d in sub["data_end_date"].dropna().astype(str).tolist()
                if str(d).lower() not in ("nan", "none") and len(str(d)) == 10
            ]
            latest_end = max(end_dates) if end_dates else "—"
            has_error = (sub["status"] == "error").any()
            lag = "—"
            if latest_end != "—":
                try:
                    lag_days = (today - datetime.date.fromisoformat(latest_end)).days
                    lag = f"{lag_days} 天前" if lag_days >= 0 else "未来"
                except Exception:
                    lag = "—"
            rows.append({
                "来源": label,
                "最新数据日期": latest_end,
                "滞后": lag,
                "状态": "异常" if has_error else "正常",
            })

    # 补充「行业清单(同花顺)」来源：它不在 freshness 表里，用探针单独标
    try:
        from data.health_probe import probe_ths
        p = probe_ths()
        list_ok = bool(p.get("list_ok"))
        rows.append({
            "来源": "行业清单(同花顺)",
            "最新数据日期": "实时" if list_ok else "不可达",
            "滞后": "0 天前" if list_ok else "—",
            "状态": "正常" if list_ok else "受限(反爬401)",
        })
    except Exception:
        rows.append({
            "来源": "行业清单(同花顺)",
            "最新数据日期": "—",
            "滞后": "—",
            "状态": "探测失败",
        })

    # 补充「持仓数据」来源：本地上传/云库，无新鲜度记录时单独标注
    try:
        from portfolio.holdings import load_holdings
        h = load_holdings()
        if h is not None and not h.empty:
            rows.append({
                "来源": "持仓数据",
                "最新数据日期": "已载入",
                "滞后": "0 天前",
                "状态": "正常",
            })
        else:
            rows.append({
                "来源": "持仓数据",
                "最新数据日期": "无",
                "滞后": "—",
                "状态": "空",
            })
    except Exception:
        rows.append({
            "来源": "持仓数据",
            "最新数据日期": "—",
            "滞后": "—",
            "状态": "读取失败",
        })

    return pd.DataFrame(rows)


def run_manual_data_update() -> tuple:
    """启动后台线程执行完整数据管线（非阻塞），返回 (started, message)。

    旧实现用 st.spinner 同步跑 5–10 分钟，Streamlit websocket 超时把脚本进程杀掉，
    导致资金流/板块组等后续步骤总是跑不到。改为后台线程 + 进度文件轮询，
    点击按钮立即返回，管线在后台跑，前端定时 rerun 读取进度。
    """
    _reap_stale_pipeline()   # 重建遗留的 running 不能把手动刷新也锁死
    state = _load_progress()
    if state.get("status") == "running":
        return False, "管线正在后台运行中，侧栏可见实时进度，请耐心等待（约 5–10 分钟）。"

    # 清除可能存在的旧进度文件，避免误判为仍在进行
    try:
        if PIPELINE_PROGRESS_PATH.exists():
            PIPELINE_PROGRESS_PATH.unlink()
    except Exception:
        pass

    t = threading.Thread(target=_background_pipeline_run, daemon=True)
    t.start()
    return True, "已启动完整数据管线（后台运行，约 5–10 分钟）。完成后页面会自动刷新；也可随时手动刷新查看进度。"


def _maybe_auto_refresh_on_stale():
    """Reboot/重部署后若本地数据落后，自动后台跑一次完整管线恢复最新。

    判定逻辑（**完全本地、不依赖被墙的数据源联网**）：
      1. 用本地交易日历求「最近一个收盘数据已可得的交易日」target
         （data.daily_pipeline.latest_trading_day，优先真实日历，回退 weekday）。
      2. 取本地 freshness 最新日期 local（get_local_data_status）。
      3. 若 local < target 或底层产物未达 target（data_is_current 为 False），
         说明数据过期 → 触发后台管线。

    分层更新（2026-11-24 用户要求）：只按「判断类数据」(板块行情/RS/趋势) 判过期；
    描述类个股数据（翻倍股榜单）的陈旧不在此触发，交给夜间定时任务分批补齐，
    避免每次登录都被描述性数据拖着跑全量管线。

    轻量重试：每次会话用「上次触发时间」做节流——若距上次触发已超 6 小时且
    数据仍过期，会再次触发（解决「只试一次就放弃」的问题）。侧栏显示实时进度。

    判定节流（2026-11-15 切页提速）：data_is_current 要扫 trend/rs 两目录约 180 个
    parquet 的日期列，get_local_data_status 还要查 SQLite——每次 rerun 都判定一遍
    是「切换页面慢」的固定大头。判定结果 10 分钟内不可能变化，会话级 10 分钟节流。
    """
    try:
        # 判定节流：10 分钟内不重复扫描（Reboot/新会话首次 rerun 必然正常判定）
        now_ts = time.time()
        last_check = st.session_state.get("_stale_check_at")
        if last_check is not None and (now_ts - float(last_check)) < 600:
            return
        st.session_state["_stale_check_at"] = now_ts

        # 0) 管线正在跑则不打扰
        progress = _load_progress()
        if progress.get("status") == "running":
            return

        # 1) 最近一个收盘已可得的交易日（本地日历，绝不联网）
        from data.daily_pipeline import latest_trading_day, data_is_current
        today = datetime.date.today().strftime("%Y-%m-%d")
        target = latest_trading_day(today)
        if not target:
            return

        # 2) 本地数据最新日期（板块K线/RS/趋势，随仓库镜像同步，通常总是最新）
        local, _ = get_local_data_status()

        # 3) 是否过期：本地落后 或 底层产物未达 target
        stale = (not local) or (local < target) or (not data_is_current(target))

        # 2026-11-24 分层更新（用户明确要求）：
        #   判断类（板块行情/RS/趋势/九宫格状态）旧 → 触发管线，保证做判断时数据最新；
        #   描述类（个股日线/翻倍股榜单）旧 → 不触发，交给夜间定时任务分批补齐。
        # 旧实现（2026-11-19 加的 3b）把个股落后也纳入过期判定——当时快照/账本依赖个股，
        # 但如今分布快照有独立保鲜(breadth_snapshot_auto_refresh)、账本页签已移除、
        # 翻倍股页已标注「个股数据整体滞后 X%」，不再需要靠登录管线补个股。
        # 保留这个判定会让每次登录都被描述性数据拖着跑全量管线（8 分钟），违背分层意图。

        if not stale:
            # 已是最新：清掉节流标记，便于未来真正落后时再触发
            st.session_state.pop("_auto_refresh_done", None)
            st.session_state.pop("_auto_refresh_at", None)
            return

        # 节流：距上次触发不足 6 小时则跳过（避免每次 rerun 都重触发）
        last_at = st.session_state.get("_auto_refresh_at")
        now_ts = time.time()
        if last_at is not None and (now_ts - float(last_at)) < 6 * 3600:
            return

        st.session_state["_auto_refresh_done"] = True
        st.session_state["_auto_refresh_at"] = now_ts
        logger.info(f"检测到判断类数据过期(local={local}, target={target})，"
                    f"自动触发后台管线刷新（描述类个股数据不参与此判定）")
        threading.Thread(target=_background_pipeline_run, daemon=True).start()
    except Exception:
        logger.warning("启动自动刷新判断失败", exc_info=True)


FULL_MARKET_MIN_STOCKS = 3000   # 全市场约 5659 只；低于此数视为覆盖不足


def _stock_hist_cached_count() -> int:
    """个股日线缓存里已有多少只（每个信号行业的前 5 只榜单依赖它）。"""
    try:
        from config.settings import PARQUET_DIR
        d = PARQUET_DIR / "stock_hist"
        if not d.is_dir():
            return 0
        return sum(1 for f in os.listdir(d) if f.endswith(".parquet"))
    except Exception:  # noqa: BLE001
        return 0


def _stock_hist_is_empty() -> bool:
    """兼容旧调用：缓存是否为空。"""
    return _stock_hist_cached_count() == 0


def _maybe_bootstrap_stock_hist():
    """个股日线覆盖不足时，自动跑一次后台管线补齐（10 分钟节流，持久标记）。

    背景（2026-11-08）：九宫格下方的「每个行业前 5 只翻倍股」榜单需要个股日线，
    而项目此前从未落盘过个股日线。这里复用后台管线（末尾含全市场个股抓取步骤），
    用户无需手动点按钮也能自动补上；覆盖足够后本函数自然不再触发。

    覆盖率判定：缓存少于 ``FULL_MARKET_MIN_STOCKS`` 只就补一次（不要求全空），
    因为 2026-11-08 把候选池从「信号行业成分股」扩成了全市场，旧版只抓了约 400 只。
    节流标记带版本号（v2），保证口径升级会重新触发一次。

    **为何是 10 分钟而不是 24 小时**（2026-11-08 晚修复）：全市场抓取要 4–8 分钟，
    期间若 Studio 重建 / Reboot 会直接杀掉后台线程；24h 硬节流会让「抓了一半」永久
    卡住不再重试。改为「只要覆盖仍不足就每 10 分钟再补一轮」，增量抓取会接着上次的
    进度走，直到覆盖达标后本函数自然不再触发。

    判定节流（2026-11-15 切页提速）：`_stock_hist_cached_count()` 要 listdir 整个
    stock_hist 目录（5600+ 文件），每次 rerun 都扫一遍是切页固定开销。覆盖数
    60 秒内不可能变化，会话级 60 秒节流（覆盖仍不足时 10 分钟触发节流不受影响）。
    """
    try:
        now_ts = time.time()
        last_check = st.session_state.get("_bootstrap_check_at")
        if last_check is not None and (now_ts - float(last_check)) < 60:
            return
        st.session_state["_bootstrap_check_at"] = now_ts

        _reap_stale_pipeline()
        if _load_progress().get("status") == "running":
            return
        if _stock_hist_cached_count() >= FULL_MARKET_MIN_STOCKS:
            return
        from config.settings import PERSIST_DIR
        marker = PERSIST_DIR / ".stock_hist_bootstrap_v2_at"
        try:
            if marker.exists() and (time.time() - marker.stat().st_mtime) < 600:
                return
        except Exception:  # noqa: BLE001
            pass
        try:
            marker.write_text(datetime.datetime.now().isoformat(timespec="seconds"))
        except Exception:  # noqa: BLE001
            pass
        logger.info("个股日线覆盖不足，自动触发一次后台管线补齐全市场（含个股抓取步骤）")
        threading.Thread(target=_background_pipeline_run, daemon=True).start()
    except Exception:  # noqa: BLE001
        logger.warning("个股日线自动补齐判断失败", exc_info=True)


@st.cache_resource
def ensure_universe():
    """看板启动时确保板块宇宙(同花顺行业)就绪，并刷新 SQLite 板块元数据。"""
    try:
        from data.sources import get_data_source
        from data.sector_universe import ensure_em_industry_map
        from data.storage.sqlite_store import SQLiteStore
        src = get_data_source()
        ensure_em_industry_map(src)
        SQLiteStore().ensure_sectors()
    except Exception as e:
        logger.warning(f"板块宇宙初始化失败: {e}")


@st.cache_data(ttl=300, show_spinner=False)
def get_run_observability() -> Dict[str, Any]:
    """汇总运行保障信息：最近一次管线运行、下次计划运行、双源校验状态。"""
    out: Dict[str, Any] = {
        "last_run": None,
        "next_run": "—",
        "dual_source": "未配置",
    }
    try:
        from data.storage.sqlite_store import SQLiteStore
        from data.market_calendar import TradeCalendar
        from datetime import datetime, timedelta
        sqlite = SQLiteStore()
        runs = sqlite.get_last_pipeline_runs(1)
        if runs:
            r = runs[0]
            out["last_run"] = {
                "status": r.get("status"),
                "finished_at": r.get("finished_at"),
                "target_date": r.get("target_date"),
                "error": r.get("error"),
                "steps": r.get("steps"),
            }
            # 双源校验状态从 steps 中解析
            steps = r.get("steps") or ""
            for seg in steps.split(";"):
                seg = seg.strip()
                if seg.startswith("双源校验:"):
                    out["dual_source"] = seg.split(":", 1)[1].strip()
        # 下次计划运行：下一个交易日（每日 22:00 自动更新 + 07:30 兜底）
        today = datetime.now().strftime("%Y-%m-%d")
        if sqlite.count_trade_calendar() > 0:
            nxt = TradeCalendar().next_trading_day(today, offset=1)
            if nxt:
                out["next_run"] = f"{nxt} 22:00"
    except Exception as e:
        logger.warning(f"运行保障信息读取失败: {e}")
    return out


def _render_pipeline_progress():
    """侧栏展示后台管线运行进度（轮询 + 自动刷新）。"""
    state = _load_progress()
    if not state:
        return
    status = state.get("status")

    if status == "running":
        step = state.get("current_step", "")
        st.info(f"⏳ **管线运行中**\n\n{step}")
        # 心跳超时（>30 分钟无更新）视为卡死
        stuck = False
        hb = state.get("last_heartbeat")
        if hb:
            try:
                dt = datetime.datetime.fromisoformat(hb)
                if (datetime.datetime.now() - dt).total_seconds() > 1800:
                    stuck = True
            except Exception:
                pass
        if stuck:
            st.error("⚠️ 管线超过 30 分钟无进度更新，可能已卡死。可重新点击「手动刷新全部数据」重试。")
        else:
            # 2026-11-23 切页提速：去掉 time.sleep(5)+st.rerun()——它会阻塞主线程
            # 并整页重跑，后台管线运行期间每次切页都被卡住。改由侧栏的
            # @st.fragment(run_every="5s") 独立定时刷新进度，主线程零阻塞。
            st.caption("每 5 秒自动刷新进度，请保持页面打开…")
    elif status == "done":
        st.success(f"✅ **管线已完成**（{state.get('finished_at', '')}）")
        st.info("页面缓存已刷新，可在各模块查看最新数据。")
        try:
            if PIPELINE_PROGRESS_PATH.exists():
                PIPELINE_PROGRESS_PATH.unlink()
            st.cache_data.clear()
        except Exception:
            pass
    elif status == "failed":
        st.error(f"❌ **管线运行失败**\n\n{state.get('error', '')[:800]}")
        try:
            if PIPELINE_PROGRESS_PATH.exists():
                PIPELINE_PROGRESS_PATH.unlink()
        except Exception:
            pass


@st.fragment(run_every="5s")
def _progress_fragment():
    """后台运行状态：每 5 秒独立刷新本组件，不阻塞主线程、不整页 rerun。

    2026-11-23 切页提速：原 render_runtime_status(auto_refresh=True) 内部
    time.sleep(5)+st.rerun() 会阻塞主线程并触发整页重跑，后台管线运行时
    （每天 22:00 起十几分钟）用户每次切页都被卡 5 秒。fragment 是 Streamlit
    官方的局部定时刷新机制，刷新范围限于本组件，与其它页面操作互不干扰。
    """
    try:
        from dashboard.components.runtime_status import render_runtime_status_fragment
        render_runtime_status_fragment()
    except Exception:  # noqa: BLE001
        pass


def _render_run_observability():
    """侧栏「运行保障」区块：最近运行 / 下次运行 / 失败原因 / 双源校验。"""
    st.markdown("### 🛠️ 运行保障")
    info = get_run_observability()

    last = info.get("last_run")
    if last:
        status = last.get("status")
        color = {"success": "🟢", "partial": "🟡", "failed": "🔴"}.get(status, "⚪")
        st.markdown(f"{color} **最近运行**：{last.get('finished_at') or '—'}")
        st.caption(f"目标交易日 {last.get('target_date') or '—'} ｜ 双源校验：{info.get('dual_source')}")
        if status == "failed" and last.get("error"):
            st.error(f"失败原因：{last['error'][:200]}")
        elif status == "partial":
            st.warning("部分步骤未完成，详见日志。")
    else:
        st.info("暂无管线运行记录")

    st.caption(f"📅 下次计划运行：{info.get('next_run')}")

    # 个股日线 / 周期索引覆盖：直接决定「每个行业前 5 只翻倍股」榜单能否出数据。
    # 云端持久卷与本地不互通、需从零抓取，把这个数字摆出来避免用户盲等。
    try:
        from config.settings import PARQUET_DIR
        from data.build_stock_hist import full_market_universe
        _n = _stock_hist_cached_count()
        _total = len(full_market_universe())
        _idx = (PARQUET_DIR / "cache" / "stock_cycles.parquet").exists()
        _ok = _n >= FULL_MARKET_MIN_STOCKS and _idx
        st.caption(
            f"📦 个股日线 **{_n}/{_total}** 只 · 周期索引 "
            f"{'✅ 已生成' if _idx else '⏳ 生成中'} "
            f"{'（榜单已就绪）' if _ok else '（后台增量补齐中，约 5–8 分钟）'}"
        )
    except Exception:  # noqa: BLE001
        pass


# ============================================================
# 数据源诊断 & 盘中实时行情条
# ============================================================
@st.cache_data(ttl=180, show_spinner=False)
def _probe_data_source() -> dict:
    """缓存 3 分钟的数据源连通性探针（解释为何行业数据滞后到 7.30）。"""
    def _do():
        from data.health_probe import probe_ths, verdict_ths
        p = probe_ths()
        p["_verdict"] = verdict_ths(p)
        return p
    try:
        return _with_timeout(_do, seconds=8, default={"_err": "数据源探针超时（>8s），已降级"})
    except Exception as e:  # noqa: BLE001
        return {"_err": str(e)}


@st.cache_data(ttl=180, show_spinner=False)
def _get_em_industry_count() -> int:
    """缓存板块宇宙可用行业数（避免每次交互都调 get_data_source().get_em_industry_list()）。"""
    try:
        from data.sources import get_data_source
        em_map = get_data_source().get_em_industry_list() or {}
        return len(em_map)
    except Exception:  # noqa: BLE001
        return 0


def render_data_source_health():
    """侧栏数据源诊断：一眼看清同花顺各接口是否可达、行业数据为何滞后。"""
    with st.sidebar.expander("🔧 数据源诊断（同花顺滞后排查）", expanded=True):
        render_src_badge("ths")
        try:
            p = _probe_data_source()
        except Exception as e:  # noqa: BLE001
            st.error(f"诊断异常: {e}")
            return
        if "_err" in p:
            st.error(f"诊断模块异常: {p['_err']}")
            return
        v = p.get("_verdict", "")
        if v.startswith("✅"):
            st.success(v)
        elif v.startswith("⚠️"):
            st.warning(v)
        else:
            st.error(v)
        st.caption(
            f"行业清单: {'✅' if p.get('list_ok') else '❌'}"
            f"（{p.get('list_count', 0)}个）"
            f" ｜ K线: {'✅' if p.get('kline_ok') else '❌'}"
            f" ｜ 实时: {'✅' if p.get('realtime_ok') else '❌'}"
        )
        if p.get("kline_date"):
            st.caption(f"抽样(半导体881121)最新K线 = {p['kline_date']}")
        if p.get("sample_name"):
            st.caption(f"抽样首个行业 = {p['sample_name']}")

        # 补充：实际可用于更新的行业数（含兜底，已缓存）
        cnt = _get_em_industry_count()
        if cnt:
            fallback_note = "（含静态兜底）" if not p.get("list_ok") else ""
            st.caption(f"当前板块宇宙可用行业数：{cnt}{fallback_note}")


def is_trading_now() -> bool:
    """判断当前是否为 A 股交易时段（周一至周五 9:30-11:30, 13:00-15:00）。"""
    import datetime
    now = datetime.datetime.now()
    if now.weekday() >= 5:
        return False
    t = now.time()
    m1 = datetime.time(9, 30) <= t <= datetime.time(11, 30)
    m2 = datetime.time(13, 0) <= t <= datetime.time(15, 0)
    return m1 or m2


REALTIME_INTERVAL = 20  # 秒


@st.cache_data(ttl=20, show_spinner=False)
def _fetch_realtime_quotes() -> list:
    """拉取盘中实时行情（腾讯指数/ETF 实时源）。失败回退同花顺静态兜底。

    同花顺实时行业接口被反爬（运行时返回 None/401），故实时行情条改用
    腾讯 qt.gtimg.cn（运行时直连可用），展示主要指数 + 行业 ETF 实时涨跌。
    """
    try:
        from data.sources.tencent_source import TencentRealtimeSource
        src = TencentRealtimeSource()
        quotes = src.get_realtime_quotes()
        if quotes:
            return quotes
    except Exception as e:  # noqa: BLE001
        logger.warning(f"腾讯实时行情拉取失败: {e}")
    # 回退：同花顺静态兜底（涨幅置 0）
    try:
        from data.sources import get_data_source
        src = get_data_source()
        if hasattr(src, "get_realtime_sector_quotes"):
            fb = src.get_realtime_sector_quotes() or []
            if fb:
                return fb
    except Exception as e:  # noqa: BLE001
        logger.warning(f"实时行情回退源也失败: {e}")
    return []


def _chip_html(name, pct, up):
    color = "#d4380d" if up else "#389e0d"  # 红涨绿跌（A 股惯例）
    bg = "#fff1f0" if up else "#f6ffed"
    return (
        f'<span style="display:inline-block; margin:3px 4px; padding:3px 8px; '
        f'border-radius:10px; background:{bg}; color:{color}; '
        f'font-size:13px; font-weight:600; border:1px solid {color};">'
        f'{name} {pct:+.2f}%</span>'
    )


def render_realtime_ticker(live: bool):
    """顶部盘中实时行情条。live=True 时由 main() 在渲染完整个页面后统一休眠重跑。"""
    quotes = _fetch_realtime_quotes()

    col_a, col_b = st.columns([4, 1])
    with col_a:
        st.markdown("#### 📈 盘中实时行情 · 腾讯（指数 / 行业 ETF）")
        render_src_badge("tencent")
    with col_b:
        if not quotes:
            st.caption("⚪ 实时源不可用")
        elif is_trading_now():
            st.caption("🔴 交易时段")
        else:
            st.caption("⚪ 已收盘")

    if not quotes:
        st.info("当前未取到实时行情（需同花顺源且网络可达；本沙箱网络受限时可能为空）。")
        return

    ups = [q for q in quotes if q["pct"] > 0]
    downs = [q for q in quotes if q["pct"] < 0]
    flat = len(quotes) - len(ups) - len(downs)
    st.caption(f"共 {len(quotes)} 个行业 ｜ 🔴上涨 {len(ups)} ｜ 🟢下跌 {len(downs)} ｜ ⚪平 {flat}")

    top_up = sorted(ups, key=lambda x: -x["pct"])[:24]
    top_down = sorted(downs, key=lambda x: x["pct"])[:24]
    chips = "".join(_chip_html(q["name"], q["pct"], True) for q in top_up)
    chips += "".join(_chip_html(q["name"], q["pct"], False) for q in top_down)
    st.markdown(
        f'<div style="overflow-x:auto; white-space:nowrap; padding:6px 0; '
        f'border-top:1px solid #eee; border-bottom:1px solid #eee;">{chips}</div>',
        unsafe_allow_html=True,
    )


@st.fragment
def _render_realtime_ticker_fragment(live: bool):
    """实时行情条自包含刷新：用 fragment 局部重跑，避免整页每 20s 重算拖慢所有交互。

    原实现在 main() 末尾 `time.sleep(20); st.rerun()` 整页重跑，导致一旦勾选「盘中实时刷新」，
    整个 app 每 20 秒从头执行一遍，用户点击被整页重跑节奏干扰，表现为「点一下转半天」。
    改为 fragment 后，只有行情条这一小块按 20s 局部刷新，主页面（含各业务 tab）保持静态。
    """
    render_realtime_ticker(live)
    if live:
        time.sleep(REALTIME_INTERVAL)
        st.rerun(scope="fragment")


def _startup_background_tasks(user: str) -> None:
    """登录后后台串行执行的启动任务（2026-11-15 优化）。

    原先这串网络/数据库重活在登录成功的同一次 rerun 里同步执行
    （镜像恢复≤30s + 种子包 + 宇宙初始化≤15s + 持仓行业补全≤10s），
    用户点登录后要等它们全跑完才看到页面——「登录转圈长」的主要来源。
    现在移到后台线程，页面立即渲染；各项独立 try/except，失败走各自
    原有兜底（自动刷新判定 / 回退缓存），不影响页面功能。

    2026-11-16：每步上报进度到 runtime_status.json，页面（含登录页）可显示
    「正在做什么 / 第几步 / 已跑多久」，把右上角的 Stop 转圈变成可读的进度条。
    同日：每步耗时记入 login_timing.json，登录成功后显示明细表。
    """
    from dashboard.components.runtime_status import status_begin, status_end, status_step
    from dashboard.components.login_timing import record, finish_startup
    _lower_thread_priority()
    status_begin(
        "正在准备数据（登录后自动执行）",
        steps=["恢复行情镜像", "恢复个股日线种子包", "初始化行业清单", "补全持仓行业"],
        source="startup",
    )

    # 每步耗时都记，失败也记（标注「失败」），try/finally 保证不漏。
    try:
        from data.storage.parquet_mirror import restore_parquet_from_mirror
        status_step("恢复行情镜像（最多 30 秒）", step_index=0)
        _t0 = time.time()
        try:
            _with_timeout(restore_parquet_from_mirror, seconds=30, default=None)
            _note = ""
        except Exception:
            _note = "失败"
            logger.warning("后台恢复 parquet 镜像失败（走原自动刷新逻辑）", exc_info=True)
        finally:
            record("恢复行情镜像", time.time() - _t0, _note)
    except Exception:
        logger.warning("后台镜像步骤计时失败", exc_info=True)

    try:
        from data.seed_stock_data import restore_seed_if_needed
        status_step("恢复个股日线种子包", step_index=1)
        _t0 = time.time()
        try:
            _seed = restore_seed_if_needed()
            _restored = int((_seed or {}).get("restored") or 0)
            _note = f"恢复 {_restored} 只" if _restored else "无需恢复"
            if _restored:
                logger.info("已从种子包恢复个股日线 %s 只", _restored)
        except Exception:
            _note = "失败"
            logger.warning("后台种子包恢复失败（不影响页面）", exc_info=True)
        finally:
            record("恢复个股日线种子包", time.time() - _t0, _note)
    except Exception:
        logger.warning("后台种子包步骤计时失败", exc_info=True)

    try:
        status_step("初始化行业清单（最多 15 秒）", step_index=2)
        _t0 = time.time()
        try:
            _with_timeout(ensure_universe, seconds=15, default=None)
            _note = ""
        except Exception:
            _note = "失败"
            logger.warning("后台宇宙初始化失败（各处回退缓存）", exc_info=True)
        finally:
            record("初始化行业清单", time.time() - _t0, _note)
    except Exception:
        logger.warning("后台行业清单步骤计时失败", exc_info=True)

    try:
        from dashboard.views.portfolio import autofill_missing_sectors
        status_step("补全持仓行业信息（最多 10 秒）", step_index=3)
        _t0 = time.time()
        try:
            _filled = _with_timeout(
                lambda: autofill_missing_sectors(user_id=user), seconds=10, default=0,
            )
            _note = f"补全 {_filled} 个" if _filled else "无需补全"
            if _filled:
                logger.info("后台已自动补全 %s 个持仓的行业信息", _filled)
        except Exception:
            _note = "失败"
            logger.warning("后台持仓行业补全失败", exc_info=True)
        finally:
            record("补全持仓行业", time.time() - _t0, _note)
    except Exception:
        logger.warning("后台持仓补全步骤计时失败", exc_info=True)

    # 新闻摘要自动保鲜（2026-11-19）：数据陈旧时后台抓一次，每天最多一次。
    # 抓取模块只在这里（后台任务）import，页面渲染路径零外网依赖（架构铁律）。
    try:
        from dashboard.components.news_auto_refresh import ensure_fresh
        _news = ensure_fresh()
        if _news.get("attempted"):
            logger.info("新闻摘要自动保鲜：%s（最新 %s）",
                        _news.get("reason"), _news.get("latest_date"))
    except Exception:
        logger.warning("新闻摘要自动保鲜失败（不影响页面）", exc_info=True)

    # 分布快照自动保鲜（2026-11-19）：live 快照缺失/陈旧时后台重算一次（约 75s，
    # 低优先级后台线程，不阻塞页面），每天最多一次。生成模块只在这里 import，
    # 页面渲染路径（breadth_snapshot/signal_perf）仍不 import 生成脚本（架构铁律）。
    _t0 = time.time()
    _note = ""
    try:
        from dashboard.components.breadth_snapshot_auto_refresh import ensure_fresh as _bs_fresh
        _bs = _bs_fresh()
        _note = _bs.get("reason") or ""
        if _bs.get("attempted"):
            logger.info("分布快照自动保鲜：%s", _note)
    except Exception:
        _note = "失败"
        logger.warning("分布快照自动保鲜失败（不影响页面）", exc_info=True)
    finally:
        record("刷新分布快照", time.time() - _t0, (_note or "")[:120])

    status_end("准备完成")
    finish_startup()


def main():
    """主入口"""
    # 页面配置
    st.set_page_config(
        page_title="A股板块轮动分析系统",
        page_icon="📊",
        layout="wide",
        initial_sidebar_state="expanded",
    )

    # 登录守卫：未登录只显示登录/注册界面，不渲染任何业务页面
    from auth import guard, logout_control, deploy_tag
    current_user = guard()
    if not current_user:
        return
    st.session_state["username"] = current_user

    # 登录后启动任务（2026-11-15 优化）：网络/数据库类重活全部后台化，页面立即渲染。
    # 每会话只触发一次；同步路径仅保留轻量快判断（种子包幂等标记、遗留状态清理、
    # 自动刷新判定、个股补齐判定——它们毫秒级且会自行起后台线程）。
    if not st.session_state.get("_startup_bg_done"):
        st.session_state["_startup_bg_done"] = True
        threading.Thread(
            target=_startup_background_tasks, args=(current_user,), daemon=True,
        ).start()

    # 重建会杀掉后台 daemon 线程，进度文件可能遗留 status="running"；
    # 先清掉，否则下面两个自动触发入口（以及用户手动刷新）全被死锁挡住。
    _reap_stale_pipeline()

    # Reboot/重部署后 Git seed 会覆盖本地最新 parquet，自动恢复到最新数据
    _maybe_auto_refresh_on_stale()

    # 个股日线覆盖不足：每 10 分钟补一轮直到全市场抓齐（榜单依赖）
    _maybe_bootstrap_stock_hist()

    # ================================================================
    # 侧边栏
    # ================================================================
    with st.sidebar:
        st.title("📊 板块轮动分析")

        # 导航（刷新保留、关页重置）—— 上移到侧边栏顶部，便于快速切换页面
        from dashboard.components.nav_state import persistent_radio
        page = persistent_radio(
            "page",
            # 2026-11-22 用户要求移除「策略研究」「盘后报告」页面
            # 2026-12-20 用户要求移除「板块生态观察」页面
            ["市场温度计", "板块轮动监控", "持仓管理", "底背离跟踪"],
            label="导航菜单",
            default="持仓管理",
        )

        # 页面访问埋点（2026-11-22）：每会话每页只记一次，避免 rerun 刷计数
        try:
            from dashboard.components.page_visit_tracker import record_visit as _pv
            _seen = st.session_state.setdefault("_pv_seen", set())
            if page not in _seen:
                _seen.add(page)
                _pv(page)
        except Exception:  # noqa: BLE001
            pass

        # 九宫格状态口径已固定为「并排对照」（2026-11-08 用户拍板移除切换器），
        # grid_version.get_grid_mode()/dual_mode() 恒返回 dual，无需任何控件。

        # 退出登录
        logout_control()

        # 一键全链路自检：出问题时点开即可拿到完整报告，无需逐项试错
        from auth import render_diagnostics_panel
        render_diagnostics_panel(in_sidebar=True)

        st.markdown("---")

        # 数据源诊断：为何刷新后行业数据仍滞后到 7.30（置顶 + 默认展开，确保一眼可见）
        render_data_source_health()

        st.markdown("---")

        # 数据状态与手动刷新
        st.markdown("### 📡 数据状态")
        render_src_badge("derived", base=["ths_kline", "em_flow"])

        # 运行状态进度条：用 fragment 每 5 秒自刷新（2026-11-23 切页提速）。
        # 旧版 render_runtime_status(auto_refresh=True) 内部 time.sleep(5)+st.rerun()
        # 会阻塞主线程并整页重跑——后台管线运行期间每次切页都被卡 5 秒。
        _progress_fragment()

        # 本次登录耗时明细（2026-11-16）：登录成功后显示每个任务各花了几秒。
        try:
            from dashboard.components.login_timing import render_login_timing
            render_login_timing(expanded=True)
        except Exception:  # noqa: BLE001
            pass

        source_date = get_latest_source_date()
        local_date, summary_df = get_local_data_status()

        col1, col2 = st.columns(2)
        with col1:
            st.caption("数据源最新交易日")
            st.markdown(f"**{source_date or '—'}**")
        with col2:
            st.caption("本地最新数据日期")
            st.markdown(f"**{local_date or '—'}**")

        # 手动刷新按钮
        if st.button("🔄 手动刷新全部数据", key="manual_refresh_data"):
            success, msg = run_manual_data_update()
            if success:
                st.success(msg)
            else:
                st.warning(msg)
            st.rerun()

        # 后台管线进度展示（运行中实时轮询，完成后自动刷新页面）
        _render_pipeline_progress()

        # 盘中实时刷新开关
        live_realtime = st.checkbox(
            "🔴 盘中实时刷新（每 20 秒）",
            value=False,
            help="开启后行情条在交易时段每 20 秒自动刷新；需同花顺源且网络可达。",
        )

        # 后台数据管线运行时不与实时刷新抢网络：自动暂停盘中实时刷新
        _pipeline_running = False
        try:
            _pipeline_running = _load_progress().get("status") == "running"
        except Exception:
            pass
        effective_live = live_realtime and not _pipeline_running

        # 各数据来源最新日期明细（用户可读维度，覆盖行情/指标/资金流/持仓/行业清单）
        try:
            src_summary = get_source_date_summary()
            if src_summary is not None and not src_summary.empty:
                st.markdown("##### 📅 各数据来源最新日期")
                st.dataframe(
                    src_summary,
                    hide_index=True,
                    use_container_width=True,
                    column_config={
                        "来源": st.column_config.TextColumn("来源", width="medium"),
                        "最新数据日期": st.column_config.TextColumn("最新数据日期"),
                        "滞后": st.column_config.TextColumn("滞后"),
                        "状态": st.column_config.TextColumn("状态"),
                    },
                )
            else:
                st.info("暂无数据新鲜度记录")
        except Exception:
            pass

        st.markdown("---")

        # 运行保障（可观测性）：最近运行 / 下次运行 / 失败原因 / 双源校验
        _render_run_observability()
        render_src_badge("derived", base=["history"])

        # 页面活跃度报告（2026-11-22）：哪些页面长期未使用，可据此精简
        try:
            from dashboard.components.page_visit_tracker import render_activity_report
            _known_pages = ["市场温度计", "板块轮动监控", "持仓管理", "底背离跟踪"]
            with st.expander("📅 页面活跃度（30 天未用会列出）", expanded=False):
                render_activity_report(_known_pages, threshold_days=30)
        except Exception:  # noqa: BLE001
            pass

        st.markdown("---")
        # 数据来源图例：解码界面各数据块的来源徽标
        render_legend()

        st.markdown("---")
        st.markdown("### 图例说明")
        st.markdown("🟢 ⑥弱转强、⑨底背离 — 买入信号")
        st.markdown("🟡 ③加速冲顶 — 持有不追")
        st.markdown("🟠 ①领涨减速、④强转弱 — 减仓信号")
        st.markdown("🔴 ⑦持续杀跌、⑧下跌中继 — 风险信号")
        st.markdown("⚪ ⑤中性震荡 — 观望")
        st.markdown("🟢 ②稳健上行 — 持有")

        st.markdown("---")
        st.caption(f"P3看板层 v1.0 ｜ 部署版本 {deploy_tag()}")
        # 存储后端提示：让「数据会不会丢」随时可见（显示真实连通性，不误导）
        try:
            from data.storage import pg_store as _pg
            _st = _pg.storage_status()
            if _st["safe"]:
                if _st.get("backend") == "persist-volume":
                    st.success(f"💾 持久卷已接管，数据重启不丢：{_st['detail']}")
                else:
                    st.success(f"💾 云数据库已连通，数据持久安全：{_st['detail']}")
            else:
                st.error(f"⚠️ 数据不安全：{_st['detail']}")
        except Exception:
            pass

    # ================================================================
    # 顶部盘中实时行情条
    # ================================================================
    _render_realtime_ticker_fragment(effective_live)

    # ================================================================
    # 页面路由
    # ================================================================
    if page == "市场温度计":
        from dashboard.views.market_temp import render
        render()
    elif page == "板块轮动监控":
        from dashboard.views.rotation import render
        render()
    elif page == "持仓管理":
        from dashboard.views.portfolio import render
        render()
    # 2026-12-20 用户要求移除「板块生态观察」（含「信号绩效」旧别名）页面入口
    elif page == "底背离跟踪":
        from dashboard.views.double_off import render
        render()

    # 盘中实时自动刷新已下放到 _render_realtime_ticker_fragment（fragment 局部重跑），
    # 主页面不再因实时刷新而整页重算，避免「点一下转半天」。


if __name__ == "__main__":
    main()

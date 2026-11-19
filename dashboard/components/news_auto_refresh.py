"""新闻摘要自动保鲜：让「新闻对账」数据不停在旧日期。

背景（2026-11-19 用户反馈）
---------------------------
页面截图显示「最新 2026-11-15」，而本地代码抓取正常（能拿到 11-19）。
根因是**云端持久卷那份摘要文件陈旧**：每日管线第 12 步偶尔没抓成功时，
页面就一直显示旧数据，用户无从刷新（页面渲染路径禁止 import 抓取模块）。

方案（符合架构铁律）
--------------------
- 抓取模块**只在后台任务**（app._startup_background_tasks）里 import，
  页面渲染路径（news_mapping）仍保持零外网依赖。
- 登录后后台检查：若摘要最新日期 < 今天（或文件缺失），就抓一次。
- 用持久标记控制频率：**每天最多自动抓一次**，避免每次登录/刷新都联网。
- 全容错：任何失败静默记录，绝不影响页面。

用法：由 app.py 后台任务调用 `ensure_fresh()`。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import threading
from pathlib import Path
from typing import Any, Dict

# 进程内锁：防止多个后台任务（多会话/AppTest）并发抓取互相覆盖。
# 央视接口偶发返回旧期，并发抓时最后写入的可能是旧的 → 必须串行化。
_LOCK = threading.Lock()

try:
    from config.settings import PERSIST_DIR
    _DIR = Path(str(PERSIST_DIR)) / "news_zwtx"
except Exception:  # noqa: BLE001
    _DIR = Path(".") / ".persist" / "news_zwtx"

DATA_FILE = _DIR / "zwtx_latest.json"
MARKER_FILE = _DIR / ".auto_refresh_marker.json"


def is_stale() -> bool:
    """数据是否陈旧：文件缺失 / 最新日期 < 今天 / 解析失败。"""
    if not DATA_FILE.exists():
        return True
    try:
        d = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        dates = [x.get("date") for x in (d.get("dates") or []) if x.get("date")]
        if not dates:
            return True
        latest = max(str(x) for x in dates)
        return latest < _dt.date.today().isoformat()
    except Exception:  # noqa: BLE001
        return True


def _ran_today() -> bool:
    """今天是否已自动抓过（持久标记，跨会话有效）。"""
    try:
        m = json.loads(MARKER_FILE.read_text(encoding="utf-8"))
        return str(m.get("date")) == _dt.date.today().isoformat()
    except Exception:  # noqa: BLE001
        return False


def _mark_ran(result: Dict[str, Any]) -> None:
    try:
        _DIR.mkdir(parents=True, exist_ok=True)
        MARKER_FILE.write_text(json.dumps({
            "date": _dt.date.today().isoformat(),
            "at": _dt.datetime.now().isoformat(timespec="seconds"),
            "latest_date": result.get("latest_date", ""),
            "ok": bool(result.get("ok")),
        }, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def ensure_fresh() -> Dict[str, Any]:
    """若数据陈旧且今天没自动抓过，就抓一次（后台线程调用）。

    返回 {"attempted": bool, "ok": bool, "latest_date": str, "reason": str}。
    """
    out = {"attempted": False, "ok": False, "latest_date": "", "reason": ""}
    # 用锁包住整个「检查 + 抓取 + 写标记」，避免多会话后台任务并发抓取时
    # 旧结果后写入覆盖新结果（央视接口偶发抖动返回旧期）。
    with _LOCK:
        try:
            if not is_stale():
                out["reason"] = "已是最新"
                return out
            if _ran_today():
                out["reason"] = "今天已自动抓过，跳过"
                return out
            # 抓取模块只在这里（后台任务）import，页面渲染路径不碰
            from data.fetch_zwtx_titles import refresh_live_titles
            out["attempted"] = True
            result = refresh_live_titles()
            out["ok"] = bool(result.get("ok"))
            out["latest_date"] = str(result.get("latest_date") or "")
            out["reason"] = result.get("error") or ("抓取成功" if out["ok"] else "抓取失败")
            _mark_ran(result)
            return out
        except Exception as e:  # noqa: BLE001
            out["reason"] = "%s: %s" % (type(e).__name__, str(e)[:200])
            return out


def _current_latest() -> str:
    """当前文件里的最新日期（供回退保护用）。"""
    try:
        d = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        dates = [str(x.get("date")) for x in (d.get("dates") or []) if x.get("date")]
        return max(dates) if dates else ""
    except Exception:  # noqa: BLE001
        return ""

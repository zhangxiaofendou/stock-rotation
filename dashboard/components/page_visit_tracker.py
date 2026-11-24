"""页面访问埋点：记录每个页面/页签的最后访问时间，供「长期未使用」识别。

背景（2026-11-22 用户问「识别哪些页面最近一个月没点进去过」）
--------------------------------------------------------------
排查确认项目此前**没有任何页面访问记录**：SQLite 18 张表无一张记录页面访问，
浏览器历史/服务端日志也拿不到。本模块从现在开始轻量埋点：
  - 每次进入页面（或切换页签）记一条最后访问时间到持久卷 JSON；
  - 侧栏报告显示各页面/页签「上次访问 / 距今天数」，超阈值高亮；
  - 攒够数据后可准确识别长期未使用的页面（默认 30 天）。

设计（与 news_auto_refresh / runtime_status 同构）：
  - 只写文件、不依赖 st.* 上下文以外的东西；报告渲染单独函数。
  - 原子写（.tmp + os.replace），全 try/except，失败绝不影响页面。
  - 会话内去重由调用方用 st.session_state 控制（同一会话同一页只记一次）。
  - 存储只保留每个页面/页签的 last_seen + 累计次数 + 首见时间，体积极小。

数据格式：
  {"version": 1, "items": {"市场温度计": {"last_seen": "...", "count": 5, "first_seen": "..."},
                            "板块生态观察/分布与形态": {...}}}
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Tuple

_LOCK = threading.Lock()

try:
    from config.settings import PERSIST_DIR
    _DIR = Path(str(PERSIST_DIR))
except Exception:  # noqa: BLE001
    _DIR = Path(".") / ".persist"

DATA_FILE = _DIR / "page_visits.json"


def _empty() -> Dict[str, Any]:
    return {"version": 1, "items": {}}


def _read() -> Dict[str, Any]:
    try:
        if not DATA_FILE.exists():
            return _empty()
        d = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or not isinstance(d.get("items"), dict):
            return _empty()
        return d
    except Exception:  # noqa: BLE001
        return _empty()


def _write(d: Dict[str, Any]) -> None:
    try:
        DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = DATA_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(str(tmp), str(DATA_FILE))
    except Exception:  # noqa: BLE001
        pass


def record_visit(name: str) -> bool:
    """记录一次页面/页签访问。name 如「市场温度计」或「板块生态观察/分布热力」。

    返回是否真的写入（去重由调用方控制，这里只更新时间与计数）。全容错。
    """
    name = str(name or "").strip()
    if not name:
        return False
    with _LOCK:
        try:
            d = _read()
            now = _dt.datetime.now().isoformat(timespec="seconds")
            item = d["items"].get(name) or {}
            item["count"] = int(item.get("count", 0)) + 1
            item["first_seen"] = item.get("first_seen") or now
            item["last_seen"] = now
            d["items"][name] = item
            _write(d)
            return True
        except Exception:  # noqa: BLE001
            return False


def last_seen(name: str) -> str:
    """返回某页面/页签的最后访问时间（ISO 秒），无记录返回空串。"""
    try:
        return str((_read()["items"].get(name) or {}).get("last_seen") or "")
    except Exception:  # noqa: BLE001
        return ""


def _days_since(iso: str) -> int:
    if not iso:
        return -1
    try:
        dt = _dt.datetime.fromisoformat(iso[:19])
        return max(0, (_dt.datetime.now() - dt).days)
    except Exception:  # noqa: BLE001
        return -1


def activity_report(known: List[str], threshold_days: int = 30) -> List[Dict[str, Any]]:
    """生成页面活跃度报告。

    known: 当前应用存在的所有页面/页签名（含页签用 "页面/页签" 形式）。
    返回按「距今天数降序」排列的列表，每项：
      {name, last_seen, days, count, status}  status: never/active/stale
    threshold_days 天没访问（或从未访问）判为 stale。
    """
    try:
        items = _read()["items"]
    except Exception:  # noqa: BLE001
        items = {}
    rows = []
    for name in known:
        it = items.get(name) or {}
        ls = str(it.get("last_seen") or "")
        days = _days_since(ls)
        if not ls or days < 0:
            status = "never"
        elif days >= threshold_days:
            status = "stale"
        else:
            status = "active"
        rows.append({
            "name": str(name),
            "last_seen": ls[:16].replace("T", " "),
            "days": days,
            "count": int(it.get("count", 0)),
            "status": status,
        })
    rows.sort(key=lambda r: (r["days"] if r["days"] >= 0 else 10 ** 6, r["name"]))
    return rows


def render_activity_report(known: List[str], threshold_days: int = 30) -> None:
    """在侧栏渲染「页面活跃度」报告（供 app.py 调用）。"""
    import streamlit as st
    rows = activity_report(known, threshold_days)
    stale = [r for r in rows if r["status"] in ("never", "stale")]
    if stale:
        st.markdown("### 📅 页面活跃度")
        st.caption(f"超过 {threshold_days} 天未使用（含从未使用）的页面：")
        for r in stale:
            if r["status"] == "never":
                st.markdown(f"⚪ **{r['name']}**：从未访问")
            else:
                st.markdown(f"🟡 **{r['name']}**：{r['days']} 天未访问（上次 {r['last_seen']}）")
    else:
        st.caption("📅 所有页面近期都在使用")


def reset_all() -> None:
    """清空访问记录（测试/用户重置用）。"""
    with _LOCK:
        _write(_empty())

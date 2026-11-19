"""分布快照自动保鲜：让「板块生态观察·分布热力」不再停在静态基线。

背景（2026-11-19 用户截图「自动更新」）
------------------------------------------
页面显示「数据快照 2026-11-04~2026-11-13 · 本次生成 2026-11-15 23:19」，
而底层个股日线已到 11-19。根因：**云端持久卷那份 live 快照缺失或陈旧**，
查表层（breadth_snapshot）就回退到随仓库发布的静态基线（11-13），
而页面渲染路径禁止 import 生成脚本，用户无从刷新。

方案（与 news_auto_refresh.py 同构，符合架构铁律）
--------------------------------------------------
- 生成模块**只在后台任务**（app._startup_background_tasks）里 import，
  页面渲染路径（breadth_snapshot / signal_perf）仍零外网依赖、不 import 生成脚本。
- 登录后后台检查：live 快照缺失 / 损坏 / generated_at 不是今天 → 后台重算一次。
- 持久标记控制频率：**每天最多重算一次**，避免每次登录都跑（重算要扫全市场个股日线）。
- 进程内锁防多会话并发重算（重算写同一文件，并发会互相覆盖）。
- 全容错：任何失败静默记录，绝不影响页面。

用法：由 app.py 后台任务调用 `ensure_fresh()`。
"""
from __future__ import annotations

import datetime as _dt
import json
import threading
from pathlib import Path
from typing import Any, Dict

# 进程内锁：防止多会话/AppTest 后台任务并发重算、互相覆盖同一快照文件。
_LOCK = threading.Lock()

try:
    from config.settings import PERSIST_DIR
    _DIR = Path(str(PERSIST_DIR))
except Exception:  # noqa: BLE001
    _DIR = Path(".") / ".persist"

DATA_FILE = _DIR / "breadth_snapshot.json"
MARKER_FILE = _DIR / ".breadth_autofresh_marker.json"


def _live_meta() -> Dict[str, Any]:
    """读 live 快照的 _meta；缺失/损坏返回空 dict。"""
    try:
        if not DATA_FILE.exists():
            return {}
        d = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or not d.get("sectors"):
            return {}
        return dict(d.get("_meta") or {})
    except Exception:  # noqa: BLE001
        return {}


def is_stale() -> bool:
    """live 快照是否陈旧：缺失 / 损坏 / 生成日不是今天。"""
    m = _live_meta()
    if not m:
        return True
    gen = str(m.get("generated_at") or "")[:10]
    if not gen:
        return True
    return gen < _dt.date.today().isoformat()


def _ran_today() -> bool:
    """今天是否已自动重算过（持久标记，跨会话有效）。"""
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
            "snapshot_end": result.get("end", ""),
            "ok": bool(result.get("ok")),
        }, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def ensure_fresh() -> Dict[str, Any]:
    """若 live 快照陈旧且今天没重算过，就后台重算一次。

    返回 {"attempted": bool, "ok": bool, "end": str, "reason": str}。
    """
    out: Dict[str, Any] = {"attempted": False, "ok": False, "end": "", "reason": ""}
    with _LOCK:
        try:
            if not is_stale():
                out["reason"] = "live 快照已是今天生成"
                return out
            if _ran_today():
                out["reason"] = "今天已自动重算过，跳过"
                return out
            # 生成模块只在这里（后台任务）import，页面渲染路径不碰
            from data.build_breadth_snapshot import refresh_live_snapshot
            out["attempted"] = True
            result = refresh_live_snapshot()
            out["ok"] = bool(result.get("ok"))
            out["end"] = str(result.get("end") or "")
            out["reason"] = result.get("error") or (
                "重算成功（至 %s）" % out["end"] if out["ok"] else "重算失败"
            )
            _mark_ran(result)
            return out
        except Exception as e:  # noqa: BLE001
            out["reason"] = "%s: %s" % (type(e).__name__, str(e)[:200])
            return out


def current_snapshot_end() -> str:
    """当前 live 快照的 snapshot_end（供页面/自检观察）。"""
    return str(_live_meta().get("snapshot_end") or "")

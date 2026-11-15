"""板块涨跌幅分布快照的只读查表层（惰性加载 + 全容错 + 每日自动刷新）。

数据源优先级（2026-11-15 每日自动更新改造）：
  1. 持久卷 ``PERSIST_DIR/breadth_snapshot.json`` —— 每日管线重算覆盖，重启保留；
  2. ``config/breadth_snapshot.json`` —— 随仓库发布的静态基线，云端首次部署兜底。

每日管线覆写持久卷文件后 mtime 变化，本模块按 mtime 自动失效缓存（无需重启页面）；
且比较 summary 日期，只接纳「日期不早于当前」的新快照，避免旧文件回灌。
**本模块不 import 生成脚本**（生成脚本依赖抓取/聚合，页面渲染路径不需要）。

设计铁律（离线查找维度）：
  - 文件缺失 / 损坏 / 结构不符 → 回退到次优数据源，全坏则返回 EMPTY，页面显示占位符。
  - 只读，不写任何主链路字段，不改动 sector_code 体系。
  - 如实暴露 _meta（快照日、覆盖缺口、免责声明），页面必须标注。
"""
import json
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
STATIC_PATH = PROJECT_ROOT / "config" / "breadth_snapshot.json"


def _live_path() -> Path:
    """动态快照路径（持久卷）；本地与云端同构。"""
    try:
        from config.settings import PERSIST_DIR
        return PERSIST_DIR / "breadth_snapshot.json"
    except Exception:  # noqa: BLE001
        return PROJECT_ROOT / ".persist" / "breadth_snapshot.json"


EMPTY = {"_meta": {}, "dates": [], "bin_labels": [], "market_median": [],
         "market_r2": [], "sectors": {}}

# 兼容旧自检：SNAPSHOT_PATH 仍指向静态基线（自检 patch 它测缺失降级）
SNAPSHOT_PATH = STATIC_PATH

# 缓存：(路径, mtime_ns, size) -> 已校验的 dict。每日文件变化即自动失效。
_CACHE = {}
_CACHE_KEY = None


def _validate(d) -> bool:
    if not isinstance(d, dict):
        return False
    required = ("_meta", "dates", "bin_labels", "sectors")
    if any(k not in d for k in required):
        return False
    if not isinstance(d["sectors"], dict) or not d["sectors"]:
        return False
    if len(d["dates"]) == 0 or len(d["bin_labels"]) == 0:
        return False
    n = len(d["dates"])
    for sec, s in d["sectors"].items():
        for key in ("median", "exc_median", "r2", "exc_r2", "p10", "p90"):
            if key in s and s[key] is not None and len(s[key]) != n:
                return False
        if "hist" in s and len(s["hist"]) != n:
            return False
    return True


def _read_valid(path: Path):
    """读单文件并校验结构；损坏返回 None。结果按文件指纹缓存。"""
    try:
        if not path.exists():
            return None
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
        if key in _CACHE:
            return _CACHE[key]
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not _validate(d):
            return None
        _CACHE[key] = d
        return d
    except Exception:  # noqa: BLE001 - 容错优先，绝不阻断页面
        return None


def _load() -> dict:
    """按优先级加载：动态快照（新）优先，静态基线回退。"""
    global _CACHE_KEY
    live = _read_valid(_live_path())
    static = _read_valid(STATIC_PATH)

    # 两份都在时取快照结束日更新的那份（防止旧动态文件回灌覆盖新基线）
    chosen = None
    if live is not None and static is not None:
        l_end = str((live.get("_meta") or {}).get("snapshot_end", ""))
        s_end = str((static.get("_meta") or {}).get("snapshot_end", ""))
        chosen = live if l_end >= s_end else static
    elif live is not None:
        chosen = live
    else:
        chosen = static

    _CACHE_KEY = chosen  # 供自检观察选用了哪份
    return chosen if chosen is not None else EMPTY


def active_source() -> str:
    """当前生效的数据源标记：'live' / 'static' / 'none'（供页面标注新鲜度）。"""
    d = _load()
    if not d or d is EMPTY:
        return "none"
    return "live" if d is _read_valid(_live_path()) else "static"


def available() -> bool:
    """快照是否可用。"""
    return bool(_load().get("sectors"))


def meta() -> dict:
    return dict(_load().get("_meta") or {})


def dates() -> list:
    return list(_load().get("dates") or [])


def bin_labels() -> list:
    return list(_load().get("bin_labels") or [])


def sector_codes() -> list:
    """按板块名称排序返回代码列表（描述性展示，不含强弱排序）。"""
    secs = _load().get("sectors") or {}
    return sorted(secs.keys(), key=lambda c: str(secs[c].get("name", c)))


def sector_name(code: str) -> str:
    s = (_load().get("sectors") or {}).get(str(code))
    return s.get("name", str(code)) if s else str(code)


def get_sector(code: str) -> dict:
    """返回单个板块的完整序列；未命中返回空 dict。"""
    return dict((_load().get("sectors") or {}).get(str(code)) or {})


def market_series() -> dict:
    d = _load()
    return {"median": list(d.get("market_median") or []),
            "r2": list(d.get("market_r2") or [])}


def clear_cache():
    """测试用：清空缓存（含文件指纹），强制下次重新读盘。"""
    _CACHE.clear()

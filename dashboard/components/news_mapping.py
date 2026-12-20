"""新闻 → 881 板块 → 九宫格状态 对账只读查表层。

铁律（与 breadth_snapshot 相同）：
  - 本模块为页面渲染路径，只读两类文件，禁止 import 抓取模块 data.fetch_zwtx_titles：
      1) config/news_sector_map.json           静态映射词表（随仓库发布）
      2) PERSIST_DIR/news_zwtx/zwtx_latest.json 每日管线抓取的朝闻天下摘要
  - 全容错：任何文件缺失/损坏返回 EMPTY，不抛异常、不阻断页面。

纯描述性：只做「新闻词 → 板块 → 当前状态」关联展示，不打分、不排序、不给买卖信号。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MAP_PATH = PROJECT_ROOT / "config" / "news_sector_map.json"
# 2026-12-20：随仓库发布的静态新闻兜底。央视网接口偶发只回旧期（如抓取时只拿到
# 11-14），live 文件就会「生成时间新、数据日期旧」。页面在 live 数据日期落后于
# 静态兜底时改用静态，保证每次登录看到的是最新完整数据。
NEWS_SEED_PATH = PROJECT_ROOT / "config" / "news_zwtx_seed.json"

# 缓存：(path, mtime_ns, size) -> dict。管线覆写后自动失效。
_CACHE: dict = {}

# 板块状态跨渲染缓存：calc_all_sectors_state 快照失效时会全量重算 90 板块
# （读 180 个 parquet，云端可达 10s+），Streamlit 每次 rerun 都进组件会重复算。
# 手工 TTL 缓存（不用 st.cache_data：自检 patch 与无 runtime 环境行为更可控）。
_STATES_CACHE: dict = {"rows": None, "at": 0.0}
_STATES_TTL = 1800  # 30 分钟；每日管线 22:00 刷新指标后最多 30 分钟内自动换新

EMPTY_MAP = {"_meta": {}, "words": {}}
EMPTY_TITLES = {"_meta": {}, "dates": []}


def _titles_path() -> Path:
    try:
        from config.settings import PERSIST_DIR
        return Path(str(PERSIST_DIR)) / "news_zwtx" / "zwtx_latest.json"
    except Exception:  # noqa: BLE001
        return PROJECT_ROOT / ".persist" / "news_zwtx" / "zwtx_latest.json"


def _read_valid(path: Path):
    try:
        if not path.exists():
            return None
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
        if key in _CACHE:
            return _CACHE[key]
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return None
        _CACHE[key] = d
        return d
    except Exception:  # noqa: BLE001
        return None


def load_news_map() -> dict:
    """静态映射词表 {word: [板块名,...]}；缺失/损坏返回 EMPTY_MAP。"""
    d = _read_valid(MAP_PATH)
    if not d or not isinstance(d.get("words"), dict):
        return EMPTY_MAP
    return d


def load_latest_titles() -> dict:
    """每日管线抓取的摘要文件；live 数据日期落后于静态兜底时用静态（2026-12-20）。

    live 缺失/损坏也退回静态兜底；两者都没有才返回 EMPTY_TITLES。
    """
    def _latest_date(d: dict) -> str:
        return max((day.get("date") or "" for day in (d or {}).get("dates") or []), default="")

    live = _read_valid(_titles_path())
    seed = _read_valid(NEWS_SEED_PATH)
    live_ok = bool(live) and isinstance(live.get("dates"), list)
    seed_ok = bool(seed) and isinstance(seed.get("dates"), list)
    if live_ok and seed_ok:
        return live if _latest_date(live) >= _latest_date(seed) else seed
    if live_ok:
        return live
    if seed_ok:
        return seed
    return EMPTY_TITLES


def titles_source() -> str:
    d = load_latest_titles()
    return "live" if d and d is not EMPTY_TITLES else "none"


def _sector_name_to_code() -> dict:
    """板块中文名 → 881code。读 em_industry_universe.json（{code: name}）。"""
    try:
        path = PROJECT_ROOT / "config" / "em_industry_universe.json"
        d = _read_valid(path) or {}
        return {str(v).strip(): str(k) for k, v in d.items()}
    except Exception:  # noqa: BLE001
        return {}


def _all_titles_text(titles: dict) -> tuple:
    """摘要文件 → (合并全文, 条目列表, 最新日期)。"""
    lines: list = []
    latest = ""
    for day in titles.get("dates") or []:
        if not latest:
            latest = day.get("date", "")
        for ep in day.get("episodes") or []:
            for item in ep.get("items") or []:
                if item:
                    lines.append(item)
    return ("\n".join(lines), lines, latest)


def match_text(text: str, words: dict, items: list | None = None) -> list:
    """在文本里做子串匹配 → [{word, sector_names, news: [...]}]，按词首现顺序。

    items：新闻条目列表（每条一句）。给定时，额外记录**包含该词的新闻原句**
    到 hit["news"]（2026-11-19 用户要求「把命中的新闻内容也放进来」）。
    不给 items 时行为与旧版完全一致（向后兼容自检与其它调用）。
    """
    hits: list = []
    seen_words: set = set()
    item_list = list(items or [])
    for word, sector_names in (words or {}).items():
        if not word or word not in text:
            continue
        if word in seen_words:
            continue
        seen_words.add(word)
        # 命中该词的新闻原句（全部返回；2026-12-20 去掉原5条上限，
        # 页面改在表格下方按板块完整展示，用户要求看到全部新闻内容）
        news = [s for s in item_list if word in s] if item_list else []
        hits.append({
            "word": word,
            "sector_names": list(sector_names or []),
            "news": news,
        })
    return hits


def _sector_states() -> dict:
    """全部板块当前九宫格状态 {sector_code: row_dict}。失败返回空 dict。

    复用 StateMachine.calc_all_sectors_state()（自带 state_snapshot 快照缓存，
    一致性校验：logic_version + 数据日期）。外层再套 30 分钟 TTL 缓存：
    快照失效后第一次全量重算较慢（云端 2vCPU 可达 10s+），之后 rerun 直接命中，
    且管线换新数据后最多 30 分钟自动失效重取。
    """
    import time as _time
    now = _time.time()
    if _STATES_CACHE["rows"] is not None and now - _STATES_CACHE["at"] < _STATES_TTL:
        return _STATES_CACHE["rows"]
    try:
        from model.state_machine import StateMachine
        sm = StateMachine()
        df = sm.calc_all_sectors_state()
        if df is None or df.empty:
            return {}
        out = {}
        for _, row in df.iterrows():
            out[str(row.get("sector_code"))] = {
                "state": (None if row.get("state") is None else str(row.get("state"))),
                "raw_state": (None if row.get("raw_state") is None else str(row.get("raw_state"))),
                "trend": (None if row.get("trend") is None else str(row.get("trend"))),
                "pending_days": row.get("pending_days"),
                "confirmed_days": row.get("confirmed_days"),
                "date": (None if row.get("date") is None else str(row.get("date"))),
            }
        _STATES_CACHE.update(rows=out, at=now)
        return out
    except Exception:  # noqa: BLE001
        return {}


def _named_companies(text: str) -> list:
    """在文本中匹配股票简称（len>=3，剔除 *ST 前缀后匹配），去重保序。

    返回 [{code, name, industry}]；industry 用 portfolio.industry_resolver 离线解析。
    """
    companies: list = []
    name2code = _sector_name_to_code()
    _code2name = {v: k for k, v in name2code.items()}
    try:
        from data.build_stock_hist import load_stock_names
        names = load_stock_names()
    except Exception:  # noqa: BLE001
        return []
    if not names:
        return []
    matched: list = []
    seen_codes: set = set()
    for code, name in names.items():
        short = name.replace("*ST", "").replace("ST", "") if name.startswith(("*ST", "ST")) else name
        if not short or len(short) < 3 or short not in text:
            continue
        if code in seen_codes:
            continue
        seen_codes.add(code)
        matched.append((code, name))
    if not matched:
        return []
    try:
        from portfolio.industry_resolver import resolve_stock_industry_batch
        ind_map = resolve_stock_industry_batch([c for c, _ in matched],
                                               online_fallback=False) or {}
    except Exception:  # noqa: BLE001
        ind_map = {}
    for code, name in matched[:30]:  # 防极端长文本刷屏，上限 30 只
        industry = ""
        ind = ind_map.get(code) if isinstance(ind_map, dict) else None
        if isinstance(ind, tuple) and len(ind) >= 2:
            # ind = (东财行业名, 881code)。展示优先 881 板块名（与九宫格口径一致）
            if ind[1]:
                industry = _code2name.get(str(ind[1]), str(ind[1]))
            elif ind[0]:
                industry = str(ind[0]) + "≈"
        elif isinstance(ind, str):
            industry = ind
        companies.append({"code": code, "name": name, "industry": industry})
    return companies


def build_recon(text: str | None = None) -> dict:
    """对账主入口。

    text=None：用每日管线抓到的最新朝闻天下摘要（全部条目合并）。
    text 传入：页面手动粘贴文本走同一链路（兜底 / 即时查询）。
    """
    if text:
        # 粘贴文本：换行优先；若无换行则按中文分号「；」拆（贴整段摘要的场景）
        import re as _re
        parts = [s.strip() for s in _re.split(r"[\n；;]", text) if s.strip()]
        merged, items, latest = text, parts, ""
        source = "pasted"
    else:
        titles = load_latest_titles()
        merged, items, latest = _all_titles_text(titles)
        source = "live" if merged else "none"

    result = {
        "source": source,
        "latest_date": latest,
        "items": items,
        "text_len": len(merged),
        "matched": [],
        "unmatched_words": [],
        "companies": [],
        "states_ok": False,
        "states_date": "",
    }
    if not merged:
        return result

    words = load_news_map().get("words") or {}
    hits = match_text(merged, words, items=items)   # items 用于带出命中新闻原句
    if not hits:
        return result

    name2code = _sector_name_to_code()
    states = _sector_states()
    result["states_ok"] = bool(states)
    if states:
        any_date = next(iter(states.values())).get("date")
        result["states_date"] = str(any_date or "")

    # 聚合：板块 → 命中词列表（一词多板块全列出；一板块多词合并）
    agg: dict = {}
    for h in hits:
        if not h["sector_names"]:
            result["unmatched_words"].append(h["word"])
            continue
        for sname in h["sector_names"]:
            code = name2code.get(sname)
            if code is None:
                # 映射表写了未知名（不该发生，自检守着），降级为未知板块展示
                key = "?" + sname
                row = agg.setdefault(key, {
                    "sector_code": "", "sector_name": sname, "words": [], "news": [],
                    "state": None, "raw_state": None, "trend": None,
                    "pending_days": None, "confirmed_days": None,
                })
            else:
                st = states.get(code) or {}
                row = agg.setdefault(code, {
                    "sector_code": code, "sector_name": sname, "words": [], "news": [],
                    "state": st.get("state"), "raw_state": st.get("raw_state"),
                    "trend": st.get("trend"),
                    "pending_days": st.get("pending_days"),
                    "confirmed_days": st.get("confirmed_days"),
                })
            if h["word"] not in row["words"]:
                row["words"].append(h["word"])
            # 累加命中该板块任一词的新闻原句（去重、保序）
            for n in h.get("news") or []:
                if n not in row["news"]:
                    row["news"].append(n)

    result["matched"] = list(agg.values())
    result["companies"] = _named_companies(merged)
    return result


def clear_cache() -> None:
    _CACHE.clear()
    _STATES_CACHE.update(rows=None, at=0.0)

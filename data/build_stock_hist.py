# -*- coding: utf-8 -*-
"""抓取个股日线并落 parquet，供「上一轮上涨周期涨幅」榜单使用。

背景（2026-11-08）：页面要展示「个股自己上一轮上涨周期涨幅 >100% 的前 5 只」。
个股日线此前从未落盘（``stock_hist/`` 为空），本项目只支持按需抓单只。
本模块提供**批量、增量、限时、绝不抛错**的抓取，挂在每日管线末尾跑。

用法::

    python -m data.build_stock_hist                    # 默认：买入/持有信号行业的成分股
    python -m data.build_stock_hist --all              # 全市场（约 5600 只，耗时长）
    python -m data.build_stock_hist --codes 600029,000001
    python -m data.build_stock_hist --max-codes 400 --workers 8 --budget 180

设计取舍：
  - **增量**：本地已有且已覆盖参考交易日（板块最新数据日）的个股直接跳过，
    多次运行逐步补全，不重复下载。
  - **限时**：单次最多花 ``budget`` 秒，超时即停（管线不允许被个股抓取拖死）。
  - **宽容**：任何单只失败只记日志，不影响整体；返回统计供管线展示。
  - **离线映射**：板块 → 成分股用仓库内 ``stock_industry_em.json``（个股→行业）
    × ``em_to_sw.json``（行业→881）反查，不依赖任何网络接口。
"""
import argparse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pandas as pd

from config.logger import get_logger
from config.settings import PERSIST_DIR, PARQUET_DIR
from data.storage.parquet_store import ParquetStore

logger = get_logger(__name__)

BUY_STATES = ("⑥弱转强", "⑨底背离")
HOLD_STATES = ("②稳健上行",)
SIGNAL_STATES = BUY_STATES + HOLD_STATES

_CN_TO_EN = {
    "日期": "date", "开盘": "open", "收盘": "close", "最高": "high",
    "最低": "low", "成交量": "volume", "成交额": "amount",
    "涨跌幅": "pct_change", "换手率": "turnover",
}
_CORE_COLS = ["date", "open", "high", "low", "close", "volume"]

NAMES_PATH = PERSIST_DIR / "stock_names.json"
CYCLE_INDEX_PATH = PARQUET_DIR / "cache" / "stock_cycles.parquet"


# ============================================================
# 离线映射：881 板块 → 成分股代码
# ============================================================
def _load_json(name: str) -> dict:
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "config", name)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取 {name} 失败: {e}")
        return {}


# 同花顺 881 行业名 → 申万二级名（仅用于申万映射里带「Ⅱ」或名称略有差异的板块）
# 这些别名经过 config/stock_industry_sw.json 实际二级名核对，不是猜的。
_SW_L2_ALIASES = {
    "IT服务": ["IT服务Ⅱ"],
    "游戏": ["游戏Ⅱ"],
    "军工电子": ["军工电子Ⅱ"],
    "其他电子": ["其他电子Ⅱ"],
    "轨交设备": ["轨交设备Ⅱ"],
    "燃气": ["燃气Ⅱ"],
    "白酒": ["白酒Ⅱ"],
    "旅游及酒店": ["旅游及景区", "酒店餐饮"],
    "汽车整车": ["乘用车", "商用车"],
    "油气开采及服务": ["油服工程"],
    "电子化学品": ["电子化学品Ⅱ"],
    "非金属材料": ["非金属材料Ⅱ"],
}


def _sw_l2_index() -> dict:
    """{申万二级名: [股票代码]}，来自随仓库发布的 stock_industry_sw.json。"""
    sw = _load_json("stock_industry_sw.json")
    out = {}
    for code, info in sw.items():
        n = str((info or {}).get("l2") or "").strip()
        if n:
            out.setdefault(n, []).append(str(code))
    return out


def offline_sector_components(sector_codes) -> dict:
    """反查 881 板块 → 成分股代码（纯离线，三路合并），返回 {881: [code, ...]}。

    合并来源（按可信度依次叠加，去重）：
      A. ``stock_industry_em.json``（个股→东财行业名）× ``em_to_sw.json``（名→881）
      B. 881 行业名 == 申万二级名（或加「Ⅱ」后缀 / 走 ``_SW_L2_ALIASES``）
      C. ``em_to_sw_industry.json`` 众数桥接，仅在二级置信度 ≥0.8 时采用
         （低置信桥接会把别的行业股票混进来，已设闸门）

    单路只覆盖 65/90，三路合并可达 80/90，别名补齐后 90/90。

    2026-11-15 用户要求：**只保留 A 股**——沪 B(900xxx)/深 B(200xxx)/北交所
    及三板（43/83/87/92 开头）等全部过滤，榜单口径统一为沪深 A 股。
    """
    want = {str(c) for c in sector_codes}
    out = {c: set() for c in want}
    if not want:
        return {}

    universe = _load_json("em_industry_universe.json")  # 881 -> 同花顺行业名
    stock_to_ind = _load_json("stock_industry_em.json")
    ind_to_881 = _load_json("em_to_sw.json")
    bridge = _load_json("em_to_sw_industry.json")
    l2index = _sw_l2_index()

    # A. 东财行业名 → 881
    for code, ind in stock_to_ind.items():
        c881 = str(ind_to_881.get(ind, ""))
        if c881 in want:
            out[c881].add(str(code))

    emnames = {}
    for name, c in ind_to_881.items():
        emnames.setdefault(str(c), []).append(name)

    # B/C 按 881 名匹配申万二级
    for c881 in want:
        nm = str(universe.get(c881) or "").strip()
        l2_candidates = []
        if nm in l2index:
            l2_candidates.append(nm)
        if (nm + "Ⅱ") in l2index:
            l2_candidates.append(nm + "Ⅱ")
        l2_candidates.extend(_SW_L2_ALIASES.get(nm, []))
        for l2 in set(l2_candidates):
            out[c881].update(l2index.get(l2, []))
        # C. 众数桥接（置信度闸门）
        for emn in emnames.get(c881, []):
            b = bridge.get(emn) or {}
            l2 = b.get("l2")
            try:
                conf = float(b.get("c2") or 0)
            except (TypeError, ValueError):
                conf = 0.0
            if l2 and conf >= 0.8:
                out[c881].update(l2index.get(str(l2), []))

    # 沪深 A 股白名单前缀（2026-11-15 用户要求：B 股/北交所/三板一律不要）
    return {c: sorted(v for v in codes if _is_a_share(v))
            for c, codes in out.items()}


# 沪 A 主板/科创 60xxxx；深 A 主板 000/001/002/003；创业板 300/301/302。
# 沪 B 900xxx、深 B 200xxx、北交所 43/83/87/92、三板 400/420 等一律排除。
A_SHARE_PREFIXES = ("600", "601", "603", "605", "688", "689",
                    "000", "001", "002", "003", "300", "301", "302")


def _is_a_share(code: str) -> bool:
    """判断是否沪深 A 股代码（6 位数字 + 白名单前缀）。"""
    c = str(code).strip()
    return len(c) == 6 and c.isdigit() and c[:3] in A_SHARE_PREFIXES


def full_market_universe() -> list:
    """全市场 A 股代码（两份随仓库发布的行业映射取并集，去重保序）。"""
    seen, out = set(), []
    for name in ("stock_industry_em.json", "stock_industry_sw.json"):
        for code in _load_json(name).keys():
            c = str(code)
            if c not in seen:
                seen.add(c)
                out.append(c)
    return out


def signal_sector_codes() -> list:
    """当前处于「买入/持有」信号的板块代码（⑥弱转强 / ⑨底背离 / ②稳健上行）。"""
    try:
        from data.storage.sqlite_store import SQLiteStore
        from model.state_machine import StateMachine
        df = StateMachine(ParquetStore(), SQLiteStore()).calc_all_sectors_state()
        if df is None or df.empty or "state" not in df.columns:
            return []
        return [str(c) for c in df[df["state"].isin(SIGNAL_STATES)]["sector_code"].tolist()]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取信号板块失败（个股抓取将跳过本次）: {e}")
        return []


def signal_sector_universe() -> list:
    """买入/持有信号行业的成分股代码（离线映射，去重保序）。"""
    sectors = signal_sector_codes()
    if not sectors:
        return []
    mapping = offline_sector_components(sectors)
    seen, out = set(), []
    for codes in mapping.values():
        for c in codes:
            if c not in seen:
                seen.add(c)
                out.append(c)
    return out


# ============================================================
# 参考交易日（用于增量判断）
# ============================================================
def reference_date() -> str:
    """本地板块行情的最新日期（YYYY-MM-DD）；取不到则空串（表示不跳过任何个股）。"""
    try:
        idx_dir = os.path.join(str(PARQUET_DIR), "index_hist")
        if not os.path.isdir(idx_dir):
            return ""
        files = [f for f in os.listdir(idx_dir)
                 if f.endswith(".parquet") and not f.startswith("benchmark_")]
        latest = ""
        # 2026-12-27 修复：不再只抽样前 8 个文件。当日仅 20/95 个板块 K 线更新到
        # 12-25，前 8 个恰好都是旧日 12-23 → reference_date 低估为 12-23，导致
        # 4913 只末日=12-23 的个股被判「已最新」跳过、个股补齐永远不触发。
        # 全量只读日期列（95 个小文件约 1s）取最大值，真实反映最新交易日。
        for f in files:
            try:
                df = pd.read_parquet(os.path.join(idx_dir, f), columns=["日期"])
            except Exception:
                try:
                    df = pd.read_parquet(os.path.join(idx_dir, f), columns=["date"])
                except Exception:
                    continue
            col = "日期" if "日期" in df.columns else ("date" if "date" in df.columns else None)
            if col is None or df.empty:
                continue
            v = str(df[col].max())[:10]
            latest = max(latest, v)
        return latest
    except Exception:  # noqa: BLE001
        return ""


_STOCK_STALE_CACHE = {}   # {(target, sample): (ts, result)}  进程内 5 分钟缓存


def stock_hist_is_stale(target: str = "", sample: int = 30, stale_ratio: float = 0.5,
                        force: bool = False) -> tuple:
    """抽样判断个股日线是否整体落后于目标交易日（只读、低成本）。

    背景（2026-11-19）：自动刷新判定此前只看 freshness 表里的板块K线日期
    （随仓库镜像同步，总是最新），掩盖了个股日线停在种子包旧日期的事实 →
    管线从不触发，快照/账本跟着旧。本函数把个股日线的新鲜度纳入判定。

    返回 ``(is_stale: bool, ratio: float)``：ratio = 抽样中「最新日期 < target」的比例。
    ratio >= stale_ratio 判为陈旧。target 为空时取 reference_date()。
    文件数不足 sample 时全量检查；无个股文件返回 (True, 1.0)（缺失即陈旧）。

    force=True 绕过 5 分钟缓存——补齐循环里每轮都更新了文件，必须重判新鲜度，
    否则缓存会让"刚补完"仍被当成陈旧（或反过来）。
    """
    try:
        target = str(target or reference_date() or "")[:10]
        # 进程内缓存 5 分钟：AppTest/多会话每次 rerun 都会调本函数，
        # 读 40 个 parquet 会显著拖慢页面（实测 8 页签自检 42s→109s）。
        # 陈旧判定结果 5 分钟内不会变化，缓存安全。
        ck = (target, sample, stale_ratio)
        if not force:
            cached = _STOCK_STALE_CACHE.get(ck)
            if cached and (time.time() - cached[0]) < 300:
                return cached[1]
        stock_dir = Path(PARQUET_DIR) / "stock_hist"
        files = list(stock_dir.glob("*.parquet")) if stock_dir.is_dir() else []
        if not files:
            return True, 1.0
        if not target:
            return False, 0.0  # 无法判定目标日时保守不触发（避免误刷）
        # 固定步长抽样，覆盖整个目录而非只看前几只（种子包按代码排序，
        # 前几只可能恰好都是同一批更新的）
        n = min(sample, len(files))
        step = max(1, len(files) // n)
        picks = files[::step][:n]
        behind = 0
        checked = 0
        for f in picks:
            try:
                df = pd.read_parquet(f, columns=["date"])
                if df.empty:
                    continue
                last = str(df["date"].max())[:10]
                checked += 1
                if last < target:
                    behind += 1
            except Exception:  # noqa: BLE001
                continue
        if checked == 0:
            return True, 1.0
        ratio = behind / checked
        result = (ratio >= stale_ratio, round(ratio, 3))
        _STOCK_STALE_CACHE[ck] = (time.time(), result)
        return result
    except Exception:  # noqa: BLE001
        return False, 0.0  # 判定失败保守不触发，绝不因自检逻辑阻断页面


def _normalize(df: pd.DataFrame) -> pd.DataFrame:
    """统一列名为英文并只保留核心列（上游可能返回中文列）。"""
    if df is None or df.empty:
        return df
    d = df.rename(columns={k: v for k, v in _CN_TO_EN.items() if k in df.columns}).copy()
    if "date" not in d.columns:
        return pd.DataFrame()
    d["date"] = d["date"].astype(str).str[:10]
    keep = [c for c in _CORE_COLS if c in d.columns]
    if "close" not in keep:
        return pd.DataFrame()
    d = d[keep].dropna(subset=["close"])
    d = d[d["close"] > 0].sort_values("date").drop_duplicates(subset=["date"], keep="last")
    return d.reset_index(drop=True)


def _existing_max_date(store: ParquetStore, code: str) -> str:
    """只读 date 列判断增量，避免全市场 5600 只时逐个读完整 OHLCV。"""
    try:
        path = os.path.join(str(PARQUET_DIR), "stock_hist", f"{code}.parquet")
        if not os.path.exists(path):
            return ""
        df = pd.read_parquet(path, columns=["date"])
        if df.empty:
            return ""
        return str(df["date"].max())[:10]
    except Exception:  # noqa: BLE001
        return ""


def _fetch_one(code: str, days: int) -> pd.DataFrame:
    from data.sources import get_data_source
    src = get_data_source()
    start = (pd.Timestamp.today() - pd.Timedelta(days=int(days) * 2)).strftime("%Y%m%d")
    end = pd.Timestamp.today().strftime("%Y%m%d")
    raw = src.get_stock_hist(str(code), start, end)
    return _normalize(raw)


def build_cycle_index() -> dict:
    """把全市场个股「上一轮上涨周期」预计算落盘，供页面秒级读取。

    逐只算 5600 个 ZigZag 约需 40–50 秒，放在后台管线/离线脚本里跑；
    页面只读 ``cache/stock_cycles.parquet`` 一个文件（毫秒级）。
    """
    from model.swing_cycle import find_last_up_cycle

    d = os.path.join(str(PARQUET_DIR), "stock_hist")
    files = [os.path.join(d, f) for f in os.listdir(d) if f.endswith(".parquet")] \
        if os.path.isdir(d) else []
    rows = []
    for f in files:
        try:
            df = pd.read_parquet(f, columns=["date", "close"]).dropna(subset=["close"])
            if df.empty:
                continue
            cyc = find_last_up_cycle(df["date"].tolist(), df["close"].tolist())
            if not cyc:
                continue
            rows.append({
                "code": os.path.basename(f).split(".")[0],
                "gain": float(cyc["gain"]),
                "start_date": str(cyc["start_date"])[:10],
                "end_date": str(cyc["end_date"])[:10],
                "start_price": float(cyc["start_price"]),
                "end_price": float(cyc["end_price"]),
                "ongoing": bool(cyc["ongoing"]),
                "latest_date": str(df["date"].max())[:10],
            })
        except Exception:  # noqa: BLE001
            continue
    try:
        os.makedirs(os.path.dirname(str(CYCLE_INDEX_PATH)), exist_ok=True)
        pd.DataFrame(rows).to_parquet(str(CYCLE_INDEX_PATH), index=False)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"写入周期索引失败: {e}")
        return {"rows": 0, "files": len(files), "ok": False}
    logger.info(f"周期索引已落盘：{len(rows)}/{len(files)} 只 → {CYCLE_INDEX_PATH}")
    _mark_cycle_index_built()   # 记录生成时刻，供按需重建判定
    return {"rows": len(rows), "files": len(files), "ok": True}


def cycle_index_stale(idx_path=None, stock_dir=None) -> bool:
    """判断周期索引是否需要（重新）生成。

    触发条件：
      * 索引文件不存在；或
      * 索引行数远少于个股缓存文件数（<90%）——典型场景是云端重启时种子包补齐了
        大量新股，但持久卷里残留一份旧索引（只含早期抓到的股票），导致页面扫描
        「已扫描 0/N」。此时旧索引已过期，必须重建/覆盖。

    默认读取全局 ``CYCLE_INDEX_PATH`` / 缓存目录；也可传入具体路径
    （``restore_seed_if_needed`` 在镜像目录里调用时使用）。
    """
    idx_p = CYCLE_INDEX_PATH if idx_path is None else idx_path
    if not idx_p.exists():
        return True
    try:
        if stock_dir is not None:
            files = sum(1 for _ in stock_dir.glob("*.parquet"))
        else:
            files = _cached_stock_count()
        if files <= 0:
            return True
        idx_rows = len(pd.read_parquet(str(idx_p)))
        return idx_rows < files * 0.9
    except Exception:  # noqa: BLE001
        return True


def cycle_index_needs_rebuild() -> bool:
    """判断周期索引是否需要重建（2026-11-19 按需重建优化）。

    与 ``cycle_index_stale`` 的区别：
      * cycle_index_stale 只看「行数 vs 文件数」，漏得掉「文件数没变但行情变了」；
      * 本函数用**时间判据**：只要任一某个股 parquet 的修改时间晚于索引
        生成时刻，就说明个股数据更新过 → 必须重建。

    判据实现：索引旁写一个 ``.built_at`` 标记文件（记录 build_cycle_index 完成时刻）。
    比较个股目录最新 mtime 与该标记；标记不存在（旧版本索引）时保守返回 True 重建一次。
    """
    marker = Path(str(CYCLE_INDEX_PATH) + ".built_at")
    if not CYCLE_INDEX_PATH.exists() or not marker.exists():
        return True   # 索引或标记不存在 → 保守重建
    try:
        built_at = float(marker.read_text(encoding="utf-8").strip())
    except Exception:  # noqa: BLE001
        return True
    d = Path(str(PARQUET_DIR)) / "stock_hist"
    if not d.is_dir():
        return False
    # 只要有一个文件的 mtime 晚于索引生成时刻（留 2 秒容差避开写入竞态），就需重建
    try:
        for f in d.glob("*.parquet"):
            if f.stat().st_mtime > built_at + 2:
                return True
    except Exception:  # noqa: BLE001
        return True
    return False


def _mark_cycle_index_built():
    """在周期索引落地后写完成时刻标记（供 cycle_index_needs_rebuild 判定）。"""
    try:
        marker = Path(str(CYCLE_INDEX_PATH) + ".built_at")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(str(time.time()), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _update_names(codes, workers: int = 4):
    """批量取股票名称并落盘（失败静默；名称仅用于展示）。

    用东财批量列表接口 ``ulist.np/get``（``get_realtime_sector_quotes`` 封装）：
    单只的 ``stock/get`` 接口多代码会返回空，不能用。
    """
    try:
        from data.sources.eastmoney_source import EastMoneyLiveSource, _secid_of_stock
        pairs = [(c, _secid_of_stock(c)) for c in codes]
        pairs = [(c, s) for c, s in pairs if s]
        if not pairs:
            return {}
        src = EastMoneyLiveSource()
        names = {}
        chunk = 200  # 东财批量接口单批上限
        for i in range(0, len(pairs), chunk):
            part = pairs[i:i + chunk]
            try:
                items = src.get_realtime_sector_quotes(secids=[s for _, s in part])
            except Exception:  # noqa: BLE001
                continue
            for item in items or []:
                c = str(item.get("code") or "")
                n = str(item.get("name") or "")
                if c and n:
                    names[c] = n
        if names:
            try:
                old = {}
                if os.path.exists(NAMES_PATH):
                    with open(NAMES_PATH, encoding="utf-8") as f:
                        old = json.load(f)
                old.update(names)
                os.makedirs(os.path.dirname(str(NAMES_PATH)), exist_ok=True)
                with open(NAMES_PATH, "w", encoding="utf-8") as f:
                    json.dump(old, f, ensure_ascii=False)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"写入股票名称失败（不影响抓取）: {e}")
        return names
    except Exception as e:  # noqa: BLE001
        logger.warning(f"获取股票名称失败（不影响抓取）: {e}")
        return {}


def load_stock_names() -> dict:
    """读取已缓存的股票名称 {code: name}；没有则空字典。"""
    try:
        if os.path.exists(NAMES_PATH):
            with open(NAMES_PATH, encoding="utf-8") as f:
                return {str(k): str(v) for k, v in json.load(f).items()}
    except Exception:  # noqa: BLE001
        pass
    return {}


# ============================================================
# 主流程
# ============================================================
def build(codes, days: int = 400, workers: int = 8, max_codes: int = None,
          budget: float = 180.0, fetch_names: bool = True) -> dict:
    """批量抓取个股日线，返回统计 ``{"candidates","ok","failed","skipped","elapsed"}``。"""
    started = time.time()
    codes = [str(c) for c in (codes or []) if str(c).strip()]
    codes = list(dict.fromkeys(codes))
    if max_codes:
        codes = codes[:int(max_codes)]

    stats = {"candidates": len(codes), "ok": 0, "failed": 0, "skipped": 0, "elapsed": 0.0}
    if not codes:
        return stats

    store = ParquetStore()
    ref = reference_date()
    # 2026-11-22 优化：预扫描要对 5600+ 只逐个读 parquet 的 date 列判断
    # 是否已最新（冷盘实测约 135s，占个股步骤 200s 的大头）。改为 8 线程
    # 并发读，只读不写、判定逻辑不变；STOCK_SCAN_WORKERS=1 可退回串行。
    try:
        scan_workers = max(1, min(32, int(os.environ.get("STOCK_SCAN_WORKERS", "8"))))
    except Exception:  # noqa: BLE001
        scan_workers = 8

    def _max_date(c):
        return c, _existing_max_date(store, c) if ref else ""

    if scan_workers <= 1:
        max_dates = dict(_max_date(c) for c in codes)
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=scan_workers) as ex:
            max_dates = dict(ex.map(_max_date, codes))

    todo = []
    for c in codes:
        if ref and max_dates.get(c, "") >= ref:
            stats["skipped"] += 1
            continue
        todo.append(c)

    # 2026-12-20：按落后程度排序——最旧的先抓。限时预算下（150s）优先补齐落后最多的股票，
    # 避免「轮到落后的已超时」导致部分个股永远停在旧日期（用户每次登录要看到最新）。
    if ref:
        todo.sort(key=lambda c: max_dates.get(c, ""))

    if not todo:
        stats["elapsed"] = round(time.time() - started, 1)
        return stats

    deadline = started + max(10.0, float(budget))

    def _merge_save(code: str, df: pd.DataFrame) -> None:
        """按日期增量追加，保留本地已有历史，避免兜底源 640 根覆盖 800 根历史
        或混用两个数据源造成口径断裂（2026-12-24 腾讯兜底引入）。
        """
        if "date" not in df.columns or df.empty:
            store.save_stock_hist(code, df)
            return
        local_end = _existing_max_date(store, code)
        new_end = str(df["date"].max())[:10]
        if not local_end or new_end <= local_end:
            # 本地无数据或新数据不比本地新 → 幂等不动
            if not local_end:
                store.save_stock_hist(code, df)
            return
        old = store.load_stock_hist(code)
        if old is None or old.empty or "date" not in old.columns:
            store.save_stock_hist(code, df)
            return
        old["date"] = old["date"].astype(str).str[:10]
        add = df[df["date"].astype(str).str[:10] > local_end].copy()
        if add.empty:
            return
        merged = pd.concat([old, add], ignore_index=True)
        merged = merged.sort_values("date").drop_duplicates(subset=["date"], keep="last")
        store.save_stock_hist(code, merged.reset_index(drop=True))

    def _work(code):
        try:
            df = _fetch_one(code, days)
            if df is None or df.empty or len(df) < 30:
                return code, 0
            _merge_save(code, df)
            return code, len(df)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"个股 {code} 日线抓取失败: {e}")
            return code, -1

    ok_codes = []
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex:
        futures = {ex.submit(_work, c): c for c in todo}
        for fut in as_completed(futures):
            if time.time() > deadline:
                for f in futures:
                    f.cancel()
                logger.info("个股日线抓取达到时间预算，剩余顺延到下次管线")
                break
            try:
                _code, n = fut.result()
            except Exception:  # noqa: BLE001
                stats["failed"] += 1
                continue
            if n > 0:
                stats["ok"] += 1
                ok_codes.append(_code)
            else:
                stats["failed"] += 1

    if fetch_names and ok_codes:
        _update_names(ok_codes, workers=workers)

    # 新抓到数据 → 刷新周期索引（页面只读索引，不在请求里逐只算 ZigZag）
    if stats["ok"]:
        try:
            stats["index"] = build_cycle_index()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"刷新周期索引失败（不影响抓取）: {e}")

    stats["elapsed"] = round(time.time() - started, 1)
    logger.info(f"个股日线抓取完成：候选 {stats['candidates']} / 新增 {stats['ok']} / "
                f"失败 {stats['failed']} / 跳过 {stats['skipped']} / {stats['elapsed']}s")
    return stats


def prioritized_universe() -> list:
    """全市场个股，但把「买入/持有」信号行业成分股排在前面。

    这样限时抓取的首轮就能覆盖当前页面要展示的行业，剩余代码在后续管线
    轮次里增量补齐；即使预算耗尽，页面也不会一片空白。
    """
    first = signal_sector_universe()
    seen = set(first)
    rest = [c for c in full_market_universe() if c not in seen]
    return first + rest


def _cached_stock_count() -> int:
    try:
        d = os.path.join(str(PARQUET_DIR), "stock_hist")
        return len([f for f in os.listdir(d) if f.endswith(".parquet")]) if os.path.isdir(d) else 0
    except Exception:  # noqa: BLE001
        return 0


def enrich_stock_hist(workers: int = 10, budget: float = None) -> dict:
    """管线入口：全市场个股日线增量抓取（限时、绝不抛错）。

    首次（缓存 < 1000 只）给 420s 预算一次抓大半，之后每轮 150s 增量补齐；
    实测 10 并发约 12 只/秒，5600 只首轮即可基本抓完。
    """
    try:
        codes = prioritized_universe()
        if not codes:
            logger.info("全市场股票清单为空，跳过个股日线任务")
            return {"candidates": 0, "ok": 0, "failed": 0, "skipped": 0, "elapsed": 0.0}
        if budget is None:
            budget = 420.0 if _cached_stock_count() < 1000 else 150.0
        return build(codes, workers=workers, budget=budget)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"个股日线任务失败（不影响主管线）: {e}")
        return {"candidates": 0, "ok": 0, "failed": 0, "skipped": 0, "elapsed": 0.0}


def fill_full_market(min_stocks: int = 3000, max_rounds: int = 8,
                     wall_clock: float = 1500.0) -> dict:
    """管线入口：覆盖不足时，在**同一次后台任务里循环**把全市场个股日线抓齐。

    为什么必须循环（2026-11-08 第三个卡点）：单次 ``enrich_stock_hist`` 有限时预算
    （首轮 420s、之后 150s），云端 2vCPU + 网络慢时一轮只能抓 1000~2000 只。
    原先靠 ``app._maybe_bootstrap_stock_hist`` 每 10 分钟再触发一轮，但那个触发点
    **只在页面会话执行 main() 时才会跑**——用户关掉页面，补齐就永远停在半路。
    这里把「补到达标」收进同一个后台线程，一次触发跑到底；日常已达标时仍只跑
    一轮增量（更新当日日线），不重复抓、不改变每日管线行为。

    返回 ``{"rounds","ok","failed","skipped","cached","done","reason","elapsed"}``。
    """
    started = time.time()
    stats = {"rounds": 0, "ok": 0, "failed": 0, "skipped": 0,
             "cached": _cached_stock_count(), "done": False, "reason": "", "elapsed": 0.0}

    def _accum(r):
        stats["ok"] += int(r.get("ok", 0))
        stats["failed"] += int(r.get("failed", 0))
        stats["skipped"] += int(r.get("skipped", 0))

    # 日常快路径：文件数够 **且** 数据新鲜 → 只跑一轮增量（不重复抓 5600 只）。
    # 2026-11-23 修复（关键）：此前只看「文件数量」判断覆盖达标——文件早够 5643 只，
    # 于是永远只跑一轮 150s 增量；但种子包里 2000+ 只停在 11-06，一轮只补到 371 只，
    # 其余 AkShare 断连失败被跳过 → 数据永远新旧混杂、翻倍股榜单日期对不上。
    # 现在加新鲜度判据：抽样落后占比 >= stale_ratio 判陈旧，陈旧就不要走快路径，
    # 落到下面的多轮循环继续补（受 max_rounds / wall_clock / 连续无新增约束）。
    # 2026-12-20：用户要求「每次登录都看到最新」——快路径的新鲜度判定收紧到
    # 2%（原默认50%会漏掉「少数个股落后」：24%落后被判新鲜、只跑一轮补不完）。
    # 只要 2% 以上个股落后就走多轮补齐；优先抓落后股（见 build() todo 排序）。
    STRICT_STALE_RATIO = 0.02
    coverage_ok = stats["cached"] >= min_stocks
    fresh_ok = False
    if coverage_ok:
        try:
            fresh_ok = not stock_hist_is_stale(force=True, stale_ratio=STRICT_STALE_RATIO)[0]
        except Exception:  # noqa: BLE001
            fresh_ok = False  # 判定失败保守走多轮补，不因异常跳过修复
    if coverage_ok and fresh_ok:
        _accum(enrich_stock_hist())
        stats["rounds"] = 1
        stats["cached"] = _cached_stock_count()
        stats["done"] = True
        stats["reason"] = "覆盖已达标且数据新鲜，执行常规增量"
        stats["elapsed"] = round(time.time() - started, 1)
        try:
            if cycle_index_needs_rebuild():
                logger.info("个股增量有更新，重建周期索引…")
                build_cycle_index()
            else:
                logger.info("个股增量无变化，跳过周期索引重建（省约 47s）")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"日常增量后重建周期索引失败（不影响抓取）: {e}")
        return stats
    if coverage_ok and not fresh_ok:
        logger.info("文件数达标但个股数据抽样落后，进入多轮补齐（新鲜度优先）")

    zero_rounds = 0
    for _ in range(max(1, int(max_rounds))):
        if time.time() - started > wall_clock:
            stats["reason"] = "达到总时长上限"
            break
        r = enrich_stock_hist()
        stats["rounds"] += 1
        _accum(r)
        stats["cached"] = _cached_stock_count()
        if cycle_index_stale():
            try:
                build_cycle_index()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"补建周期索引失败（不影响抓取）: {e}")
        # 2026-11-23：达标判据加新鲜度——数量够但数据旧不能算补齐。
        # force=True 绕过 5 分钟缓存，反映本轮刚补的结果。
        try:
            fresh = not stock_hist_is_stale(force=True, stale_ratio=STRICT_STALE_RATIO)[0]
        except Exception:  # noqa: BLE001
            fresh = False
        if stats["cached"] >= min_stocks and fresh and not cycle_index_stale():
            stats["done"] = True
            stats["reason"] = "全市场覆盖达标、数据新鲜且索引已生成"
            break
        zero_rounds = zero_rounds + 1 if int(r.get("ok", 0)) == 0 else 0
        if zero_rounds >= 2:
            stats["reason"] = "连续两轮无新增（网络/数据源受限），本轮停止"
            break
        time.sleep(5)
    else:
        stats["reason"] = "达到最大轮数"

    stats["elapsed"] = round(time.time() - started, 1)
    logger.info(f"全市场个股日线补齐：{stats['rounds']} 轮 / 新增 {stats['ok']} / "
                f"缓存 {stats['cached']} 只 / done={stats['done']} / {stats['reason']}")
    return stats


def enrich_for_signal_sectors(max_codes: int = 600, workers: int = 8,
                              budget: float = 150.0) -> dict:
    """兼容旧入口：现统一走全市场增量抓取。"""
    return enrich_stock_hist(workers=max(8, int(workers)), budget=budget)


def main():
    ap = argparse.ArgumentParser(description="抓取个股日线并落 parquet")
    ap.add_argument("--codes", default="", help="逗号分隔的股票代码；留空默认全市场（信号行业优先）")
    ap.add_argument("--signal-only", action="store_true", help="只抓买入/持有信号行业成分股")
    ap.add_argument("--index-only", action="store_true", help="不抓行情，只重算周期索引")
    ap.add_argument("--max-codes", type=int, default=0, help="本次最多抓多少只（0=不限）")
    ap.add_argument("--days", type=int, default=400, help="回溯自然日数（默认 400）")
    ap.add_argument("--workers", type=int, default=10, help="并发数（默认 10）")
    ap.add_argument("--budget", type=float, default=420.0, help="时间预算秒（默认 420）")
    args = ap.parse_args()

    if args.index_only:
        print(json.dumps(build_cycle_index(), ensure_ascii=False))
        return

    if args.codes.strip():
        codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    elif args.signal_only:
        codes = signal_sector_universe()
    else:
        codes = prioritized_universe()

    stats = build(codes, days=args.days, workers=args.workers,
                  max_codes=(args.max_codes or None), budget=args.budget)
    print(json.dumps(stats, ensure_ascii=False))


if __name__ == "__main__":
    main()

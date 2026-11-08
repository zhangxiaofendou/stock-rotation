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


def offline_sector_components(sector_codes) -> dict:
    """反查 881 板块 → 成分股代码（离线）。返回 {881: [code, ...]}。

    口径说明：``stock_industry_em.json`` 是「个股 → 行业名」，
    ``em_to_sw.json`` 是「行业名 → 881 代码」。两者交叉得到映射，
    覆盖以本地配置实际收录的行业为准（未收录的板块返回空列表，不报错）。
    """
    stock_to_ind = _load_json("stock_industry_em.json")
    ind_to_881 = _load_json("em_to_sw.json")
    want = {str(c) for c in sector_codes}
    out = {c: [] for c in want}
    for code, ind in stock_to_ind.items():
        c881 = str(ind_to_881.get(ind, ""))
        if c881 in want:
            out[c881].append(str(code))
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
        for f in files[:8]:  # 抽样足够：同一天更新的写盘
            try:
                df = pd.read_parquet(os.path.join(idx_dir, f), columns=["日期"])
            except Exception:
                try:
                    df = pd.read_parquet(os.path.join(idx_dir, f))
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
    try:
        df = store.load_stock_hist(code)
        if df is None or df.empty or "date" not in df.columns:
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
    todo = []
    for c in codes:
        if ref and _existing_max_date(store, c) >= ref:
            stats["skipped"] += 1
            continue
        todo.append(c)

    if not todo:
        stats["elapsed"] = round(time.time() - started, 1)
        return stats

    deadline = started + max(10.0, float(budget))

    def _work(code):
        try:
            df = _fetch_one(code, days)
            if df is None or df.empty or len(df) < 30:
                return code, 0
            store.save_stock_hist(code, df)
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

    stats["elapsed"] = round(time.time() - started, 1)
    logger.info(f"个股日线抓取完成：候选 {stats['candidates']} / 新增 {stats['ok']} / "
                f"失败 {stats['failed']} / 跳过 {stats['skipped']} / {stats['elapsed']}s")
    return stats


def enrich_for_signal_sectors(max_codes: int = 600, workers: int = 8,
                              budget: float = 150.0) -> dict:
    """管线入口：抓取「买入/持有」信号行业的成分股日线（限时、增量、绝不抛错）。"""
    try:
        codes = signal_sector_universe()
        if not codes:
            logger.info("无买入/持有信号行业成分股可抓，跳过个股日线任务")
            return {"candidates": 0, "ok": 0, "failed": 0, "skipped": 0, "elapsed": 0.0}
        return build(codes, max_codes=max_codes, workers=workers, budget=budget)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"个股日线任务失败（不影响主管线）: {e}")
        return {"candidates": 0, "ok": 0, "failed": 0, "skipped": 0, "elapsed": 0.0}


def main():
    ap = argparse.ArgumentParser(description="抓取个股日线并落 parquet")
    ap.add_argument("--codes", default="", help="逗号分隔的股票代码；留空按信号行业")
    ap.add_argument("--all", action="store_true", help="全市场（配置内全部股票）")
    ap.add_argument("--max-codes", type=int, default=0, help="本次最多抓多少只（0=不限）")
    ap.add_argument("--days", type=int, default=400, help="回溯自然日数（默认 400）")
    ap.add_argument("--workers", type=int, default=8, help="并发数（默认 8）")
    ap.add_argument("--budget", type=float, default=300.0, help="时间预算秒（默认 300）")
    args = ap.parse_args()

    if args.codes.strip():
        codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    elif args.all:
        codes = [str(c) for c in _load_json("stock_industry_em.json").keys()]
    else:
        codes = signal_sector_universe()

    stats = build(codes, days=args.days, workers=args.workers,
                  max_codes=(args.max_codes or None), budget=args.budget)
    print(json.dumps(stats, ensure_ascii=False))


if __name__ == "__main__":
    main()

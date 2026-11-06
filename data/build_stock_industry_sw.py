# -*- coding: utf-8 -*-
"""离线生成「个股代码 → 申万行业分类」映射（随仓库发布，App 运行时只读、绝不联网）。

用法（本地执行，需要 akshare）：
    python data/build_stock_industry_sw.py

产出：config/stock_industry_sw.json
    顶层 dict，键为 6 位股票代码，值为
        {"l1": 申万一级名, "l1c": "801xxx", "l2": 申万二级名, "l2c": "801xxx"}
    另含一个特殊键 "_meta"（生成时间 / 来源 / 成分快照日），查表时跳过下划线开头的键。

数据源与已知局限（重要）：
  - 申万官网分类接口 ak.stock_industry_clf_hist_sw() 走 www.swsresearch.com，
    在沙箱/云端实测 SSL 失败（印证 2026-08-01 弃用申万的判断），因此**不用它**。
  - 改用 akshare 的「指数成分反查」：
        index_realtime_sw(symbol='一级行业'/'二级行业')  -> 指数代码 + 名称
        index_component_sw(symbol=指数代码)              -> 该指数成分股
    这两个接口实测可用（akshare 1.18.64）。
  - 成分股是申万发布的**历史快照**（当前计入日期 2021-12-13），
    此后上市/调整分类的新股不会被收录，属已知局限；未收录时查表返回 None，页面显示占位。
  - 三级行业实时接口 index_realtime_sw('三级行业') 实测报 Length mismatch，暂不生成三级。

设计约束：本脚本**只在本地跑一次**，云端 App 只读 JSON。
不要把 sector_code 改成 801xxx —— 状态机/指标层绑定同花顺 881xxx。
"""
import json
import os
import sys
import time
import warnings
from datetime import datetime, timezone

warnings.filterwarnings("ignore")

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(_ROOT, "config", "stock_industry_sw.json")


def _load_akshare():
    try:
        import akshare as ak
        return ak
    except ImportError:
        print("ERROR: 本脚本需 akshare（仅本地生成时使用，App 运行时不依赖）", file=sys.stderr)
        raise


def _index_list(ak, level):
    """取申万一级/二级行业指数 [(代码, 名称)]，带重试。"""
    for attempt in range(3):
        try:
            df = ak.index_realtime_sw(symbol=level)
            if df is None or df.empty:
                raise ValueError("空表")
            return list(zip(df["指数代码"].astype(str), df["指数名称"].astype(str)))
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                print(f"  WARN 取{level}列表失败: {exc}", file=sys.stderr)
                return []
            time.sleep(1.5)
    return []


def _components(ak, code):
    """取某申万指数成分股代码集合，带重试；失败返回空集合。"""
    for attempt in range(3):
        try:
            df = ak.index_component_sw(symbol=code)
            if df is None or df.empty:
                return set()
            return set(df["证券代码"].astype(str).str.strip().str.zfill(6))
        except Exception:  # noqa: BLE001
            if attempt == 2:
                return set()
            time.sleep(1.0)
    return set()


def main():
    ak = _load_akshare()
    l1 = _index_list(ak, "一级行业")
    l2 = _index_list(ak, "二级行业")
    print(f"申万一级指数 {len(l1)} 个，二级指数 {len(l2)} 个")
    if not l1 and not l2:
        print("ERROR: 未取到任何指数列表，终止（不写文件）", file=sys.stderr)
        sys.exit(1)

    data = {}
    snapshot_dates = set()

    def put(codes, field_name, field_code, name, idx_code):
        nonlocal snapshot_dates
        for c in codes:
            row = data.setdefault(c, {"l1": None, "l1c": None,
                                     "l2": None, "l2c": None})
            row[field_name] = name
            row[field_code] = idx_code

    t0 = time.time()
    for i, (code, name) in enumerate(l1, 1):
        cs = _components(ak, code)
        put(cs, "l1", "l1c", name, code)
        if i % 10 == 0 or i == len(l1):
            print(f"  一级 {i}/{len(l1)}  累计个股 {len(data)}")
    for i, (code, name) in enumerate(l2, 1):
        cs = _components(ak, code)
        put(cs, "l2", "l2c", name, code)
        if i % 20 == 0 or i == len(l2):
            print(f"  二级 {i}/{len(l2)}  累计个股 {len(data)}")

    elapsed = time.time() - t0
    stocks = {k: v for k, v in data.items() if not k.startswith("_")}
    both = sum(1 for v in stocks.values() if v["l1"] and v["l2"])
    only1 = sum(1 for v in stocks.values() if v["l1"] and not v["l2"])
    only2 = sum(1 for v in stocks.values() if v["l2"] and not v["l1"])

    # 与东财离线包对比覆盖率
    em_path = os.path.join(_ROOT, "config", "stock_industry_em.json")
    em_codes = set()
    if os.path.exists(em_path):
        with open(em_path, "r", encoding="utf-8") as f:
            em_codes = {str(k).strip().zfill(6) for k in json.load(f)}
    covered = len(set(stocks) & em_codes)

    stocks["_meta"] = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "source": "akshare index_realtime_sw + index_component_sw (offline build)",
        "akshare_version": getattr(ak, "__version__", "unknown"),
        "component_snapshot_note": "申万指数成分快照，计入日期见各指数（当前为 2021-12-13）；此后新股未收录",
        "l1_index_count": len(l1), "l2_index_count": len(l2),
        "stock_count": len(stocks) - 1,
        "coverage_vs_em": f"{covered}/{len(em_codes)}" if em_codes else "n/a",
        "build_seconds": round(elapsed, 1),
    }

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(stocks, f, ensure_ascii=False, separators=(",", ":"))
    print(f"\n写入 {OUT}")
    print(f"  个股 {len(stocks)-1} 只 | 一级+二级齐全 {both} | 仅一级 {only1} | 仅二级 {only2}")
    print(f"  覆盖东财包 {covered}/{len(em_codes)} ({covered/max(len(em_codes),1)*100:.1f}%)")
    print(f"  耗时 {elapsed:.1f}s")
    sample = stocks.get("300459")
    print(f"  校验 300459 汤姆猫 -> {sample}")


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""每日种子包保鲜（2026-12-22，供 21:00 自动化任务调用）。

背景：每日 21:00 管线只更新本地个股 parquet，种子包（随仓库发布、云端首次恢复用）
不会自动重建 → 长期停在旧日期（如 12-18），新部署恢复后个股就停在旧日。

本脚本做两件事：
  1. 扫描本地全市场个股末日的**众数**（真实最新交易日，避免抽样最大值被少数新数据误导）
  2. 仅当众数 > 种子包 manifest 的 data_end 时重建种子包；否则跳过（幂等，避免每天
     产生无意义的 15MB git 提交）

输出（供自动化/调用方判断是否需要推送仓库）：
  - 打印 NEED_PUSH=1 / NEED_PUSH=0
  - 退出码恒 0（失败只记日志，不影响主管线）

用法：
  python -m data.refresh_seed_daily
"""
import sys
import json
from pathlib import Path
from collections import Counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.settings import PARQUET_DIR  # noqa: E402
from data.seed_stock_data import (  # noqa: E402
    build_seed_zip, _iter_seed_parts, _seed_manifest,
)


def market_data_end():
    """本地全市场个股末日的众数 = 真实最新交易日（多数股票都到那天）。"""
    files = sorted((Path(PARQUET_DIR) / "stock_hist").glob("*.parquet"))
    ends = []
    for f in files:
        try:
            import pandas as pd
            d = pd.read_parquet(f, columns=["date"])
            if not d.empty:
                ends.append(str(d["date"].max())[:10])
        except Exception:  # noqa: BLE001
            continue
    if not ends:
        return ""
    return Counter(ends).most_common(1)[0][0]


def main():
    try:
        parts = _iter_seed_parts()
        cur = _seed_manifest(parts) if parts else {}
        seed_end = str(cur.get("data_end") or "")
        market_end = market_data_end()
        print(f"种子包末日={seed_end or '无'} 本地市场末日={market_end or '无'}")
        if not market_end or (seed_end and market_end <= seed_end):
            print("NEED_PUSH=0  种子包已是最新，跳过重建")
            return 0
        r = build_seed_zip()
        print(f"种子包已重建: {r['stocks']}只 data_end={r['data_end']} "
              f"parts={len(r['parts'])} MB={round(r['bytes'] / 1024 / 1024, 2)}")
        print(f"NEED_PUSH=1  data_end={r['data_end']}")
    except Exception as e:  # noqa: BLE001
        print(f"种子包刷新失败(不影响主管线): {type(e).__name__}: {str(e)[:120]}")
        print("NEED_PUSH=0")
    return 0


if __name__ == "__main__":
    sys.exit(main())

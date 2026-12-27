# -*- coding: utf-8 -*-
"""守住「东财断连 + 同花顺个股 502 时，腾讯 qfq 兜底补齐个股日线」这条修复。

2026-12-27：东财行情全线 RemoteDisconnected、同花顺个股 last800.js 间歇 502/403，
双层同时失效导致 4913 只个股停在 12-23，而判断类数据已到 12-25，底背离页出现
「九宫格截至 12-25 / 个股走势停在 12-23」的日期割裂。修复 = THSDataSource 加
腾讯 qfq 兜底 + build_stock_hist 按日期增量合并（不截断历史/不混用数据源口径）。
"""
import sys
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {detail}")


def main():
    from data.sources.ths_source import THSDataSource, _KLINE_EN, _CN_COLS
    from data.build_stock_hist import _normalize

    src = THSDataSource()
    check("_tencent_kline 方法存在", hasattr(src, "_tencent_kline"))

    # 真实兜底抓取：腾讯/新浪任一源可用即过（单一源限流不应导致假 FAIL）
    import time
    def _try(fn):
        for _ in range(3):
            d = fn("300959")
            if d is not None and not d.empty:
                return d
            time.sleep(1)
        return None
    df = _try(src._tencent_kline) or _try(src._sina_kline)
    src_name = "腾讯" if _try(src._tencent_kline) is not None else "新浪"
    check("兜底源(腾讯/新浪)返回非空", df is not None and not df.empty)
    check("列名与同花顺 _ths_kline 一致", df is not None and list(df.columns) == list(_CN_COLS.values()))
    check("日期格式 YYYY-MM-DD 无残缺",
          bool(df is not None and df["日期"].astype(str).str.match(r"^\d{4}-\d{2}-\d{2}$").all()),
          str(df["日期"].tail(3).tolist()) if df is not None else "")
    check("末日到最新交易日 2026-12-25",
          bool(df is not None and str(df["日期"].max())[:10] >= "2026-12-25"),
          str(df["日期"].max()) if df is not None else "")
    check("成交量单位=股(>1e6)",
          bool(df is not None and float(df["成交量"].iloc[-1]) > 1e6),
          str(df["成交量"].iloc[-1]) if df is not None else "")
    check("收盘价与同花顺口径一致(12-23=69.55)",
          bool(df is not None and abs(float(df.loc[df["日期"] == "2026-12-23", "收盘"].iloc[0]) - 69.55) < 0.02))

    # _normalize 后核心列齐备（build_stock_hist 会用）
    norm = _normalize(df)
    check("_normalize 输出英文核心列",
          list(norm.columns) == ["date", "open", "high", "low", "close", "volume"],
          str(norm.columns.tolist()))
    check("_normalize 末日正确", str(norm["date"].max())[:10] >= "2026-12-25")

    # 新浪兜底独立可用性
    sina = _try(src._sina_kline)
    check("新浪兜底返回非空", sina is not None and not sina.empty)
    check("新浪兜底列名一致", sina is not None and list(sina.columns) == list(_CN_COLS.values()))
    check("新浪兜底末日到 12-25", bool(sina is not None and str(sina["日期"].max())[:10] >= "2026-12-25"))

    # 回退顺序：同花顺失败→腾讯→新浪→东财（源码断言，防止退回「直接回退东财」）
    import inspect
    code = inspect.getsource(THSDataSource.get_stock_hist)
    check("get_stock_hist 含腾讯兜底", "_tencent_kline" in code)
    check("get_stock_hist 含新浪兜底", "_sina_kline" in code)
    check("腾讯兜底在东财 _fb 之前", code.index("_tencent_kline") < code.index("self._fb"))
    check("新浪兜底优先于腾讯(避免腾讯重试拖垮补齐)",
          code.index("_sina_kline") < code.index("_tencent_kline") < code.index("self._fb"))

    # reference_date 必须全量扫描板块 index_hist（不能只抽样前 8 个文件），
    # 否则少数板块已到最新日、前 8 个仍停在旧日时会低估参考日，
    # 导致末日=旧参考日的个股被误判「已最新」跳过补齐。
    import inspect
    from data.build_stock_hist import reference_date
    src_ref = inspect.getsource(reference_date)
    check("reference_date 全量扫描（无 files[:8] 抽样）", "files[:8]" not in src_ref)
    ref = reference_date()
    check("reference_date 反映最新交易日 >=12-25", bool(ref and ref >= "2026-12-25"), str(ref))
    check("非 A 股快速返回 None（不拖垮东财重试）",
          src.get_stock_hist("900903") is None and src.get_stock_hist("920017") is None)

    print(f"\n结果: {PASS} PASS / {FAIL} FAIL")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

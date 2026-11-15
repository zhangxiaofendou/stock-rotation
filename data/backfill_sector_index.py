# -*- coding: utf-8 -*-
"""补 881 板块指数的早期历史（只在本地跑，产出随仓库发布）。

背景（2026-11-15 长历史验证）：个股日线可回溯到 2015，但
``data/storage/parquet/index_hist/{881xxx}.parquet`` 只从 2023-04 起，
join 后有效验证窗口被截成 41 个月，跨不到 2018/2020 式行情。

同花顺官方静态行情接口 ``d.10jqka.com.cn/v6/line/48_{code}/01/all.js``
返回该板块指数**自 2007 年起的全量日线**（JSONP，每 4 个整数一组：
收盘×1000 / 涨跌额 / 成交量相关 / 其他），实测 881101 有 4655 根。

设计取舍：
  - **只补缺口**：输出独立文件 ``index_hist_early/{code}.parquet``，
    绝不覆盖现有 index_hist，避免两个数据源在同一序列里混用造成口径断裂。
  - **只用早期段**：默认截止到 ``--until``（现有 index_hist 起点之前），
    拼接由分析脚本显式完成，不悄悄改主链路。
  - **宽容**：单板块失败只记日志，不影响其他板块；失败不写文件。
  - **不被 App import**：本脚本只在本地 / CI 手动执行，云端零依赖。

用法::

    python -m data.backfill_sector_index --until 2023-04-12
    python -m data.backfill_sector_index --codes 881101,881121 --until 2023-04-12
"""
import argparse
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import pandas as pd
import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = PROJECT_ROOT / "data" / "storage" / "parquet" / "index_hist_early"
UNIVERSE = PROJECT_ROOT / "config" / "em_industry_universe.json"
URL = "https://d.10jqka.com.cn/v6/line/48_{code}/01/all.js"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
      "Referer": "https://q.10jqka.com.cn/"}


def fetch_one(code: str, until: str, session=None, retries: int = 3) -> tuple:
    """返回 (code, DataFrame 或 None, 说明)。502/超时做指数退避重试。"""
    s = session or requests.Session()
    try:
        r = None
        for k in range(retries + 1):
            try:
                r = s.get(URL.format(code=code), timeout=15, headers=UA)
                if r.status_code == 200:
                    break
                # 502/5xx 多为限流，退避后重试
                if r.status_code >= 500 and k < retries:
                    time.sleep(0.8 * (2 ** k))
                    continue
                break
            except requests.RequestException:
                if k < retries:
                    time.sleep(0.8 * (2 ** k))
                    continue
                raise
        if r is None or r.status_code != 200:
            return code, None, "HTTP %s" % (r.status_code if r is not None else "no response")
        m = re.search(r"^[^(]+\((.*)\)\s*;?\s*$", r.text, re.S)
        if not m:
            return code, None, "JSONP 解析失败"
        d = json.loads(m.group(1))
        price = [int(x) for x in str(d.get("price", "")).split(",") if x != ""]
        dates = str(d.get("dates", "")).split(",")
        years = d.get("sortYear") or []
        total = int(d.get("total") or 0)
        if not price or not dates or not years or total <= 0:
            return code, None, "字段缺失"
        if len(price) < total * 4:
            return code, None, "price 长度不足"

        # 日期还原：sortYear = [[年, 该年交易日数], ...]
        full = []
        i = 0
        for y, n in years:
            for mmdd in dates[i:i + n]:
                full.append("%04d-%s-%s" % (int(y), mmdd[:2], mmdd[2:]))
            i += n
        if len(full) < total:
            return code, None, "日期还原不足"

        factor = float(d.get("priceFactor") or 1000)
        rows = []
        for j in range(total):
            # 每 4 个一组，第 1 个是收盘价（×priceFactor）
            close = price[j * 4] / factor
            if close <= 0:
                continue
            rows.append((full[j], close))
        df = pd.DataFrame(rows, columns=["日期", "收盘"])
        df["日期"] = pd.to_datetime(df["日期"])
        df = df[df["日期"] <= pd.Timestamp(until)].dropna().sort_values("日期")
        df = df.drop_duplicates(subset=["日期"], keep="last").reset_index(drop=True)
        if df.empty:
            return code, None, "截止日之前无数据"
        return code, df, "%d 根 %s~%s" % (len(df), df["日期"].min().date(), df["日期"].max().date())
    except Exception as e:  # noqa: BLE001
        return code, None, "%s: %s" % (type(e).__name__, str(e)[:60])


def _check_splice(out: Path, until: str) -> dict:
    """核对早段末日收盘 vs 现有 index_hist 首日收盘，标出衔接异常板块。"""
    main_dir = PROJECT_ROOT / "data" / "storage" / "parquet" / "index_hist"
    diffs, deviating = [], []
    for f in sorted(out.glob("*.parquet")):
        mf = main_dir / f.name
        if not mf.exists():
            continue
        try:
            e = pd.read_parquet(f)
            m = pd.read_parquet(mf)
            m["日期"] = pd.to_datetime(m["日期"])
            if e.empty or m.empty:
                continue
            pct = abs(float(m["收盘"].iloc[0]) / float(e["收盘"].iloc[-1]) - 1) * 100
            diffs.append(pct)
            if pct > 2.0:
                deviating.append({"sector": f.stem, "diff_pct": round(pct, 2)})
        except Exception:  # noqa: BLE001
            continue
    return {
        "checked": len(diffs),
        "mean_abs_diff_pct": round(float(sum(diffs) / len(diffs)), 3) if diffs else None,
        "max_abs_diff_pct": round(float(max(diffs)), 3) if diffs else None,
        "deviating_gt_2pct": len(deviating),
        "deviating_sectors": deviating,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--until", default="2023-04-12", help="只保留该日期之前的记录")
    ap.add_argument("--codes", default="", help="逗号分隔的板块代码，默认全量 90 个")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--out", default=str(OUT_DIR))
    a = ap.parse_args()

    universe = json.load(open(UNIVERSE, encoding="utf-8"))
    codes = [c.strip() for c in a.codes.split(",") if c.strip()] or sorted(universe.keys())
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    ok, fail = 0, []
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(fetch_one, c, a.until, session): c for c in codes}
        for fu in as_completed(futs):
            code, df, msg = fu.result()
            if df is None:
                fail.append((code, msg))
                continue
            df.to_parquet(out / ("%s.parquet" % code), index=False)
            ok += 1

    # 统计以「磁盘上实际存在的文件」为准：只写成功文件、不删除已有文件，
    # 因此限流重跑不会把历史成功结果误记为失败。
    existing = sorted(out.glob("881*.parquet"))
    total_ok = len(existing)
    missing = [c for c in codes if not (out / ("%s.parquet" % c)).exists()]

    # 衔接质量核对：与现有 index_hist 首日收盘比较，标出可能的口径差异
    splice = _check_splice(out, a.until)
    meta = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": "同花顺 d.10jqka.com.cn/v6/line/48_{code}/01/all.js",
        "until": a.until,
        "sectors_ok": total_ok,
        "sectors_requested": len(codes),
        "sectors_missing": missing,
        "this_run_failed": fail[:20],
        "failures": fail[:20],
        "splice": splice,
        "notes": [
            "独立文件，不覆盖 index_hist；避免两个数据源在同一序列混用",
            "THS 静态接口只提供收盘价（4 元组第 1 个 × priceFactor）",
            "拼接时以现有 index_hist 起点为界，早段用本目录、晚段用原目录",
            "splice.deviating_sectors 列出两源衔接差 >2% 的板块，拼接前须人工复核",
        ],
    }
    with open(out / "_meta.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    print("on-disk=%d requested=%d this_run_failed=%d missing=%d out=%s" % (
        total_ok, len(codes), len(fail), len(missing), out))
    for c, m in fail[:10]:
        print("  FAIL", c, m)


if __name__ == "__main__":
    main()

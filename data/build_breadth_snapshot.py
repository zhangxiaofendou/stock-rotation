# -*- coding: utf-8 -*-
"""离线生成「板块涨跌幅分布」静态快照（只在本地跑，产出随仓库发布）。

背景（2026-11-15）：信号绩效页改版讨论经过三轮历史验证，结论是
「个股横截面广度 / 分布类指标无稳定预测力」，因此产品侧只做**描述性展示**：
1% 分箱热力图、中位数与右尾占比轨迹、形态迁移清单。
不排序、不打分、不给买卖符号、不写硬阈值。

本脚本把个股日线聚合成「板块 × 交易日 × 1% 分箱占比」，
输出 config/breadth_snapshot.json，云端看板只读该文件、零网络依赖。

调用方铁律：**页面渲染路径（dashboard/）不 import 本脚本**。
本脚本只有两类合法调用方：① 本地 / CI 手动 CLI 生成静态基线；
② 云端每日管线调用 ``refresh_live_snapshot()`` 重算动态快照。
页面渲染路径只读查表层、不执行抓取或聚合。

两种产出：
  - 静态基线：CLI 生成 → config/breadth_snapshot.json（随仓库发布，云端首次兜底）；
  - 动态快照：每日管线调 refresh_live_snapshot() → 持久卷（每天覆盖、重启保留）。

用法::

    python -m data.build_breadth_snapshot --stock-dir <个股日线目录> --days 250
    python -m data.build_breadth_snapshot --from-archive <归档分卷目录>

输入：个股日线 parquet，每个文件含 date/close 两列（种子包与长历史格式一致）。
输出：config/breadth_snapshot.json，含 _meta 与各板块序列。
"""
import argparse
import json
import os
import zipfile
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = PROJECT_ROOT / "config" / "breadth_snapshot.json"


def _live_out_path() -> Path:
    """动态快照落盘位置：持久卷（云端每日覆盖、重启保留）。

    放在持久卷而非 config/ —— 后者随仓库发布且云端只读，无法每日刷新。
    本地开发时 PERSIST_DIR = PROJECT_ROOT/.persist，与云端行为一致。
    """
    from config.settings import PERSIST_DIR
    return PERSIST_DIR / "breadth_snapshot.json"

# 1% 分箱：-11% ~ +11%，两端设溢出箱容纳 20cm 板与极端涨跌。
BIN_EDGES = np.arange(-11.0, 12.0, 1.0)  # -11,-10,...,11 共 23 个边界 -> 22 箱 + 2 溢出
BIN_LABELS = ["≤-11%"] + [f"{int(e):+d}~{int(e) + 1:+d}%" for e in BIN_EDGES[:-1]] + ["≥+11%"]


def _load_stock_returns(stock_dir: str, archive_dir: str = None):
    """读取个股日线 → {code: Series(date→涨跌幅)}。支持目录或归档分卷 zip。"""
    series = {}
    if archive_dir:
        for zp in sorted(Path(archive_dir).glob("long_hist_part*.zip")):
            with zipfile.ZipFile(zp) as z:
                for name in z.namelist():
                    if not name.startswith("stock_hist/") or not name.endswith(".parquet"):
                        continue
                    import io
                    d = pd.read_parquet(io.BytesIO(z.read(name)))
                    code = Path(name).stem
                    series[code] = _to_returns(d)
    else:
        for f in sorted(Path(stock_dir).glob("*.parquet")):
            series[f.stem] = _to_returns(pd.read_parquet(f))
    return series


def _to_returns(d: pd.DataFrame):
    d = d[["date", "close"]].copy()
    d["date"] = pd.to_datetime(d["date"])
    d["close"] = pd.to_numeric(d["close"], errors="coerce")
    d = d.dropna().sort_values("date")
    # 未复权日线在除权日会产生假涨跌，clip 到 ±25%（宽于 20cm 板）
    r = d.set_index("date")["close"].pct_change().clip(-0.25, 0.25)
    return r


def build(stock_dir: str, archive_dir: str, days: int, min_members: int = 10) -> dict:
    from data.build_stock_hist import offline_sector_components

    universe = json.load(open(PROJECT_ROOT / "config" / "em_industry_universe.json", encoding="utf-8"))
    comp = offline_sector_components(sorted(universe.keys()))
    series = _load_stock_returns(stock_dir, archive_dir)
    if not series:
        raise RuntimeError("没有读到任何个股日线，拒绝生成空快照")
    ret = pd.DataFrame(series).sort_index()
    # days 是「交易日数」而非自然日，直接按行数裁尾，避免标签与实际不符
    if days > 0 and len(ret) > days:
        ret = ret.iloc[-days:]
    dates = [d.strftime("%Y-%m-%d") for d in ret.index]

    # 全市场基准（等权同口径，用于超额）
    valid_n = ret.notna().sum(axis=1).replace(0, np.nan)
    mkt_median = ret.median(axis=1)
    mkt_r2 = (ret > 0.02).sum(axis=1) / valid_n

    sectors = {}
    for sec, members in comp.items():
        cols = [c for c in members if c in ret.columns]
        if len(cols) < min_members:
            continue
        sub = ret[cols]
        n = sub.notna().sum(axis=1).replace(0, np.nan)

        # 1% 分箱占比矩阵：行=日期，列=箱
        pct = sub.to_numpy(dtype="float64") * 100.0
        finite = np.isfinite(pct)
        hist = np.zeros((len(ret), len(BIN_LABELS)), dtype="float32")
        for j in range(len(BIN_LABELS)):
            if j == 0:
                mask = finite & (pct < BIN_EDGES[0])
            elif j == len(BIN_LABELS) - 1:
                mask = finite & (pct >= BIN_EDGES[-1])
            else:
                lo, hi = BIN_EDGES[j - 1], BIN_EDGES[j]
                mask = finite & (pct >= lo) & (pct < hi)
            hist[:, j] = mask.sum(axis=1) / n.to_numpy()

        med = sub.median(axis=1)
        r2 = (sub > 0.02).sum(axis=1) / n
        p10 = sub.quantile(0.10, axis=1)
        p90 = sub.quantile(0.90, axis=1)
        sectors[sec] = {
            "name": str(universe.get(sec, sec)),
            "n": int(np.nanmedian(n)),
            "median": _f(med),
            "exc_median": _f(med - mkt_median),
            "r2": _f(r2),
            "exc_r2": _f(r2 - mkt_r2),
            "p10": _f(p10),
            "p90": _f(p90),
            "hist": [[round(float(v), 4) for v in row] for row in hist],
        }

    return {
        "_meta": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "source": "个股日线离线聚合（本地生成，非实时）",
            "snapshot_start": dates[0],
            "snapshot_end": dates[-1],
            "trading_days": len(dates),
            "sectors": len(sectors),
            "stocks": len(series),
            "bins": len(BIN_LABELS),
            "coverage_note": "成分股按当前名单回溯，存在幸存者偏差；个股日线未复权，除权日已 clip ±25%",
            "disclaimer": "纯描述性展示，不构成投资建议；历史验证表明分布类指标无稳定预测力",
        },
        "dates": dates,
        "bin_labels": BIN_LABELS,
        "market_median": _f(mkt_median),
        "market_r2": _f(mkt_r2),
        "sectors": sectors,
    }


def _f(s):
    return [None if pd.isna(v) else round(float(v), 5) for v in s]


def refresh_live_snapshot(days: int = 250, min_members: int = 10) -> dict:
    """每日管线调用：从持久卷个股日线重算快照，原子写入持久卷。

    与离线的 ``build()`` 区别：
      - 输入固定为持久卷 ``PARQUET_DIR/stock_hist``（每日已增量更新到最新收盘）；
      - 输出固定为持久卷 ``breadth_snapshot.json``（原子替换，页面读不到半成品）；
      - 在 _meta 里打 ``generated_by=daily_pipeline`` 与 ``live=True`` 供页面标注。

    返回 ``{"ok": bool, "path": str, "sectors": int, "days": int, "end": str, "error": str}``。
    全容错：任何异常都返回 ok=False，由调用方（每日管线）记日志，不影响主管线。
    """
    result = {"ok": False, "path": "", "sectors": 0, "days": 0, "end": "", "error": ""}
    try:
        from config.settings import PARQUET_DIR
        stock_dir = str(PARQUET_DIR / "stock_hist")
        result["path"] = str(_live_out_path())
        data = build(stock_dir, None, days, min_members)
        meta = data.setdefault("_meta", {})
        meta["generated_by"] = "daily_pipeline"
        meta["live"] = True
        meta["source"] = "每日管线自动重算（持久卷个股日线，非实时）"
        out = _live_out_path()
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(str(tmp), str(out))
        result.update(ok=True, sectors=data["_meta"]["sectors"],
                      days=data["_meta"]["trading_days"],
                      end=data["_meta"]["snapshot_end"])
        return result
    except Exception as e:  # noqa: BLE001 - 容错优先，不影响每日主管线
        result["error"] = "%s: %s" % (type(e).__name__, e)
        return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stock-dir", default="", help="个股日线 parquet 目录")
    ap.add_argument("--from-archive", default="", help="归档分卷 zip 所在目录")
    ap.add_argument("--days", type=int, default=250, help="保留最近 N 个交易日")
    ap.add_argument("--out", default=str(OUT_PATH))
    a = ap.parse_args()
    if not a.stock_dir and not a.from_archive:
        ap.error("必须给 --stock-dir 或 --from-archive")
    data = build(a.stock_dir, a.from_archive, a.days)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    print("written", out, "%.2f MB" % (out.stat().st_size / 1e6),
          "sectors=", data["_meta"]["sectors"], "days=", data["_meta"]["trading_days"])


if __name__ == "__main__":
    main()

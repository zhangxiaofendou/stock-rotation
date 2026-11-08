"""个股日线「种子包」：随仓库发布，云端启动即拥有全市场数据。

背景（2026-11-08）
------------------
云端持久卷与本地不互通：``parquet_mirror`` 的 ``MIRROR_SUBDIRS`` 只有
``index_hist / indicators/rs / indicators/trend``，**不含 stock_hist / cache**。
所以每次重部署，云端都要从零抓 5659 只个股日线。而后台抓取是 daemon 线程，
会被重建杀掉、又受云端网络限制（沙盒里 AkShare 都装不上），连续修了三个卡点
仍无法保证「用户打开页面时数据一定在」。

解法：把本地已抓好的个股日线**精简**成一个 zip 随代码仓库发布
（只保留 ``date / close`` 两列、每只末 250 根，约 15MB；页面与周期索引都只用这两列）。
Studio 启动时若持久卷里个股不足，就从 zip 释放，**不依赖云端联网、不依赖后台线程**。
之后每日管线增量更新保持数据新鲜。

设计约束
--------
* **绝不覆盖**已有文件：云端可能已抓到更新数据，只补缺口。
* **幂等**：数量达标且索引/名称都在时直接返回，一次会话重复调用无副作用。
* **绝不阻断页面**：整段 try/except 包住，异常只记日志。
* zip 用 ``.zip`` 后缀（``mirror.py`` 的 ``EXCLUDE_EXT`` 排除 ``.parquet``，
  但 zip 不在其中，能随镜像同步）。

命令行：``python -m data.seed_stock_data --build`` 重新生成种子包。
"""
from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path

from config.logger import get_logger
from config.settings import PARQUET_DIR, PERSIST_DIR

logger = get_logger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SEED_ZIP = PROJECT_ROOT / "data" / "seed" / "stock_data.zip"

# 页面 _load_stock_close_series / 索引 build_cycle_index / 增量判断
# 全部只读这两列；OHLCV 其它列对榜单无用途，精简可把 152MB 压到约 15MB。
KEEP_COLUMNS = ["date", "close"]
KEEP_BARS = 250
MIN_STOCKS = 3000           # 与 app.FULL_MARKET_MIN_STOCKS 保持一致

# zip 内路径 → 解压后的目标（相对 PERSIST_DIR）
_ZIP_STOCK_PREFIX = "stock_hist/"
_ZIP_INDEX = "stock_cycles.parquet"
_ZIP_NAMES = "stock_names.json"


def build_seed_zip(dest: Path = None) -> dict:
    """扫描本地个股缓存，生成精简种子包。返回统计字典。"""
    import pandas as pd

    dest = Path(dest) if dest else SEED_ZIP
    dest.parent.mkdir(parents=True, exist_ok=True)
    src_dir = Path(PARQUET_DIR) / "stock_hist"
    files = sorted(src_dir.glob("*.parquet")) if src_dir.is_dir() else []
    stats = {"stocks": 0, "index": False, "names": False, "bytes": 0, "path": str(dest)}

    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=6) as z:
        for f in files:
            try:
                df = pd.read_parquet(f, columns=KEEP_COLUMNS)
                if df.empty:
                    continue
                buf = io.BytesIO()
                df.tail(KEEP_BARS).to_parquet(buf, index=False, compression="snappy")
                z.writestr(_ZIP_STOCK_PREFIX + f.name, buf.getvalue())
                stats["stocks"] += 1
            except Exception as e:  # noqa: BLE001
                logger.warning(f"种子包跳过 {f.name}: {e}")

        idx = Path(PARQUET_DIR) / "cache" / "stock_cycles.parquet"
        if idx.exists():
            z.write(idx, _ZIP_INDEX)
            stats["index"] = True

        names = Path(PERSIST_DIR) / _ZIP_NAMES
        if names.exists():
            z.write(names, _ZIP_NAMES)
            stats["names"] = True

    stats["bytes"] = dest.stat().st_size
    logger.info(f"个股种子包生成完成：{stats['stocks']} 只 / 索引 {stats['index']} / "
                f"名称 {stats['names']} / {stats['bytes'] / 1024 / 1024:.1f} MB")
    return stats


def restore_seed_if_needed(force: bool = False) -> dict:
    """云端启动时调用：个股缓存不足则从种子包释放，只补缺口、绝不覆盖。

    返回 ``{"status", "restored", "index", "names", "total"}``：
      - ``status="skip"``  已有数据足够，无需释放
      - ``status="ok"``    已释放（或部分释放）
      - ``status="no_seed"`` 仓库里没有种子包（本地开发正常情况）
    """
    result = {"status": "skip", "restored": 0, "index": False,
              "names": False, "total": 0}
    try:
        zip_path = SEED_ZIP
        if not zip_path.exists():
            result["status"] = "no_seed"
            return result

        stock_dir = Path(PARQUET_DIR) / "stock_hist"
        stock_dir.mkdir(parents=True, exist_ok=True)
        existing = sum(1 for _ in stock_dir.glob("*.parquet"))
        idx_path = Path(PARQUET_DIR) / "cache" / "stock_cycles.parquet"
        names_path = Path(PERSIST_DIR) / _ZIP_NAMES
        need_stocks = force or existing < MIN_STOCKS
        need_index = force or not idx_path.exists()
        need_names = force or not names_path.exists()
        if not (need_stocks or need_index or need_names):
            result["total"] = existing
            return result

        with zipfile.ZipFile(zip_path, "r") as z:
            for info in z.infolist():
                name = info.filename
                if name.startswith(_ZIP_STOCK_PREFIX) and name.endswith(".parquet"):
                    if not need_stocks:
                        continue
                    target = stock_dir / name[len(_ZIP_STOCK_PREFIX):]
                    if target.exists():        # 绝不覆盖云端已有的（可能更新）
                        continue
                    target.write_bytes(z.read(name))
                    result["restored"] += 1
                elif name == _ZIP_INDEX and need_index and not idx_path.exists():
                    idx_path.parent.mkdir(parents=True, exist_ok=True)
                    idx_path.write_bytes(z.read(name))
                    result["index"] = True
                elif name == _ZIP_NAMES and need_names and not names_path.exists():
                    names_path.parent.mkdir(parents=True, exist_ok=True)
                    names_path.write_bytes(z.read(name))
                    result["names"] = True

        result["total"] = sum(1 for _ in stock_dir.glob("*.parquet"))
        # 幂等：缺口已全部补齐时（existing < MIN_STOCKS 但 zip 里没有缺失文件，
        # 例如测试环境/部分数据源不可得）返回 skip，避免每次启动都记一次 "ok"。
        if result["restored"] or result["index"] or result["names"]:
            result["status"] = "ok"
            logger.info(f"个股种子包已释放：新增 {result['restored']} 只 / 索引 {result['index']} "
                        f"/ 名称 {result['names']} / 现有 {result['total']} 只")
        else:
            result["status"] = "skip"
    except Exception as e:  # noqa: BLE001
        logger.warning(f"个股种子包释放失败（不影响页面）: {e}", exc_info=True)
        result["status"] = "error"
    return result


def main():
    import argparse
    ap = argparse.ArgumentParser(description="生成/检查个股日线种子包")
    ap.add_argument("--build", action="store_true", help="重新生成种子包")
    ap.add_argument("--check", action="store_true", help="检查种子包内容")
    args = ap.parse_args()

    if args.build:
        print(json.dumps(build_seed_zip(), ensure_ascii=False, indent=2))
    elif args.check:
        if not SEED_ZIP.exists():
            print("种子包不存在")
            return
        with zipfile.ZipFile(SEED_ZIP) as z:
            names = z.namelist()
        stocks = [n for n in names if n.startswith(_ZIP_STOCK_PREFIX)]
        print(json.dumps({
            "path": str(SEED_ZIP), "bytes": SEED_ZIP.stat().st_size,
            "stocks": len(stocks), "index": _ZIP_INDEX in names,
            "names": _ZIP_NAMES in names,
        }, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(restore_seed_if_needed(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

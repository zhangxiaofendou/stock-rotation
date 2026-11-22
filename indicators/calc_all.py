"""
指标批量计算脚本
================
一次性计算所有131个板块的RS指标和价格趋势，保存到Parquet。

用法:
    cd /workspace/stock-rotation
    PYTHONPATH=. python -m indicators.calc_all

输出目录:
    data/storage/parquet/indicators/
      - rs/            RS指标
      - trend/         价格趋势
      - crowding/      拥挤度
"""

import os
import sys
from pathlib import Path

# 确保项目根目录在 sys.path 中
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import os
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandas as pd
from config.logger import get_logger
from config.settings import PARQUET_DIR
from data.storage.parquet_store import ParquetStore
from data.storage.sqlite_store import SQLiteStore
from indicators.relative_strength import RelativeStrength
from indicators.price_trend import PriceTrend
from indicators.crowding import CrowdingIndicator

logger = get_logger(__name__)

# 输出目录
OUTPUT_DIR = PARQUET_DIR / "indicators"
RS_DIR = OUTPUT_DIR / "rs"
TREND_DIR = OUTPUT_DIR / "trend"
CROWDING_DIR = OUTPUT_DIR / "crowding"

# 2026-11-22 优化：RS/trend/crowding 三批都是「每板块读 parquet + 独立写文件」，
# 天然可并发。云端 2vCPU + 网络盘 I/O 等待占大头，并发 8 能把串行 90 次读盘
# 摊薄。设 INDICATOR_WORKERS=1 退回串行（应急/排查用）。
def _workers() -> int:
    try:
        return max(1, min(16, int(os.environ.get("INDICATOR_WORKERS", "8"))))
    except Exception:  # noqa: BLE001
        return 8


def ensure_output_dirs():
    """确保输出目录存在"""
    for d in [OUTPUT_DIR, RS_DIR, TREND_DIR, CROWDING_DIR]:
        d.mkdir(parents=True, exist_ok=True)


def calc_all_rs_indicators(parquet_store, sqlite_store):
    """
    批量计算所有板块的RS指标

    参数:
        parquet_store: ParquetStore 实例
        sqlite_store: SQLiteStore 实例
    """
    logger.info("=" * 60)
    logger.info("开始批量计算RS指标")
    logger.info("=" * 60)

    rs = RelativeStrength(parquet_store, sqlite_store)
    results = rs.calc_all_sectors_rs(window=250, lookback=5)

    # 横截面排名：把全市场同日 RS 动量/分位排名写回每个板块，
    # 供状态机识别「真正领跑市场」的板块，拦截「只和自己比」导致的加速冲顶假阳性。
    cross_results = rs.calc_cross_sectional_ranks(results)

    success_count = 0
    for sector_code, df in results.items():
        try:
            # 合并横截面排名列（按日期对齐，缺失日留空）
            if sector_code in cross_results:
                df = df.merge(cross_results[sector_code], on="date", how="left")
            safe_code = sector_code.replace(".", "_")
            output_path = RS_DIR / f"{safe_code}.parquet"
            df.to_parquet(output_path, index=False)
            success_count += 1
            logger.debug(f"保存RS指标: {sector_code} -> {output_path}")
        except Exception as e:
            logger.error(f"保存RS指标失败 {sector_code}: {e}")

    logger.info(f"RS指标批量计算完成: 成功保存 {success_count}/{len(results)} 个板块")
    return results


def calc_all_trend_indicators(parquet_store, sqlite_store):
    """
    批量计算所有板块的价格趋势

    参数:
        parquet_store: ParquetStore 实例
        sqlite_store: SQLiteStore 实例
    """
    logger.info("=" * 60)
    logger.info("开始批量计算价格趋势")
    logger.info("=" * 60)

    trend = PriceTrend(parquet_store, sqlite_store)
    benchmark_map = sqlite_store.get_benchmark_map()

    if benchmark_map.empty:
        logger.error("未找到板块-基准映射数据")
        return

    workers = _workers()
    codes = list(benchmark_map["sector_code"])

    def _calc_one(sector_code):
        if not parquet_store.index_hist_exists(sector_code):
            logger.debug(f"板块 {sector_code} 数据不存在，跳过")
            return "skip"
        df = trend.calc_trend_series(sector_code)
        if df is not None and not df.empty:
            safe_code = sector_code.replace(".", "_")
            df.to_parquet(TREND_DIR / f"{safe_code}.parquet", index=False)
            return "ok"
        return "fail"

    status = {"ok": 0, "fail": 0, "skip": 0}
    if workers <= 1:
        for code in codes:
            try:
                status[_calc_one(code)] += 1
            except Exception as e:  # noqa: BLE001
                logger.error(f"计算板块 {code} 趋势异常: {e}")
                status["fail"] += 1
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [(c, ex.submit(_calc_one, c)) for c in codes]
            for code, fut in futs:
                try:
                    status[fut.result()] += 1
                except Exception as e:  # noqa: BLE001
                    logger.error(f"计算板块 {code} 趋势异常: {e}")
                    status["fail"] += 1

    logger.info(f"价格趋势批量计算完成: 成功={status['ok']}, 失败={status['fail']}, "
                f"跳过={status['skip']} (workers={workers})")


def calc_all_crowding_indicators(parquet_store, sqlite_store):
    """
    批量计算所有板块的拥挤度指标

    参数:
        parquet_store: ParquetStore 实例
        sqlite_store: SQLiteStore 实例
    """
    logger.info("=" * 60)
    logger.info("开始批量计算拥挤度指标")
    logger.info("=" * 60)

    crowding = CrowdingIndicator(parquet_store, sqlite_store)
    benchmark_map = sqlite_store.get_benchmark_map()

    if benchmark_map.empty:
        logger.error("未找到板块-基准映射数据")
        return

    workers = _workers()
    codes = list(benchmark_map["sector_code"])

    def _calc_one(sector_code):
        if not parquet_store.index_hist_exists(sector_code):
            logger.debug(f"板块 {sector_code} 数据不存在，跳过")
            return "skip"
        df = crowding.calc_crowding_score(sector_code)
        if df is not None and not df.empty:
            safe_code = sector_code.replace(".", "_")
            df.to_parquet(CROWDING_DIR / f"{safe_code}.parquet", index=False)
            return "ok"
        return "fail"

    status = {"ok": 0, "fail": 0, "skip": 0}
    if workers <= 1:
        for code in codes:
            try:
                status[_calc_one(code)] += 1
            except Exception as e:  # noqa: BLE001
                logger.error(f"计算板块 {code} 拥挤度异常: {e}")
                status["fail"] += 1
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [(c, ex.submit(_calc_one, c)) for c in codes]
            for code, fut in futs:
                try:
                    status[fut.result()] += 1
                except Exception as e:  # noqa: BLE001
                    logger.error(f"计算板块 {code} 拥挤度异常: {e}")
                    status["fail"] += 1

    logger.info(f"拥挤度批量计算完成: 成功={status['ok']}, 失败={status['fail']}, "
                f"跳过={status['skip']} (workers={workers})")


def main():
    """主入口"""
    logger.info("=" * 60)
    logger.info("P1 指标批量计算开始")
    logger.info("=" * 60)

    # 初始化存储引擎
    parquet_store = ParquetStore()
    sqlite_store = SQLiteStore()

    # 确保输出目录存在
    ensure_output_dirs()

    # 1. 计算RS指标
    calc_all_rs_indicators(parquet_store, sqlite_store)

    # 2. 计算价格趋势
    calc_all_trend_indicators(parquet_store, sqlite_store)

    # 3. 计算拥挤度
    calc_all_crowding_indicators(parquet_store, sqlite_store)

    logger.info("=" * 60)
    logger.info("P1 指标批量计算全部完成！")
    logger.info(f"输出目录: {OUTPUT_DIR}")
    logger.info("=" * 60)


if __name__ == "__main__":
    main()

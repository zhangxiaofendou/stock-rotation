"""
每日全量更新与指标重算管线
=======================
每天 22:00（收盘后）由定时任务调用，并额外配置 07:30 兜底自动化。
目标是：无论何时运行，都把数据补到**最新交易日收盘**，覆盖"22:00 因无网失败、
次日有网时再补"的场景。

确保：
  - 全部板块行情更新到最新交易日收盘
  - 基准指数（沪深300/中证500/中证1000）同步更新（RS 强依赖基准）
  - 所有指标重算：RS 指标 + 横截面排名 + 绝对价格趋势（落盘）
  - 清除派生快照缓存，看板下次加载即用最新数据

设计原则：
  - 幂等：重复运行安全；已是最新交易日收盘则直接跳过，不重复劳动
  - 兜底：网络步骤失败自动重试；次日 07:30 兜底自动化在联网时点补跑
  - 单步失败不阻断其余步骤，失败项写入日志
  - 周末/法定节假日自动跳过（最新交易日回退到最近的 weekday）

用法：
    cd stock-rotation
    python -m data.daily_pipeline
"""

import sys
import os
import subprocess
import logging
import time
from pathlib import Path
from datetime import datetime, timedelta

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pandas as pd  # noqa: E402
from config.logger import get_logger  # noqa: E402
from config.settings import PARQUET_DIR  # noqa: E402
from config.sector_map import SW_LEVEL2_MAP  # noqa: E402
from data.sources import get_data_source  # noqa: E402
from data.storage.parquet_store import ParquetStore  # noqa: E402
from data.storage.sqlite_store import SQLiteStore  # noqa: E402
from data.freshness import DataFreshness  # noqa: E402
from data.daily_update import update_benchmarks as refresh_benchmarks  # noqa: E402
from indicators.price_trend import PriceTrend  # noqa: E402
from model.state_machine import StateMachine  # noqa: E402

logger = get_logger(__name__)

# SQLite benchmark_map 中的基准代码 -> Parquet 存储文件名前缀
# （与 relative_strength._load_benchmark_data 的格式转换一致）
BENCHMARKS = {
    "000300.SH": "sh000300",  # 沪深300
    "000905.SH": "sh000905",  # 中证500
    "000852.SH": "sh000852",  # 中证1000
}

TREND_DIR = os.path.join(str(PARQUET_DIR), "indicators", "trend")


def is_trading_day(today: str) -> bool:
    """
    判断是否为交易日。

    优先查已入库的**真实交易日历**（含法定节假日，data/market_calendar.py +
    trade_calendar 表）；日历为空或过旧时回退到「周一至周五」近似，保证
    管线在任何环境下都能跑（节假日照常运行，AkShare 无新数据则下游自动跳过）。
    """
    try:
        from data.market_calendar import TradeCalendar
        from data.storage.sqlite_store import SQLiteStore
        if SQLiteStore().count_trade_calendar() > 0:
            return TradeCalendar().is_trading_day(today)
    except Exception as e:
        logger.debug(f"真实交易日历查询失败，回退 weekday：{e}")
    return datetime.strptime(today, "%Y-%m-%d").weekday() < 5


def close_data_available(today: str, now: datetime) -> bool:
    """判断 `today` 这天的收盘行情在 `now` 时刻是否已经可拉到。

    历史日期的收盘数据恒可得（A 股收盘即落库）；未来日期永远不可能有；只有
    「同一天」才需要看时刻：必须 ≥ 15:30（沪深收盘集合竞价结束，THS/东财
    接口此时开始提供当日 K 线 / 板块收盘）。

    之所以非要 15:30 这一刀：早盘 07:30 这种兜底自动化如果把目标日定为当天
    （因为当天是 weekday），下游就拉到空数据、产物的「最新日期」被刷新为空，
    看板因此一直停留在上一个真正成功的真实交易日（看板上看到「板块涨幅统计
    2026-07-31」就是这条 bug 的表现）。正确做法是把任何尚未收盘的候选日都
    当作「不可得」，继续向历史回溯。
    """
    try:
        target = datetime.strptime(today, "%Y-%m-%d").date()
    except Exception:
        return False
    if target < now.date():
        return True   # 历史日 → 永可得
    if target > now.date():
        return False  # 未来日 → 永不可得
    # 同日：必须是交易日，且当前时刻已过 15:30
    if not is_trading_day(today):
        return False
    cutoff = datetime.strptime("15:30", "%H:%M").time()
    return now.time() >= cutoff


def latest_trading_day(today: str, now: datetime = None) -> str:
    """
    返回 ≤ today 的、且收盘数据在 `now` 时刻已可得的最近交易日。

    优先用真实交易日历（含节假日）；日历为空或最近 30 天无任何交易日
    （日历过旧）时回退 weekday 法。

    与原版的差异：原版只看「今天是不是 weekday」就直接返回，导致周一 07:30
    这种「今天是交易日但当天收盘数据根本还没出」的场景把目标错误地定为当天，
    然后下游拉到空数据、产物的最新日期被刷新为空——最终板块页面停留在上一次
    真正成功跑出来的日期（实测就是 2026-07-31）。本版本在候选日就是 `today`
    时再叠一层 close_data_available 过滤，确保目标一定是「跑就一定能拉到数据」
    的那一个交易日。历史日直接采纳（历史数据恒可得）。
    """
    if now is None:
        now = datetime.now()
    try:
        from data.market_calendar import TradeCalendar
        from data.storage.sqlite_store import SQLiteStore
        if SQLiteStore().count_trade_calendar() > 0:
            cal = TradeCalendar()
            d = datetime.strptime(today, "%Y-%m-%d")
            for _ in range(30):
                ds = d.strftime("%Y-%m-%d")
                if cal.is_trading_day(ds):
                    if d.date() < now.date() or close_data_available(ds, now):
                        return ds
                d -= timedelta(days=1)
            logger.debug("真实日历最近 30 天无交易日（可能过旧），回退 weekday")
    except Exception as e:
        logger.debug(f"真实交易日历查询失败，回退 weekday：{e}")
    # weekday 回退：同样按 close_data_available 过滤
    d = datetime.strptime(today, "%Y-%m-%d")
    for _ in range(10):
        if d.weekday() < 5 and (
            d.date() < now.date()
            or close_data_available(d.strftime("%Y-%m-%d"), now)
        ):
            return d.strftime("%Y-%m-%d")
        d -= timedelta(days=1)
    return today


def ensure_trade_calendar():
    """确保交易日历已入库（含法定节假日）。

    优先 AkShare 拉取（在线）；失败/离线则回填 2000-2030 的 weekday 近似
    作为安全网。仅在 trade_calendar 表为空时执行，幂等。
    """
    from data.storage.sqlite_store import SQLiteStore
    sqlite = SQLiteStore()
    if sqlite.count_trade_calendar() > 0:
        logger.info("交易日历已存在（%s 条），跳过初始化。", sqlite.count_trade_calendar())
        return True
    try:
        from data.market_calendar import TradeCalendar
        ok = TradeCalendar(get_data_source(), sqlite).fetch_and_store()
        if ok:
            logger.info("交易日历通过 AkShare 初始化完成。")
            return True
    except Exception as e:
        logger.warning(f"AkShare 交易日历拉取失败，回退 weekday 近似：{e}")
    _build_weekday_calendar(sqlite)
    return True


def _build_weekday_calendar(sqlite: SQLiteStore):
    """离线回退：把 2000-01-01 ~ 2030-12-31 的周一至周五写入交易日历。
    不含法定节假日，仅作安全网。"""
    from datetime import date
    rows = []
    d = date(2000, 1, 1)
    end = date(2030, 12, 31)
    while d <= end:
        if d.weekday() < 5:
            rows.append((d.strftime("%Y-%m-%d"), 1, d.weekday()))
        d += timedelta(days=1)
    if rows:
        sqlite.insert_trade_calendar_batch(rows)
        logger.info(f"离线 weekday 近似日历已写入 {len(rows)} 条（不含法定节假日）。")


def _max_date_in_dir(d: str, col: str = "date"):
    """返回目录下所有 parquet 文件某日期列的最大日期；目录为空/无文件返回 None。"""
    if not os.path.isdir(d):
        return None
    files = [f for f in os.listdir(d) if f.endswith(".parquet")]
    if not files:
        return None
    mx = None
    for f in files:
        try:
            s = pd.read_parquet(os.path.join(d, f), columns=[col])[col]
            cur = pd.to_datetime(s).max()
            if mx is None or cur > mx:
                mx = cur
        except Exception:
            continue
    return mx


def _oldest_last_date_in_dir(d: str, col: str = "date"):
    """返回目录下各 parquet「最新日期」中最早的那个；目录为空/无文件返回 None。

    每个板块文件都含整段历史，故不能用文件内最小日期（永远是建仓初期），
    而应：先对每个文件取其最新日期(max)，再在这些最新日期里取最小值(min)。
    该值代表「最滞后那个板块的最新日期」，是幂等守卫的正确判据。
    """
    if not os.path.isdir(d):
        return None
    files = [f for f in os.listdir(d) if f.endswith(".parquet")]
    if not files:
        return None
    oldest_last = None
    for f in files:
        try:
            s = pd.read_parquet(os.path.join(d, f), columns=[col])[col]
            cur = pd.to_datetime(s).max()  # 该板块文件的最新日期
            if oldest_last is None or cur < oldest_last:
                oldest_last = cur
        except Exception:
            continue
    return oldest_last


def data_is_current(target: str) -> bool:
    """
    判断本地数据是否已更新到目标交易日收盘。

    同时检查趋势(trend)与 RS 两个最终产物目录——只有两个目录内**每一个**
    产物文件的最新日期都 ≥ 目标交易日（即「最滞后板块」也已覆盖目标日），
    才认为整条管线已成功完成，可安全幂等跳过。任一步骤（行情/基准/RS/趋势）
    失败导致**任何一个板块**滞后，都返回 False 触发补跑。

    2026-11-19 修复：旧实现取目录内所有日期的最大值，少数板块(14/90)超前到
    目标日就会把最大值抬到目标日，掩盖多数板块(75/90)滞后，误判「已最新」
    而幂等跳过，滞后永远补不上。改用「最滞后板块的最新日期」后，任何一个
    滞后板块都会触发补跑。
    """
    trend_dir = TREND_DIR
    rs_dir = os.path.join(str(PARQUET_DIR), "indicators", "rs")
    mt = _oldest_last_date_in_dir(trend_dir)
    mr = _oldest_last_date_in_dir(rs_dir)
    if mt is None or mr is None:
        return False
    return mt.strftime("%Y-%m-%d") >= target and mr.strftime("%Y-%m-%d") >= target


def _record_parquet_freshness(data_type: str, directory: str, col: str = "date",
                              freshness: DataFreshness = None) -> str:
    """记录 parquet 目录的最新日期到 data_freshness（无 key 聚合）。"""
    f = freshness or DataFreshness()
    mx = _max_date_in_dir(directory, col=col)
    end_date = mx.strftime("%Y-%m-%d") if mx is not None else None
    count = 0
    if os.path.isdir(directory):
        count = len([fn for fn in os.listdir(directory) if fn.endswith(".parquet")])
    f.record_update(
        data_type=data_type,
        data_key=None,
        data_end=end_date,
        record_count=count,
        status="ok" if end_date else "stale",
    )
    return end_date


def _record_sqlite_freshness(data_type: str, date_sql: str, count_sql: str,
                             freshness: DataFreshness = None) -> str:
    """记录 SQLite 表最新日期与行数到 data_freshness（无 key 聚合）。"""
    f = freshness or DataFreshness()
    sqlite = SQLiteStore()
    end_date = None
    count = 0
    try:
        conn = sqlite._get_conn()
        try:
            row = conn.execute(date_sql).fetchone()
            end_date = row[0] if row and row[0] else None
            row = conn.execute(count_sql).fetchone()
            count = row[0] if row and row[0] else 0
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"记录 {data_type} 新鲜度失败: {e}")
    f.record_update(
        data_type=data_type,
        data_key=None,
        data_end=end_date,
        record_count=count,
        status="ok" if end_date else "stale",
    )
    return end_date


def update_benchmarks():
    """同步更新基准指数与新鲜度记录，复用手动刷新唯一实现。"""
    updated, errors = refresh_benchmarks(
        get_data_source(), ParquetStore(), DataFreshness()
    )
    logger.info(f"基准指数更新完成：成功 {updated}，失败 {errors}")


def recompute_trends():
    """重算并落盘所有板块的绝对价格趋势。

    state_machine / scoring / circuit_breaker 均读取 indicators/trend/*.parquet，
    但项目内无其它入口负责写回，故每日管线必须显式重算，否则状态机用旧趋势。
    """
    pt = PriceTrend(ParquetStore(), SQLiteStore())
    os.makedirs(TREND_DIR, exist_ok=True)
    ok = err = 0
    for code in SW_LEVEL2_MAP:
        try:
            df = pt.calc_trend_series(code)
            if df is None or df.empty:
                continue
            safe = code.replace(".", "_")
            df.to_parquet(os.path.join(TREND_DIR, f"{safe}.parquet"), index=False)
            ok += 1
        except Exception as e:
            logger.error(f"趋势重算失败 {code}: {e}")
            err += 1
    logger.info(f"趋势重算完成: 成功 {ok}, 失败 {err}")


# 2026-11-22 用户要求移除信号账本更新：原 sync_signal_events() /
# enrich_signal_performance() 两个函数及其管线调用均已删除。
# 信号事件/表现账本不再每日更新；相关网页页签也一并移除。


def enrich_fund_flow(target: str):
    """计算每个板块的资金流信号并落盘。

    真实主力资金流来自 AkShare 同花顺行业资金流（运行时可达，映射到 881xxx），
    替代此前用涨跌幅代理的方案。AkShare 不可用时回退到 MoneyFlowIndicator 的
    涨跌幅代理逻辑，保证离线可运行。

    单步失败不阻断其余板块；rec 始终包含全部绑定字段，避免 executemany 绑定缺失。
    """
    try:
        parquet, sqlite = ParquetStore(), SQLiteStore()

        # 清除旧的资金流排名缓存，避免跨日/跨源时用上昨日或测试数据
        try:
            for cache_path in parquet.fund_flow_dir.glob("sector_fund_flow_*.parquet"):
                cache_path.unlink()
                logger.info(f"已清除资金流缓存: {cache_path.name}")
        except Exception as e:
            logger.warning(f"清除资金流缓存失败: {e}")

        # 1) 优先取 AkShare 真实同花顺行业资金流（映射到 881xxx）
        real_ff: dict = {}
        try:
            from data.sources.akshare_fund_flow import fetch_ths_industry_fund_flow
            real_ff = fetch_ths_industry_fund_flow()
            logger.info(f"真实行业资金流获取成功: {len(real_ff)} 个板块")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"AkShare 真实资金流获取失败，回退涨跌幅代理: {e}")

        # 2) 回退源（仅当 AkShare 失败时使用）
        mfi = None
        if not real_ff:
            try:
                from indicators.money_flow import MoneyFlowIndicator
                mfi = MoneyFlowIndicator(parquet, sqlite, get_data_source())
            except Exception as e:  # noqa: BLE001
                logger.warning(f"资金流回退指标初始化失败: {e}")

        rows = []
        for code in SW_LEVEL2_MAP:
            rec = {
                "sector_code": code,
                "date": target,
                "signal": "中性",
                "rank": None,
                "rank_change": None,
                "trend": None,
                "main_net_inflow": None,
            }
            rf = real_ff.get(code)
            if rf:
                # 真实资金流：主力净流入决定信号与排名
                net = rf["net_inflow"]
                rec["main_net_inflow"] = net
                rec["signal"] = "正向" if net > 0 else ("反向" if net < 0 else "中性")
            elif mfi is not None:
                # 回退：涨跌幅代理
                try:
                    sig = mfi.calc_fund_flow_signal(code)
                    rec["signal"] = sig or "中性"
                    trend = mfi.calc_fund_flow_trend(code, days=5)
                    if trend:
                        rec["rank"] = trend.get("current_rank")
                        rec["rank_change"] = trend.get("rank_change")
                        rec["trend"] = trend.get("trend")
                except Exception as e:
                    logger.debug(f"板块 {code} 资金流回退计算失败: {e}")
            rows.append(rec)
        sqlite.upsert_sector_fund_flow(rows)
        logger.info(f"资金流落盘完成: {len(rows)} 个板块（真实 {len(real_ff)} 个）")
    except Exception as e:
        logger.error(f"资金流落盘失败: {e}")
        raise


def enrich_divergence(target: str):
    """计算每个板块的分化度（一致性指标）并落盘。

    无成分股时用指数日内波动率替代，离线即可运行（依赖 index_hist parquet）。
    """
    try:
        from indicators.divergence import SectorDivergence
        parquet, sqlite = ParquetStore(), SQLiteStore()
        sd = SectorDivergence(parquet, sqlite)
        rows = []
        ok = skip = 0
        for code in SW_LEVEL2_MAP:
            try:
                d = sd.calc_divergence(code, target)
                if d is None:
                    skip += 1
                    continue
                rows.append({
                    "sector_code": code, "date": target,
                    "divergence": float(d), "method": "auto",
                })
                ok += 1
            except Exception as e:
                skip += 1
        if rows:
            sqlite.upsert_sector_divergence(rows)
        logger.info(f"分化度落盘完成: 成功 {ok}, 跳过 {skip}")
    except Exception as e:
        logger.error(f"分化度落盘失败: {e}")
        raise


def enrich_confirmation_factors(target: str):
    """P3.4 确认因子落盘：资金流 + 分化度。任一失败不阻断另一条。"""
    enrich_fund_flow(target)
    enrich_divergence(target)


def run_module(mod: str) -> int:
    """以子进程运行一个 python -m 模块，捕获日志。返回 returncode。"""
    logger.info(f"▶ 执行 python -m {mod}")
    r = subprocess.run(
        [sys.executable, "-m", mod],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        logger.error(f"{mod} 失败 (returncode={r.returncode}):\n{r.stderr[-1500:]}")
    else:
        tail = [l for l in r.stdout.strip().splitlines() if l.strip()][-6:]
        for line in tail:
            logger.info(f"  {mod}: {line}")
    return r.returncode


def run_with_retry(mod: str, tries: int = 2, backoff: int = 60) -> int:
    """
    带重试地运行一个 python -m 模块（用于联网拉取等易失败步骤）。

    失败（returncode≠0）时按 backoff 秒退避重试，最多 tries 次。
    覆盖"22:00 当晚短暂断网/接口抖动"的场景，避免当日直接跳过。

    2026-11-19 优化：backoff 从 300 秒收紧到 60 秒。偶发抖动通常几秒~几十秒
    即恢复，等 5 分钟太久；2 次重试仍能覆盖，最坏等待从 300 秒降到 60 秒。
    """
    rc = 1
    for i in range(tries):
        rc = run_module(mod)
        if rc == 0:
            return rc
        if i < tries - 1:
            logger.warning(f"{mod} 第 {i + 1} 次失败，{backoff}s 后重试（共 {tries} 次）")
            time.sleep(backoff)
    return rc


def _backfill_missing_sector_klines():
    """管线兜底：对照当前板块宇宙，补齐缺失的行业 K 线 parquet。

    根因：当其它板块均已「current」时，data_is_current 守卫会让整条管线跳过，
    导致个别板块（如 881121 半导体）偶发漏拉后永远不被补齐。此函数在管线末尾
    无条件执行，确保 90 个同花顺行业 K 线齐全。
    """
    try:
        from data.sources import get_data_source
        from data.storage.parquet_store import ParquetStore
        from config.sector_map import SW_LEVEL2_MAP

        parquet = ParquetStore()
        source = get_data_source()
        target_codes = list(SW_LEVEL2_MAP.keys())
        if not target_codes:
            return
        missing = [c for c in target_codes if not parquet.index_hist_exists(c)]
        if not missing:
            logger.info("行业 K 线齐全（%d 个），无需补齐", len(target_codes))
            return
        logger.warning("检测到 %d 个行业 K 线缺失，启动补齐: %s", len(missing), missing)
        for code in missing:
            try:
                df = source.get_sw_index_hist(symbol=code, period="day")
                if df is not None and not df.empty:
                    parquet.save_index_hist(code, df)
                    logger.info("补齐行业 K 线 %s 成功（%d 行）", code, len(df))
                else:
                    logger.warning("补齐行业 K 线 %s 仍失败（源返回空）", code)
            except Exception as e:  # noqa: BLE001
                logger.warning("补齐行业 K 线 %s 异常: %s", code, e)
    except Exception as e:  # noqa: BLE001
        logger.warning("行业 K 线补齐流程异常（非致命）: %s", e)


def _refresh_double_off_tracking():
    """刷新底背离跟踪 JSON 到持久卷（2026-12-19）。

    必须在「幂等跳过」和「全量更新」两条路径都调用——否则数据已最新时管线幂等跳过，
    跟踪 JSON 永远不刷新，刚触发的事件 daily 只有 1 个点（用户看到的 bug）。
    失败仅记日志，不影响主管线。
    """
    try:
        import json as _json
        from config.settings import PERSIST_DIR as _PERSIST
        from data.track_double_off import build_tracking
        payload = build_tracking()
        out = _PERSIST / "double_off_tracking.json"
        out.write_text(_json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        _step(f"底背离跟踪: ok({payload['_meta']['episodes']}事件/"
              f"{payload['_meta']['tracking']}跟踪中)")
    except Exception as e:  # noqa: BLE001
        _step(f"底背离跟踪: 跳过({e})")


def main():
    run_id = datetime.now().isoformat(timespec="seconds")
    started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    steps = []
    run_status = "success"
    run_error = None
    today = datetime.now().strftime("%Y-%m-%d")

    # 分步计时（2026-11-19）：管线此前只记「步骤成败」不记「每步耗时」，
    # 出问题时无法定位瓶颈。这里给每次 steps.append 自动带上距上一步的耗时，
    # 写进 pipeline_run_log.steps（字符串字段，向后兼容，历史记录照常可读）。
    _step_t0 = [time.time()]

    def _step(summary: str):
        now = time.time()
        elapsed = now - _step_t0[0]
        _step_t0[0] = now
        step_text = f"{summary} ({elapsed:.1f}s)"
        steps.append(step_text)
        logger.info("  └ 步骤耗时 %.1fs · %s", elapsed, summary)
        return step_text

    # 0. 确保板块宇宙就绪（东财行业清单 → config.sector_map），并刷新 SQLite 元数据
    try:
        from data.sources import get_data_source
        from data.sector_universe import ensure_em_industry_map
        from data.storage.sqlite_store import SQLiteStore
        ensure_em_industry_map(get_data_source())
        SQLiteStore().ensure_sectors()
    except Exception as e:
        logger.warning("板块宇宙初始化失败(非致命): %s", e)

    # 0. 真实交易日历（含法定节假日）best-effort 保证已入库，供后续判断使用
    try:
        ensure_trade_calendar()
        _step("交易日历: ok")
    except Exception as e:
        _step(f"交易日历: 跳过({e})")

    # 目标：补到最新交易日收盘。任意时点运行都以此为目标，天然支持"失败后续补"。
    # 必须把当前时刻一并传入，否则早盘 07:30 兜底自动化会把目标错误地定在
    # 当天（当天虽是 weekday 但尚未收盘），下游拉到空数据、产物最新日期被刷新为空。
    target = latest_trading_day(today, datetime.now())

    # 幂等守卫（优先级最高）：趋势与 RS 产物均已覆盖目标交易日，说明整条管线已完成，
    # 直接跳过。这能正确覆盖「周末/节假日的正常无更新」场景（数据已是最近交易日收盘）。
    try:
        if data_is_current(target):
            logger.info(f"数据已为最新交易日 {target} 收盘，无需更新（幂等跳过）。")
            # 刷新各产物新鲜度，保证「数据状态」表格完整
            _record_parquet_freshness("indicators/rs", os.path.join(str(PARQUET_DIR), "indicators", "rs"))
            _record_parquet_freshness("indicators/crowding", os.path.join(str(PARQUET_DIR), "indicators", "crowding"))
            _record_parquet_freshness("indicators/trend", TREND_DIR)
            _record_sqlite_freshness(
                "sector_fund_flow",
                "SELECT date FROM sector_fund_flow ORDER BY date DESC LIMIT 1",
                "SELECT COUNT(*) FROM sector_fund_flow",
            )
            _record_sqlite_freshness(
                "sector_divergence",
                "SELECT date FROM sector_divergence ORDER BY date DESC LIMIT 1",
                "SELECT COUNT(*) FROM sector_divergence",
            )
            # 2026-11-22 用户要求：信号事件同步/表现补全两步已从管线移除
            # （对应网页「信号绩效」4 个账本页签亦一并移除）。账本不再每日更新。
            # 2026-11-23 用户要求移除盘后报告页面及其管线步骤（含通知）
            #
            # 2026-11-24 分层更新：判断类已最新而「整个跳过」时，描述类个股数据
            # （翻倍股榜单）仍可能停在旧日期。若判陈旧，在这里单独补个股——
            # 它不参与登录触发（登录只看判断类），只在夜间定时任务跑管线时执行，
            # 实现「判断类登录即新 / 描述类定时慢补」。fill_full_market 自带新鲜度
            # 判定与时长上限，陈旧才多轮补、新鲜则一轮快速增量，不会空耗。
            try:
                from data.build_stock_hist import (
                    fill_full_market, build_cycle_index, cycle_index_needs_rebuild)
                from data.build_stock_hist import stock_hist_is_stale
                if stock_hist_is_stale(force=True)[0]:
                    logger.info("判断类已最新，但个股数据陈旧 → 夜间补描述类（翻倍股）")
                    st_stats = fill_full_market()
                    _step(f"个股补齐(描述类·判断类已最新): "
                          f"{st_stats.get('ok', 0)}只/{st_stats.get('rounds', 0)}轮")
                    if cycle_index_needs_rebuild():
                        build_cycle_index()
                else:
                    logger.info("判断类与个股数据均最新，完全幂等跳过")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"幂等分支个股补齐失败（不影响判断类）: {e}")
            # 2026-12-19：即使判断类幂等跳过，跟踪 JSON 也要刷新
            # （否则刚触发事件的 daily 永远停在触发日）
            _refresh_double_off_tracking()
        else:
            # 非交易日但数据滞后：仍补跑到最新交易日收盘（如周六补周五数据），
            # 确保「当日更新失败 → 下一次有网时必补到最新交易日收盘」。
            if not is_trading_day(today):
                logger.info(
                    f"{today} 非交易日，但数据滞后于最新交易日 {target}，执行补跑。"
                )

            logger.info(f"========== 每日全量更新管线 {today}（目标：{target} 收盘）==========")
            # 1. 板块行情（含快照失效）—— 联网步骤，失败自动重试（如实上报 returncode）
            try:
                rc = run_with_retry("data.daily_update", tries=2, backoff=60)
                _step("板块行情: ok" if rc == 0 else f"板块行情: 失败(rc={rc})")
            except Exception as e:  # noqa: BLE001
                _step(f"板块行情: 跳过({e})")
            # 2. 基准指数（RS 强依赖，必须同步）
            # 独立容错 + 重试（2026-11-15）：原先第 2 步抛异常会中断整条管线，其后的
            # RS/趋势计算从未执行——云端指标数据曾因此停在 11-06（而板块行情已更新
            # 到 11-13），页面「状态日期」陈旧却无人察觉。容器网络对基准接口不稳是
            # 高频故障点，故给 2 次重试；仍失败也只跳过本步，后续步骤照跑（用旧基准）。
            try:
                bm_ok = False
                for attempt in range(2):
                    try:
                        update_benchmarks()
                        bm_ok = True
                        break
                    except Exception as e:  # noqa: BLE001
                        logger.warning("基准指数更新失败（第 %d 次）：%s", attempt + 1, e)
                        if attempt == 0:
                            # 2026-11-19 优化：60→20 秒。基准接口抖动通常很快恢复，
                            # 不必为一次失败白等 1 分钟（与板块行情 backoff 收紧同理）。
                            time.sleep(20)
                _step("基准指数: ok" if bm_ok else "基准指数: 失败(重试2次仍失败)")
            except Exception as e:  # noqa: BLE001
                _step(f"基准指数: 跳过({e})")
            # 3. RS 指标 + 横截面排名（rc≠0 如实记失败，不谎报 ok）
            try:
                rc = run_module("indicators.calc_all")
                _step("RS/横截面: ok" if rc == 0 else f"RS/横截面: 失败(rc={rc})")
            except Exception as e:  # noqa: BLE001
                _step(f"RS/横截面: 跳过({e})")
            _record_parquet_freshness("indicators/rs", os.path.join(str(PARQUET_DIR), "indicators", "rs"))
            _record_parquet_freshness("indicators/crowding", os.path.join(str(PARQUET_DIR), "indicators", "crowding"))
            # 4. 绝对价格趋势落盘（state_machine / scoring 读取）
            try:
                recompute_trends()
                _step("价格趋势: ok")
            except Exception as e:  # noqa: BLE001
                _step(f"价格趋势: 跳过({e})")
            _record_parquet_freshness("indicators/trend", TREND_DIR)
            # 4.5 确认因子落盘（资金流 + 分化度），无网络/无数据则优雅跳过
            try:
                enrich_confirmation_factors(target)
                _record_sqlite_freshness(
                    "sector_fund_flow",
                    "SELECT date FROM sector_fund_flow ORDER BY date DESC LIMIT 1",
                    "SELECT COUNT(*) FROM sector_fund_flow",
                )
                _record_sqlite_freshness(
                    "sector_divergence",
                    "SELECT date FROM sector_divergence ORDER BY date DESC LIMIT 1",
                    "SELECT COUNT(*) FROM sector_divergence",
                )
                _step("确认因子: ok")
            except Exception as e:
                _step(f"确认因子: 跳过({e})")
            # 2026-11-22 用户要求：信号事件同步(原步骤5)/表现补全(原步骤6)已移除。
            # 账本不再每日更新，对应网页「信号绩效」4 个账本页签亦一并移除。
            # 2026-11-23 用户要求移除盘后报告页面及其管线步骤（含通知）
            logger.info(f"========== 每日全量更新管线完成 {today}（已更新至 {target} 收盘）==========")

        # 9. 行业 K 线兜底补齐（无论行情是否 current，确保 90 行业齐全，修复个别板块漏拉）
        try:
            _backfill_missing_sector_klines()
            _step("行业K线补齐: ok")
        except Exception as e:  # noqa: BLE001
            _step(f"行业K线补齐: 跳过({e})")

        # 8. 双源校验（AkShare/Tushare），未配置第二数据源则跳过
        try:
            from data.dual_source_check import run_dual_source_check
            ds = run_dual_source_check()
            _step(f"双源校验: {ds.get('status')}")
        except Exception as e:
            _step(f"双源校验: 跳过({e})")

        # 10. 个股日线（「上一轮上涨周期」榜单用）：一次后台任务循环补到覆盖达标。
        # 覆盖已足时仍只跑一轮增量；覆盖不足时循环，避免「用户关页面就停在半路」。
        try:
            from data.build_stock_hist import (
                fill_full_market, build_cycle_index, cycle_index_needs_rebuild)
            st_stats = fill_full_market()
            # 周期索引按需重建（2026-11-19 优化）：此前每日无条件重建（~47s），
            # 但多数日子个股数据没变化（增量跳过、无新增交易日），重建是纯浪费。
            # 用 mtime 判据：个股 parquet 只要有一个比索引生成时刻新就重建，
            # 覆盖「行情变动但文件数不变」场景（比旧的 cycle_index_stale 数量判据更准）。
            try:
                if cycle_index_needs_rebuild():
                    logger.info("个股数据有更新，重建周期索引…")
                    build_cycle_index()
                else:
                    logger.info("个股数据未变化，跳过周期索引重建（省约 47s）")
            except Exception as e:  # noqa: BLE001
                _step(f"周期索引重建失败（不影响主管线）: {e}")
            _rounds = int(st_stats.get("rounds", 1))
            _note = ("已补齐" if st_stats.get("done")
                     else str(st_stats.get("reason") or "本轮未达标"))
            _step(
                f"个股日线: {_rounds}轮 +{st_stats.get('ok', 0)}"
                f"/跳过{st_stats.get('skipped', 0)}"
                f"/失败{st_stats.get('failed', 0)}"
                f"/缓存{st_stats.get('cached', 0)}只（{_note}）"
            )
        except Exception as e:  # noqa: BLE001
            _step(f"个股日线: 跳过({e})")

        # 11. 板块分布快照重算（「板块生态观察」描述性页签用）：紧随个股日线之后，
        # 用当天最新个股横截面重算 1% 分箱分布，原子写入持久卷。页面按文件 mtime
        # 自动失效缓存，刷新即见新数据，无需重启。失败仅记日志，不影响主管线。
        try:
            from data.build_breadth_snapshot import refresh_live_snapshot
            bs = refresh_live_snapshot()
            if bs.get("ok"):
                _step(
                    f"分布快照: ok({bs.get('sectors')}板块/{bs.get('days')}日/至{bs.get('end')})"
                )
            else:
                _step(f"分布快照: 跳过({bs.get('error')})")
        except Exception as e:  # noqa: BLE001
            _step(f"分布快照: 跳过({e})")

        # 12. 朝闻天下文字摘要抓取（「新闻对账」页签用）：抓最近几期整期摘要
        # 落盘持久卷，页面只读文件、渲染零外网依赖；抓取失败时页面自动回退
        # 提示手动粘贴兜底。与第 11 步同理：失败仅记日志，不影响主管线。
        try:
            from data.fetch_zwtx_titles import refresh_live_titles
            # 2026-12-20：抓最近24期（约覆盖过去8天/一周）。用户要求看过去一周新闻，
            # 原12期只有4天。央视网每天约3期，24期≈8天；页面另有静态兜底防波动。
            zt = refresh_live_titles(eps=24)
            if zt.get("ok"):
                _step(
                    f"朝闻摘要: ok({zt.get('episodes')}期/{zt.get('dates')}天/至{zt.get('latest_date')})"
                )
            else:
                _step(f"朝闻摘要: 跳过({zt.get('error')})")
        except Exception as e:  # noqa: BLE001
            _step(f"朝闻摘要: 跳过({e})")

        # 13. 九宫格状态快照预热：第 4 步更新 RS/趋势指标后 state_snapshot 因
        # 数据日期变化而失效，否则当晚第一个访问九宫格页面的人要现场全量重算
        # 90 板块（云端 2vCPU 可达 10s+）。这里主动算好写热，用户访问直接读。
        # 失败仅记日志：页面自会现场重算，只是慢一次。
        try:
            from model.state_machine import StateMachine
            # 2026-12-03 修复：原先 StateMachine() 未注入 store，快照一旦被
            # invalidate（本函数 finally 里就会删）就打印「未配置ParquetStore，
            # 无法读取RS数据」且算不出任何板块状态，预热形同虚设，当晚首个打开
            # 九宫格的用户要现场重算 90 板块。这里显式注入，保证预热真的生效。
            StateMachine(ParquetStore(), SQLiteStore()).calc_all_sectors_state()
            _step("状态快照预热: ok")
        except Exception as e:  # noqa: BLE001
            _step(f"状态快照预热: 跳过({e})")

        # 14. 底背离跟踪刷新（2026-12-06 加，2026-12-19 抽成函数以便幂等分支也调用）
        _refresh_double_off_tracking()
    except Exception as e:
        run_status = "failed"
        run_error = str(e)
        logger.exception("每日管线执行失败: %s", e)
    finally:
        finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            from data.storage.sqlite_store import SQLiteStore
            SQLiteStore().log_pipeline_run(
                run_id, started_at, finished_at, run_status, target,
                "; ".join(steps), run_error,
            )
        except Exception:
            pass
        # 管线收尾：把最新派生 parquet 镜像进云库，供 Reboot 后秒级恢复基数据
        # （防御式：失败仅记录，不影响主管线）
        try:
            from data.storage.parquet_mirror import upload_parquet_mirror
            upload_parquet_mirror()
        except Exception:
            logger.warning("管线收尾：parquet 镜像上传失败（非致命）", exc_info=True)

        # 管线成功收尾：删除旧 state_snapshot，强制下次 calc_all_sectors_state
        # 用底层最新指标重算（与 model.state_machine 的一致性校验双保险）。
        # 仅当本次非失败时清理，避免失败场景下误删用户已有快照。
        if run_status != "failed":
            try:
                from data.daily_update import invalidate_snapshots
                invalidate_snapshots()
            except Exception:
                logger.warning("管线收尾：快照清理失败（非致命）", exc_info=True)


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""自检：底背离跟踪数据与页面（2026-12-05）。

守护关键约束：
  1. JSON 结构完整（_meta + episodes）
  2. 防未来函数：每只股票 daily 的日期必须落在 [trigger_date, track_end] 内
  3. 选股条件成立：drawdown_at_trigger >= 50、prior_gain >= 0.8
  4. 事件去重：同一板块的 trigger_date 不重复（连续底背离合并为一个事件）
  5. 状态合法：status ∈ {tracking, closed}；closed 必须有 close_date
"""
import sys
import os
import pandas as pd
import json

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

STATIC_TRACK = os.path.join(ROOT, "config", "double_off_tracking.json")
# 与页面一致：优先读持久卷 live（每日管线刷新），静态基线仅作兜底
try:
    from config.settings import PERSIST_DIR as _PD
    TRACK = os.path.join(str(_PD), "double_off_tracking.json")
except Exception:  # noqa: BLE001
    TRACK = STATIC_TRACK
if not os.path.exists(TRACK):
    TRACK = STATIC_TRACK
PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append((name, detail))


if not os.path.exists(TRACK):
    check("跟踪JSON存在", False, TRACK)
else:
    with open(TRACK, encoding="utf-8") as f:
        d = json.load(f)
    m = d.get("_meta") or {}
    eps = d.get("episodes") or []
    check("JSON含_meta与episodes", bool(m) and isinstance(eps, list))
    check("_meta含data_end/params", "data_end" in m and "params" in m, str(list(m.keys())[:5]))
    check("事件数>0", len(eps) > 0, f"n={len(eps)}")

    # 1) 结构
    bad_struct = [e for e in eps if not all(k in e for k in
                  ("sector", "trigger_date", "status", "stocks", "track_end"))]
    check("每个事件结构完整", not bad_struct, f"{len(bad_struct)}个缺字段")

    # 2) 状态合法
    bad_status = [e for e in eps if e.get("status") not in ("tracking", "closed")]
    check("status仅tracking/closed", not bad_status, f"{len(bad_status)}个非法")
    bad_close = [e for e in eps if e.get("status") == "closed" and not e.get("close_date")]
    check("closed事件必须有close_date", not bad_close, f"{len(bad_close)}个缺")

    # 3) 防未来函数：daily 日期落在 [trigger, track_end]
    viol = 0
    for e in eps:
        t0, t1 = e.get("trigger_date"), e.get("track_end")
        for s in e.get("stocks", []):
            for row in s.get("daily", []):
                dt = row.get("date")
                if not (t0 <= dt <= t1):
                    viol += 1
    check("daily日期在[trigger,track_end]内(无未来函数)", viol == 0, f"{viol}条越界")

    # 4) 选股条件
    bad_pick = 0
    for e in eps:
        for s in e.get("stocks", []):
            if s.get("drawdown_at_trigger", 0) < 50:
                bad_pick += 1
            if s.get("prior_gain", 0) < 0.8:
                bad_pick += 1
    check("选股满足回撤>=50%且上周期>=80%", bad_pick == 0, f"{bad_pick}条不满足")

    # 5) 事件去重：同板块 trigger_date 不重复
    seen, dup = set(), 0
    for e in eps:
        k = (e.get("sector"), e.get("trigger_date"))
        if k in seen:
            dup += 1
        seen.add(k)
    check("同板块触发日不重复(连续底背离已合并)", dup == 0, f"{dup}个重复")

    # 6) 跟踪中事件：track_end 不应晚于数据末日（板块状态序列可能短于个股数据）
    tracking = [e for e in eps if e.get("status") == "tracking"]
    if tracking:
        bad_track = [e for e in tracking if (e.get("track_end") or "") > (m.get("data_end") or "")]
        check("跟踪中事件track_end不晚于数据末日", not bad_track, f"{len(bad_track)}个越界")
        # 2026-12-19：跟踪中事件必须用到个股数据末日，否则刚触发的事件 daily 只有1个点
        stale = [e for e in tracking if (e.get("track_end") or "") < (m.get("data_end") or "")]
        check("跟踪中事件track_end=个股数据末日", not stale,
              f"{len(stale)}个落后(如 {stale[0]['id'] if stale else ''})")

    # 7) 6个月走势窗口：页面应能读出触发日前约180天的收盘（2026-12-06 用户要求）
    sample = next((e for e in eps if e.get("stocks")), None)
    if sample:
        s0 = sample["stocks"][0]
        try:
            from dashboard.views.double_off import _stock_window
            wd, wc = _stock_window(s0.get("code"), sample["trigger_date"], sample["track_end"])
            has_pre = sum(1 for x in wd if x < sample["trigger_date"])
            check("6个月走势窗口含足够触发前数据", len(wd) >= 30 and has_pre >= 20,
                  f"总{len(wd)}点 触发前{has_pre}点")
        except Exception as e:  # noqa: BLE001
            check("6个月走势窗口函数可运行", False, f"{type(e).__name__}: {str(e)[:100]}")

    # 8) 持仓行业置顶排序（2026-12-06 用户要求）
    try:
        from dashboard.views.double_off import sort_episodes
        fake = [
            {"sector": "881001", "status": "tracking", "trigger_date": "2026-12-01"},
            {"sector": "881002", "status": "tracking", "trigger_date": "2026-12-03"},
            {"sector": "881003", "status": "closed", "trigger_date": "2026-12-04"},
            {"sector": "881004", "status": "tracking", "trigger_date": "2026-11-30"},
        ]
        sorted_e = sort_episodes(fake, mine_codes={"881002", "881003"})
        secs = [e["sector"] for e in sorted_e]
        check("持仓行业事件置顶(优先于跟踪中状态)", secs[:2] == ["881002", "881003"], str(secs))
        # 非持仓组内按日期：881001(12-01) 在 881004(11-30) 前
        check("非持仓组内触发日新→旧", secs[2:] == ["881001", "881004"], str(secs))
    except Exception as e:  # noqa: BLE001
        check("持仓行业排序可运行", False, f"{type(e).__name__}: {str(e)[:100]}")

    # 9) 个股级持仓标记（2026-12-06 用户要求：标出表格里我持仓的那只）
    try:
        from dashboard.views.double_off import build_stock_rows
        fake_stocks = [
            {"code": "600001", "name": "甲", "prior_gain": 1.2, "daily": [],
             "prior_peak_date": "2026-01-01", "drawdown_at_trigger": 60},
            {"code": "600002", "name": "乙", "prior_gain": 1.0, "daily": [],
             "prior_peak_date": "2026-02-01", "drawdown_at_trigger": 55},
        ]
        r = build_stock_rows(fake_stocks, my_stocks={"600002"})
        # 2026-12-20：改为按回撤降序（600001回撤60 > 600002回撤55）
        check("个股按回撤从大到小排", r[0]["个股"].endswith("600001）"), str([x["个股"] for x in r]))
        check("持仓个股带💼标记（不置顶）", "💼" in r[1]["个股"], str(r[1]))
        check("非持仓个股无标记", "💼" not in r[0]["个股"], str(r[0]))
        check("无冗余的『我的持仓』列", "我的持仓" not in r[0], str(list(r[0].keys())))
        from dashboard.views.double_off import sort_stocks_by_drawdown
        mixed = [{"code": "a", "drawdown_at_trigger": 30},
                 {"code": "b", "drawdown_at_trigger": "72"},
                 {"code": "c", "drawdown_at_trigger": None},
                 {"code": "d"}]
        order = [x["code"] for x in sort_stocks_by_drawdown(mixed)]
        check("回撤排序含字符串/None容错", order == ["b", "a", "c", "d"], str(order))
    except Exception as e:  # noqa: BLE001
        check("个股持仓标记可运行", False, f"{type(e).__name__}: {str(e)[:100]}")

    # 10) 持仓股未进名单时也要说明（用户"软件开发没有我的持仓"）
    try:
        from dashboard.views.double_off import split_holdings_in_episode
        epst = [{"code": "600001"}, {"code": "600002"}]
        tr, untr = split_holdings_in_episode(epst, [("600001", "甲"), ("600003", "丙")])
        check("持仓股区分进名单/未进名单", tr == ["600001 甲"] and untr == ["600003 丙"],
              f"tr={tr} untr={untr}")
    except Exception as e:  # noqa: BLE001
        check("持仓股分组可运行", False, f"{type(e).__name__}: {str(e)[:100]}")

    # 11) 红线以 JSON daily 为准，parquet 落后也画到最新（2026-12-18 用户反馈）
    try:
        from dashboard.views.double_off import split_trend_points
        pq_dates = ["2026-06-01", "2026-11-25", "2026-11-26", "2026-11-27"]  # parquet 只到触发后2天
        pq_closes = [10.0, 8.0, 7.5, 7.6]
        jd = [{"date": "2026-11-26", "close": 7.5}, {"date": "2026-12-18", "close": 8.2}]
        pre, post = split_trend_points(pq_dates, pq_closes, jd)
        check("跟踪红线取JSON daily到最新收盘日", post[-1] == ("2026-12-18", 8.2), str(post))
        check("灰线仍取parquet触发前数据", len(pre) >= 2 and all(d < "2026-11-26" for d, _ in pre), str(pre))
    except Exception as e:  # noqa: BLE001
        check("红线取daily可运行", False, f"{type(e).__name__}: {str(e)[:100]}")

    # 12) 页面级兜底：JSON daily 只1点时从 parquet 补全到最新（2026-12-19 截图 bug）
    try:
        import tempfile, shutil
        from unittest.mock import patch
        import dashboard.views.double_off as dob
        td = tempfile.mkdtemp(prefix="doubleread_")
        try:
            pdf = pd.DataFrame({"date": ["2026-12-12", "2026-12-14", "2026-12-15", "2026-12-18"],
                                "close": [10.0, 9.0, 9.5, 9.8]})
            pdf.to_parquet(os.path.join(td, "000892.parquet"), index=False)
            jd = [{"date": "2026-12-14", "close": 9.0, "pct": None}]  # 只有1点
            with patch.object(dob, "STOCK_DIR", td):
                fixed = dob.enrich_daily_from_parquet("000892", "2026-12-14", json.dumps(jd))
            check("JSON只1点时从parquet补全到最新", len(fixed) == 3 and fixed[-1]["date"] == "2026-12-18",
                  str([d["date"] for d in fixed]))
            check("补全后触发至今可算出", dob._cum_pct(fixed) is not None, str(dob._cum_pct(fixed)))
        finally:
            shutil.rmtree(td, ignore_errors=True)
    except Exception as e:  # noqa: BLE001
        check("页面兜底补全可运行", False, f"{type(e).__name__}: {str(e)[:100]}")

    # 2026-12-20：进入板块显示当前九宫格状态（确认版+机会版并排）
    try:
        states = {"881101": {"state": "④强转弱", "raw_state": "⑥弱转强",
                             "trend": "横盘", "date": "2026-12-18"}}
        h = dob.sector_state_html("881101", states)
        check("板块状态徽标含确认版状态", "④强转弱" in h and "确认版" in h, h[:120])
        check("板块状态徽标含机会版状态", "⑥弱转强" in h and "机会版" in h, h[:120])
        check("板块状态徽标含数据日期", "2026-12-18" in h, "")
        check("板块状态徽标无数据时降级为—", "—" in dob.sector_state_html("999999", {}), "")
    except Exception as e:  # noqa: BLE001
        check("板块状态徽标可运行", False, f"{type(e).__name__}: {str(e)[:100]}")

    # 2026-12-20 晚：金叉启动标记（MA5上穿MA10且5/10站上MA20，回测验证通过）
    try:
        import math
        # 构造一段先跌后涨的序列：末端 MA5 上穿 MA10 且双线站上 MA20
        n = 40
        dates = [f"2026-01-{i+1:02d}" for i in range(28)] + [f"2026-02-{i+1:02d}" for i in range(12)]
        closes = [100 - i for i in range(25)] + [76 + i * 2 for i in range(15)]  # 先跌后涨
        g = dob.golden_cross_flag(dates, closes)
        check("金叉启动能识别末端金叉", g is not None, str(g))
        check("金叉启动返回确认日格式", bool(g) and len(g[0]) == 10 and g[1] >= 0, str(g))
        # 纯下跌趋势不应有金叉
        down = dob.golden_cross_flag(dates, [100 - i for i in range(n)])
        check("单边下跌无金叉启动", down is None, str(down))
        # 数据不足时降级
        check("金叉数据不足降级为None", dob.golden_cross_flag(["2026-01-01"], [10.0]) is None, "")
        # 板块徽标带金叉标记
        h2 = dob.sector_state_html("881101", states, ("2026-12-16", 2))
        check("板块徽标含🔥金叉启动", "🔥" in h2 and "金叉启动" in h2 and "2026-12-16" in h2, h2[:200])
        h3 = dob.sector_state_html("881101", states, None)
        check("无金叉时板块徽标不显示标记", "金叉启动" not in h3, "")
        # 个股表格金叉列
        r2 = build_stock_rows(fake_stocks, my_stocks=set(), golden_map={"600002": ("2026-12-16", 2)})
        check("个股表格含金叉启动列", "金叉启动" in r2[0], str(list(r2[0].keys())))
        check("金叉个股标🔥", any("🔥" in row["金叉启动"] for row in r2), str([x["金叉启动"] for x in r2]))
        check("个股金叉标注确认日", any("2026-12-16" in row["金叉启动"] for row in r2),
              str([x["金叉启动"] for x in r2]))
        check("非金叉个股标—", any(row["金叉启动"] == "—" for row in r2), str([x["金叉启动"] for x in r2]))
    except Exception as e:  # noqa: BLE001
        check("金叉启动标记可运行", False, f"{type(e).__name__}: {str(e)[:100]}")

    # 2026-12-21：记录每一次底背离触发日 + 图上标最近一次
    try:
        from data.track_double_off import nine_trigger_dates
        dts = ["d1", "d2", "d3", "d4", "d5", "d6", "d7"]
        sts = ["⑨底背离", "⑨底背离", "⑤中性震荡", "⑨底背离",
               "⑨底背离", "④强转弱", "⑨底背离"]
        check("⑨触发日连续合并为一次", nine_trigger_dates(dts, sts, 0, 5) == ["d1", "d4"],
              str(nine_trigger_dates(dts, sts, 0, 5)))
        check("⑨触发日离开再回来算新的一次", nine_trigger_dates(dts, sts, 0, 7) == ["d1", "d4", "d7"],
              str(nine_trigger_dates(dts, sts, 0, 7)))
        check("⑨触发日窗口裁剪", nine_trigger_dates(dts, sts, 3, 7) == ["d4", "d7"],
              str(nine_trigger_dates(dts, sts, 3, 7)))
        # 生成数据里事件都带 nine_dates/last_nine_date（若 JSON 已重建）
        try:
            from config.settings import PERSIST_DIR as _PD
            tp = os.path.join(str(_PD), "double_off_tracking.json")
            if not os.path.exists(tp):
                tp = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                  "config", "double_off_tracking.json")
            dd = json.load(open(tp, encoding="utf-8"))
            eps = dd.get("episodes") or []
            with_last = [e for e in eps if e.get("last_nine_date")]
            check("事件含最近⑨日期字段", len(with_last) == len(eps) and len(eps) > 0,
                  f"{len(with_last)}/{len(eps)}")
            multi = [e for e in eps if len(e.get("nine_dates") or []) > 1]
            check("至少有多事件记录多次⑨", len(multi) > 0, f"{len(multi)}个多次触发事件")
            valid = all(e["last_nine_date"] == (e.get("nine_dates") or [None])[-1]
                        for e in eps if e.get("last_nine_date"))
            check("最近⑨=触发日列表最后一个", valid, "")
        except Exception as e:  # noqa: BLE001
            check("JSON九日期字段可运行", False, f"{type(e).__name__}: {str(e)[:100]}")
    except Exception as e:  # noqa: BLE001
        check("⑨触发日自检可运行", False, f"{type(e).__name__}: {str(e)[:100]}")

    # 2026-12-21：_load 选更新版本（旧live不得覆盖新static，云端持久卷残留坑）
    try:
        import tempfile as _tf
        td = _tf.mkdtemp()
        old = os.path.join(td, "old.json")
        new = os.path.join(td, "new.json")
        json.dump({"_meta": {"schema_version": 1, "generated_at": "2026-12-21 05:00"},
                   "episodes": [{"sector": "881125", "last_nine_date": "OLD"}]},
                  open(old, "w", encoding="utf-8"))
        json.dump({"_meta": {"schema_version": 2, "generated_at": "2026-12-21 00:17"},
                   "episodes": [{"sector": "881125", "last_nine_date": "NEW"}]},
                  open(new, "w", encoding="utf-8"))
        orig_live, orig_static = dob.LIVE_PATH, dob.STATIC_PATH
        try:
            dob.LIVE_PATH, dob.STATIC_PATH = old, new
            dob._load.clear()  # _load 带 @st.cache_data，须清缓存否则第二次测试拿旧结果
            d = dob._load()
            check("旧schema的live不覆盖新static", d["episodes"][0]["last_nine_date"] == "NEW",
                  str(d["_meta"]))
        finally:
            dob.LIVE_PATH, dob.STATIC_PATH = orig_live, orig_static
        # 反向：新live（同schema更新）应胜出
        newer = os.path.join(td, "newer.json")
        json.dump({"_meta": {"schema_version": 2, "generated_at": "2026-12-21 06:00"},
                   "episodes": [{"sector": "881125", "last_nine_date": "LIVE"}]},
                  open(newer, "w", encoding="utf-8"))
        try:
            dob.LIVE_PATH, dob.STATIC_PATH = newer, new
            dob._load.clear()
            d = dob._load()
            check("新live同schema更新时胜出", d["episodes"][0]["last_nine_date"] == "LIVE",
                  str(d["_meta"]))
        finally:
            dob.LIVE_PATH, dob.STATIC_PATH = orig_live, orig_static
            dob._load.clear()
    except Exception as e:  # noqa: BLE001
        check("_load版本选择可运行", False, f"{type(e).__name__}: {str(e)[:100]}")

print(f"\n{len(PASS)} PASS / {len(FAIL)} FAIL")
for n, dd in FAIL:
    print(f"  FAIL {n} {dd}")
sys.exit(1 if FAIL else 0)

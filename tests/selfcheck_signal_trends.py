"""买入/持有信号行业走势 + 上一轮上涨周期翻倍个股前 5 —— 自检（防假绿）。

覆盖 2026-11-08 新增功能：
  - model/swing_cycle.py：ZigZag 上一轮上涨周期识别（纯函数）
  - data/build_stock_hist.py：离线板块→成分股映射、中文列归一化、空输入不崩
  - rotation._scan_cycle_gainers：缓存扫描 + 「涨幅>100%」过滤 + 排序
  - rotation._render_signal_trends：真实渲染（左右分栏：左行业迷你走势 / 右 5 只个股
    数据与迷你走势，逐列位置追踪验证 + 空数据降级）

做法：把板块 K 线复制到临时持久目录，并造 5 只假个股（周期涨幅 250/180/120/60/40%），
再跑真实渲染函数。这样既验证筛选/排序，又验证页面不会白屏。

运行：python tests/selfcheck_signal_trends.py
退出码 0 = 全 PASS，非 0 = 有 FAIL。无 pytest 依赖。
"""
import datetime
import io
import json
import os
import shutil
import sys
import tempfile
from unittest.mock import MagicMock

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"  PASS  {name}  {detail}")
    else:
        FAIL.append(name)
        print(f"  FAIL  {name}  {detail}")


# ============================================================
# 1. 周期识别纯函数（不依赖任何数据目录）
# ============================================================
def test_swing_cycle():
    from model.swing_cycle import find_last_up_cycle, last_cycle_gain

    def run(prices, thr=0.20):
        dates = [f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}" for i in range(len(prices))]
        return find_last_up_cycle(dates, prices, threshold=thr)

    up = run([10 + 15 * i / 39 for i in range(40)])
    check("单边上行 10→25 识别 +150%", up and abs(up["gain"] - 1.5) < 0.01,
          f"{up['gain']:.3f}" if up else "None")
    check("仍在上涨标记进行中", bool(up and up["ongoing"]), "")

    v = [20 - 10 * i / 20 for i in range(21)] + [10 + 20 * i / 20 for i in range(1, 21)]
    cyc_v = run(v)
    check("V 型 20→10→30 取最近的 10→30（+200%）",
          cyc_v and abs(cyc_v["gain"] - 2.0) < 0.02,
          f"{cyc_v['gain']:.3f}" if cyc_v else "None")

    check("横盘不构成上涨周期", run([10, 10.05, 9.98, 10.02] * 10) is None, "")
    check("单边下跌不构成上涨周期",
          run([30 - 20 * i / 39 for i in range(40)]) is None, "")
    check("样本不足返回 None（<30 根）", run([10, 11, 12]) is None, "")

    two = ([10 + 10 * i / 10 for i in range(11)]
           + [20 - 6 * i / 10 for i in range(1, 11)]
           + [14 + 26 * i / 20 for i in range(1, 21)])
    cyc_two = run(two)
    check("两段上涨取最近一段（14→40 ≈ +186%）",
          cyc_two and abs(cyc_two["gain"] - 26 / 14) < 0.02,
          f"{cyc_two['gain'] * 100:.1f}%" if cyc_two else "None")
    check("非数字/异常输入不崩", last_cycle_gain(["a", "b"], [1, 2]) is None, "")


# ============================================================
# 2. 抓取模块：离线映射与归一化
# ============================================================
def test_build_stock_hist():
    from data.build_stock_hist import (
        _normalize, offline_sector_components, build, full_market_universe,
        prioritized_universe, _load_json,
    )

    m = offline_sector_components(["881272", "881155", "881135"])
    check("离线映射：软件开发成分股非空", len(m.get("881272", [])) > 10,
          f"{len(m.get('881272', []))} 只")
    check("合并映射补齐了原先缺的「纺织制造」", len(m.get("881135", [])) > 0,
          f"{len(m.get('881135', []))} 只")

    from data.build_stock_hist import _is_a_share, A_SHARE_PREFIXES
    all_codes = [c for v in m.values() for c in v]
    check("成分股只保留沪深 A 股（B股/北交所/三板过滤）",
          all(_is_a_share(c) for c in all_codes) and len(all_codes) > 0,
          f"{len(all_codes)} 只，非A股 {sum(1 for c in all_codes if not _is_a_share(c))} 只")
    check("B股/北交所代码确实被过滤（900/200/43/83/87/92 开头）",
          not any(str(c).startswith(("900", "200", "43", "83", "87", "92"))
                  for c in all_codes), "")
    check("_is_a_share 白名单判定", _is_a_share("600001") and _is_a_share("300750")
          and not _is_a_share("900901") and not _is_a_share("200596")
          and not _is_a_share("832000") and not _is_a_share("abc"), "")
    # 2026-11-15：成分股只保留沪深 A 股（排除沪B 900/深B 200/北交所 43/83/87/92 等）
    _A_PREFIX = ("600", "601", "603", "605", "688", "689",
                 "000", "001", "002", "003", "300", "301", "302")
    _bad = [c for vals in m.values() for c in vals
            if not (len(c) == 6 and c.isdigit() and c[:3] in _A_PREFIX)]
    check("离线映射只返回沪深 A 股（无 B 股/北交所）", not _bad, f"非A股: {_bad[:5]}")

    all_u = _load_json("em_industry_universe.json")
    full_map = offline_sector_components(list(all_u.keys()))
    covered = sum(1 for v in full_map.values() if v)
    check("离线映射覆盖全部 881 板块", covered == len(all_u), f"{covered}/{len(all_u)}")
    check("全市场股票清单 >5000 只", len(full_market_universe()) > 5000,
          f"{len(full_market_universe())} 只")
    check("全市场候选包含信号行业成分股且不重复",
          len(prioritized_universe()) == len(set(prioritized_universe())), "")

    raw = pd.DataFrame({"日期": ["2026-11-05", "2026-11-06"],
                        "收盘": [10.0, 10.5], "最高": [10.2, 10.6],
                        "最低": [9.7, 10.0], "成交量": [1000, 1200]})
    norm = _normalize(raw)
    check("中文列归一化为英文",
          list(norm.columns)[:3] == ["date", "close", "high"] or
          {"date", "close"} <= set(norm.columns), str(list(norm.columns)))
    check("空输入 build 返回零统计不崩",
          build([])["candidates"] == 0, "")


# ============================================================
# 3. 页面渲染（真实函数 + 临时数据目录）
# ============================================================
def _make_fixture(tmp: str):
    idx_src = os.path.join(ROOT, ".persist", "parquet", "index_hist")
    idx_dst = os.path.join(tmp, "parquet", "index_hist")
    if os.path.isdir(idx_src) and not os.path.isdir(idx_dst):
        shutil.copytree(idx_src, idx_dst)

    hist = os.path.join(tmp, "parquet", "stock_hist")
    os.makedirs(hist, exist_ok=True)

    def make(code, total_gain, n=160):
        closes = [10.0] * 60 + [10.0 * (1 + total_gain * i / 100) for i in range(1, 101)]
        dates = pd.date_range("2026-03-01", periods=len(closes), freq="D").strftime("%Y-%m-%d")
        pd.DataFrame({"date": dates, "open": closes, "high": closes,
                      "low": closes, "close": closes, "volume": 1000}).to_parquet(
            os.path.join(hist, f"{code}.parquet"), index=False)

    for code, g in [("600001", 2.5), ("600002", 1.8), ("600003", 1.2),
                    ("600004", 0.85), ("600005", 0.6), ("600006", 0.4)]:
        make(code, g)
    with open(os.path.join(tmp, "stock_names.json"), "w", encoding="utf-8") as f:
        json.dump({"600001": "翻倍甲", "600002": "翻倍乙", "600003": "翻倍丙",
                   "600004": "强势己", "600005": "半倍丁", "600006": "小涨戊"},
                  f, ensure_ascii=False)


def _stub_streamlit():
    def _dec(*a, **k):
        if len(a) == 1 and callable(a[0]) and not k:
            return a[0]
        return lambda f: f

    st = MagicMock()
    st.session_state = {}
    st.cache_data = _dec
    st.cache_resource = _dec
    # @st.dialog 必须是直通装饰器，否则被装饰函数会变成 MagicMock（假绿）
    st.dialog = lambda *a, **k: (lambda f: f)
    # 关键：MagicMock 默认真值恒 True，放大按钮会被当成「已点击」→ 全页弹窗
    st.button.return_value = False

    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    st.spinner.return_value = _Ctx()
    st.container.return_value = _Ctx()
    st.expander.return_value = _Ctx()
    st.columns.side_effect = lambda spec, **kw: [
        MagicMock() for _ in range(spec if isinstance(spec, int) else len(spec))]
    return st


def test_render(tmp: str):
    st = _stub_streamlit()
    caps, figs, labels, card_fig_counts = [], [], [], []
    # 列位置追踪：记录每张图落在卡片内第几列，验证「行业在左、个股在右」
    col_specs, fig_cols, cur = [], [], {"card": -1, "col": None}

    class _TrackedCard:
        """记录每张行业卡片里画了几张图，用于验证行业图与个股图确实在同一卡内。"""
        def __enter__(self):
            self._start = len(figs)
            cur["card"] += 1
            cur["col"] = None
            return self

        def __exit__(self, *exc):
            card_fig_counts.append(len(figs) - self._start)
            cur["col"] = None
            return False

    class _TrackedCol:
        def __init__(self, idx):
            self.idx = idx

        def __enter__(self):
            cur["col"] = self.idx
            return self

        def __exit__(self, *exc):
            cur["col"] = None
            return False

    def _columns(spec, **kw):
        n = spec if isinstance(spec, int) else len(spec)
        col_specs.append((cur["card"],
                          tuple(spec) if isinstance(spec, (list, tuple)) else spec))
        return [_TrackedCol(i) for i in range(n)]

    st.columns.side_effect = _columns
    st.caption.side_effect = lambda t="", *a, **k: caps.append(str(t))
    st.subheader.side_effect = lambda t, *a, **k: caps.append("##" + str(t))
    st.info.side_effect = lambda t="", *a, **k: caps.append("INFO:" + str(t))
    st.plotly_chart.side_effect = lambda fig, *a, **k: (
        figs.append(fig), fig_cols.append((cur["card"], cur["col"])))
    st.expander.side_effect = lambda label=None, **kw: (
        labels.append(str(label)), _TrackedCard())[1]
    sys.modules["streamlit"] = st

    import importlib
    import config.settings as settings
    import dashboard.views.rotation as rot
    # 确保模块级 PARQUET_DIR 指向临时目录（其它自检可能已 import 过，重载一次）
    importlib.reload(settings)
    importlib.reload(rot)

    state_df = pd.DataFrame([
        {"sector_code": "881272", "sector_name": "软件开发", "state": "⑥弱转强",
         "raw_state": "⑥弱转强", "trend": "上涨"},
        {"sector_code": "881155", "sector_name": "银行", "state": "⑨底背离",
         "raw_state": "⑨底背离", "trend": "下跌"},
        {"sector_code": "881149", "sector_name": "铁路公路", "state": "②稳健上行",
         "raw_state": "②稳健上行", "trend": "上涨"},
        # 确认版是「下跌中继」，原始版却是「⑨底背离」→ 应作为「仅原始版」补进来
        {"sector_code": "881101", "sector_name": "种植业与林业", "state": "⑧下跌中继",
         "raw_state": "⑨底背离", "trend": "下跌"},
    ])

    # 让所有行业的成分股都指向 fixture 里的 5 只，验证「每个行业各自前5只」
    fixture_codes = ["600001", "600002", "600003", "600004", "600005", "600006"]
    rot.offline_sector_components = lambda codes: {str(c): list(fixture_codes) for c in codes}

    rows = rot._signal_sector_rows(state_df)
    check("信号行业清单含确认版 3 个 + 仅原始版 1 个",
          len(rows) == 4 and sum(1 for r in rows if r["source"] == "raw_only") == 1,
          str([(r["name"], r["source"]) for r in rows]))
    check("确认版已有的行业不重复出现",
          len({r["code"] for r in rows}) == 4, "")

    ok = True
    try:
        rot._render_signal_trends(state_df)
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"       渲染异常: {type(e).__name__}: {e}")
    text = "\n".join(caps)
    check("页面渲染不抛异常", ok, "")
    check("出现合并后的区块标题（行业走势 + 该行业前5只）",
          "买入 / 持有信号行业走势 + 该行业前 5 只翻倍股" in text, "")
    check("买入/持有行业被列出（铁路公路/软件开发/银行）",
          all(k in text for k in ("铁路公路", "软件开发", "银行")), "")
    check("原始版独有的买入行业也进图（种植业与林业）", "种植业与林业" in text, "")
    check("原始版独有行业带「仅原始版」标注", "仅原始版" in text, "")
    check("卡片标题含近60日涨幅与翻倍股数",
          any("近60日" in l and "翻倍股" in l for l in labels),
          labels[0][:100] if labels else "无卡片")
    check("行业图与该行业个股图放在同一张卡（>=4 张图/卡）",
          bool(card_fig_counts) and max(card_fig_counts) >= 4,
          f"各卡图数 {card_fig_counts}")

    # ---- 左右分栏布局（行业在左、5 只个股在右）----
    check("卡片采用左右分栏：1 个行业列 + 5 个个股列",
          any(isinstance(s, tuple) and len(s) == 1 + rot.STOCK_CYCLE_TOP_N
              for _, s in col_specs),
          str(col_specs[:2]))
    check("左列（第 0 列）行业列比个股列宽",
          any(isinstance(s, tuple) and len(s) > 1 and s[0] > s[1]
              for _, s in col_specs),
          str(col_specs[:1]))
    per_card = {}
    for c, col in fig_cols:
        per_card.setdefault(c, []).append(col)
    layout_ok = bool(per_card) and all(
        sum(1 for x in cols if x == 0) == 1
        and all(x is not None and 1 <= x <= rot.STOCK_CYCLE_TOP_N
                for x in cols if x != 0)
        for cols in per_card.values()
    )
    check("行业迷你走势图只在左列，个股迷你走势图全在右侧列",
          layout_ok, str({c: cols for c, cols in per_card.items()}))
    check("右侧确实画出了个股图（非只有行业图）",
          sum(1 for _, col in fig_cols if col is not None and col >= 1) >= 3,
          f"右列图数 {sum(1 for _, col in fig_cols if col is not None and col >= 1)}")

    check("翻倍 3 只 + 不足5只放宽纳入 85% 的强势己，60%/40% 仍排除",
          all(k in text for k in ("翻倍甲", "翻倍乙", "翻倍丙", "强势己", "80%+ 放宽"))
          and "半倍丁" not in text and "小涨戊" not in text, "")
    check("卡片标题标注放宽数量",
          any("放宽 1 只（80%+）" in l for l in labels), str(labels[:1]))
    check("个股图 + 行业图都画出来了（>=6 张）", len(figs) >= 6, f"{len(figs)} 张")

    cycles, cov = rot._scan_all_cycles()
    check("全市场周期扫描返回代码→周期映射",
          len(cycles) == 6 and cycles["600001"]["gain"] > 2.0, str(list(cycles)))
    g, cov = rot._scan_cycle_gainers()
    check("扫描结果按涨幅降序",
          [round(float(x["gain"]), 2) for x in g] == [2.5, 1.8, 1.2],
          str([round(float(x["gain"]), 2) for x in g]))
    check("覆盖统计包含文件数与截至日",
          cov["files"] == 6 and bool(cov["latest"]), str(cov))


def test_empty_cache(tmp: str):
    """个股缓存为空时必须给出抓取指引，而不是白屏/报错。"""
    empty = os.path.join(tmp, "empty_persist")
    os.makedirs(os.path.join(empty, "parquet", "stock_hist"), exist_ok=True)
    os.environ["PERSISTENT_STORAGE_DIR"] = empty

    st = _stub_streamlit()
    caps = []
    st.caption.side_effect = lambda t="", *a, **k: caps.append(str(t))
    st.subheader.side_effect = lambda t, *a, **k: caps.append("##" + str(t))
    st.info.side_effect = lambda t, *a, **k: caps.append("INFO:" + str(t))
    st.plotly_chart.side_effect = lambda fig, *a, **k: None
    sys.modules["streamlit"] = st

    import importlib
    import config.settings as settings
    import dashboard.views.rotation as rot
    importlib.reload(settings)
    importlib.reload(rot)

    state_df = pd.DataFrame([{"sector_code": "881155", "sector_name": "银行",
                              "state": "⑨底背离", "raw_state": "⑨底背离", "trend": "下跌"}])
    ok = True
    try:
        rot._render_signal_trends(state_df)
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"       渲染异常: {type(e).__name__}: {e}")
    text = "\n".join(caps)
    check("空缓存不抛异常", ok, "")
    check("空缓存给出抓取指引（手动刷新全部数据）",
          "手动刷新全部数据" in text, "")


def test_bootstrap_trigger(tmp: str):
    """个股日线覆盖不足时的自动补齐触发（app._maybe_bootstrap_stock_hist）。"""
    from contextlib import ExitStack
    from pathlib import Path
    from unittest import mock
    import dashboard.app as app

    class _T:
        def __init__(self, target=None, daemon=None):
            self.target = target

        def start(self):
            if self.target:
                self.target()

    def _run(persist_dir, has_file=False, cached_count=None):
        # 每个场景模拟一次独立判定周期：清掉 60 秒判定节流标记（2026-11-15 切页
        # 提速加入的会话节流），否则同一 mock 会话内后续场景被节流挡住（假红）
        app.st.session_state.pop("_bootstrap_check_at", None)
        pdir = os.path.join(persist_dir, "parquet")
        sdir = os.path.join(pdir, "stock_hist")
        os.makedirs(sdir, exist_ok=True)
        if has_file:
            pd.DataFrame({"date": ["2026-11-06"], "close": [10.0]}).to_parquet(
                os.path.join(sdir, "600001.parquet"), index=False)
        calls = {"n": 0}
        fake_parquet_dir = type(
            "P", (),
            {"__fspath__": lambda s: pdir,
             "__truediv__": lambda s, k: Path(pdir) / k})()

        with ExitStack() as stack:
            stack.enter_context(mock.patch("config.settings.PARQUET_DIR", fake_parquet_dir))
            stack.enter_context(mock.patch("config.settings.PERSIST_DIR", Path(persist_dir)))
            stack.enter_context(mock.patch.object(app, "_load_progress", return_value={}))
            stack.enter_context(mock.patch.object(
                app, "_background_pipeline_run",
                side_effect=lambda: calls.__setitem__("n", calls["n"] + 1)))
            mt = stack.enter_context(mock.patch.object(app, "threading"))
            if cached_count is not None:
                stack.enter_context(mock.patch.object(
                    app, "_stock_hist_cached_count", return_value=cached_count))
            mt.Thread.side_effect = lambda target=None, daemon=None: _T(target, daemon)
            app._maybe_bootstrap_stock_hist()
        return calls["n"], os.path.exists(os.path.join(persist_dir, ".stock_hist_bootstrap_v2_at"))

    empty_dir = os.path.join(tmp, "boot_empty")
    os.makedirs(empty_dir, exist_ok=True)
    n1, marked = _run(empty_dir)
    check("缓存为空 → 自动触发一次后台管线", n1 == 1, f"触发 {n1} 次")
    check("触发后写入节流标记（v2）", marked, "")

    n2, _ = _run(empty_dir)
    check("标记新鲜期内（10 分钟内）不重复触发", n2 == 0, f"触发 {n2} 次")

    # 关键回归：重建打断抓取后，不能因 24h 硬节流永久卡住
    mp = os.path.join(empty_dir, ".stock_hist_bootstrap_v2_at")
    old = datetime.datetime.now().timestamp() - 660
    os.utime(mp, (old, old))
    n5, _ = _run(empty_dir)
    check("标记超过 10 分钟且覆盖仍不足 → 自动再补一轮", n5 == 1, f"触发 {n5} 次")

    has_dir = os.path.join(tmp, "boot_has")
    os.makedirs(has_dir, exist_ok=True)
    n3, _ = _run(has_dir, has_file=True, cached_count=6000)
    check("全市场覆盖足够 → 不触发", n3 == 0, f"触发 {n3} 次")

    partial = os.path.join(tmp, "boot_partial")
    os.makedirs(partial, exist_ok=True)
    n4, _ = _run(partial, has_file=True, cached_count=393)
    check("仅有信号行业 393 只（口径升级后覆盖不足）→ 重新触发", n4 == 1,
          f"触发 {n4} 次")


def test_stale_pipeline_reap(tmp: str):
    """重建遗留的 running 状态必须自动清理（否则补齐 + 手动刷新全被锁死）。"""
    from pathlib import Path
    from unittest import mock
    import dashboard.app as app

    p = Path(tmp) / "stale_progress.json"

    def _write(d):
        p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

    def _read():
        return json.loads(p.read_text(encoding="utf-8"))

    with mock.patch.object(app, "PIPELINE_PROGRESS_PATH", p), \
         mock.patch.object(app, "LOG_DIR", Path(tmp)):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        old = (datetime.datetime.now() - datetime.timedelta(hours=2)).isoformat(timespec="seconds")

        _write({"status": "running", "pid": -999, "last_heartbeat": now})
        check("重建后进程号不同 → 立即清理遗留 running",
              app._reap_stale_pipeline() is True, "")
        check("清理后状态改为 failed 并写明原因",
              _read().get("status") == "failed" and "重启中断" in _read().get("error", ""),
              str(_read())[:80])

        _write({"status": "running", "pid": os.getpid(), "last_heartbeat": now})
        check("同一进程内正常 running 不被误杀",
              app._reap_stale_pipeline() is False and _read().get("status") == "running", "")

        _write({"status": "running", "last_heartbeat": old})
        check("旧格式无 pid + 心跳超时 → 按 30 分钟口径清理",
              app._reap_stale_pipeline() is True, "")

        _write({"status": "running", "last_heartbeat": now})
        check("旧格式无 pid 但心跳新鲜 → 不误伤",
              app._reap_stale_pipeline() is False, "")

        _write({"status": "running", "pid": -999, "last_heartbeat": now})

        class _T:
            def __init__(self, target=None, daemon=None):
                pass

            def start(self):
                pass

        with mock.patch.object(app.threading, "Thread", _T):
            started, msg = app.run_manual_data_update()
        check("遗留 running 不再锁死「手动刷新全部数据」", started is True, msg[:40])


def test_cycle_index(tmp: str):
    """索引落盘 + 页面优先读索引（全市场时不在请求里逐只算）。"""
    from pathlib import Path
    from unittest import mock
    import importlib
    import config.settings as settings
    import data.build_stock_hist as bsh
    import dashboard.views.rotation as rot

    os.environ["PERSISTENT_STORAGE_DIR"] = tmp
    importlib.reload(settings)
    importlib.reload(bsh)
    importlib.reload(rot)

    idx = os.path.join(tmp, "parquet", "cache", "stock_cycles.parquet")
    with mock.patch.object(bsh, "CYCLE_INDEX_PATH", Path(idx)), \
         mock.patch.object(bsh, "PARQUET_DIR", Path(os.path.join(tmp, "parquet"))):
        res = bsh.build_cycle_index()
    check("周期索引落盘成功", bool(res.get("ok")) and res.get("rows") == 6,
          str(res))
    check("索引文件存在", os.path.exists(idx), "")

    cycles, cov = rot._scan_all_cycles()
    check("页面从索引读取（index=True）", cov.get("index") is True, str(cov))
    check("索引里 5 只周期涨幅正确",
          len(cycles) == 6 and abs(cycles["600001"]["gain"] - 2.5) < 0.01,
          str({k: round(v["gain"], 2) for k, v in cycles.items()}))
    check("覆盖统计带数据截至日", bool(cov.get("latest")), str(cov))
    # 2026-11-23：榜单日期必须标注口径（个股 vs 板块），否则用户误以为两处日期矛盾
    src = Path(ROOT, "dashboard/views/rotation.py").read_text(encoding="utf-8")
    check("榜单日期标注'个股数据'+口径说明",
          "个股数据" in src and "口径不同" in src and "滞后" in src,
          "源码缺少个股/板块日期口径标注")
    # 滞后提示必须用「抽样落后占比」+ st.warning 醒目呈现——
    # 只看索引 latest_date.max() 会被单只最新个股掩盖，用户反馈"没看到滞后提示"。
    check("滞后提示用抽样落后占比+warning醒目显示",
          "stock_hist_is_stale()" in src and "st.warning(" in src
          and "整体滞后" in src,
          "滞后提示退化成只看最新一只日期或藏在caption里")


def test_fill_full_market(tmp: str):
    """一次后台任务循环补到覆盖达标（不依赖页面 rerun 每 10 分钟踢一脚）。"""
    from pathlib import Path
    from unittest import mock
    import data.build_stock_hist as bsh

    idx = Path(tmp) / "cycle_index_ok.parquet"
    # 真实 parquet（行数 >= 缓存文件数 × 0.9），否则 cycle_index_stale() 读坏文件会判为过期
    import pandas as pd
    pd.DataFrame({"code": [f"{i:06d}" for i in range(5000)]}).to_parquet(str(idx))

    def _run(seq, oks, max_rounds=5):
        state = {"i": 0, "enrich": 0}
        bc_mock = mock.MagicMock(return_value={"ok": True})

        def _count():
            return seq[min(state["i"], len(seq) - 1)]

        def _enrich():
            k = state["enrich"]
            state["enrich"] += 1
            state["i"] += 1
            return {"ok": oks[min(k, len(oks) - 1)], "failed": 0, "skipped": 0}

        # 新鲜度跟随覆盖数：>=3000 判新鲜（未落后），否则判陈旧。
        # 这样 r1 文件数够且新鲜→快路径一轮；r2 补到 3200 后新鲜→退出；
        # r3/r4 始终不足→判陈旧→受连续无新增/最大轮数约束。
        def _fresh(**kw):
            return (not _count() >= 3000, 0.0)

        with mock.patch.object(bsh, "_cached_stock_count", side_effect=_count), \
             mock.patch.object(bsh, "enrich_stock_hist", side_effect=_enrich), \
             mock.patch.object(bsh, "stock_hist_is_stale", side_effect=_fresh), \
             mock.patch.object(bsh, "CYCLE_INDEX_PATH", idx), \
             mock.patch.object(bsh, "build_cycle_index", bc_mock), \
             mock.patch.object(bsh.time, "sleep", return_value=None):
            res = bsh.fill_full_market(min_stocks=3000, max_rounds=max_rounds,
                                       wall_clock=3600)
        return res, state["enrich"], bc_mock

    r1, n1, bc1 = _run([5000], [0])
    check("覆盖达标且数据新鲜 → 只跑一轮常规增量，不重复抓全市场",
          n1 == 1 and r1["rounds"] == 1 and r1["done"] and "常规增量" in r1["reason"],
          f"轮数 {r1['rounds']} / {r1['reason']}")
    check("日常路径每日无条件重建周期索引（行情变动反映到榜单）",
          bc1.called, "")

    # 2026-11-23 关键回归：文件数够但数据陈旧（种子包旧数据）→ 不能只跑一轮就 done，
    # 必须进入多轮循环继续补，直到新鲜或连续无新增。
    def _run_stale(seq, oks, max_rounds=5):
        state = {"i": 0, "enrich": 0}
        def _count():
            return seq[min(state["i"], len(seq) - 1)]
        def _enrich():
            k = state["enrich"]
            state["enrich"] += 1
            state["i"] += 1
            return {"ok": oks[min(k, len(oks) - 1)], "failed": 0, "skipped": 0}
        with mock.patch.object(bsh, "_cached_stock_count", side_effect=_count), \
             mock.patch.object(bsh, "enrich_stock_hist", side_effect=_enrich), \
             mock.patch.object(bsh, "stock_hist_is_stale", return_value=(True, 0.8)), \
             mock.patch.object(bsh, "CYCLE_INDEX_PATH", idx), \
             mock.patch.object(bsh, "build_cycle_index", mock.MagicMock()), \
             mock.patch.object(bsh.time, "sleep", return_value=None):
            res = bsh.fill_full_market(min_stocks=3000, max_rounds=max_rounds,
                                       wall_clock=3600)
        return res, state["enrich"]

    rs, ns = _run_stale([5000], [100] * 5)
    check("文件数够但个股数据陈旧 → 多轮补齐而非一轮即停",
          ns >= 2 and rs["rounds"] >= 2,
          f"轮数 {rs['rounds']} / {rs['reason']}")

    r2, n2, _ = _run([100, 1200, 2500, 3200], [1000] * 4)
    check("覆盖不足 → 同一次任务内循环补到达标",
          n2 == 3 and r2["done"] and r2["cached"] >= 3000,
          f"轮数 {r2['rounds']} 缓存 {r2['cached']} / {r2['reason']}")

    r3, n3, _ = _run([100, 100, 100, 100], [0, 0, 0])
    check("连续两轮无新增 → 提前停止，不死循环",
          n3 == 2 and not r3["done"] and "连续两轮" in r3["reason"],
          f"轮数 {r3['rounds']} / {r3['reason']}")

    r4, n4, _ = _run([100, 200, 300, 400, 500], [1, 1, 1, 1, 1], max_rounds=3)
    check("始终不达标 → 受最大轮数约束",
          n4 == 3 and not r4["done"] and "最大轮数" in r4["reason"],
          f"轮数 {r4['rounds']} / {r4['reason']}")


def test_seed_package(tmp: str):
    """种子包分卷随仓库发布：每卷 <10MiB，云端启动即释放全量数据。"""
    from pathlib import Path
    from unittest import mock
    import zipfile
    import data.seed_stock_data as seed

    base = Path(tmp) / "seed_case"
    persist = base / "persist"
    parquet = persist / "parquet"
    hist = parquet / "stock_hist"
    cache = parquet / "cache"
    hist.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)

    # 造 6 只（多于两列，验证生成时只保留 date/close）
    for code in ("600001", "600002", "600003", "600004", "600005", "600006"):
        pd.DataFrame({
            "date": [f"2026-01-{i + 1:02d}" for i in range(30)],
            "close": [10.0 + i for i in range(30)],
            "open": [10.0 + i for i in range(30)],
            "volume": [100] * 30,
        }).to_parquet(hist / f"{code}.parquet", index=False)
    pd.DataFrame({"code": [f"60000{i}" for i in range(1, 7)],
                  "gain": [2.5, 1.8, 1.2, 0.85, 0.6, 0.4],
                  "latest_date": ["2026-01-30"] * 6}).to_parquet(
        cache / "stock_cycles.parquet", index=False)
    (persist / "stock_names.json").write_text(
        json.dumps({"600001": "翻倍甲"}, ensure_ascii=False), encoding="utf-8")

    seed_dir = base / "seed"
    # 故意把分卷阈值压到极小，强制生成多卷，验证分卷逻辑而非偶然 1 卷
    with mock.patch.object(seed, "PARQUET_DIR", parquet), \
         mock.patch.object(seed, "PERSIST_DIR", persist), \
         mock.patch.object(seed, "MAX_PART_BYTES", 700):
        built = seed.build_seed_zip(seed_dir)
    parts = built["parts"]
    check("种子包生成多卷：6 只 + 索引 + 名称表",
          built["stocks"] == 6 and built["index"] and built["names"] and len(parts) >= 2,
          f"{len(parts)} 卷 / {built['stocks']} 只")
    check("每一卷都 < 10 MiB（ModelScope 非 LFS 硬限制）",
          all(p["bytes"] < 10 * 1024 * 1024 for p in parts),
          str([round(p["bytes"] / 1024, 1) for p in parts]))
    check("自定义目录生成不污染真实 SEED_DIR",
          all((seed_dir / p["name"]).exists() for p in parts), str(seed_dir))

    # 汇总所有卷，确认 6 只都在、且只保留 date/close 两列
    all_names, cols = [], []
    for p in parts:
        with zipfile.ZipFile(seed_dir / p["name"]) as z:
            for n in z.namelist():
                if n.startswith("stock_hist/"):
                    all_names.append(n)
                    cols = list(pd.read_parquet(io.BytesIO(z.read(n))).columns)
    check("多卷合计覆盖全部 6 只个股", len(all_names) == 6, str(all_names))
    check("种子包只保留 date/close 两列", cols == ["date", "close"], str(cols))

    # 模拟云端：持久卷为空，只有仓库里的分卷
    cloud = base / "cloud"
    c_parquet = cloud / "parquet"
    (c_parquet / "stock_hist").mkdir(parents=True, exist_ok=True)
    (c_parquet / "stock_hist" / "600001.parquet").write_bytes(b"KEEP_ME")
    # 模拟云端残留的过时旧索引（0 行，远小于缓存文件数）→ 必须被种子包索引覆盖
    (c_parquet / "cache").mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"code": pd.Series(dtype=str)}).to_parquet(
        c_parquet / "cache" / "stock_cycles.parquet", index=False)
    with mock.patch.object(seed, "PARQUET_DIR", c_parquet), \
         mock.patch.object(seed, "PERSIST_DIR", cloud), \
         mock.patch.object(seed, "SEED_DIR", seed_dir), \
         mock.patch.object(seed, "SEED_ZIP", seed_dir / "stock_data.zip"):
        r1 = seed.restore_seed_if_needed()
        check("云端启动遍历所有分卷补齐个股 + 索引 + 名称表",
              r1["status"] == "ok" and r1["parts"] == len(parts)
              and r1["restored"] == 5 and r1["index"] and r1["names"]
              and r1["total"] == 6, str(r1))
        check("种子包绝不覆盖云端已有文件",
              (c_parquet / "stock_hist" / "600001.parquet").read_bytes() == b"KEEP_ME", "")
        check("周期索引与名称表已释放到正确位置",
              (c_parquet / "cache" / "stock_cycles.parquet").exists()
              and (cloud / "stock_names.json").exists(), "")
        _idx_rows = len(pd.read_parquet(c_parquet / "cache" / "stock_cycles.parquet"))
        check("过时旧索引被种子包全量索引覆盖（修复「已扫描 0/40」）",
              _idx_rows == 6, f"索引 {_idx_rows} 行")
        r2 = seed.restore_seed_if_needed()
        check("再次调用幂等（skip，无重复写盘）",
              r2["status"] == "skip" and r2["restored"] == 0, str(r2))

        # 2026-12-20 根因回归：多数个股已新、少数落后（影视院线8只停12-14），
        # 整体采样判定「30%落后<50%阈值」会漏掉。新逻辑逐文件比对末日，落后者补、新者不动。
        old_file = c_parquet / "stock_hist" / "600002.parquet"
        pd.DataFrame({"date": ["2026-01-01"], "close": [1.0]}).to_parquet(old_file, index=False)
        newer_file = c_parquet / "stock_hist" / "600003.parquet"
        pd.DataFrame({"date": ["2026-02-01"], "close": [9.0]}).to_parquet(newer_file, index=False)
        # 让种子包版本「看起来更新」：把 applied manifest 的 generated_at 改旧
        amp = seed._persist_manifest_path()
        if amp.exists():
            _am = json.loads(amp.read_text(encoding="utf-8"))
            _am["generated_at"] = "2000-01-01T00:00:00"
            amp.write_text(json.dumps(_am, ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(seed, "PARQUET_DIR", c_parquet), \
             mock.patch.object(seed, "PERSIST_DIR", cloud), \
             mock.patch.object(seed, "SEED_DIR", seed_dir), \
             mock.patch.object(seed, "SEED_ZIP", seed_dir / "stock_data.zip"):
            r4 = seed.restore_seed_if_needed()
        _old_end = str(pd.read_parquet(old_file, columns=["date"])["date"].max())[:10]
        _new_end = str(pd.read_parquet(newer_file, columns=["date"])["date"].max())[:10]
        check("少数落后个股被逐文件补齐", _old_end == "2026-01-30", f"600002末日={_old_end}")
        check("云端更新的个股不被降级", _new_end == "2026-02-01", f"600003末日={_new_end}")

        # 2026-11-28 根因回归：云端残留「残缺名称表」→ 必须被种子包补齐。
        # 场景：种子包名称表含 6 只，云端持久卷那份只剩 1 只（模拟翻倍股显示代码没名字）。
        # 旧逻辑 need_names=not exists → 文件存在就不补，残缺永远修不好。
        (cloud / "stock_names.json").write_text(
            json.dumps({"600001": "翻倍甲"}, ensure_ascii=False), encoding="utf-8")
        # 构造一个「名称表齐全」的种子包：直接改现有分卷里那卷的 names 不现实，
        # 改为单独 mock _seed_names 返回齐全表（单元级验证 _names_stale + 合并写入）。
        full_names = {f"60000{i}": f"翻倍{i}" for i in range(1, 7)}
        with mock.patch.object(seed, "PARQUET_DIR", c_parquet), \
             mock.patch.object(seed, "PERSIST_DIR", cloud), \
             mock.patch.object(seed, "SEED_DIR", seed_dir), \
             mock.patch.object(seed, "_seed_names", return_value=full_names):
            r3 = seed.restore_seed_if_needed()
            merged = json.loads((cloud / "stock_names.json").read_text(encoding="utf-8"))
        check("残缺名称表被判定过时并触发补齐",
              r3["names"] is True, str(r3))
        check("残缺名称表补齐全部代码（翻倍股不再只显示代码）",
              all(f"60000{i}" in merged for i in range(1, 7)), str(merged))
        check("名称合并保留云端已有值（不被种子覆盖）",
              merged.get("600001") == "翻倍甲", str(merged.get("600001")))


def test_zoom():
    """小图默认紧凑；点「🔍 放大」才弹大图（按钮未点击时不得弹窗）。"""
    st = _stub_streamlit()
    figs = []
    st.plotly_chart.side_effect = lambda fig, *a, **k: figs.append(fig)
    sys.modules["streamlit"] = st

    import importlib
    import dashboard.views.rotation as rot
    importlib.reload(rot)

    dates = [f"2026-01-{i + 1:02d}" for i in range(40)]
    closes = [10 + i * 0.3 for i in range(40)]
    args = ("unit", "测试行业（881999）", "副标题", dates, closes, "#E53935")

    # 未点击：只画小图
    st.button.return_value = False
    rot._zoomable_chart(*args)
    check("按钮未点击时只渲染 1 张小图", len(figs) == 1, f"{len(figs)} 张")
    small = figs[0]
    check("小图隐藏坐标轴且高度 <=120",
          small.layout.xaxis.visible is False and (small.layout.height or 0) <= 120,
          f"height={small.layout.height}")
    btn_label = str(st.button.call_args_list[0].args[0]) if st.button.call_args_list else ""
    check("放大按钮文案为「🔍 放大」", "放大" in btn_label, btn_label)

    # 点击：小图 + 弹窗大图
    figs.clear()
    st.button.return_value = True
    rot._zoomable_chart(*args)
    check("点击放大后共渲染 2 张图（小图 + 大图）", len(figs) == 2, f"{len(figs)} 张")
    if len(figs) == 2:
        big = figs[1]
        check("大图带标题、坐标轴与 MA20",
              bool(big.layout.title.text)
              and big.layout.xaxis.visible is not False
              and len(big.data) >= 2,
              f"title={big.layout.title.text[:24] if big.layout.title.text else '—'}, "
              f"traces={len(big.data)}")
        check("大图比小图明显更高",
              (big.layout.height or 0) >= 3 * (small.layout.height or 1),
              f"{small.layout.height} → {big.layout.height}")


def main():
    print("=" * 70)
    print("买入/持有行业走势 + 上一轮上涨周期翻倍个股 自检")
    print("=" * 70)

    # 2026-12-20：补齐必须「优先抓落后股」+「2%严格阈值」，否则少数落后永不更新
    import pathlib as _pl
    _bsh_src = _pl.Path("data/build_stock_hist.py").read_text(encoding="utf-8")
    check("补齐时优先抓落后股（todo按末日排序）",
          "todo.sort(key=lambda c: max_dates.get(c, \"\"))" in _bsh_src, "")
    check("fill_full_market用严格2%新鲜度阈值",
          "STRICT_STALE_RATIO = 0.02" in _bsh_src
          and "stale_ratio=STRICT_STALE_RATIO" in _bsh_src, "")

    # 2026-12-14：翻倍股卡片日期标年份（同年省略结束日年份、跨年完整）
    # 注意：此处不能 import rotation——main 后面会 reload 它并 patch mock，
    # 提前 import 会固定模块级常量、破坏后续 fixture（曾致 13 项假 FAIL）。
    _rot_src = open("dashboard/views/rotation.py", encoding="utf-8").read()
    check("周期日期有标年份的格式化函数", "def format_cycle_dates" in _rot_src, "")
    check("周期起始日带完整年份", 'st.caption(format_cycle_dates(d0, d1))' in _rot_src, "")

    tmp = os.path.join(tempfile.gettempdir(), "sr_signal_trends_test")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)
    _make_fixture(tmp)
    os.environ["PERSISTENT_STORAGE_DIR"] = tmp

    print("\n[1] 上一轮上涨周期识别（纯函数）")
    test_swing_cycle()

    print("\n[2] 个股日线抓取模块（离线映射/归一化）")
    test_build_stock_hist()

    print("\n[3] 页面渲染（真实函数 + 临时数据）")
    test_render(tmp)

    print("\n[4] 空数据降级")
    test_empty_cache(tmp)

    print("\n[5] 个股日线为空时自动补齐触发")
    test_bootstrap_trigger(tmp)

    print("\n[6] 周期索引（页面只读索引，不在请求里硬算 ZigZag）")
    test_cycle_index(tmp)

    print("\n[7] 小图 + 点击放大")
    test_zoom()

    print("\n[8] 重建遗留 running 状态清理 + 补齐重试")
    test_stale_pipeline_reap(tmp)

    print("\n[9] 一次后台任务循环补到覆盖达标")
    test_fill_full_market(tmp)

    print("\n[10] 种子包（云端启动即有数据，不依赖联网）")
    test_seed_package(tmp)

    print("\n" + "=" * 70)
    print(f"结果: {len(PASS)} PASS / {len(FAIL)} FAIL")
    if FAIL:
        print("失败项:", FAIL)
        sys.exit(1)
    print("全部通过 ✅")
    sys.exit(0)


if __name__ == "__main__":
    main()

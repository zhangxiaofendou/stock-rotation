"""买入/持有信号行业走势 + 上一轮上涨周期翻倍个股前 5 —— 自检（防假绿）。

覆盖 2026-11-08 新增功能：
  - model/swing_cycle.py：ZigZag 上一轮上涨周期识别（纯函数）
  - data/build_stock_hist.py：离线板块→成分股映射、中文列归一化、空输入不崩
  - rotation._scan_cycle_gainers：缓存扫描 + 「涨幅>100%」过滤 + 排序
  - rotation._render_signal_trends：真实渲染（含 买入/持有 行业图 + 个股前5 + 空数据降级）

做法：把板块 K 线复制到临时持久目录，并造 5 只假个股（周期涨幅 250/180/120/60/40%），
再跑真实渲染函数。这样既验证筛选/排序，又验证页面不会白屏。

运行：python tests/selfcheck_signal_trends.py
退出码 0 = 全 PASS，非 0 = 有 FAIL。无 pytest 依赖。
"""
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
    from data.build_stock_hist import _normalize, offline_sector_components, build

    m = offline_sector_components(["881272", "881155", "881135"])
    check("离线映射：软件开发成分股非空", len(m.get("881272", [])) > 10,
          f"{len(m.get('881272', []))} 只")
    check("离线映射：未收录板块返回空列表不报错", m.get("881135") == [], "")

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
                    ("600004", 0.6), ("600005", 0.4)]:
        make(code, g)
    with open(os.path.join(tmp, "stock_names.json"), "w", encoding="utf-8") as f:
        json.dump({"600001": "翻倍甲", "600002": "翻倍乙", "600003": "翻倍丙",
                   "600004": "半倍丁", "600005": "小涨戊"}, f, ensure_ascii=False)


def _stub_streamlit():
    def _dec(*a, **k):
        if len(a) == 1 and callable(a[0]) and not k:
            return a[0]
        return lambda f: f

    st = MagicMock()
    st.session_state = {}
    st.cache_data = _dec
    st.cache_resource = _dec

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
    caps, figs = [], []
    st.caption.side_effect = lambda t="", *a, **k: caps.append(str(t))
    st.subheader.side_effect = lambda t, *a, **k: caps.append("##" + str(t))
    st.info.side_effect = lambda t, *a, **k: caps.append("INFO:" + str(t))
    st.plotly_chart.side_effect = lambda fig, *a, **k: figs.append(fig)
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
        {"sector_code": "881101", "sector_name": "种植业", "state": "⑧下跌中继",
         "raw_state": "⑧下跌中继", "trend": "下跌"},
    ])

    ok = True
    try:
        rot._render_signal_trends(state_df)
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"       渲染异常: {type(e).__name__}: {e}")
    text = "\n".join(caps)
    check("页面渲染不抛异常", ok, "")
    check("出现「买入/持有信号行业走势」区块", "买入 / 持有信号行业走势" in text, "")
    check("买入/持有行业被列出（铁路公路/软件开发/银行）",
          all(k in text for k in ("铁路公路", "软件开发", "银行")), "")
    check("下跌中继行业不被列出", "种植业" not in text, "")
    check("个股榜单区块出现", "上一轮上涨周期涨幅" in text, "")
    check("只列 >100% 的三只，60%/40% 被排除",
          all(k in text for k in ("翻倍甲", "翻倍乙", "翻倍丙"))
          and "半倍丁" not in text and "小涨戊" not in text, "")
    check("个股图 + 行业图都画出来了（>=3 张）", len(figs) >= 3, f"{len(figs)} 张")

    g, cov = rot._scan_cycle_gainers()
    check("扫描结果按涨幅降序",
          [round(float(x["gain"]), 2) for x in g] == [2.5, 1.8, 1.2],
          str([round(float(x["gain"]), 2) for x in g]))
    check("覆盖统计包含文件数与截至日",
          cov["files"] == 5 and bool(cov["latest"]), str(cov))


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
    """个股日线为空时的自动补齐触发（app._maybe_bootstrap_stock_hist）。"""
    from unittest import mock
    import dashboard.app as app

    def _run(persist_dir, has_file=False):
        pdir = os.path.join(persist_dir, "parquet")
        sdir = os.path.join(pdir, "stock_hist")
        os.makedirs(sdir, exist_ok=True)
        if has_file:
            pd.DataFrame({"date": ["2026-11-06"], "close": [10.0]}).to_parquet(
                os.path.join(sdir, "600001.parquet"), index=False)
        calls = {"n": 0}
        with mock.patch("config.settings.PARQUET_DIR", type("P", (), {"__fspath__": lambda s: pdir, "__truediv__": lambda s, k: __import__("pathlib").Path(pdir) / k})()), \
             mock.patch("config.settings.PERSIST_DIR", __import__("pathlib").Path(persist_dir)), \
             mock.patch.object(app, "_load_progress", return_value={}), \
             mock.patch.object(app, "_background_pipeline_run",
                               side_effect=lambda: calls.__setitem__("n", calls["n"] + 1)), \
             mock.patch.object(app, "threading") as mt:
            class _T:
                def __init__(self, target=None, daemon=None):
                    self.target = target

                def start(self):
                    if self.target:
                        self.target()
            mt.Thread.side_effect = lambda target=None, daemon=None: _T(target, daemon)
            app._maybe_bootstrap_stock_hist()
        return calls["n"], os.path.exists(os.path.join(persist_dir, ".stock_hist_bootstrap_at"))

    empty_dir = os.path.join(tmp, "boot_empty")
    os.makedirs(empty_dir, exist_ok=True)
    n1, marked = _run(empty_dir)
    check("缓存为空 → 自动触发一次后台管线", n1 == 1, f"触发 {n1} 次")
    check("触发后写入 24h 节流标记", marked, "")

    n2, _ = _run(empty_dir)
    check("标记新鲜期内不重复触发", n2 == 0, f"触发 {n2} 次")

    has_dir = os.path.join(tmp, "boot_has")
    os.makedirs(has_dir, exist_ok=True)
    n3, _ = _run(has_dir, has_file=True)
    check("已有个股缓存 → 不触发", n3 == 0, f"触发 {n3} 次")


def main():
    print("=" * 70)
    print("买入/持有行业走势 + 上一轮上涨周期翻倍个股 自检")
    print("=" * 70)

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

    print("\n" + "=" * 70)
    print(f"结果: {len(PASS)} PASS / {len(FAIL)} FAIL")
    if FAIL:
        print("失败项:", FAIL)
        sys.exit(1)
    print("全部通过 ✅")
    sys.exit(0)


if __name__ == "__main__":
    main()

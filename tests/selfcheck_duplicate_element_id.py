"""
自检：Streamlit 重复元素 ID（DuplicateElementID）回归守卫
=========================================================
背景：持仓页「持仓行业九宫格分布」在并排对照模式下会渲染两张散点图
（已确认版 / 原始版）。两版数据恰好相同时，两张 plotly 图的参数完全一致，
Streamlit 会算出相同的元素 ID 并抛 DuplicateElementIDError（重复元素 ID 报错）。

本自检覆盖：
  1. **全量扫描**：dashboard/ 下每一处 st.plotly_chart(...) 都必须显式带 key
     （用括号配对扫描，支持跨行调用）——防止以后新增图表时再犯同样的错。
  2. **并排两图 key 必须不同**：持仓九宫格并排模式渲染两次，两次 key 不得相同
     （相同即等于没改，等于重新引入 bug）。
  3. **单版模式也有 key**：单版渲染同样要带 key，且与并排模式不冲突。
  4. **真实渲染验证**：用 mock 捕获实际传给 st.plotly_chart 的 key 参数。

防假绿：测试 1 用源码扫描，测试 2/3/4 用 mock 捕获真实调用，
两者互相独立，不会因为「函数没被调用」而假绿。
"""
import os
import re
import sys
import types
import unittest
from unittest import mock

import pandas as pd


def _passthrough(*args, **kwargs):
    """同时兼容 @st.cache_resource 和 @st.cache_data(ttl=...) 两种写法。"""
    if len(args) == 1 and callable(args[0]) and not kwargs:
        return args[0]
    return lambda f: f


_fake_st = mock.MagicMock()
_fake_st.cache_data = _passthrough
_fake_st.cache_resource = _passthrough
_fake_st.fragment = lambda f: f
# 容器类 mock 必须返回正确个数，否则 st.columns(2) 解包会 ValueError
_fake_st.columns = lambda spec, **kw: [mock.MagicMock(), mock.MagicMock()]
sys.modules["streamlit"] = _fake_st

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import dashboard.views.portfolio as P  # noqa: E402

DASHBOARD = os.path.join(ROOT, "dashboard")


def _iter_plotly_calls(src):
    """在源码里找出所有 st.plotly_chart(...) 调用块。

    用括号配对扫描，支持跨行参数（grep 单行会漏掉 state_card.py 那种
    key 写在下一行的情况）。
    """
    for m in re.finditer(r"st\.plotly_chart\(", src):
        i = m.end()
        depth = 1
        while i < len(src) and depth:
            if src[i] == "(":
                depth += 1
            elif src[i] == ")":
                depth -= 1
            i += 1
        yield m.start(), src[m.end():i]


class PlotlyKeyCoverageTest(unittest.TestCase):
    """1. dashboard/ 下每个 plotly_chart 都必须带 key。"""

    def test_all_plotly_charts_have_key(self):
        missing = []
        for dirpath, _dirs, files in os.walk(DASHBOARD):
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                path = os.path.join(dirpath, fn)
                with open(path, encoding="utf-8") as fh:
                    src = fh.read()
                for pos, block in _iter_plotly_calls(src):
                    if "key=" not in block:
                        line = src[:pos].count("\n") + 1
                        rel = os.path.relpath(path, ROOT)
                        missing.append("%s:%d" % (rel, line))
        self.assertEqual(
            missing, [],
            "以下 st.plotly_chart 缺少 key（可能触发 DuplicateElementID）：%s" % missing)


class PortfolioGridKeyTest(unittest.TestCase):
    """2/3. 持仓九宫格并排两图必须用不同 key。"""

    def setUp(self):
        _fake_st.reset_mock()
        self._badge = mock.patch.object(P, "render_src_badge")
        self._badge.start()

    def tearDown(self):
        self._badge.stop()

    def _analysis(self):
        """两版状态完全相同的数据 —— 正是触发重复元素 ID 的场景。"""
        return pd.DataFrame([
            {"security_code": "600000", "security_name": "浦发银行", "sector_name": "银行",
             "sector_code": "881155", "sector_state": "⑥弱转强",
             "raw_sector_state": "⑥弱转强",
             "market_value": 10000.0, "profit_pct": 5.0},
        ])

    def _keys(self):
        keys = []
        for call in _fake_st.plotly_chart.call_args_list:
            kw = call.kwargs
            self.assertIn("key", kw, "plotly_chart 调用必须带 key 参数")
            keys.append(kw["key"])
        return keys

    def test_dual_mode_two_charts_different_keys(self):
        """并排对照渲染两张图，key 必须不同。"""
        df = self._analysis()
        df["raw_sector_state"] = "⑥弱转强"
        with mock.patch.object(P, "dual_mode", return_value=True):
            P._render_portfolio_grid(df)
        keys = self._keys()
        self.assertEqual(len(keys), 2, f"并排模式应渲染 2 张图，实际 {len(keys)}")
        self.assertNotEqual(
            keys[0], keys[1],
            "并排两图 key 相同 → Streamlit 会认为重复元素（DuplicateElementID）")

    def test_single_mode_has_key(self):
        """单版模式也要带 key。"""
        df = self._analysis()
        with mock.patch.object(P, "dual_mode", return_value=False), \
                mock.patch.object(P, "use_raw_version", return_value=False):
            P._render_portfolio_grid(df)
        keys = self._keys()
        self.assertEqual(len(keys), 1, f"单版应渲染 1 张图，实际 {len(keys)}")
        self.assertTrue(keys[0], "单版图的 key 不应为空")

    def test_transition_timeline_has_key(self):
        """状态变化轨迹甘特图也要带 key。"""
        df = self._analysis()
        series_map = {"881155": pd.DataFrame({
            "date": ["2026-08-04", "2026-08-05"],
            "state": ["⑥弱转强", "⑥弱转强"],
        })}
        with mock.patch.object(P, "load_state_series_cached", side_effect=series_map.get):
            P._render_state_transitions(df, n_changes=3)
        keys = self._keys()
        self.assertTrue(keys, "应至少渲染一张图")
        for k in keys:
            self.assertTrue(k, "甘特图 key 不应为空")


class MarketTempDistKeyTest(unittest.TestCase):
    """5. 市场温度计状态分布图：双版本并排不能写死 key（2026-11-28 云端报错）。"""

    def test_dist_charts_uses_version_suffix(self):
        src = open(os.path.join(ROOT, "dashboard/views/market_temp.py"),
                   encoding="utf-8").read()
        # 旧写法（写死 key）必须消失——双版本渲染两次必报 DuplicateElementKey
        self.assertNotIn('key="mt_state_dist"', src, "状态分布柱图写死了 key")
        self.assertNotIn('key="mt_state_pie"', src, "状态分布饼图写死了 key")
        # 新写法：两个图的 key 都带版本后缀
        self.assertIn('key=f"mt_state_dist_{key_suffix}"', src, "柱图 key 缺版本后缀")
        self.assertIn('key=f"mt_state_pie_{key_suffix}"', src, "饼图 key 缺版本后缀")
        # 双版本调用处必须传不同后缀
        self.assertIn('key_suffix="confirmed"', src, "已确认版未传后缀")
        self.assertIn('key_suffix="raw"', src, "原始版未传后缀")


if __name__ == "__main__":
    unittest.main(verbosity=2)

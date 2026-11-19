"""
自检：akshare 接口改名兼容（1.20.44 / 1.20.45 大批 API 更名且不保留旧名）
==========================================================================
背景（2026-11-19）：云端 akshare 升到 ≥1.20.44 后，get_benchmark_hist 里
`self.ak.stock_zh_index_daily(...)` 抛 AttributeError（更名 index_zh_daily_sina），
基准指数全线更新失败。requirements 用 akshare>=1.16.0 不锁版本，云/本地版本可能不一致。

本自检用 mock 的 ak 对象模拟三种环境，验证 _ak_call / get_benchmark_hist 都能工作：
  1. 只有新名（云端新版，如 1.20.45）—— 必须走新名
  2. 只有旧名（本地旧版，如 1.18.64）—— 必须走旧名
  3. 新旧都没有 —— 抛出清晰的 AttributeError（不是静默失败）

并防假绿：断言所有受影响的调用点都改用了 _ak_call，不再直接 `self.ak.<旧名>`。
"""
import os
import sys
import types
import unittest
from unittest import mock

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import data.sources.akshare_source as mod


class _FakeAk:
    """模拟 akshare 模块，可指定只提供新名或只提供旧名。"""
    def __init__(self, available: set):
        self._available = available
        self.calls = []

    def __getattr__(self, name):
        if name in self._available:
            def fn(*args, **kwargs):
                self.calls.append((name, args, kwargs))
                return pd.DataFrame({"date": ["2026-01-01"], "close": [1.0]})
            return fn
        raise AttributeError(name)


class CompatibilityTest(unittest.TestCase):
    def test_new_only_uses_new_name(self):
        """云端新版：只有 index_zh_daily_sina，应走新名。"""
        ak = _FakeAk({"index_zh_daily_sina"})
        src = mod.AkShareSource.__new__(mod.AkShareSource)  # 跳过 __init__ 避免真 import
        src.ak = ak
        df = src.get_benchmark_hist("sh000300")
        self.assertFalse(df.empty)
        self.assertEqual(ak.calls[0][0], "index_zh_daily_sina")

    def test_old_only_uses_old_name(self):
        """本地旧版：只有 stock_zh_index_daily，应回退旧名。"""
        ak = _FakeAk({"stock_zh_index_daily"})
        src = mod.AkShareSource.__new__(mod.AkShareSource)
        src.ak = ak
        df = src.get_benchmark_hist("sh000300")
        self.assertFalse(df.empty)
        self.assertEqual(ak.calls[0][0], "stock_zh_index_daily")

    def test_both_prefers_new(self):
        ak = _FakeAk({"stock_zh_index_daily", "index_zh_daily_sina"})
        src = mod.AkShareSource.__new__(mod.AkShareSource)
        src.ak = ak
        src.get_benchmark_hist("sh000300")
        self.assertEqual(ak.calls[0][0], "index_zh_daily_sina", "两个都有时应优先新名")

    def test_neither_raises_clear_error(self):
        """新旧都没有时：_ak_call 本身抛清晰 AttributeError（重试装饰会吞掉并返回 None，
        这是设计行为，故直接测 _ak_call 而非装饰后的方法）。"""
        ak = _FakeAk(set())
        with self.assertRaises(AttributeError) as ctx:
            mod._ak_call(ak, "stock_zh_index_daily", symbol="sh000300")
        self.assertIn("index_zh_daily_sina", str(ctx.exception))
        self.assertIn("stock_zh_index_daily", str(ctx.exception))

    def test_trade_calendar_compat(self):
        ak = _FakeAk({"calendar_trade_date_hist_sina"})
        src = mod.AkShareSource.__new__(mod.AkShareSource)
        src.ak = ak
        df = src.get_trade_calendar()
        self.assertFalse(df.empty)
        self.assertEqual(ak.calls[0][0], "calendar_trade_date_hist_sina")

    def test_fund_flow_compat(self):
        cases = [
            ("get_market_fund_flow", "stock_fund_flow_market_em"),
            ("get_concept_fund_flow", "stock_fund_flow_concept_em"),
            ("get_sector_fund_flow_rank", "stock_fund_flow_sector_rank_em"),
            ("get_stock_individual_fund_flow", "stock_fund_flow_individual_hist_em"),
        ]
        for method, new_name in cases:
            with self.subTest(method=method):
                ak = _FakeAk({new_name})
                src = mod.AkShareSource.__new__(mod.AkShareSource)
                src.ak = ak
                fn = getattr(src, method)
                df = fn()
                self.assertFalse(df.empty)
                self.assertEqual(ak.calls[0][0], new_name)

    def test_date_index_normalized(self):
        """新版若把 date 变成索引，应还原成列（下游要求 date 列存在）。"""
        ak = mock.MagicMock()
        df = pd.DataFrame({"close": [1.0]}, index=pd.Index(["2026-01-01"], name="date"))
        ak.index_zh_daily_sina.return_value = df
        src = mod.AkShareSource.__new__(mod.AkShareSource)
        src.ak = ak
        out = src.get_benchmark_hist("sh000300")
        self.assertIn("date", out.columns)


class AntiFakeGreenTest(unittest.TestCase):
    """防假绿：所有受影响调用点必须改走 _ak_call，不留直接旧名调用。"""

    def test_no_direct_old_name_calls(self):
        path = os.path.join(ROOT, "data/sources/akshare_source.py")
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()
        old_names = [
            "stock_zh_index_daily", "tool_trade_date_hist_sina",
            "stock_individual_fund_flow", "stock_market_fund_flow",
            "stock_sector_fund_flow_rank", "stock_concept_fund_flow",
        ]
        offenders = []
        for i, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            for name in old_names:
                if f"self.ak.{name}(" in line:
                    offenders.append(f"{i}: {stripped}")
        self.assertEqual(
            offenders, [],
            "以下调用点仍直接调用旧名 API（新版会 AttributeError）：\n" + "\n".join(offenders))

    def test_all_aliases_present(self):
        required = [
            "stock_zh_index_daily", "tool_trade_date_hist_sina",
            "stock_individual_fund_flow", "stock_market_fund_flow",
            "stock_sector_fund_flow_rank", "stock_concept_fund_flow",
        ]
        for name in required:
            self.assertIn(name, mod._AK_ALIASES, f"缺少 {name} 的改名映射")


if __name__ == "__main__":
    unittest.main(verbosity=2)

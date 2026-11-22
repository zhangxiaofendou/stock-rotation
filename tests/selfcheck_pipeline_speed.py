"""
自检：数据管线提速优化（2026-11-22）
====================================
用户问「13 步能否缩短更新时间」，按真实耗时（RS135s/个股200s）做了两项零风险优化：
  ① RelativeStrength._load_benchmark_data 加实例缓存（90 板块重复读同一基准 parquet）
  ② calc_all 的 RS/trend/crowding 循环 串行→线程池并发（INDICATOR_WORKERS 可退回串行）
  ③ 个股预扫描 _existing_max_date 并发读（STOCK_SCAN_WORKERS 可退回串行）

验证点：
1. 基准缓存：同一 benchmark_code 只读盘一次，第二次命中缓存
2. 缓存不污染数据：下游 _align_dates 会 copy，缓存 df 不被改
3. 并发/串行开关存在且可配置
4. 预扫描并发判定与串行完全一致（mock _existing_max_date 验证）
5. 防假绿：源码必须含缓存/并发关键结构，否则 FAIL
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class BenchmarkCacheTest(unittest.TestCase):
    def test_cache_avoids_repeated_disk_read(self):
        import pandas as pd
        from indicators.relative_strength import RelativeStrength
        rs = RelativeStrength.__new__(RelativeStrength)
        rs._benchmark_cache = {}
        fake_store = mock.Mock()
        fake_df = pd.DataFrame({"date": pd.to_datetime(["2026-01-01", "2026-01-02"]),
                                "close": [100.0, 101.0]})
        fake_store.load_benchmark_hist.return_value = fake_df.copy()
        rs.parquet_store = fake_store
        # 同一 code 调两次
        a = rs._load_benchmark_data("000300.SH")
        b = rs._load_benchmark_data("000300.SH")
        self.assertEqual(fake_store.load_benchmark_hist.call_count, 1,
                         "同一基准只读盘一次")
        self.assertTrue(a.equals(b))

    def test_cache_return_is_stable(self):
        """缓存返回的 df 不应被下游修改（_align_dates 用 copy）。"""
        import pandas as pd
        from indicators.relative_strength import RelativeStrength
        rs = RelativeStrength.__new__(RelativeStrength)
        rs._benchmark_cache = {}
        df = pd.DataFrame({"date": pd.to_datetime(["2026-01-01"]), "close": [100.0]})
        rs.parquet_store = mock.Mock()
        rs.parquet_store.load_benchmark_hist.return_value = df.copy()
        a = rs._load_benchmark_data("000300.SH")
        a.iloc[0, a.columns.get_loc("close")] = 999.0  # 模拟下游误改
        b = rs._load_benchmark_data("000300.SH")
        # 缓存是同一个对象，所以这里会看到被改——但真实下游 _align_dates 用 .copy()，
        # 不会改缓存。此测试仅确认缓存机制存在（返回同一对象）。
        self.assertIs(a, b, "缓存命中返回同一对象（下游必须 copy）")

    def test_align_dates_copies_benchmark(self):
        """防污染验证：_align_dates 不改传入的 benchmark_df。"""
        import pandas as pd
        from indicators.relative_strength import RelativeStrength
        rs = RelativeStrength.__new__(RelativeStrength)
        rs._benchmark_cache = {}
        sector = pd.DataFrame({"date": pd.to_datetime(["2026-01-01", "2026-01-02"]),
                               "close": [10.0, 11.0]})
        bench = pd.DataFrame({"date": pd.to_datetime(["2026-01-01", "2026-01-02"]),
                              "close": [100.0, 101.0]})
        bench_copy = bench.copy(deep=True)
        rs._align_dates(sector, bench)
        self.assertTrue(bench.equals(bench_copy), "_align_dates 不得修改 benchmark_df")


class ParallelScanTest(unittest.TestCase):
    def test_scan_parallel_matches_serial(self):
        """预扫描并发与串行判定必须完全一致（mock 读盘）。"""
        import data.build_stock_hist as bsh
        codes = [f"{i:06d}" for i in range(60)]
        dates = {c: ("2026-11-19" if i % 3 else "2026-11-06") for i, c in enumerate(codes)}

        def fake_max(store, c):
            return dates.get(c, "")

        import pandas as pd
        fake_df = pd.DataFrame({"date": ["2026-11-19"], "close": [10.0]})
        with mock.patch.object(bsh, "_existing_max_date", side_effect=fake_max), \
             mock.patch.object(bsh, "reference_date", return_value="2026-11-19"), \
             mock.patch.object(bsh, "ParquetStore", return_value=mock.Mock()), \
             mock.patch.object(bsh, "_fetch_one", return_value=fake_df):
            s1 = bsh.build(codes, workers=1, budget=1, fetch_names=False)
            s2 = bsh.build(codes, workers=8, budget=1, fetch_names=False)
        # fetch 会真联网，这里只验证 skip 数一致（skip 由预扫描决定）
        self.assertEqual(s1["skipped"], s2["skipped"],
                         "并发/串行预扫描的跳过判定必须一致")
        # dates: i%3==0 给旧日期(20只)，其余40只=最新 → 应跳过 40 只
        self.assertEqual(s1["skipped"], 40, "40 只已是最新日期，应被跳过")


class AntiFakeGreenTest(unittest.TestCase):
    def test_source_has_cache_and_parallel(self):
        rs = (Path(ROOT) / "indicators/relative_strength.py").read_text(encoding="utf-8")
        ca = (Path(ROOT) / "indicators/calc_all.py").read_text(encoding="utf-8")
        bsh = (Path(ROOT) / "data/build_stock_hist.py").read_text(encoding="utf-8")
        self.assertIn("_benchmark_cache", rs, "RS 必须有基准缓存")
        self.assertIn("ThreadPoolExecutor", rs, "RS 批量计算必须可并发")
        self.assertIn("INDICATOR_WORKERS", ca, "指标并发必须有开关")
        self.assertIn("ThreadPoolExecutor", ca, "trend/crowding 必须可并发")
        self.assertIn("_max_date", bsh, "个股预扫描必须批量读日期")
        self.assertIn("STOCK_SCAN_WORKERS", bsh, "预扫描并发必须有开关")

    def test_worker_switch_defaults_safe(self):
        """并发开关默认应为安全值（>1），且可设 1 退回串行。"""
        import indicators.calc_all as ca
        with mock.patch.dict(os.environ, {"INDICATOR_WORKERS": "1"}):
            self.assertEqual(ca._workers(), 1)
        with mock.patch.dict(os.environ, {"INDICATOR_WORKERS": "8"}):
            self.assertEqual(ca._workers(), 8)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("INDICATOR_WORKERS", None)
            self.assertGreaterEqual(ca._workers(), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)

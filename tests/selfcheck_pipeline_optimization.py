"""
自检：数据更新性能优化（2026-11-19）
====================================
针对「一次更新 967 秒/16 分钟」做的 4 项优化，本自检覆盖：

1. 分步计时：daily_pipeline.main 用 _step() 包装每步，带耗时写进 steps
2. 收紧重试：run_with_retry 默认 backoff 60（原 300）；基准 sleep 20（原 60）
3. 周期索引按需重建：cycle_index_needs_rebuild + .built_at 标记；
   mtime 判据能识别「文件数不变但内容更新」
4. 板块并发预取：SECTOR_FETCH_WORKERS 配置 + ThreadPoolExecutor 预取；
   =1 时退回串行（应急开关）

防假绿：集成断言检查每个优化点真的接进了代码，且旧值不再出现。
"""
import os
import sys
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class TimingTest(unittest.TestCase):
    """1. 分步计时。"""

    def test_step_appends_elapsed(self):
        """_step 应把耗时拼进步骤文本。用源码级检查 main 内定义了 _step 且调用它。"""
        src = Path(ROOT, "data/daily_pipeline.py").read_text(encoding="utf-8")
        self.assertIn("def _step(summary: str):", src, "main 内应定义 _step 计时辅助")
        self.assertIn("elapsed", src, "应计算 elapsed 耗时")
        # 业务步骤应走 _step（至少若干处），不再裸 steps.append
        n_step = src.count("_step(")
        self.assertGreater(n_step, 20, f"业务步骤应使用 _step（当前 {n_step} 处）")
        # main() 函数体里除辅助函数内部外，不应再有裸 steps.append
        main_src = src[src.index("def main():"):]
        # 辅助函数内部那处 steps.append(step_text) 是允许的
        body = main_src.replace("steps.append(step_text)", "")
        self.assertNotIn("steps.append(", body, "业务步骤不应再直接 steps.append（会漏耗时）")

    def test_step_writes_seconds_to_log(self):
        """耗时文本格式应含秒数。"""
        src = Path(ROOT, "data/daily_pipeline.py").read_text(encoding="utf-8")
        self.assertIn("{elapsed:.1f}s", src, "步骤文本应带耗时秒数")


class RetryBackoffTest(unittest.TestCase):
    """2. 收紧重试等待。"""

    def test_run_with_retry_default_is_60(self):
        import inspect
        from data.daily_pipeline import run_with_retry
        sig = inspect.signature(run_with_retry)
        self.assertEqual(sig.parameters["backoff"].default, 60,
                         "板块行情重试 backoff 应从 300 收紧到 60")

    def test_benchmark_sleep_is_20(self):
        src = Path(ROOT, "data/daily_pipeline.py").read_text(encoding="utf-8")
        # 基准指数步骤里的 sleep 应为 20
        self.assertIn("time.sleep(20)", src, "基准失败等待应从 60 收紧到 20")
        self.assertNotIn("time.sleep(60)", src, "不应残留 60 秒等待")


class CycleIndexOnDemandTest(unittest.TestCase):
    """3. 周期索引按需重建（mtime 判据）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cycle_ondemand_")
        import data.build_stock_hist as bsh
        self.bsh = bsh
        self._old_idx, self._old_dir = bsh.CYCLE_INDEX_PATH, bsh.PARQUET_DIR
        idx = Path(self.tmp) / "cycles.parquet"
        pd.DataFrame({"code": ["600000"], "gain": [0.1]}).to_parquet(idx)
        bsh.CYCLE_INDEX_PATH = idx
        bsh.PARQUET_DIR = Path(self.tmp)
        (Path(self.tmp) / "stock_hist").mkdir(exist_ok=True)

    def tearDown(self):
        self.bsh.CYCLE_INDEX_PATH = self._old_idx
        self.bsh.PARQUET_DIR = self._old_dir

    def test_no_marker_returns_true(self):
        """无标记（旧索引）→ 保守重建。"""
        marker = Path(str(self.bsh.CYCLE_INDEX_PATH) + ".built_at")
        if marker.exists():
            marker.unlink()
        self.assertTrue(self.bsh.cycle_index_needs_rebuild(),
                        "旧索引无标记应触发一次重建以写入标记")

    def test_no_data_change_skips_rebuild(self):
        """个股文件都没变（mtime 早于标记）→ 跳过重建。"""
        stock_dir = Path(self.tmp) / "stock_hist"
        f = stock_dir / "600000.parquet"
        pd.DataFrame({"date": ["2026-01-01"], "close": [1.0]}).to_parquet(f)
        # 标记设为未来时刻 → 所有文件 mtime 都早于它
        marker = Path(str(self.bsh.CYCLE_INDEX_PATH) + ".built_at")
        marker.write_text(str(time.time() + 100), encoding="utf-8")
        self.assertFalse(self.bsh.cycle_index_needs_rebuild(),
                         "数据未变化应跳过重建")

    def test_data_changed_triggers_rebuild(self):
        """个股文件比标记新（即使文件数没变）→ 必须重建。"""
        stock_dir = Path(self.tmp) / "stock_hist"
        f = stock_dir / "600000.parquet"
        pd.DataFrame({"date": ["2026-01-01"], "close": [1.0]}).to_parquet(f)
        # 标记设为过去 → 文件 mtime 晚于它
        marker = Path(str(self.bsh.CYCLE_INDEX_PATH) + ".built_at")
        marker.write_text(str(time.time() - 100), encoding="utf-8")
        self.assertTrue(self.bsh.cycle_index_needs_rebuild(),
                        "文件内容更新（mtime 变新）应触发重建，即使文件数不变")

    def test_build_index_writes_marker(self):
        """build_cycle_index 成功后应写标记。"""
        src = Path(ROOT, "data/build_stock_hist.py").read_text(encoding="utf-8")
        self.assertIn("_mark_cycle_index_built()", src,
                      "build_cycle_index 成功后应写 .built_at 标记")


class ConcurrentPrefetchTest(unittest.TestCase):
    """4. 板块并发预取。"""

    def test_config_default_and_bounds(self):
        from config.settings import SECTOR_FETCH_WORKERS
        self.assertGreaterEqual(SECTOR_FETCH_WORKERS, 1)
        self.assertLessEqual(SECTOR_FETCH_WORKERS, 16)

    def test_prefetch_uses_threadpool_with_switch(self):
        src = Path(ROOT, "data/daily_update.py").read_text(encoding="utf-8")
        self.assertIn("ThreadPoolExecutor", src, "应使用线程池并发预取")
        self.assertIn("SECTOR_FETCH_WORKERS > 1", src, "应有并发/串行切换开关")
        self.assertIn("prefetched", src, "应有预取结果字典")


class AntiFakeGreenTest(unittest.TestCase):
    """防假绿：旧值/旧写法不得残留。"""

    def test_no_old_backoff_300(self):
        src = Path(ROOT, "data/daily_pipeline.py").read_text(encoding="utf-8")
        self.assertNotIn("run_with_retry(\"data.daily_update\", tries=2, backoff=300)", src,
                         "板块行情 backoff=300 应已收紧")

    def test_no_unconditional_cycle_rebuild(self):
        """fill_full_market 日常路径不应再无条件重建。"""
        src = Path(ROOT, "data/build_stock_hist.py").read_text(encoding="utf-8")
        # 日常路径的旧注释「每日无条件重建」应被「按需重建」替代
        self.assertNotIn("返回前每日无条件重建一次周期索引", src,
                         "日常路径应改为按需重建")
        self.assertIn("cycle_index_needs_rebuild()", src,
                      "应接入按需重建判据")

    def test_optimizations_registered_in_run_all(self):
        src = Path(ROOT, "tests/run_all.py").read_text(encoding="utf-8")
        self.assertIn("selfcheck_pipeline_optimization", src,
                      "本自检应注册进 run_all")


if __name__ == "__main__":
    unittest.main(verbosity=2)

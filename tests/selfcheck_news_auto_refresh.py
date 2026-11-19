"""
自检：新闻摘要自动保鲜（2026-11-19）
====================================
用户截图问「时间为什么是 11 月 15 日」——云端持久卷摘要陈旧。
本模块让登录后后台自动保鲜（陈旧就抓、每天最多一次），页面渲染路径仍零外网依赖。

验证点：
1. is_stale：文件缺失 / 旧日期 / 今天 / 损坏 四种情况
2. ensure_fresh：陈旧且今天没抓过 → 调 refresh_live_titles
3. 今天已抓过 → 跳过（持久标记）
4. 已是最新 → 不抓
5. 抓取失败 → 全容错不抛，写标记（避免每次登录都重试一整天）
6. **架构铁律**：页面渲染路径（news_mapping / signal_perf）不得 import 抓取模块；
   只有后台任务（app.py / news_auto_refresh）可以
7. 防假绿：ensure_fresh 降级为不抓后，关键断言必须 FAIL
"""
import os
import sys
import json
import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class FreshnessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="news_fresh_")
        import dashboard.components.news_auto_refresh as nar
        self.nar = nar
        self._old_data, self._old_marker = nar.DATA_FILE, nar.MARKER_FILE
        nar.DATA_FILE = Path(self.tmp) / "zwtx_latest.json"
        nar.MARKER_FILE = Path(self.tmp) / ".marker.json"
        nar.DATA_FILE.parent.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.nar.DATA_FILE = self._old_data
        self.nar.MARKER_FILE = self._old_marker

    def _write_data(self, dates):
        self.nar.DATA_FILE.write_text(
            json.dumps({"dates": [{"date": d, "episodes": []} for d in dates]}),
            encoding="utf-8")

    def test_missing_is_stale(self):
        self.assertTrue(self.nar.is_stale(), "文件缺失应判陈旧")

    def test_old_date_is_stale(self):
        self._write_data(["2026-11-14"])
        self.assertTrue(self.nar.is_stale(), "旧日期应判陈旧")

    def test_today_is_fresh(self):
        self._write_data([datetime.date.today().isoformat()])
        self.assertFalse(self.nar.is_stale(), "今天的日期不算陈旧")

    def test_corrupt_is_stale(self):
        self.nar.DATA_FILE.write_text("not json", encoding="utf-8")
        self.assertTrue(self.nar.is_stale(), "损坏文件应判陈旧")

    def test_stale_triggers_fetch(self):
        self._write_data(["2026-11-14"])
        fake = {"ok": True, "latest_date": datetime.date.today().isoformat(), "error": ""}
        with mock.patch("data.fetch_zwtx_titles.refresh_live_titles", return_value=fake):
            out = self.nar.ensure_fresh()
        self.assertTrue(out["attempted"], "陈旧应尝试抓取")
        self.assertTrue(out["ok"])
        self.assertTrue(self.nar.MARKER_FILE.exists(), "应写当天标记")

    def test_fresh_skips_fetch(self):
        self._write_data([datetime.date.today().isoformat()])
        with mock.patch("data.fetch_zwtx_titles.refresh_live_titles") as m:
            out = self.nar.ensure_fresh()
        m.assert_not_called()
        self.assertFalse(out["attempted"], "已最新不应抓")

    def test_ran_today_skips_fetch(self):
        self._write_data(["2026-11-14"])
        self.nar.MARKER_FILE.write_text(json.dumps({
            "date": datetime.date.today().isoformat()}), encoding="utf-8")
        with mock.patch("data.fetch_zwtx_titles.refresh_live_titles") as m:
            out = self.nar.ensure_fresh()
        m.assert_not_called()
        self.assertIn("已自动抓过", out["reason"])

    def test_fetch_failure_is_tolerated(self):
        self._write_data(["2026-11-14"])
        with mock.patch("data.fetch_zwtx_titles.refresh_live_titles",
                        return_value={"ok": False, "error": "network down"}):
            out = self.nar.ensure_fresh()
        self.assertFalse(out["ok"])
        self.assertTrue(self.nar.MARKER_FILE.exists(), "失败也应写标记，避免整天反复重试")

    def test_exception_is_tolerated(self):
        self._write_data(["2026-11-14"])
        with mock.patch("data.fetch_zwtx_titles.refresh_live_titles",
                        side_effect=RuntimeError("boom")):
            out = self.nar.ensure_fresh()   # 不应抛异常
        self.assertFalse(out["ok"])
        self.assertIn("RuntimeError", out["reason"])


class ArchitectureTest(unittest.TestCase):
    """架构铁律：页面渲染路径禁止 import 抓取模块。"""

    def test_render_path_never_imports_fetcher(self):
        import re
        for rel in ("dashboard/components/news_mapping.py",
                    "dashboard/views/signal_perf.py"):
            src = Path(ROOT, rel).read_text(encoding="utf-8")
            # 只看真正的 import 语句，不管 docstring 里"禁止 import xxx"的说明文字
            real_imports = re.findall(
                r"^\s*(?:from\s+data\.fetch_zwtx_titles\s+import|import\s+data\.fetch_zwtx_titles)",
                src, flags=re.MULTILINE)
            self.assertEqual(
                real_imports, [],
                f"{rel} 是页面渲染路径，禁止 import 抓取模块（零外网依赖）")

    def test_background_task_wires_freshness(self):
        src = Path(ROOT, "dashboard/app.py").read_text(encoding="utf-8")
        self.assertIn("news_auto_refresh", src, "后台任务应接入新闻保鲜")
        self.assertIn("ensure_fresh", src)

    def test_freshness_registered_in_run_all(self):
        src = Path(ROOT, "tests/run_all.py").read_text(encoding="utf-8")
        self.assertIn("selfcheck_news_auto_refresh", src, "应注册进 run_all")


class AntiFakeGreenTest(unittest.TestCase):
    def test_fetch_is_actually_called_when_stale(self):
        """防假绿：若 ensure_fresh 从不调抓取，陈旧数据永远不会自动更新。"""
        tmp = tempfile.mkdtemp(prefix="news_afg_")
        import dashboard.components.news_auto_refresh as nar
        old_d, old_m = nar.DATA_FILE, nar.MARKER_FILE
        try:
            nar.DATA_FILE = Path(tmp) / "d.json"
            nar.MARKER_FILE = Path(tmp) / "m.json"
            # 无文件 → 陈旧
            with mock.patch("data.fetch_zwtx_titles.refresh_live_titles",
                            return_value={"ok": True, "latest_date": "2026-11-19"}) as m:
                nar.ensure_fresh()
            self.assertTrue(m.called, "陈旧时必须真的调用抓取模块")
        finally:
            nar.DATA_FILE, nar.MARKER_FILE = old_d, old_m


if __name__ == "__main__":
    unittest.main(verbosity=2)

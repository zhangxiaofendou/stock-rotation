"""
自检：页面访问埋点（2026-11-22）
================================
用户选「方案A」：从现在记录每次访问的页面/页签，攒数据后识别长期未用页面。

验证点：
1. record_visit 写入 last_seen / count 累加 / first_seen 不变
2. 多页面/页签独立记录
3. activity_report：never / active / stale 三态 + 阈值 + 按天数降序
4. 损坏文件容错（读成空，不抛异常）
5. 原子写不产生残留 tmp
6. 防假绿：app.py 必须接入 record_visit + render_activity_report；
   signal_perf.py 必须接入页签埋点
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class VisitTrackerTest(unittest.TestCase):
    def setUp(self):
        import dashboard.components.page_visit_tracker as pvt
        self.pvt = pvt
        self.tmp = Path(tempfile.mkdtemp(prefix="pvt_"))
        self._old = pvt.DATA_FILE
        pvt.DATA_FILE = self.tmp / "page_visits.json"

    def tearDown(self):
        self.pvt.DATA_FILE = self._old

    def test_empty_report_never(self):
        rows = self.pvt.activity_report(["A", "B"], 30)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["status"] == "never" for r in rows))
        self.assertTrue(all(r["days"] == -1 for r in rows))

    def test_record_updates_time_and_count(self):
        self.assertTrue(self.pvt.record_visit("市场温度计"))
        self.assertTrue(self.pvt.record_visit("市场温度计"))
        d = json.loads(self.pvt.DATA_FILE.read_text(encoding="utf-8"))
        it = d["items"]["市场温度计"]
        self.assertEqual(it["count"], 2)
        self.assertTrue(it["first_seen"])
        self.assertTrue(it["last_seen"])
        # 二次访问只更新时间，不改首见时间
        first = it["first_seen"]
        self.pvt.record_visit("市场温度计")
        d2 = json.loads(self.pvt.DATA_FILE.read_text(encoding="utf-8"))
        self.assertEqual(d2["items"]["市场温度计"]["first_seen"], first)
        self.assertEqual(d2["items"]["市场温度计"]["count"], 3)

    def test_multi_pages_independent(self):
        self.pvt.record_visit("持仓管理")
        self.pvt.record_visit("板块生态观察/分布热力")
        d = json.loads(self.pvt.DATA_FILE.read_text(encoding="utf-8"))
        self.assertIn("持仓管理", d["items"])
        self.assertIn("板块生态观察/分布热力", d["items"])
        self.assertEqual(len(d["items"]), 2)

    def test_report_status_and_sort(self):
        self.pvt.record_visit("今日页")
        rows = self.pvt.activity_report(["今日页", "从未页"], 30)
        by = {r["name"]: r for r in rows}
        self.assertEqual(by["今日页"]["status"], "active")
        self.assertEqual(by["今日页"]["days"], 0)
        self.assertEqual(by["从未页"]["status"], "never")
        # 从未访问(days=-1→排最后) 应排在 active 之后
        self.assertEqual(rows[0]["name"], "今日页")

    def test_stale_threshold(self):
        # 手动造一条 40 天前的记录
        old = "2026-01-01T10:00:00"
        self.pvt.DATA_FILE.write_text(json.dumps({
            "version": 1, "items": {"老页": {"last_seen": old, "count": 1, "first_seen": old}}
        }), encoding="utf-8")
        rows = self.pvt.activity_report(["老页"], 30)
        self.assertEqual(rows[0]["status"], "stale")
        self.assertGreaterEqual(rows[0]["days"], 30)

    def test_corrupt_file_tolerated(self):
        self.pvt.DATA_FILE.write_text("not json", encoding="utf-8")
        self.assertEqual(self.pvt.last_seen("任意"), "")
        rows = self.pvt.activity_report(["任意"], 30)
        self.assertEqual(rows[0]["status"], "never")
        self.assertTrue(self.pvt.record_visit("任意"))  # 损坏后仍能重建

    def test_no_tmp_residue(self):
        self.pvt.record_visit("A")
        self.assertFalse(list(self.tmp.glob("*.tmp")), "不应残留 .tmp")


class AntiFakeGreenTest(unittest.TestCase):
    def test_app_wires_recording_and_report(self):
        src = (Path(ROOT) / "dashboard/app.py").read_text(encoding="utf-8")
        self.assertIn("page_visit_tracker", src, "app.py 应接入埋点模块")
        self.assertIn("record_visit", src, "导航后应记录页面访问")
        self.assertIn("render_activity_report", src, "侧栏应渲染活跃度报告")
        self.assertIn("_pv_seen", src, "应有会话内去重")

    def test_signal_perf_wires_tab_recording(self):
        src = (Path(ROOT) / "dashboard/views/signal_perf.py").read_text(encoding="utf-8")
        self.assertIn("page_visit_tracker", src, "页签切换应记录访问")
        self.assertIn("record_visit", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)

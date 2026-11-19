"""
自检：分布快照自动保鲜（2026-11-19）
====================================
用户截图「自动更新」——分布热力页停在静态基线 11-13（本次生成 11-15），
而底层个股日线已到 11-19。根因是云端持久卷 live 快照缺失/陈旧，页面回退基线。

本模块让登录后后台自动重算（陈旧就重算、每天最多一次），页面渲染路径仍零外网依赖。

验证点：
1. is_stale：文件缺失 / 旧生成日 / 今天 / 空 sectors / 损坏 / 无 generated_at
2. ensure_fresh：陈旧且今天没算过 → 调 refresh_live_snapshot
3. 今天已算过 → 跳过（持久标记）
4. 已最新 → 不重算
5. 重算失败 / 抛异常 → 全容错不抛
6. 架构铁律：页面渲染路径（breadth_snapshot / signal_perf / build_breadth_snapshot 的读层）
   不得在渲染函数里被触发重算；生成模块只在后台 import
7. 后台任务接线：app.py 含 breadth_snapshot_auto_refresh 且 record 埋点
8. 防假绿：ensure_fresh 降级为不重算后，关键断言必须 FAIL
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
        self.tmp = tempfile.mkdtemp(prefix="breadth_fresh_")
        import dashboard.components.breadth_snapshot_auto_refresh as bsf
        self.bsf = bsf
        self._old_data, self._old_marker = bsf.DATA_FILE, bsf.MARKER_FILE
        bsf.DATA_FILE = Path(self.tmp) / "breadth_snapshot.json"
        bsf.MARKER_FILE = Path(self.tmp) / ".marker.json"

    def tearDown(self):
        self.bsf.DATA_FILE = self._old_data
        self.bsf.MARKER_FILE = self._old_marker

    def _write(self, gen, sectors=("881111",), end="2026-11-19"):
        self.bsf.DATA_FILE.write_text(json.dumps({
            "_meta": {"generated_at": gen, "snapshot_end": end},
            "sectors": {s: {"name": s} for s in sectors},
        }), encoding="utf-8")

    def test_missing_is_stale(self):
        self.assertTrue(self.bsf.is_stale(), "文件缺失应判陈旧")

    def test_old_gen_is_stale(self):
        self._write("2026-11-15T23:19:38")
        self.assertTrue(self.bsf.is_stale(), "旧生成日应判陈旧")

    def test_today_is_fresh(self):
        self._write(datetime.date.today().isoformat() + "T10:00:00")
        self.assertFalse(self.bsf.is_stale(), "今天生成的快照不算陈旧")

    def test_corrupt_is_stale(self):
        self.bsf.DATA_FILE.write_text("not json", encoding="utf-8")
        self.assertTrue(self.bsf.is_stale(), "损坏文件应判陈旧")

    def test_empty_sectors_is_stale(self):
        self._write(datetime.date.today().isoformat() + "T10:00:00", sectors=())
        self.assertTrue(self.bsf.is_stale(), "无 sectors 视作无效/陈旧")

    def test_no_gen_is_stale(self):
        self.bsf.DATA_FILE.write_text(json.dumps({
            "_meta": {"snapshot_end": "2026-11-19"},
            "sectors": {"881111": {"name": "x"}}}), encoding="utf-8")
        self.assertTrue(self.bsf.is_stale(), "无 generated_at 应判陈旧")

    def test_stale_triggers_rebuild(self):
        self._write("2026-11-15T23:19:38")
        fake = {"ok": True, "end": "2026-11-19", "sectors": 85, "days": 250, "error": ""}
        with mock.patch("data.build_breadth_snapshot.refresh_live_snapshot", return_value=fake):
            out = self.bsf.ensure_fresh()
        self.assertTrue(out["attempted"], "陈旧应尝试重算")
        self.assertTrue(out["ok"])
        self.assertEqual(out["end"], "2026-11-19")
        self.assertTrue(self.bsf.MARKER_FILE.exists(), "应写当天标记")

    def test_fresh_skips_rebuild(self):
        self._write(datetime.date.today().isoformat() + "T10:00:00")
        with mock.patch("data.build_breadth_snapshot.refresh_live_snapshot") as m:
            out = self.bsf.ensure_fresh()
        m.assert_not_called()
        self.assertFalse(out["attempted"], "已最新不应重算")

    def test_ran_today_skips_rebuild(self):
        self._write("2026-11-15T23:19:38")
        self.bsf.MARKER_FILE.write_text(json.dumps({
            "date": datetime.date.today().isoformat()}), encoding="utf-8")
        with mock.patch("data.build_breadth_snapshot.refresh_live_snapshot") as m:
            out = self.bsf.ensure_fresh()
        m.assert_not_called()
        self.assertIn("已自动重算过", out["reason"])

    def test_rebuild_failure_is_tolerated(self):
        self._write("2026-11-15T23:19:38")
        with mock.patch("data.build_breadth_snapshot.refresh_live_snapshot",
                        return_value={"ok": False, "error": "no stock data"}):
            out = self.bsf.ensure_fresh()
        self.assertFalse(out["ok"])
        self.assertTrue(self.bsf.MARKER_FILE.exists(), "失败也应写标记，避免整天反复重算")

    def test_exception_is_tolerated(self):
        self._write("2026-11-15T23:19:38")
        with mock.patch("data.build_breadth_snapshot.refresh_live_snapshot",
                        side_effect=RuntimeError("boom")):
            out = self.bsf.ensure_fresh()   # 不应抛异常
        self.assertFalse(out["ok"])
        self.assertIn("RuntimeError", out["reason"])

    def test_current_end_reads_meta(self):
        self._write("2026-11-19T10:00:00", end="2026-11-18")
        self.assertEqual(self.bsf.current_snapshot_end(), "2026-11-18")


class ArchitectureTest(unittest.TestCase):
    """架构铁律：页面渲染路径禁止触发生成脚本。"""

    def test_render_path_never_imports_builder(self):
        import re
        for rel in ("dashboard/components/breadth_snapshot.py",
                    "dashboard/views/signal_perf.py"):
            src = Path(ROOT, rel).read_text(encoding="utf-8")
            real_imports = re.findall(
                r"^\s*(?:from\s+data\.build_breadth_snapshot\s+import|import\s+data\.build_breadth_snapshot)",
                src, flags=re.MULTILINE)
            # signal_perf 的提示文案里提到命令行，但不是 import；正则只看真 import 语句
            self.assertEqual(
                real_imports, [],
                f"{rel} 是页面渲染路径，禁止 import 生成脚本（零外网依赖）")

    def test_background_task_wires_freshness(self):
        src = Path(ROOT, "dashboard/app.py").read_text(encoding="utf-8")
        self.assertIn("breadth_snapshot_auto_refresh", src, "后台任务应接入分布快照保鲜")
        self.assertIn("刷新分布快照", src, "应有登录耗时埋点")

    def test_freshness_registered_in_run_all(self):
        src = Path(ROOT, "tests/run_all.py").read_text(encoding="utf-8")
        self.assertIn("selfcheck_breadth_autofresh", src, "应注册进 run_all")


class AntiFakeGreenTest(unittest.TestCase):
    def test_rebuild_is_actually_called_when_stale(self):
        tmp = tempfile.mkdtemp(prefix="breadth_afg_")
        import dashboard.components.breadth_snapshot_auto_refresh as bsf
        old_d, old_m = bsf.DATA_FILE, bsf.MARKER_FILE
        try:
            bsf.DATA_FILE = Path(tmp) / "d.json"
            bsf.MARKER_FILE = Path(tmp) / "m.json"
            with mock.patch("data.build_breadth_snapshot.refresh_live_snapshot",
                            return_value={"ok": True, "end": "2026-11-19"}) as m:
                bsf.ensure_fresh()
            self.assertTrue(m.called, "陈旧时必须真的调用生成脚本")
        finally:
            bsf.DATA_FILE, bsf.MARKER_FILE = old_d, old_m


if __name__ == "__main__":
    unittest.main(verbosity=2)

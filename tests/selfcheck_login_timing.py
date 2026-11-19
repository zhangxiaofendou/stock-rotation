"""
自检：登录耗时明细（登录后显示每个任务各花了几秒）
==================================================
背景（2026-11-16 用户反馈）：用户想知道登录过程里每个任务各花了多少时间。
本模块记录「账号校验 + 4 个启动任务」耗时，登录成功后在主页侧栏显示明细表。

验证点：
1. begin_login → record → finish_startup 全链路，报告结构正确
2. 合计 = 各步之和；最慢项计算正确
3. 原子写：每次写后读都是完整 JSON
4. **陈旧判定**：pid 不同（重启）→ 返回空，不展示旧数据
5. record 在**未 begin_login 时自动补建会话**（URL token 登录场景）
6. 渲染：明细表含每步名称/耗时/合计/最慢项；无数据不渲染
7. **失败也记耗时**：note 标注「失败」不影响耗时记录
8. **防假绿集成断言**：auth.py 必须埋点账号校验耗时；app.py 必须给
   4 步埋点 + finish_startup + 主页必须渲染明细表
"""
import os
import sys
import json
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class _FakeSt:
    def __init__(self):
        self.markdowns = []
        self.captions = []
        self.expanders = []
        self._expanded = []

    def markdown(self, *a, **k): self.markdowns.append(str(a[0]) if a else "")
    def caption(self, *a, **k): self.captions.append(str(a[0]) if a else "")
    def expander(self, label, expanded=False, **k):
        self.expanders.append(str(label))
        self._expanded.append(bool(expanded))
        class _E:
            def __enter__(s): return s
            def __exit__(s, *x): return False
        return _E()


class LoginTimingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="login_timing_")
        import dashboard.components.login_timing as lt
        self.lt = lt
        self._old_dir, self._old_file = lt._DIR, lt.FILE
        lt._DIR = self.tmp
        lt.FILE = os.path.join(self.tmp, "login_timing.json")
        self.st = _FakeSt()

    def tearDown(self):
        self.lt._DIR = self._old_dir
        self.lt.FILE = self._old_file

    # --------------------------------------------------
    def test_full_roundtrip(self):
        self.lt.begin_login()
        self.lt.record("账号密码校验", 0.05)
        self.lt.record("恢复行情镜像", 3.2, "")
        self.lt.record("恢复个股日线种子包", 0.8, "恢复 12 只")
        self.lt.finish_startup()
        r = self.lt.get_report()
        self.assertTrue(r)
        self.assertEqual(len(r["phases"]), 3)
        self.assertTrue(r["startup_done"])
        self.assertEqual(r["phases"][2]["note"], "恢复 12 只")

    def test_atomic_writes_valid_json(self):
        self.lt.begin_login()
        for i in range(6):
            self.lt.record(f"步骤{i}", float(i))
            with open(self.lt.FILE, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertIn("phases", data)
        self.assertFalse(os.path.exists(self.lt.FILE + ".tmp"))

    def test_stale_pid_returns_empty(self):
        """进程重启后旧记录作废。"""
        self.lt.begin_login()
        self.lt.record("账号密码校验", 0.1)
        with open(self.lt.FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        data["pid"] = 999999
        with open(self.lt.FILE, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.assertEqual(self.lt.get_report(), {})

    def test_record_auto_creates_session(self):
        """未 begin_login 直接 record（URL token 登录场景）也应记录。"""
        # 确保没有旧文件
        if os.path.exists(self.lt.FILE):
            os.remove(self.lt.FILE)
        self.lt.record("账号密码校验", 0.02)
        r = self.lt.get_report()
        self.assertTrue(r)
        self.assertEqual(len(r["phases"]), 1)

    def test_failed_step_still_recorded(self):
        """失败步骤也记耗时，note 标注失败。"""
        self.lt.begin_login()
        self.lt.record("恢复行情镜像", 30.0, "失败")
        r = self.lt.get_report()
        self.assertEqual(r["phases"][0]["note"], "失败")
        self.assertEqual(r["phases"][0]["seconds"], 30.0)

    def test_same_step_overwrites_not_appends(self):
        """同名步骤覆盖而非追加（防止重复触发时耗时累加）。"""
        self.lt.begin_login()
        self.lt.record("恢复行情镜像", 3.2)
        self.lt.record("恢复行情镜像", 0.5, "第二次")
        r = self.lt.get_report()
        self.assertEqual(len(r["phases"]), 1, "同名步骤不应重复")
        self.assertEqual(r["phases"][0]["seconds"], 0.5)
        self.assertEqual(r["phases"][0]["note"], "第二次")

    def test_render_includes_pipeline_in_total(self):
        """数据管线耗时必须并入明细表，且计入合计（2026-11-19 用户要求）。"""
        self.lt.begin_login()
        self.lt.record("账号密码校验", 0.05)
        self.lt.record("恢复行情镜像", 2.21)
        self.lt.record_pipeline(607.0, "13 步完成")
        self.lt.finish_startup()
        with mock.patch.dict(sys.modules, {"streamlit": self.st}):
            self.lt.render_login_timing()
        table = "\n".join(self.st.markdowns)
        self.assertIn("更新全站数据", table, "明细表必须列出数据管线耗时")
        self.assertIn("607.00", table, "数据管线 607 秒应出现在表中")
        # 合计 = 0.05+2.21+607.00 = 609.26
        self.assertIn("609.26", table, "合计必须包含数据管线耗时")
        # 最慢项应是数据管线
        caps = "\n".join(self.st.captions)
        self.assertIn("更新全站数据", caps, "最慢项应指向数据管线")

    def test_pipeline_survives_new_login_session(self):
        """数据管线在登录前完成，新会话 begin_login 后仍应保留（30 分钟内）。"""
        self.lt.begin_login()
        self.lt.record_pipeline(607.0, "13 步完成")  # 登录前已完成
        self.lt.begin_login()                        # 用户点登录，开新会话
        self.lt.record("账号密码校验", 0.05)
        r = self.lt.get_report()
        self.assertIn("last_pipeline", r, "新会话应保留最近完成的数据管线耗时")
        self.assertEqual(r["last_pipeline"]["seconds"], 607.0)

    def test_stale_pipeline_not_kept(self):
        """超过 30 分钟的旧管线记录不应带进新会话。"""
        self.lt.begin_login()
        self.lt.record_pipeline(607.0)
        # 篡改 finished_ts 为 1 小时前
        with open(self.lt.FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        data["last_pipeline"]["finished_ts"] = __import__("time").time() - 4000
        with open(self.lt.FILE, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.lt.begin_login()
        r = self.lt.get_report()
        self.assertNotIn("last_pipeline", r, "陈旧管线记录不应保留")

    def test_render_shows_each_step_and_total(self):
        self.lt.begin_login()
        self.lt.record("账号密码校验", 0.05)
        self.lt.record("恢复行情镜像", 3.20)
        self.lt.record("初始化行业清单", 1.00)
        self.lt.finish_startup()
        with mock.patch.dict(sys.modules, {"streamlit": self.st}):
            self.lt.render_login_timing()
        self.assertTrue(self.st.expanders)
        self.assertIn("登录耗时明细", self.st.expanders[0])
        table = "\n".join(self.st.markdowns)
        for name in ("账号密码校验", "恢复行情镜像", "初始化行业清单"):
            self.assertIn(name, table, f"明细表应包含 {name}")
        self.assertIn("合计", table)
        self.assertIn("4.25", table, "合计应为 0.05+3.20+1.00=4.25")
        # 最慢项提示
        caps = "\n".join(self.st.captions)
        self.assertIn("最慢", caps)
        self.assertIn("恢复行情镜像", caps)

    def test_render_shows_in_progress_hint(self):
        self.lt.begin_login()
        self.lt.record("账号密码校验", 0.05)
        # 未 finish_startup → 应提示后台进行中
        with mock.patch.dict(sys.modules, {"streamlit": self.st}):
            self.lt.render_login_timing()
        caps = "\n".join(self.st.captions)
        self.assertIn("进行中", caps)

    def test_render_nothing_without_data(self):
        if os.path.exists(self.lt.FILE):
            os.remove(self.lt.FILE)
        with mock.patch.dict(sys.modules, {"streamlit": self.st}):
            self.lt.render_login_timing()
        self.assertEqual(self.st.expanders, [])
        self.assertEqual(self.st.markdowns, [])


class IntegrationTest(unittest.TestCase):
    """防假绿：断言埋点真的接进了代码，不是写了没人用的孤儿模块。"""

    def test_auth_records_login_verification(self):
        with open(os.path.join(ROOT, "auth.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("begin_login", src, "登录动作应开启计时会话")
        self.assertIn("账号密码校验", src, "登录动作应记录账号校验耗时")

    def test_app_records_all_four_startup_steps(self):
        with open(os.path.join(ROOT, "dashboard/app.py"), encoding="utf-8") as fh:
            src = fh.read()
        for name in ("恢复行情镜像", "恢复个股日线种子包", "初始化行业清单", "补全持仓行业"):
            self.assertIn(f'record("{name}"', src, f"启动任务应给「{name}」埋点计时")
        self.assertIn("finish_startup", src, "启动任务结束应标记 finish_startup")

    def test_pipeline_records_into_login_timing(self):
        """数据管线结束必须调用 record_pipeline（否则明细表看不到 607 秒那项）。"""
        with open(os.path.join(ROOT, "dashboard/app.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn(
            "record_pipeline", src,
            "后台数据管线结束应把耗时记进登录明细（用户要求把更新数据时间列进去）",
        )
        self.assertIn("_record_pipe", src, "管线成功/失败分支都应记录耗时")

    def test_render_merges_pipeline_into_table(self):
        """渲染函数必须把 last_pipeline 并入表格显示。"""
        path = os.path.join(ROOT, "dashboard/components/login_timing.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("last_pipeline", src, "渲染逻辑应处理数据管线独立字段")
        self.assertIn("更新全站数据", src, "表格应显示数据管线这一行")

    def test_main_page_renders_timing(self):
        with open(os.path.join(ROOT, "dashboard/app.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn(
            "render_login_timing", src,
            "主页面（登录后）必须渲染耗时明细表",
        )

    def test_timing_is_registered_in_run_all(self):
        with open(os.path.join(ROOT, "tests/run_all.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("selfcheck_login_timing", src, "自检必须注册进 run_all")


if __name__ == "__main__":
    unittest.main(verbosity=2)

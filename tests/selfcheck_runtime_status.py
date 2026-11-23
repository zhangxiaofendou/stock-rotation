"""
自检：运行状态进度展示（把「Stop 转圈」变成看得懂的进度条）
==========================================================
背景（2026-11-16 用户反馈）：ModelScope 创空间右上角一直转圈，
但完全不知道后台在跑什么、还要多久。本模块提供 runtime_status 机制。

验证点：
1. 状态落盘与读取：status_begin → status_step → status_end 全链路
2. 进度文件是**原子写**（.tmp + os.replace），不会读到半个 JSON
3. **陈旧状态自动判定**：进程号不同（被重启杀掉）→ 标记 failed 并清理
4. 页面渲染：running / done / failed 三种状态各自渲染出对应文案
5. **登录页也渲染进度**（用户没登录时也要看得到后台在干什么）
6. 云库连接合并：healthcheck + count_cloud_rows 合并为 cloud_status() 一次连接
7. **防假绿**：断言进度模块真的被 app.py / auth.py 引用（不是写了没人用）
"""
import os
import sys
import json
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _passthrough(*args, **kwargs):
    if len(args) == 1 and callable(args[0]) and not kwargs:
        return args[0]
    return lambda f: f


class _FakeSt:
    """最小 streamlit 替身：只实现 runtime_status 用到的方法。"""
    def __init__(self):
        self.info_msgs = []
        self.success_msgs = []
        self.error_msgs = []
        self.caption_msgs = []
        self.progress_calls = []
        self.spinners = []

    def info(self, *a, **k): self.info_msgs.append(str(a[0]) if a else "")
    def success(self, *a, **k): self.success_msgs.append(str(a[0]) if a else "")
    def error(self, *a, **k): self.error_msgs.append(str(a[0]) if a else "")
    def warning(self, *a, **k): pass
    def caption(self, *a, **k): self.caption_msgs.append(str(a[0]) if a else "")
    def progress(self, *a, **k): self.progress_calls.append((a, k))
    def spinner(self, *a, **k):
        class _S:
            def __enter__(s): return s
            def __exit__(s, *x): return False
        return _S()
    def rerun(self, *a, **k): pass


class RuntimeStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rt_status_")
        # 状态目录指到临时目录，避免污染真实持久卷
        import dashboard.components.runtime_status as rs
        self.rs = rs
        self._old_dir = rs._STATUS_DIR
        self._old_file = rs.STATUS_FILE
        rs._STATUS_DIR = self.tmp
        rs.STATUS_FILE = os.path.join(self.tmp, "runtime_status.json")
        rs._CURRENT.clear()
        self.st = _FakeSt()

    def tearDown(self):
        self.rs._STATUS_DIR = self._old_dir
        self.rs.STATUS_FILE = self._old_file
        self.rs._CURRENT.clear()

    # --------------------------------------------------
    def test_begin_step_end_roundtrip(self):
        self.rs.status_begin("正在补数据", steps=["A", "B", "C"], source="test")
        self.rs.status_step("执行 B", step_index=1)
        st = self.rs.current_status()
        self.assertEqual(st["status"], "running")
        self.assertEqual(st["title"], "正在补数据")
        self.assertEqual(st["current_step"], "执行 B")
        self.assertEqual(st["step_index"], 1)
        self.assertEqual(st["source"], "test")
        self.assertEqual(len(st["steps"]), 3)

        self.rs.status_end("全部完成")
        st = self.rs.current_status()
        self.assertEqual(st["status"], "done")
        self.assertEqual(st["current_step"], "全部完成")

    def test_status_file_is_valid_json_after_each_write(self):
        """原子写：任何时刻读到的都是完整 JSON（不是半个）。"""
        self.rs.status_begin("任务", steps=["x"])
        for i in range(5):
            self.rs.status_step(f"step {i}")
            with open(self.rs.STATUS_FILE, encoding="utf-8") as fh:
                data = json.load(fh)     # 不应抛 JSONDecodeError
            self.assertIn("status", data)
        self.assertFalse(
            os.path.exists(self.rs.STATUS_FILE + ".tmp"),
            "不应残留 .tmp 临时文件",
        )

    def test_stale_pid_is_marked_failed(self):
        """进程号不同 = 上次运行被重启杀掉 → 自动标记 failed，不能一直显示运行中。"""
        self.rs.status_begin("任务", steps=["a"])
        # 篡改 pid 模拟「重启后遗留状态」
        with open(self.rs.STATUS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        data["pid"] = 999999
        with open(self.rs.STATUS_FILE, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        st = self.rs.current_status()
        self.assertEqual(st["status"], "failed")
        self.assertIn("中断", st.get("error", ""))

    def test_render_running_shows_progress_bar(self):
        self.rs.status_begin("正在更新全站数据", steps=["A", "B", "C"])
        self.rs.status_step("执行 B", step_index=1)
        with mock.patch.dict(sys.modules, {"streamlit": self.st}):
            self.rs.render_runtime_status()
        self.assertTrue(self.st.info_msgs, "运行中应渲染 info")
        self.assertIn("正在更新全站数据", self.st.info_msgs[0])
        self.assertIn("执行 B", self.st.info_msgs[0])
        self.assertTrue(self.st.progress_calls, "运行中应渲染进度条")
        pct = self.st.progress_calls[0][0][0]
        self.assertTrue(0 < pct <= 1, f"进度应在 (0,1]，实际 {pct}")

    def test_render_done_and_failed(self):
        self.rs.status_begin("任务", steps=["A"])
        self.rs.status_end("搞定")
        with mock.patch.dict(sys.modules, {"streamlit": self.st}):
            self.rs.render_runtime_status()
        self.assertTrue(self.st.success_msgs)
        self.assertIn("已完成", self.st.success_msgs[0])

        self.st = _FakeSt()
        self.rs.status_begin("任务2", steps=["A"])
        self.rs.status_end("炸了", ok=False)
        with mock.patch.dict(sys.modules, {"streamlit": self.st}):
            self.rs.render_runtime_status()
        self.assertTrue(self.st.error_msgs)
        self.assertIn("失败", self.st.error_msgs[0])

    def test_render_nothing_when_no_status(self):
        self.rs.status_clear()
        with mock.patch.dict(sys.modules, {"streamlit": self.st}):
            self.rs.render_runtime_status()
        self.assertEqual(self.st.info_msgs, [])
        self.assertEqual(self.st.progress_calls, [])

    def test_write_failure_never_raises(self):
        """状态上报失败绝不能影响业务逻辑 —— 目录不可写时应静默。"""
        self.rs._STATUS_DIR = "/proc/nonexistent_dir_xyz"   # 必然写不进去
        self.rs.STATUS_FILE = os.path.join(self.rs._STATUS_DIR, "s.json")
        try:
            self.rs.status_begin("任务")     # 不应抛异常
            self.rs.status_step("x")
            self.rs.status_end("y")
        except Exception as e:  # noqa: BLE001
            self.fail(f"状态上报不应抛异常：{e}")


class IntegrationTest(unittest.TestCase):
    """防假绿：断言这套机制真的接进了页面，不是写了没人用的孤儿模块。"""

    def test_no_blocking_sleep_rerun_on_switch(self):
        """防假绿：进度轮询不得用 sleep+rerun 阻塞主线程（2026-11-23 切页提速）。

        后台管线运行期间，旧实现每次页面 rerun（含切页）都 time.sleep(5)+st.rerun()
        并整页重跑，导致切页卡 5 秒且循环。改为 @st.fragment(run_every) 局部定时刷新。
        """
        with open(os.path.join(ROOT, "dashboard/components/runtime_status.py"),
                  encoding="utf-8") as fh:
            rs = fh.read()
        # 去掉注释行后，running 分支不得再有真正的 sleep/rerun 调用
        code_lines = [ln for ln in rs.splitlines() if not ln.strip().startswith("#")]
        code = "\n".join(code_lines)
        self.assertNotIn("sleep(5)", code, "render 里仍有 sleep(5) 阻塞")
        self.assertNotIn("st.rerun()", code, "render 里仍有 st.rerun() 整页重跑")
        with open(os.path.join(ROOT, "dashboard/app.py"), encoding="utf-8") as fh:
            app = fh.read()
        self.assertIn("@st.fragment(run_every=", app, "app 缺少 fragment 定时刷新")
        self.assertIn("_progress_fragment()", app, "app 侧栏未调用 fragment 进度组件")

    def test_app_and_auth_reference_runtime_status(self):
        for rel in ("dashboard/app.py", "auth.py"):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn(
                "runtime_status", src,
                f"{rel} 必须引用 runtime_status，否则进度面板不会出现在页面上",
            )

    def test_startup_task_reports_steps(self):
        with open(os.path.join(ROOT, "dashboard/app.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("status_begin", src, "后台任务必须调用 status_begin 上报开始")
        self.assertIn("status_step", src, "后台任务必须调用 status_step 上报步骤")
        self.assertIn("status_end", src, "后台任务必须调用 status_end 上报结束")

    def test_login_page_renders_status(self):
        """登录页（未登录）也必须能看到进度。"""
        with open(os.path.join(ROOT, "auth.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn(
            "render_runtime_status", src,
            "登录页必须渲染运行状态（用户反馈正是在登录页看到转圈）",
        )

    def test_cloud_status_merges_two_connections(self):
        """登录页横幅必须用合并后的 cloud_status（一次连接），不再是两次建连。"""
        with open(os.path.join(ROOT, "auth.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("cloud_status", src, "横幅应改用一次连接的 cloud_status()")
        # 旧的双调用不应再出现在 banner 里
        banner = src[src.find("def _cloud_banner_cached"):src.find("def _render_auth")]
        self.assertNotIn(
            "pg_store.healthcheck()", banner,
            "banner 不应再单独调 healthcheck（会多建一次连接）",
        )
        self.assertNotIn(
            "pg_store.count_cloud_rows()", banner,
            "banner 不应再单独调 count_cloud_rows（会多建一次连接）",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)

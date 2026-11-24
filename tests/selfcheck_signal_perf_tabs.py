"""
自检：板块生态观察 4 个页签真机渲染自查（2026-11-22）
====================================================
逐个切换页签，用 streamlit AppTest 真机渲染，断言每个页签 0 异常。

2026-11-22 用户要求：移除 4 个账本页签（绩效总览/路径分析/信号明细/失效预警）
及对应每日更新步骤。现仅剩 4 个不依赖账本的页签。

验证点：
1. 每个页签切换后 AppTest 异常数为 0
2. 3 个描述页签（分布热力/形态轨迹/形态迁移）显示「数据快照」口径头
3. 新闻对账页签正常渲染
4. 防假绿：4 个账本页签必须从 tabs 列表和源码分发中消失
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 2026-11-25：三个描述性页签合并为「分布与形态」一页（共用一次板块选择）
TABS = ["新闻对账", "分布与形态"]
DESCRIPTIVE = {"分布与形态"}
# 旧的三页签 + 四个账本页签都必须从 tabs 消失（防假绿）
REMOVED = ["绩效总览", "路径分析", "信号明细", "失效预警",
           "分布热力", "形态轨迹", "形态迁移"]


class TabRenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from streamlit.testing.v1 import AppTest
        cls.AppTest = AppTest
        # 测试隔离：写入"种子包已应用"标记，避免每次 AppTest run 触发
        # restore_seed_if_needed 的版本覆盖（覆盖 5600+ 文件会让每个 tab 耗时 90s）。
        # 渲染自检只关心页面能正常渲染，不关心数据恢复。
        try:
            import sys as _sys
            from pathlib import Path as _Path
            import json as _json
            _root = _Path(__file__).resolve().parent.parent
            _sys.path.insert(0, str(_root))
            from config.settings import PERSIST_DIR
            from data.seed_stock_data import _seed_manifest, _iter_seed_parts, _write_applied_manifest
            parts = _iter_seed_parts()
            if parts:
                m = _seed_manifest(parts)
                if m:
                    _write_applied_manifest(m)
        except Exception:
            pass

    def _run_tab(self, tab):
        at = self.AppTest.from_file("dashboard/app.py", default_timeout=90)
        at.session_state["auth_user"] = "selfcheck"
        # 关键：跳过后台启动任务。每个 tab 新建 AppTest 都是新 session，
        # 不注入 _startup_bg_done 会每次触发 _startup_background_tasks
        # （含快照重算 75s + 种子检查 + 个股补齐）→ 8 tab 要跑十几分钟。
        # 本自检只验证「页面能否正常渲染」，后台数据准备由各自自检覆盖。
        at.session_state["_startup_bg_done"] = True
        at.session_state["_stale_check_at"] = __import__("time").time()
        # persistent_radio/persistent_tabs 都先读 session_state 缓存；
        # 直接注入缓存键比 query_params 更可靠（AppTest 下 query_params.get 返回 str 非 list）
        at.session_state["page"] = "板块生态观察"
        at.session_state["signal_perf_tab"] = tab
        at.run()
        return at

    def test_all_tabs_render_without_exception(self):
        for tab in TABS:
            with self.subTest(tab=tab):
                at = self._run_tab(tab)
                errs = [str(e.value) for e in at.exception]
                self.assertEqual(errs, [], f"页签「{tab}」渲染异常: {errs[:2]}")

    def test_descriptive_tabs_show_snapshot_header(self):
        for tab in DESCRIPTIVE:
            with self.subTest(tab=tab):
                at = self._run_tab(tab)
                alltext = "\n".join(
                    [c.value for c in at.caption]
                    + [m.value for m in at.markdown]
                    + [i.value for i in at.info])
                self.assertIn("数据快照", alltext,
                              f"页签「{tab}」应显示数据快照口径头")
                self.assertIn("不构成投资建议", alltext,
                              f"页签「{tab}」应显示免责声明")

    def test_tab_list_matches_source(self):
        """防假绿：保留页签在源码中；4 个账本页签必须从分发中消失。"""
        src = open(os.path.join(ROOT, "dashboard/views/signal_perf.py"),
                   encoding="utf-8").read()
        for tab in TABS:
            self.assertIn('"%s"' % tab, src, f"源码缺少页签「{tab}」")
        # 账本页签不得在 tabs 列表或分发判断里（注释提及不算）
        import re
        m = re.search(r"tabs\s*=\s*\[([^\]]*)\]", src)
        active_tabs = m.group(1) if m else ""
        for tab in REMOVED:
            self.assertNotIn('"%s"' % tab, active_tabs,
                             f"账本页签「{tab}」仍在 tabs 列表")
        dispatch = [ln for ln in src.splitlines()
                    if re.search(r'active\s*==\s*"(绩效总览|路径分析|信号明细|失效预警)"', ln)]
        self.assertEqual(dispatch, [], f"仍有账本页签分发: {dispatch[:1]}")

    def test_breadth_combined_shares_one_selector(self):
        """防退化：合并页必须共用一次板块选择，不再每块内容各选一次。"""
        import re as _re
        src = open(os.path.join(ROOT, "dashboard/views/signal_perf.py"),
                   encoding="utf-8").read()
        self.assertIn("_render_breadth_combined", src, "缺少合并渲染函数")
        # 合并页只有 breadth_combined_sector 一个板块选择框；
        # 旧的 breadth_heat_sector / breadth_traj_sector 不再被分发调用
        self.assertIn('key="breadth_combined_sector"', src, "合并页缺少共享板块选择器")
        m = _re.search(r"if active == \"分布与形态\":\s*\n\s*(\w+\(\))", src)
        self.assertTrue(m and m.group(1) == "_render_breadth_combined()",
                        "分发未指向合并页")

    def test_pipeline_no_longer_updates_ledger(self):
        """防假绿：管线不得再调用已删除的两步（否则每天仍白等45秒）。"""
        pipe = open(os.path.join(ROOT, "data/daily_pipeline.py"),
                    encoding="utf-8").read()
        import re as _re
        # 真调用形如 sync_signal_events() / enrich_signal_performance()（排除注释）
        for fn in ("sync_signal_events", "enrich_signal_performance"):
            calls = [ln for ln in pipe.splitlines()
                     if _re.search(r"(?<!def )\b%s\s*\(" % fn, ln)
                     and not ln.strip().startswith("#")]
            self.assertEqual(calls, [], f"管线仍调用 {fn}: {calls[:1]}")
        self.assertNotIn('"信号事件同步: ok"', pipe)
        self.assertNotIn('"信号表现补全: ok"', pipe)

    def test_strategy_research_removed(self):
        """防假绿：策略研究页已从导航和路由移除（2026-11-22 用户要求）。"""
        app_src = open(os.path.join(ROOT, "dashboard/app.py"),
                       encoding="utf-8").read()
        import re as _re
        # 导航列表可能夹着注释行，直接找含"市场温度计"的列表行提取
        nav_line = next((ln for ln in app_src.splitlines()
                         if "市场温度计" in ln and "[" in ln), "")
        self.assertTrue(nav_line, "未找到导航列表行")
        self.assertNotIn("策略研究", nav_line, "导航仍含策略研究")
        self.assertNotIn('elif page == "策略研究"', app_src, "路由仍含策略研究")
        self.assertFalse(
            os.path.exists(os.path.join(ROOT, "dashboard/views/strategy_research.py")),
            "strategy_research.py 仍存在")

    def test_reports_removed(self):
        """防假绿：盘后报告页+管线步骤已从导航/路由/管线移除（2026-11-23 用户要求）。"""
        app_src = open(os.path.join(ROOT, "dashboard/app.py"),
                       encoding="utf-8").read()
        nav_line = next((ln for ln in app_src.splitlines()
                         if "市场温度计" in ln and "[" in ln), "")
        self.assertTrue(nav_line, "未找到导航列表行")
        self.assertNotIn("盘后报告", nav_line, "导航仍含盘后报告")
        self.assertNotIn('elif page == "盘后报告"', app_src, "路由仍含盘后报告")
        self.assertFalse(
            os.path.exists(os.path.join(ROOT, "dashboard/views/reports.py")),
            "reports.py 仍存在")
        pipe = open(os.path.join(ROOT, "data/daily_pipeline.py"),
                    encoding="utf-8").read()
        import re as _re
        calls = [ln for ln in pipe.splitlines()
                 if _re.search(r"(?<!def )\bgenerate_daily_report\s*\(", ln)
                 and not ln.strip().startswith("#")]
        self.assertEqual(calls, [], f"管线仍调用 generate_daily_report: {calls[:1]}")
        self.assertNotIn('"盘后报告: ok"', pipe, "管线仍记录盘后报告步骤")


if __name__ == "__main__":
    unittest.main(verbosity=2)

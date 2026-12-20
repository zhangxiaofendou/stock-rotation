"""
自检：板块生态观察页面已从导航和路由移除（2026-12-20 用户要求）
=================================================================
2026-12-20 用户要求删除「板块生态观察」页面（含「信号绩效」旧别名）。
- 导航列表不再含「板块生态观察」
- app.py 路由不再分发「板块生态观察」/「信号绩效」
- 页面活跃度报告不再列该页签

说明：signal_perf.py 视图文件与 breadth_snapshot 组件保留（后台保鲜/管线仍在用），
只是不再有页面入口。本自检验证「入口已移除」而非文件已删除。

历史：2026-11-22 移除 4 个账本页签、2026-11-25 三描述页签合并为「分布与形态」，
这些约束继续保留以防回退。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class PageRemovedTest(unittest.TestCase):
    def test_page_removed_from_nav_and_route(self):
        """防假绿：板块生态观察已从导航和路由移除（2026-12-20 用户要求）。"""
        app_src = open(os.path.join(ROOT, "dashboard/app.py"),
                       encoding="utf-8").read()
        # 导航列表可能夹着注释行，直接找含"市场温度计"的列表行提取
        nav_line = next((ln for ln in app_src.splitlines()
                         if "市场温度计" in ln and "[" in ln), "")
        self.assertTrue(nav_line, "未找到导航列表行")
        self.assertNotIn('"板块生态观察"', nav_line, "导航仍含板块生态观察页签")
        self.assertNotIn('elif page in ("板块生态观察", "信号绩效")', app_src,
                         "路由仍分发板块生态观察/信号绩效")

    def test_activity_report_no_longer_lists_page(self):
        """页面活跃度报告不再列板块生态观察子页签。"""
        app_src = open(os.path.join(ROOT, "dashboard/app.py"),
                       encoding="utf-8").read()
        self.assertNotIn('"板块生态观察/" + t', app_src,
                         "活跃度报告仍列板块生态观察子页签")

    def test_old_bookmark_safe_fallback(self):
        """防假绿：旧书签残留已删除页面名时，persistent_radio 安全回退不崩。"""
        src = open(os.path.join(ROOT, "dashboard/components/nav_state.py"),
                   encoding="utf-8").read()
        self.assertIn("if cur not in options:", src,
                      "persistent_radio 缺少残留页面名回退保护")
        self.assertIn("index=options.index(cur)", src,
                      "radio index 仍直接用 session_state 值（旧书签会崩）")

    def test_ledger_tabs_still_removed(self):
        """防假绿：4 个账本页签仍从 signal_perf.py 的 tabs 列表消失（防回退）。"""
        import re
        src = open(os.path.join(ROOT, "dashboard/views/signal_perf.py"),
                   encoding="utf-8").read()
        m = re.search(r"tabs\s*=\s*\[([^\]]*)\]", src)
        active_tabs = m.group(1) if m else ""
        for tab in ["绩效总览", "路径分析", "信号明细", "失效预警"]:
            self.assertNotIn('"%s"' % tab, active_tabs,
                             "账本页签「%s」回到 tabs 列表" % tab)

    def test_strategy_research_removed(self):
        """防假绿：策略研究页已从导航和路由移除（2026-11-22 用户要求）。"""
        app_src = open(os.path.join(ROOT, "dashboard/app.py"),
                       encoding="utf-8").read()
        nav_line = next((ln for ln in app_src.splitlines()
                         if "市场温度计" in ln and "[" in ln), "")
        self.assertTrue(nav_line, "未找到导航列表行")
        self.assertNotIn("策略研究", nav_line, "导航仍含策略研究")
        self.assertNotIn('elif page == "策略研究"', app_src, "路由仍含策略研究")

    def test_reports_removed(self):
        """防假绿：盘后报告页+管线步骤已从导航/路由/管线移除（2026-11-23 用户要求）。"""
        app_src = open(os.path.join(ROOT, "dashboard/app.py"),
                       encoding="utf-8").read()
        nav_line = next((ln for ln in app_src.splitlines()
                         if "市场温度计" in ln and "[" in ln), "")
        self.assertTrue(nav_line, "未找到导航列表行")
        self.assertNotIn("盘后报告", nav_line, "导航仍含盘后报告")
        self.assertNotIn('elif page == "盘后报告"', app_src, "路由仍含盘后报告")
        pipe = open(os.path.join(ROOT, "data/daily_pipeline.py"),
                    encoding="utf-8").read()
        import re as _re
        calls = [ln for ln in pipe.splitlines()
                 if _re.search(r"(?<!def )\bgenerate_daily_report\s*\(", ln)
                 and not ln.strip().startswith("#")]
        self.assertEqual(calls, [], f"管线仍调用 generate_daily_report: {calls[:1]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)

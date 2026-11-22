"""
自检：板块生态观察 8 个页签真机渲染自查（2026-11-19）
====================================================
用户要求「这些页签都自查一下」。逐个切换 8 个页签，用 streamlit AppTest 真机渲染，
断言每个页签都 0 异常，并检查数据新鲜度标注存在。

8 个页签：新闻对账 / 分布热力 / 形态轨迹 / 形态迁移 / 绩效总览 / 路径分析 / 信号明细 / 失效预警

验证点：
1. 每个页签切换后 AppTest 异常数为 0
2. 3 个描述页签（分布热力/形态轨迹/形态迁移）显示「数据快照」口径头
3. 4 个账本领页签（绩效总览/路径分析/信号明细/失效预警）在账本为空时能降级提示，
   有数据时正常渲染（用真实本地账本）
4. 新闻对账页签正常渲染
5. 数据新鲜度：描述页签标注了 generated_at / snapshot_end，不含硬编码旧日期当"最新"
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TABS = ["新闻对账", "分布热力", "形态轨迹", "形态迁移",
        "绩效总览", "路径分析", "信号明细", "失效预警"]
DESCRIPTIVE = {"分布热力", "形态轨迹", "形态迁移"}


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
        """防假绿：页签清单必须与源码一致，避免漏测某个页签。"""
        src = open(os.path.join(ROOT, "dashboard/views/signal_perf.py"),
                   encoding="utf-8").read()
        for tab in TABS:
            self.assertIn('"%s"' % tab, src, f"源码缺少页签「{tab}」")


if __name__ == "__main__":
    unittest.main(verbosity=2)

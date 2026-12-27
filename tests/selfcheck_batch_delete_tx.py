# -*- coding: utf-8 -*-
"""守住「按标的批量删除逐笔流水」这条功能（2026-12-27）。

已清仓股票在逐笔记录里仍留有多笔历史，逐笔删太繁琐；本次给 SQLiteStore /
PGStore / PortfolioHoldings 增加 delete_portfolio_transactions_by_code，
并在页面每个标的分组加「一键删除全部 N 笔」+ 二次确认。
"""
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {detail}")


def main():
    from data.storage.sqlite_store import SQLiteStore
    from portfolio.holdings import PortfolioHoldings

    # 真实临时 SQLite 库，验证批量删除 + 持仓重算
    with tempfile.TemporaryDirectory() as td:
        db = str(Path(td) / "t.db")
        s = SQLiteStore(db_path=db)
        uid = "u_test"

        # 模拟截图里的 300426 华智数煤（6 笔：买 1200/1100/400/100/1100，卖 1100）
        # 净持仓 = 1200+1100+400+100+1100-1100 = 2800 > 0（仍未清仓，用于验证重算）
        trades = [
            ("2026-01-23", "BUY", 1100, 8.64),
            ("2026-01-23", "BUY", 1200, 8.66),
            ("2026-05-19", "SELL", 1100, 7.23),
            ("2026-07-01", "BUY", 100, 5.24),
            ("2026-07-01", "BUY", 400, 5.24),
            ("2026-07-09", "BUY", 1100, 5.42),
        ]
        for d, side, q, p in trades:
            s.record_portfolio_transaction(d, "300426", "华智数煤", side, q, p, user_id=uid)
        # 另加一只别的标的，验证按代码删除不误伤
        s.record_portfolio_transaction("2026-06-01", "BUY", 500, 10.0, "贵州茅台", user_id=uid) if False else None
        s.record_portfolio_transaction("2026-06-01", "600519", "贵州茅台", "BUY", 500, 10.0, user_id=uid)

        tx_before = s.get_portfolio_transactions(user_id=uid)
        pos_before = s.get_portfolio_positions(user_id=uid)
        check("初始流水 7 笔", len(tx_before) == 7, str(len(tx_before)))
        check("初始持仓 2 只", len(pos_before) == 2, str(len(pos_before)))

        svc = PortfolioHoldings(store=s, user_id=uid)
        n = svc.delete_transactions_by_code("300426")
        tx_after = s.get_portfolio_transactions(user_id=uid)
        pos_after = s.get_portfolio_positions(user_id=uid)
        check("批量删除返回笔数=6", n == 6, str(n))
        check("300426 流水已清空", len(tx_after[tx_after["security_code"] == "300426"]) == 0)
        check("其他标的流水未误删", len(tx_after[tx_after["security_code"] == "600519"]) == 1)
        check("300426 持仓已清除", len(pos_after[pos_after["security_code"] == "300426"]) == 0)
        check("其他标的持仓仍在", len(pos_after[pos_after["security_code"] == "600519"]) == 1)

        # 幂等：再次删同一标的返回 0，不报错
        check("重复批量删除幂等返回 0", svc.delete_transactions_by_code("300426") == 0)

    # 云库 PGStore 同样具备该方法（源码断言）
    import inspect
    from data.storage.pg_store import PGStore
    check("PGStore 有批量删除方法", hasattr(PGStore, "delete_portfolio_transactions_by_code"))
    check("SQLiteStore 有批量删除方法", hasattr(SQLiteStore, "delete_portfolio_transactions_by_code"))

    # 页面有「一键删除」按钮与二次确认
    code = Path("dashboard/views/portfolio.py").read_text(encoding="utf-8")
    check("页面含一键删除按钮", "一键删除" in code and "del_all_" in code)
    check("页面含二次确认", "confirm_del_code" in code and "确认全部删除" in code)
    check("状态切换后 st.rerun 即时刷新", code.count("st.rerun()") >= 3)

    # AppTest 真机验证完整交互（一键删除 → 二次确认 → 确认删除 / 取消）
    from streamlit.testing.v1 import AppTest
    def _btn(at, key):
        for b in at.button:
            if b.key == key:
                return b
        return None
    def _click_rerun(at, key):
        _btn(at, key).click().run()
        at.run()
    with tempfile.TemporaryDirectory() as td:
        db = str(Path(td) / "t.db")
        s = SQLiteStore(db_path=db)
        s.record_portfolio_transaction("2026-01-23", "300426", "华智数煤", "BUY", 1100, 8.64, user_id="u1")
        s.record_portfolio_transaction("2026-06-01", "600519", "贵州茅台", "BUY", 500, 10.0, user_id="u1")
        script = (
            "from data.storage.sqlite_store import SQLiteStore\n"
            "from portfolio.holdings import PortfolioHoldings\n"
            "from dashboard.views.portfolio import _render_transactions\n"
            f"s = SQLiteStore(db_path={db!r})\n"
            "_render_transactions(PortfolioHoldings(store=s, user_id='u1'))\n"
        )
        p = Path(td) / "app.py"
        p.write_text(script, encoding="utf-8")
        at = AppTest.from_file(str(p)).run()
        check("AppTest 初始无异常", len(at.exception) == 0)
        check("AppTest 一键删除按钮存在", _btn(at, "del_all_300426") is not None)
        _click_rerun(at, "del_all_300426")
        check("AppTest 二次确认出现", _btn(at, "confirm_del_all_300426") is not None)
        _click_rerun(at, "confirm_del_all_300426")
        tx = s.get_portfolio_transactions(limit=500, user_id="u1")
        check("AppTest 确认后 300426 清空", len(tx[tx["security_code"] == "300426"]) == 0)
        check("AppTest 不误伤 600519", len(tx[tx["security_code"] == "600519"]) == 1)
        _click_rerun(at, "del_all_600519")
        check("AppTest 取消按钮出现", _btn(at, "cancel_del_all_600519") is not None)
        _click_rerun(at, "cancel_del_all_600519")
        check("AppTest 取消不删数据", len(s.get_portfolio_transactions(limit=500, user_id="u1")) == 1)

    print(f"\n结果: {PASS} PASS / {FAIL} FAIL")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

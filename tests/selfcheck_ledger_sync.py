# -*- coding: utf-8 -*-
"""自检：本地账本 → 云库 合并同步（幂等差集，只增不删）。

运行：python tests/selfcheck_ledger_sync.py
打印 PASS/FAIL 并 sys.exit，不用 pytest。

覆盖：
  1. 差集合并语义：云库已有 1 笔 + 本地 3 笔 → 插 2 跳 1
  2. 幂等：第二遍 0 插入全跳过
  3. dry_run 只统计不写入
  4. 容错：云库未启用返回明确错误不抛出
  5. 防假绿：比对键降级为恒命中时 inserted 必须 0
"""
import os
import sys
import tempfile
from contextlib import ExitStack
from unittest.mock import patch

ROOT = Path = __import__("pathlib").Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS, FAIL = [], []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)
    print(("PASS  " if cond else "FAIL  ") + name)


def finish():
    print("\n%d PASS / %d FAIL" % (len(PASS), len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("  - " + f)
    sys.exit(1 if FAIL else 0)


ROWS = [
    ("2026-11-10", "511210", "国债ETF", "BUY", 200, 0.94, 0.0),
    ("2026-11-14", "600519", "贵州茅台", "BUY", 100, 1500.0, 5.0),
    ("2026-11-15", "300750", "宁德时代", "BUY", 50, 210.0, 3.0),
]


def build_env(tmp):
    """隔离环境：本地临时 SQLite + 桩云库（可变行集合，插入即落库）。"""
    import data.storage.sqlite_store as ss
    import data.storage.pg_store as pg

    db = os.path.join(tmp, "test.db")
    stack = ExitStack()
    stack.enter_context(patch.object(ss, "SQLITE_DB_PATH", db))
    stack.enter_context(patch.object(pg, "_DRIVER", "psycopg2"))
    stack.enter_context(patch.dict(os.environ, {"DATABASE_URL": "postgresql://u:p@localhost:5432/t"}))

    from data.storage.sqlite_store import SQLiteStore
    pg.reset_pool()

    sqlite = SQLiteStore()
    for row in ROWS:
        sqlite.record_portfolio_transaction(*row, user_id="alice")

    # 云库原有第 1 笔（注意 dedup 元组口径：(trade_date, code, side, qty, price)）
    cloud = {"rows": [("2026-11-10", "511210", "BUY", 200.0, 0.94)]}

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def execute(self, sql, params=None):
            if "select trade_date, security_code, side, quantity, price" in sql.lower():
                self._rows = list(cloud["rows"])
            return self

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return (1,)

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def commit(self):
            pass

        def close(self):
            pass

    def fake_record(**kw):
        cloud["rows"].append((kw["trade_date"], kw["security_code"], kw["side"],
                              float(kw["quantity"]), float(kw["price"])))

    # 底层建连必须显式桩掉：否则 connect() 走真实驱动/本机 5432，结果依赖测试机环境
    stack.enter_context(patch.object(pg, "_connect", return_value=FakeConn()))
    stack.enter_context(patch.object(pg, "connect", return_value=FakeConn()))
    stack.enter_context(patch.object(pg, "ensure_schema", lambda *a, **k: None))
    stack.enter_context(patch.object(pg.PGStore, "record_portfolio_transaction",
                                     side_effect=fake_record))
    return stack, cloud


def main():
    tmp = tempfile.mkdtemp()
    stack, cloud = build_env(tmp)
    with stack:
        from portfolio import ledger_sync as ls

        # 1 差集合并
        r1 = ls.sync_local_ledger_to_pg("alice")
        ck((r1["inserted"], r1["skipped"], r1["cloud"], r1["errors"]) == (2, 1, 1, 0),
           "差集合并：插 2 跳 1（云库原有 %s）" % r1["cloud"])
        inserted_codes = sorted({d for d in []} ) if False else None
        ck(r1["ok"] is True, "同步返回 ok=True")

        # 2 幂等
        r2 = ls.sync_local_ledger_to_pg("alice")
        ck(r2["inserted"] == 0 and r2["skipped"] == 3, "幂等复跑：0 插入全跳过")

        # 3 dry_run
        cloud["rows"] = [("2026-11-10", "511210", "BUY", 200.0, 0.94)]  # 重置云库
        r3 = ls.sync_local_ledger_to_pg("alice", dry_run=True)
        ck(r3["inserted"] == 2 and r3["cloud"] == 1,
           "dry_run：统计 2 笔待插入且云库未被写入（%s 笔）" % len(cloud["rows"]))
        ck(len(cloud["rows"]) == 1, "dry_run 未真正写入云库")

        # 5 防假绿：把比对函数 patch 成「全部视为已存在」→ inserted 必须 0
        with patch("portfolio.trade_import.trade_dedup_key",
                   side_effect=lambda *a: ("always-hit",)):
            cloud["rows"] = [ROWS[0][:5]]
            r4 = ls.sync_local_ledger_to_pg("alice")
        ck(r4["inserted"] == 0 and r4["skipped"] == 3,
           "防假绿：比对键恒命中时 0 插入（否则自检是假绿）")

    # 4 容错：云库未启用（无驱动）不抛出
    import data.storage.pg_store as pg
    tmp2 = tempfile.mkdtemp()
    with patch.object(pg, "_DRIVER", None), \
         patch.dict(os.environ, {}, clear=False):
        os.environ.pop("DATABASE_URL", None)
        pg.reset_pool()
        r5 = ls.sync_local_ledger_to_pg("alice")
        ck(r5["ok"] is False and "未启用" in (r5["detail"] or [""])[0],
           "云库未启用时返回明确错误不抛出")
    pg.reset_pool()
    finish()


if __name__ == "__main__":
    main()

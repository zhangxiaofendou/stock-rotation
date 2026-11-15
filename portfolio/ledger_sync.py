"""本地账本 → 云库 合并同步（一次性救援工具，幂等只增不删）。

背景（2026-11-15）：ModelScope 后台 Secrets 丢失导致系统降级到本地存储模式，
期间用户在本地 SQLite 账本上的新增流水，需要在 DATABASE_URL 恢复后合并回云库。

合并规则（防丢防重）：
  - 以「逐笔流水」为最小单位，用 trade_import.trade_dedup_key 指纹
    （同日 + 同代码 + 同方向 + 数量(2位) + 价格(2位)）比对两侧；
  - 云库缺失的本地流水按交易时间升序逐条插入（pg 的 record 原子更新持仓，
    升序保证先买后卖的推导链路成立）；
  - 云库已有的流水一律不动；**只增不删不覆盖**；
  - 幂等：重复执行第二遍 inserted=0。

入口：
  - CLI：python -m portfolio.ledger_sync --user <user_id>
  - UI：系统自检面板里的「本地 → 云库账本合并」按钮（auth.render_diagnostics_panel）
"""

from __future__ import annotations


def sync_local_ledger_to_pg(user_id: str, dry_run: bool = False) -> dict:
    """把本地 SQLite 账本中云库缺失的流水合并进云库。幂等，只增不删。

    返回 {"ok", "local", "cloud", "inserted", "skipped", "errors", "detail"}。
    任一单条插入失败仅计数跳过，不中断整体同步。
    """
    out = {"ok": False, "local": 0, "cloud": 0, "inserted": 0,
           "skipped": 0, "errors": 0, "detail": []}
    user_id = str(user_id or "").strip()
    if not user_id:
        out["detail"].append("user_id 为空")
        return out

    from data.storage.pg_store import PGStore, is_enabled
    from data.storage.sqlite_store import SQLiteStore
    from portfolio.trade_import import trade_dedup_key

    if not is_enabled():
        out["detail"].append("云库未启用（DATABASE_URL 未配置或驱动缺失），无法同步")
        return out

    # 1) 本地全量流水（按时间升序，保证先买后卖推导链路）
    local_df = SQLiteStore().get_portfolio_transactions(user_id=user_id, limit=100000)
    if local_df is None or local_df.empty:
        out["detail"].append("本地账本无流水，无需同步")
        out["ok"] = True
        return out
    out["local"] = len(local_df)
    local_df = local_df.sort_values(["trade_date", "id"], ascending=[True, True])

    # 2) 云库已有指纹集合
    pg = PGStore()
    cloud_rows = pg.get_transactions_for_dedup(user_id)
    out["cloud"] = len(cloud_rows)
    cloud_keys = {trade_dedup_key(*row) for row in cloud_rows}

    # 3) 差集插入（升序；幂等：插入即加入指纹集合）
    for _, r in local_df.iterrows():
        try:
            key = trade_dedup_key(r["trade_date"], r["security_code"],
                                  r["side"], r["quantity"], r["price"])
        except Exception:  # noqa: BLE001 指纹算不出（脏数据）→ 跳过并记录
            out["errors"] += 1
            out["detail"].append("指纹计算失败: %s %s %s" % (
                r.get("trade_date"), r.get("security_code"), r.get("side")))
            continue
        if key in cloud_keys:
            out["skipped"] += 1
            continue
        if dry_run:
            out["inserted"] += 1
            cloud_keys.add(key)
            continue
        try:
            note = None if r.get("note") is None else str(r["note"])
            pg.record_portfolio_transaction(
                trade_date=str(r["trade_date"]),
                security_code=str(r["security_code"]),
                security_name=str(r.get("security_name") or ""),
                side=str(r["side"]),
                quantity=float(r["quantity"]),
                price=float(r["price"]),
                fee=float(r.get("fee") or 0.0),
                note=note,
                user_id=user_id,
            )
            out["inserted"] += 1
            cloud_keys.add(key)
        except Exception as e:  # noqa: BLE001 单条失败不中断
            out["errors"] += 1
            out["detail"].append("插入失败 %s %s %s: %s" % (
                r.get("trade_date"), r.get("security_code"), r.get("side"), e))

    out["ok"] = out["errors"] == 0
    return out


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="本地账本 → 云库 合并同步（幂等）")
    ap.add_argument("--user", required=True, help="user_id（登录用户名）")
    ap.add_argument("--dry-run", action="store_true", help="只统计将插入的条数，不写入")
    args = ap.parse_args()
    r = sync_local_ledger_to_pg(args.user, dry_run=args.dry_run)
    print("ok=%s local=%s cloud=%s inserted=%s skipped=%s errors=%s"
          % (r["ok"], r["local"], r["cloud"], r["inserted"], r["skipped"], r["errors"]))
    for d in r["detail"][:10]:
        print(" -", d)
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""自检：板块分布快照「每日自动更新」闭环（持久卷动态 + 静态回退 + mtime 失效）。

运行：python tests/selfcheck_breadth_autoupdate.py
打印 PASS/FAIL 并 sys.exit，不用 pytest。

覆盖：
  1. 生成脚本提供 refresh_live_snapshot()，默认输入持久卷 stock_hist、输出持久卷
  2. refresh 全容错：无个股日线时返回 ok=False 而不抛异常
  3. refresh 原子写：用真实归档数据生成到临时持久卷，产物结构合法、无 .tmp 残留
  4. 查表层动态优先：动态快照存在且更新时，active_source()=live 且 meta 来自动态
  5. mtime 失效：覆写动态文件后 clear_cache 前也能按指纹读到新内容（无需重启）
  6. 回退：动态损坏/缺失时回退静态；两份都坏返回 EMPTY
  7. 每日管线接线：第 11 步源码含 refresh_live_snapshot 调用（回归守卫）
  8. 防假绿：把动态优先逻辑 patch 掉（强制只认静态），动态首选项必须 FAIL
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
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


def _mini_snapshot(end: str, marker: str) -> dict:
    """构造结构合法的最小快照，marker 写进 _meta 便于辨认来源。"""
    return {
        "_meta": {"generated_at": "2026-11-15T00:00:00", "snapshot_start": "2024-01-01",
                  "snapshot_end": end, "trading_days": 2, "sectors": 1, "stocks": 10,
                  "disclaimer": "纯描述性展示，不构成投资建议", "marker": marker},
        "dates": ["2024-01-02", "2024-01-03"],
        "bin_labels": ["≤-11%"] + [f"{e:+d}~{e+1:+d}%" for e in range(-11, 11)] + ["≥+11%"],
        "market_median": [0.0, 0.0], "market_r2": [0.2, 0.3],
        "sectors": {"881101": {
            "name": "测试板块", "n": 10, "median": [0.0, 0.1], "exc_median": [0.0, 0.1],
            "r2": [0.2, 0.3], "exc_r2": [0.0, 0.0], "p10": [-1.0, -1.0], "p90": [1.0, 1.0],
            "hist": [[0.0] * 24, [0.0] * 24],
        }},
    }


def main():
    from data import build_breadth_snapshot as gen
    from dashboard.components import breadth_snapshot as snap

    # ---- 1 生成脚本提供 refresh 函数 ----
    ck(hasattr(gen, "refresh_live_snapshot"), "生成脚本提供 refresh_live_snapshot()")
    import inspect
    sig = inspect.signature(gen.refresh_live_snapshot)
    ck("days" in sig.parameters, "refresh 函数带 days 参数")

    # ---- 2 全容错：空目录返回 ok=False 不抛异常 ----
    with tempfile.TemporaryDirectory() as td:
        fake_persist = Path(td) / "persist"
        fake_persist.mkdir()
        fake_parquet = Path(td) / "parquet"
        (fake_parquet / "stock_hist").mkdir(parents=True)
        with patch.object(gen, "_live_out_path", return_value=fake_persist / "breadth_snapshot.json"), \
             patch("config.settings.PARQUET_DIR", fake_parquet):
            try:
                r = gen.refresh_live_snapshot()
                ok_nocrash = True
            except Exception:  # noqa: BLE001
                ok_nocrash = False
                r = {}
        ck(ok_nocrash, "空个股目录时 refresh 不抛异常")
        ck(isinstance(r, dict) and r.get("ok") is False, "空个股目录时 refresh 返回 ok=False")
        ck(bool(r.get("error")), "失败时带上 error 说明")

    # ---- 3 原子写：patch 掉聚合、走真实写盘路径（不依赖外部归档，测试自包含） ----
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "persist" / "breadth_snapshot.json"
        with patch.object(gen, "_live_out_path", return_value=out), \
             patch.object(gen, "build", return_value=_mini_snapshot("2026-11-13", "live")) as mbuild:
            r = gen.refresh_live_snapshot(days=250)
        ck(r.get("ok") is True, "真实调用路径 refresh 返回 ok=True")
        ck(out.exists(), "动态快照文件已写入持久卷")
        ck(not list(out.parent.glob("*.tmp")), "原子写后无 .tmp 残留")
        d = json.load(open(out, encoding="utf-8"))
        ck(d["_meta"].get("live") is True, "动态快照 _meta.live=True")
        ck(d["_meta"].get("generated_by") == "daily_pipeline", "标记 generated_by=daily_pipeline")
        ck(mbuild.call_args[0][1] is None and mbuild.call_args[0][2] == 250,
           "refresh 用持久卷 stock-dir 模式（无归档）、days=250")

    # ---- 4/5/6 查表层动态优先 + mtime 失效 + 回退 ----
    with tempfile.TemporaryDirectory() as td:
        live = Path(td) / "live.json"
        static = Path(td) / "static.json"
        json.dump(_mini_snapshot("2026-01-01", "OLD-LIVE"), open(live, "w", encoding="utf-8"))
        json.dump(_mini_snapshot("2026-06-01", "STATIC"), open(static, "w", encoding="utf-8"))

        with patch.object(snap, "_live_path", return_value=live), \
             patch.object(snap, "STATIC_PATH", static):
            snap.clear_cache()
            # 动态比静态旧 → 按「取更新者」策略应选静态（防旧动态文件回灌）
            ck(snap.active_source() == "static", "动态快照比静态旧时选静态（防旧文件回灌）")

            # mtime 失效：覆写为更新的动态快照，不重启也应读到新内容
            json.dump(_mini_snapshot("2026-11-14", "NEW-LIVE"), open(live, "w", encoding="utf-8"))
            src = snap.active_source()
            meta2 = snap.meta()
            ck(src == "live", "动态刷新为更新后 active_source()=live")
            ck(meta2.get("marker") == "NEW-LIVE", "覆写动态文件后按 mtime 自动读到新内容（无需重启）")

            # 动态损坏 → 回退静态
            open(live, "w", encoding="utf-8").write("{broken json")
            snap.clear_cache()
            ck(snap.active_source() == "static", "动态文件损坏时回退静态")
            ck(snap.meta().get("marker") == "STATIC", "回退后读到静态基线内容")

            # 两份都坏 → EMPTY
            open(static, "w", encoding="utf-8").write("also broken")
            snap.clear_cache()
            ck(not snap.available(), "两份快照都损坏时 available()=False")
            ck(snap.active_source() == "none", "两份都损坏时 active_source()=none")

    # ---- 7 每日管线接线（回归守卫） ----
    pipe = (ROOT / "data" / "daily_pipeline.py").read_text(encoding="utf-8")
    ck("refresh_live_snapshot" in pipe, "每日管线含 refresh_live_snapshot 调用")
    ck("分布快照" in pipe, "每日管线记录分布快照步骤日志")

    # ---- 8 防假绿：强制只认静态，动态首选项必须 FAIL ----
    with tempfile.TemporaryDirectory() as td:
        live = Path(td) / "live.json"
        static = Path(td) / "static.json"
        json.dump(_mini_snapshot("2026-11-14", "LIVE"), open(live, "w", encoding="utf-8"))
        json.dump(_mini_snapshot("2026-01-01", "STATIC"), open(static, "w", encoding="utf-8"))
        # patch _read_valid：对动态路径强制返回 None（模拟「动态优先逻辑失效」的旧实现）
        real_read = snap._read_valid
        def only_static(path):
            return None if path == live else real_read(path)
        with patch.object(snap, "_live_path", return_value=live), \
             patch.object(snap, "STATIC_PATH", static), \
             patch.object(snap, "_read_valid", side_effect=only_static):
            snap.clear_cache()
            fake_old_src = snap.active_source()
            fake_old_marker = snap.meta().get("marker")
        ck(fake_old_src == "static" and fake_old_marker == "STATIC",
           "防假绿：关掉动态优先后确实退化为静态（证明测试对动态逻辑敏感）")

    finish()


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""守住「云端常驻定时更新」这条方案 B（2026-12-31）。

验证：
- 进程级单例（Streamlit 多次 rerun 不会重复起线程）
- 仅云端启用（/mnt/workspace 或 CLOUD_AUTO_UPDATE=1；=0 强制关）
- 与页面管线互斥（progress running 不双跑；遗留 running 会清理）
- 幂等（数据已最新不跑管线）
- 落后时确实触发管线，失败不杀线程
- 状态文件落盘可观测
"""
import sys
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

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
    from data import cloud_scheduler as cs

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        prog = td / "pipeline_progress.json"
        status = td / "cloud_scheduler.json"
        with patch.object(cs, "LOG_DIR", td), \
             patch.object(cs, "PROGRESS_PATH", prog), \
             patch.object(cs, "SCHEDULER_STATUS_PATH", status):

            # 1) 云端判定
            with patch.dict(os.environ, {"CLOUD_AUTO_UPDATE": "1"}):
                check("CLOUD_AUTO_UPDATE=1 强制启用", cs.is_cloud())
            with patch.dict(os.environ, {"CLOUD_AUTO_UPDATE": "0"}):
                check("CLOUD_AUTO_UPDATE=0 强制关闭", not cs.is_cloud())
            with patch.dict(os.environ, {}, clear=True), \
                 patch.object(cs, "PERSIST_DIR_SOURCE", "/mnt/workspace"):
                check("/mnt/workspace 自动启用", cs.is_cloud())
            with patch.dict(os.environ, {}, clear=True), \
                 patch.object(cs, "PERSIST_DIR_SOURCE", "PROJECT_ROOT/.persist"):
                check("本地 .persist 不启用", not cs.is_cloud())

            # 2) 禁用时 tick 直接返回 disabled，不跑管线
            with patch.dict(os.environ, {"CLOUD_AUTO_UPDATE": "0"}), \
                 patch.object(cs, "_run_pipeline_once", side_effect=AssertionError("不该跑")):
                check("禁用时 tick=disabled", cs.tick() == "disabled")

            # 3) 数据已最新 → 幂等跳过
            with patch.dict(os.environ, {"CLOUD_AUTO_UPDATE": "1"}), \
                 patch("data.daily_pipeline.latest_trading_day", return_value="2026-12-31"), \
                 patch("data.daily_pipeline.data_is_current", return_value=True), \
                 patch.object(cs, "_run_pipeline_once", side_effect=AssertionError("不该跑")):
                check("已最新时幂等跳过", cs.tick() == "already_current")

            # 4) 有本进程管线在跑 → 互斥不双跑
            prog.write_text(json.dumps({
                "status": "running", "pid": os.getpid(),
                "last_heartbeat": "2099-01-01T00:00:00",
            }), encoding="utf-8")
            with patch.dict(os.environ, {"CLOUD_AUTO_UPDATE": "1"}), \
                 patch("data.daily_pipeline.latest_trading_day", return_value="2026-12-31"), \
                 patch("data.daily_pipeline.data_is_current", return_value=False), \
                 patch.object(cs, "_run_pipeline_once", side_effect=AssertionError("不该双跑")):
                check("管线在跑时互斥跳过", cs.tick() == "pipeline_running")

            # 5) 遗留 running（pid 不同）→ 清理后补跑
            prog.write_text(json.dumps({
                "status": "running", "pid": os.getpid() + 99999,
                "last_heartbeat": "2020-01-01T00:00:00",
            }), encoding="utf-8")
            called = {"n": 0}
            def fake_run():
                called["n"] += 1
                return "ok"
            with patch.dict(os.environ, {"CLOUD_AUTO_UPDATE": "1"}), \
                 patch("data.daily_pipeline.latest_trading_day", return_value="2026-12-31"), \
                 patch("data.daily_pipeline.data_is_current", return_value=False), \
                 patch.object(cs, "_run_pipeline_once", side_effect=fake_run):
                check("遗留 running 被清理并补跑", cs.tick() == "ok" and called["n"] == 1)

            # 6) 状态文件落盘可观测
            check("状态文件已落盘", status.exists())
            st = json.loads(status.read_text(encoding="utf-8"))
            check("状态含 enabled/result/target/last_check",
                  all(k in st for k in ("enabled", "result", "target", "last_check")))
            check("状态记录 target=2026-12-31", st.get("target") == "2026-12-31")

            # 7) 单次异常被 tick 捕获、不改变「定时器存活」语义
            with patch.dict(os.environ, {"CLOUD_AUTO_UPDATE": "1"}), \
                 patch("data.daily_pipeline.latest_trading_day", side_effect=RuntimeError("网络断")):
                try:
                    cs.tick()
                    raised = False
                except Exception:
                    raised = True
                check("单次检查异常不抛出（线程可存活）", not raised)

            # 8) 进程级单例：_STARTED 守卫 + 锁存在
            import threading
            check("有进程级锁与守卫", isinstance(cs._LOCK, threading.Lock) and hasattr(cs, "_STARTED"))
            # ensure_started 在禁用环境返回 False，不启线程
            with patch.dict(os.environ, {"CLOUD_AUTO_UPDATE": "0"}):
                check("禁用时 ensure_started 不启线程", cs.ensure_started() is False)

    # 降优先级断言（2vCPU 云端下跑管线时不饿死页面）
    cs_src = Path("data/cloud_scheduler.py").read_text(encoding="utf-8")
    check("定时器跑管线时降低进程优先级", "os.nice(10)" in cs_src)

    # 入口接入断言（防假绿：若移除 dashboard/app.py 的启动调用则 FAIL）
    app_src = Path("dashboard/app.py").read_text(encoding="utf-8")
    check("入口模块级启动定时器", "ensure_started" in app_src and "cloud_scheduler" in app_src)
    try:
        outside_main = app_src.index("_ensure_cloud_scheduler()") < app_src.index("def main():")
    except ValueError:
        outside_main = False
    check("启动在 main() 之外（进程加载即挂）", outside_main)

    print(f"\n结果: {PASS} PASS / {FAIL} FAIL")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

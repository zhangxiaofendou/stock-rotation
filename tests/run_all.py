"""一键跑完全部自检。

交付前的统一验证入口：编译检查 + 全部 selfcheck 脚本。
任何一项失败即以非零码退出，避免把「可能没问题」的版本交出去。

    python tests/run_all.py
"""

import os
import py_compile
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable

COMPILE_TARGETS = [
    "auth.py",
    "diagnostics.py",
    "dashboard/app.py",
    "portfolio/holdings.py",
    "portfolio/stock_lookup.py",
    "portfolio/fees.py",
    "portfolio/stock_lookup.py",
    "report/generator.py",
    "data/storage/pg_store.py",
    "data/storage/parquet_mirror.py",
    "data/storage/sqlite_store.py",
    "dashboard/pages/portfolio.py",
    "dashboard/components/version_indicator.py",
    "model/state_history.py",
    "dashboard/pages/reports.py",
    "dashboard/pages/mirror_pair.py",
    "data/daily_pipeline.py",
    "data/build_stock_hist.py",
    "model/swing_cycle.py",
    "dashboard/views/rotation.py",
]

SUITES = [
    ("认证逻辑", "tests/selfcheck_auth.py"),
    ("Postgres 存储层", "tests/selfcheck_pg.py"),
    ("诊断器有效性", "tests/selfcheck_diagnostics.py"),
    ("页面渲染冒烟", "tests/selfcheck_ui_smoke.py"),
    ("行情自动补全", "tests/selfcheck_lookup.py"),
    ("持仓分析逻辑", "tests/selfcheck_portfolio_analysis.py"),
    ("费用自动估算", "tests/selfcheck_fees.py"),
    ("ETF板块关联", "tests/selfcheck_etf_sector.py"),
    ("ETF行情链路", "tests/selfcheck_etf_quote.py"),
    ("存储后端真实状态", "tests/selfcheck_storage_status.py"),
    ("数据自动刷新", "tests/selfcheck_auto_refresh.py"),
    ("持仓属性修改", "tests/selfcheck_metadata_edit.py"),
    ("管线目标交易日", "tests/selfcheck_pipeline_target.py"),
    ("管线守卫部分滞后", "tests/selfcheck_guard_partial_lag.py"),
    ("数据更新性能优化（计时/重试/索引/并发）", "tests/selfcheck_pipeline_optimization.py"),
    ("管线提速（RS缓存+并发/预扫描并发）", "tests/selfcheck_pipeline_speed.py"),
    ("Sankey 板块组配色", "tests/selfcheck_sankey_group_color.py"),
    ("行情 per-code 缓存", "tests/selfcheck_quote_cache.py"),
    ("行业名→代码关联", "tests/selfcheck_sector_resolve.py"),
    ("实时行情条 fragment 刷新", "tests/selfcheck_realtime_fragment.py"),
    ("parquet 云端镜像", "tests/selfcheck_parquet_mirror.py"),
    ("九宫格状态历史", "tests/selfcheck_state_history.py"),
    ("持仓九宫格与状态轨迹", "tests/selfcheck_portfolio_grid.py"),
    ("重复元素ID回归守卫（plotly key 覆盖）", "tests/selfcheck_duplicate_element_id.py"),
    ("运行状态进度展示（Stop 转圈可见化）", "tests/selfcheck_runtime_status.py"),
    ("登录耗时明细（每步各花几秒）", "tests/selfcheck_login_timing.py"),
    ("实时批量+行业回退", "tests/selfcheck_eastmoney_batch.py"),
    ("部署版本角标+名称归一化兜底", "tests/selfcheck_version_and_normalized_match.py"),
    ("买入持有行业走势+周期翻倍个股", "tests/selfcheck_signal_trends.py"),
    ("个股突破信号回测口径+追涨证伪", "tests/selfcheck_breakout_signal.py"),
    ("板块带动/抗跌信号过滤口径", "tests/selfcheck_stock_start.py"),
    ("底背离跟踪数据约束(防未来函数/去重)", "tests/selfcheck_double_off.py"),
    ("akshare 接口改名兼容（1.20.44+）", "tests/selfcheck_akshare_rename.py"),
    ("禁止撞标准库文件名", "tests/selfcheck_no_stdlib_shadow.py"),
    ("板块分布快照与描述性页签", "tests/selfcheck_breadth_snapshot.py"),
    ("板块分布快照每日自动更新", "tests/selfcheck_breadth_autoupdate.py"),
    ("板块指数早期补数", "tests/selfcheck_index_backfill.py"),
    ("新闻对账：朝闻天下→板块→九宫格", "tests/selfcheck_news_mapping.py"),
    ("生态观察8页签真机渲染自查", "tests/selfcheck_signal_perf_tabs.py"),
    ("新闻摘要自动保鲜", "tests/selfcheck_news_auto_refresh.py"),
    ("分布快照自动保鲜", "tests/selfcheck_breadth_autofresh.py"),
    ("页面访问埋点", "tests/selfcheck_page_visits.py"),
    ("种子包数据版本覆盖", "tests/selfcheck_seed_version.py"),
    ("本地账本→云库合并同步", "tests/selfcheck_ledger_sync.py"),
]


def main() -> int:
    failures = []

    print("=" * 62)
    print("  交付前全量自检")
    print("=" * 62)

    print("\n[1/2] 语法编译")
    for rel in COMPILE_TARGETS:
        path = os.path.join(ROOT, rel)
        if not os.path.exists(path):
            print(f"  [SKIP] {rel}（文件不存在）")
            continue
        try:
            py_compile.compile(path, doraise=True)
            print(f"  [OK]   {rel}")
        except Exception as e:
            print(f"  [FAIL] {rel} -> {e}")
            failures.append(f"编译 {rel}")

    print("\n[2/2] 自检套件")
    for label, rel in SUITES:
        path = os.path.join(ROOT, rel)
        if not os.path.exists(path):
            print(f"  [SKIP] {label}（{rel} 不存在）")
            continue
        proc = subprocess.run([PY, path], cwd=ROOT, capture_output=True, text=True)
        tail = [ln for ln in (proc.stdout or "").splitlines() if "结果：" in ln]
        summary = tail[-1].strip() if tail else "(无摘要)"
        if proc.returncode == 0:
            print(f"  [OK]   {label:<16} {summary}")
        else:
            print(f"  [FAIL] {label:<16} {summary}")
            failures.append(label)
            for ln in (proc.stdout or "").splitlines():
                if "[FAIL]" in ln:
                    print(f"         {ln.strip()}")
            if proc.stderr.strip():
                print(f"         stderr: {proc.stderr.strip()[:400]}")

    print("\n" + "=" * 62)
    if failures:
        print(f"  未通过：{', '.join(failures)}")
        print("=" * 62)
        return 1
    print("  全部通过，可以交付")
    print("=" * 62)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

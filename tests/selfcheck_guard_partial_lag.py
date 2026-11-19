"""data_is_current 守卫回归自检（部分板块滞后场景）。

背景 bug（2026-11-19）：守卫用「目录内最大日期」判断是否已最新。当少数板块
（14/90）因故超前到目标交易日、多数板块（75/90）仍滞后时，最大日期=目标日，
守卫误判「已最新」而幂等跳过，导致滞后板块永远补不上。

修复：改为「目录内最小日期」判断——所有产物文件都>=目标日才算最新。

本测试用临时目录构造 trend/rs parquet，覆盖三种场景；关键是场景 2（部分滞后）
在旧实现下必须 FAIL、新实现下 PASS。
"""

import sys
import tempfile
from pathlib import Path

import pandas as pd

sys.path.insert(0, ".")

import data.daily_pipeline as dp  # noqa: E402

TARGET = "2026-11-19"


def _write(path, dates):
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"date": pd.to_datetime(dates)}).to_parquet(path, index=False)


def make_dirs(root, trend_dates, rs_dates):
    """trend_dates/rs_dates: list[list[str]]，每个子列表是一个板块文件的日期序列。"""
    tdir = root / "indicators" / "trend"
    rdir = root / "indicators" / "rs"
    for i, dates in enumerate(trend_dates):
        _write(tdir / f"t{i}.parquet", dates)
    for i, dates in enumerate(rs_dates):
        _write(rdir / f"r{i}.parquet", dates)
    return tdir, rdir


def is_current(trend_dates, rs_dates):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        tdir, _ = make_dirs(root, trend_dates, rs_dates)
        old_trend, old_parquet = dp.TREND_DIR, dp.PARQUET_DIR
        try:
            dp.TREND_DIR = str(tdir)
            dp.PARQUET_DIR = root  # rs_dir = root/indicators/rs
            return dp.data_is_current(TARGET)
        finally:
            dp.TREND_DIR, dp.PARQUET_DIR = old_trend, old_parquet


checks = []

# 场景1：全部覆盖目标日 -> 应为 True
checks.append(("全部覆盖目标日 -> True",
               is_current([["2026-11-18", TARGET], ["2026-11-18", TARGET]],
                          [["2026-11-18", TARGET], ["2026-11-18", TARGET]]) is True))

# 场景2（核心回归）：多数滞后，仅少数超前 -> 应为 False。旧实现会误判 True。
checks.append(("多数滞后(75)+少数超前(14) -> False",
               is_current([["2026-11-17"], [TARGET], [TARGET]],
                          [["2026-11-17"], [TARGET], [TARGET]]) is False))

# 场景3：trend 全覆盖但 rs 有滞后 -> 应为 False
checks.append(("rs 存在滞后 -> False",
               is_current([[TARGET], [TARGET]],
                          [[TARGET], ["2026-11-17"]]) is False))

# 场景4：全部滞后 -> False
checks.append(("全部滞后 -> False",
               is_current([["2026-11-17"]], [["2026-11-17"]]) is False))

passed = sum(ok for _, ok in checks)
for name, ok in checks:
    print(f"[{'OK' if ok else 'FAIL'}] {name}")
print(f"结果：{passed}/{len(checks)} 通过")
sys.exit(1 if passed != len(checks) else 0)

"""管线目标交易日（latest_trading_day）回归自检。

背景 bug：早盘 07:30 兜底自动化运行时，latest_trading_day 直接返回「今天」
（周一~周五都是交易日），但当天尚未收盘、行情根本不存在，于是幂等守卫
data_is_current(target) 恒为 False —— 每天早上都会白跑一次全量重算。

修复：只把「收盘数据已可获取」的交易日当作目标（当天 15:30 之前顺延到上一交易日）。
"""

import sys
from datetime import datetime

sys.path.insert(0, ".")

from data.daily_pipeline import latest_trading_day, close_data_available  # noqa: E402

checks = []


def check(name, condition):
    checks.append((name, bool(condition)))


def dt(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M")


# ---- close_data_available ----
check("当天 07:30 收盘数据不可得",
      close_data_available("2026-08-03", dt("2026-08-03 07:30")) is False)
check("当天 15:29 收盘数据仍不可得",
      close_data_available("2026-08-03", dt("2026-08-03 15:29")) is False)
check("当天 15:30 收盘数据可得",
      close_data_available("2026-08-03", dt("2026-08-03 15:30")) is True)
check("当天 22:00 收盘数据可得",
      close_data_available("2026-08-03", dt("2026-08-03 22:00")) is True)
check("历史日期恒可得",
      close_data_available("2026-07-31", dt("2026-08-03 07:30")) is True)

# ---- latest_trading_day ----
# 核心回归：周一早盘 07:30，目标必须是上周五（07-31），不能是当天（08-03）。
mon_morning = latest_trading_day("2026-08-03", dt("2026-08-03 07:30"))
check(f"周一 07:30 目标=上周五 07-31（实得 {mon_morning}）",
      mon_morning == "2026-07-31")

# 22:00 主自动化：当天已收盘，目标就是当天，行为不变。
mon_night = latest_trading_day("2026-08-03", dt("2026-08-03 22:00"))
check(f"周一 22:00 目标=当天 08-03（实得 {mon_night}）",
      mon_night == "2026-08-03")

# 周二早盘：目标是周一（前一交易日），不是当天。
tue_morning = latest_trading_day("2026-08-04", dt("2026-08-04 07:30"))
check(f"周二 07:30 目标=周一 08-03（实得 {tue_morning}）",
      tue_morning == "2026-08-03")

# 周六任意时刻：目标都是周五，与时间无关。
sat = latest_trading_day("2026-08-08", dt("2026-08-08 07:30"))
check(f"周六 07:30 目标=周五 08-07（实得 {sat}）", sat == "2026-08-07")

# 周日早盘：目标仍是周五。
sun = latest_trading_day("2026-08-09", dt("2026-08-09 07:30"))
check(f"周日 07:30 目标=周五 08-07（实得 {sun}）", sun == "2026-08-07")

# 目标永远不晚于当天。
check("目标不晚于当天", mon_morning <= "2026-08-03" and tue_morning <= "2026-08-04")

# 2026-11-24 分层更新：幂等跳过分支里必须仍补描述类个股数据（翻倍股），
# 否则判断类一新就整个跳过、个股永远停在旧日期。源码断言防退化。
import pathlib  # noqa: E402
_pipe_src = pathlib.Path("data/daily_pipeline.py").read_text(encoding="utf-8")
_start = _pipe_src.find("if data_is_current(target)")
_island = _pipe_src[_start:_pipe_src.find("        else:", _start)]
check("判断类幂等跳过时仍补描述类个股（翻倍股）",
      "fill_full_market()" in _island and "stock_hist_is_stale" in _island)
# 2026-12-19：幂等跳过时也必须刷新底背离跟踪 JSON，
# 否则刚触发事件 daily 只有 1 个点、表格「触发至今」全是「—」（用户截图 bug）。
_start2 = _pipe_src.find("if data_is_current(target)")
# 2026-12-22 修：原断言用「无参调用 _refresh_double_off_tracking()」+「else 非交易日」标记，
# 但代码已改为带参调用 step_fn=_step 且该 else 标记不存在 → 断言永远 FAIL（假阴性）。
# 改为：在幂等分支后 3000 字符内找带参或无参调用即可。
_island2 = _pipe_src[_start2:_start2 + 3000]
check("幂等跳过时仍刷新底背离跟踪",
      "_refresh_double_off_tracking(" in _island2)

passed = sum(ok for _, ok in checks)
for name, ok in checks:
    print(f"[{'OK' if ok else 'FAIL'}] {name}")
print(f"结果：{passed}/{len(checks)} 通过")
sys.exit(1 if passed != len(checks) else 0)

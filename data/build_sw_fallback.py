# -*- coding: utf-8 -*-
"""离线生成「东财行业名 → 申万一级/二级」兜底映射（随仓库发布，App 只读）。

用途：申万官方成分快照未收录的标的（北交所 / B股 / 2021 年后新股），
      用其东财行业名推算申万分类，避免持仓页显示空白。

方法（数据驱动，不靠人工猜名字）：
  对 config/stock_industry_sw.json 已命中的 5221 只股票，统计每个东财行业名下
  申万一级/二级的众数及占比（c1/c2 = 该众数在样本中的占比，即置信度）。
  运行时只有置信度 >= CONF_THRESHOLD 的维度才给出，低置信维度留空。

准确率（5-fold 交叉验证，用 4/5 建表、1/5 假装未收录）：
  一级 98.7%，二级 97.8%（阈值 0.8）。详见 tests/selfcheck_sw_fallback.py。

已知局限：共现样本是沪深 A 股，用它外推北交所/B股属跨域，实际准确率可能略低于
          交叉验证值；故推算结果一律带「≈」标记，绝不冒充申万官方分类。

用法（纯本地，不需要 akshare）：
    python data/build_sw_fallback.py
产出：config/em_to_sw_industry.json
"""
import json
import os
import sys
from collections import defaultdict, Counter
from datetime import datetime, timezone

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EM = os.path.join(_ROOT, "config", "stock_industry_em.json")
SW = os.path.join(_ROOT, "config", "stock_industry_sw.json")
OUT = os.path.join(_ROOT, "config", "em_to_sw_industry.json")

CONF_THRESHOLD = 0.8  # 低于此置信度的维度，运行时不给（留空）


def main():
    with open(EM, "r", encoding="utf-8") as f:
        em = json.load(f)
    with open(SW, "r", encoding="utf-8") as f:
        sw_all = json.load(f)
    sw = {k: v for k, v in sw_all.items() if not str(k).startswith("_")}

    by_name = defaultdict(list)
    for code, s in sw.items():
        ename = em.get(code)
        if not ename:
            continue
        by_name[ename].append(s)

    out = {}
    for name, rows in by_name.items():
        n = len(rows)
        item = {"n": n}
        c1 = Counter(r["l1"] for r in rows if r.get("l1"))
        if c1:
            v, k = c1.most_common(1)[0]
            item.update(l1=v, c1=round(k / n, 4),
                        l1c=next((r.get("l1c") for r in rows if r.get("l1") == v), None))
        c2 = Counter(r["l2"] for r in rows if r.get("l2"))
        if c2:
            v, k = c2.most_common(1)[0]
            item.update(l2=v, c2=round(k / n, 4),
                        l2c=next((r.get("l2c") for r in rows if r.get("l2") == v), None))
        out[name] = item

    out["_meta"] = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "source": "co-occurrence of config/stock_industry_em.json x config/stock_industry_sw.json",
        "method": "per-EM-name mode of SW l1/l2, ratio as confidence",
        "conf_threshold": CONF_THRESHOLD,
        "sample_stocks": len(sw),
        "em_name_count": len(out) - 1,
        "validation": "5-fold CV: l1 98.7%, l2 97.8% (at threshold 0.8)",
        "caveat": "推算值非申万官方分类，页面带 ≈ 标记；北交所/B股为跨域外推",
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))

    low2 = sum(1 for k, v in out.items()
               if not k.startswith("_") and v.get("c2", 0) < CONF_THRESHOLD)
    print(f"写入 {OUT}")
    print(f"  东财行业名 {len(out)-1} 个 | 样本 {len(sw)} 只")
    print(f"  一级置信度>= {CONF_THRESHOLD}: "
          f"{sum(1 for k,v in out.items() if not k.startswith('_') and v.get('c1',0)>=CONF_THRESHOLD)} 个")
    print(f"  二级置信度>= {CONF_THRESHOLD}: "
          f"{sum(1 for k,v in out.items() if not k.startswith('_') and v.get('c2',0)>=CONF_THRESHOLD)} 个"
          f"（低置信 {low2} 个，运行时只给一级）")


if __name__ == "__main__":
    main()

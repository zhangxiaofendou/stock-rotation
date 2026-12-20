# -*- coding: utf-8 -*-
"""自检：朝闻天下 → 板块 → 九宫格状态 新闻对账（离线查找维度模式）。

运行：python tests/selfcheck_news_mapping.py
打印 PASS/FAIL 并 sys.exit，不用 pytest。

覆盖：
  1. 映射表结构有效（词数、板块名必须存在于 em_industry_universe.json）
  2. 查表层：match_text 子串匹配 / 一词多板块 / 粘贴路径 build_recon
  3. live 路径：patch 持久卷 titles 文件；缺失/损坏回退 none 不抛错
  4. 抓取模块：brief 清洗、refresh_live_titles 原子写 / 空数据 / 异常容错
  5. import 铁律：页面渲染路径禁止 import 抓取模块；每日管线必须 import
  6. 页面源码与 mock 真机渲染：页签、免责、双版本列、无买卖打分列
  7. 防假绿：match_text 降级为恒空后关键断言必须 FAIL
"""
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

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


FIXTURE_STATES = {
    "881121": {"state": "⑨底背离", "raw_state": "⑥弱转强", "trend": "上涨",
               "pending_days": 2, "confirmed_days": 5, "date": "2026-11-14"},
    "881102": {"state": "⑤中性震荡", "raw_state": "⑤中性震荡", "trend": "震荡",
               "pending_days": 0, "confirmed_days": 9, "date": "2026-11-14"},
}

FIXTURE_EPISODES = [
    {"date": "2026-11-14", "time": "2026-11-14 08:00:00", "guid": "g1",
     "title": "《朝闻天下》 20261114 08:00",
     "brief": "新版医保药品目录发布；生猪价格反弹",
     "items": ["新版医保药品目录发布", "生猪价格反弹"]},
    {"date": "2026-11-14", "time": "2026-11-14 06:00:00", "guid": "g2",
     "title": "《朝闻天下》 20261114 06:00",
     "brief": "半导体设备出货回暖；宁德时代发布固态电池进展",
     "items": ["半导体设备出货回暖", "宁德时代发布固态电池进展"]},
]

FIXTURE_TITLES = {
    "_meta": {"generated_at": "2026-11-14 22:00:00", "generated_by": "daily_pipeline"},
    "dates": [{"date": "2026-11-14", "episodes": FIXTURE_EPISODES}],
}

FIXTURE_NAMES = {"300750": "宁德时代", "600519": "贵州茅台", "000001": "平安银行"}


def main():
    from dashboard.components import news_mapping as nm

    # ---- 1 映射表有效性 ----
    m = json.load(open(ROOT / "config" / "news_sector_map.json", encoding="utf-8"))
    words = m.get("words") or {}
    ck(len(words) >= 100, "映射词条 >=100（当前 %d）" % len(words))
    uni = json.load(open(ROOT / "config" / "em_industry_universe.json", encoding="utf-8"))
    names = set(str(v).strip() for v in uni.values())
    bad = [(w, s) for w, secs in words.items() for s in (secs or []) if str(s).strip() not in names]
    ck(not bad, "映射表板块名全部存在于 881 宇宙（非法 %s）" % (bad[:3] or "clean"))
    ck(all(isinstance(v, list) and v for v in words.values()), "每个词至少命中一个板块")
    ck(all(w.strip() == w and w for w in words), "词条无空串/首尾空格")

    # ---- 2 查表层 ----
    nm.clear_cache()
    loaded = nm.load_news_map()
    ck(loaded is not nm.EMPTY_MAP and len(loaded.get("words") or {}) == len(words),
       "load_news_map 读取完整词表")
    hits = nm.match_text("新版医保药品目录发布；生猪价格反弹", words)
    hw = {h["word"] for h in hits}
    ck("医保" in hw and "生猪" in hw, "match_text 中文词命中")
    ck(any(h["word"] == "AI" for h in nm.match_text("跨国AI团队的创新机遇", words)),
       "match_text 英文词（AI）命中")
    ck(nm.match_text("今天天气不错", words) == [], "未命中文本返回空列表")
    # 一词多板块
    multi = [h for h in nm.match_text("人形机器人量产提速", words) if h["word"] == "人形机器人"]
    ck(multi and len(multi[0]["sector_names"]) >= 2, "一词可命中多板块")

    # ---- 2b 命中新闻原句带出（2026-11-19 用户要求）----
    items = ["新版医保药品目录发布", "生猪价格反弹", "今天天气不错"]
    hit_med = [h for h in nm.match_text("\n".join(items), words, items=items)
               if h["word"] == "医保"]
    ck(hit_med and hit_med[0].get("news") == ["新版医保药品目录发布"],
       "match_text 带 items 时应带出命中该词的新闻原句")
    hit_noitems = [h for h in nm.match_text("新版医保药品目录发布", words)
                   if h["word"] == "医保"]
    ck(hit_noitems and hit_noitems[0].get("news") == [],
       "不给 items 时 news 为空（向后兼容旧调用）")

    # ---- 3 build_recon 粘贴路径（patch 状态与名称表，自包含） ----
    text = "新版医保药品目录发布；半导体设备出货回暖；宁德时代发布固态电池进展；生猪价格反弹。"
    with patch.object(nm, "_sector_states", return_value=dict(FIXTURE_STATES)), \
         patch("data.build_stock_hist.load_stock_names", return_value=dict(FIXTURE_NAMES)), \
         patch("portfolio.industry_resolver.resolve_stock_industry_batch",
               return_value={"300750": ("电池", "881281")}):
        r = nm.build_recon(text=text)
    ck(r["source"] == "pasted", "粘贴路径 source=pasted")
    ck(r["states_ok"] is True, "状态查询接入（fixture）")
    smap = {m["sector_name"]: m for m in r["matched"]}
    ck("半导体" in smap and smap["半导体"]["state"] == "⑨底背离",
       "板块关联到确认版状态")
    ck("半导体" in smap and smap["半导体"]["raw_state"] == "⑥弱转强",
       "板块关联到机会版状态")
    ck(smap.get("电池", {}).get("words") == ["固态电池"], "板块聚合命中词")
    # 板块行应带命中新闻原句（粘贴路径按行拆 item）
    ck(smap.get("电池", {}).get("news") == ["宁德时代发布固态电池进展"],
       "板块行带出命中该词的新闻原句")
    comps = {c["name"]: c for c in r["companies"]}
    ck("宁德时代" in comps and comps["宁德时代"]["code"] == "300750",
       "点名公司按简称匹配")
    ck(comps.get("宁德时代", {}).get("industry") == "电池",
       "点名公司行业显示 881 板块名")
    ck("贵州茅台" not in comps and "平安银行" not in comps,
       "未出现在文本中的公司不误报")

    # 未知名容错：映射表出现宇宙外板块名也不抛错
    with patch.object(nm, "load_news_map",
                      return_value={"words": {"神秘词": ["不存在的板块"]}}), \
         patch.object(nm, "_sector_states", return_value={}):
        r2 = nm.build_recon(text="神秘词相关新闻")
    ck(any(m["sector_name"] == "不存在的板块" for m in r2["matched"]),
       "宇宙外板块名降级展示不抛错")

    # ---- 4 live 路径 + 容错 ----
    real_titles_path = nm._titles_path
    real_seed_path = nm.NEWS_SEED_PATH
    tmpdir = tempfile.mkdtemp()
    fx = Path(tmpdir) / "zwtx_latest.json"
    fx.write_text(json.dumps(FIXTURE_TITLES, ensure_ascii=False), encoding="utf-8")
    no_seed = Path(tmpdir) / "__no_seed__.json"  # 隔离静态兜底，本节只测 live 路径
    try:
        nm.NEWS_SEED_PATH = no_seed
        nm._titles_path = lambda: fx
        nm.clear_cache()
        ck(nm.titles_source() == "live", "live 文件存在时 source=live")
        with patch.object(nm, "_sector_states", return_value=dict(FIXTURE_STATES)), \
             patch("data.build_stock_hist.load_stock_names", return_value={}):
            r3 = nm.build_recon()
        ck(r3["source"] == "live" and r3["latest_date"] == "2026-11-14",
           "live 路径读最新日期")
        merged_words = [w for m_ in r3["matched"] for w in m_["words"]]
        ck("医保" in merged_words and "生猪" in merged_words,
           "live 文本（全部条目合并）参与匹配")

        # 缺失 / 损坏
        nm._titles_path = lambda: Path(tmpdir) / "__missing__.json"
        nm.clear_cache()
        ck(nm.titles_source() == "none", "titles 文件缺失 source=none")
        ck(nm.build_recon()["matched"] == [], "titles 缺失时 build_recon 空匹配")
        bad = Path(tmpdir) / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        nm._titles_path = lambda: bad
        nm.clear_cache()
        ck(nm.titles_source() == "none", "titles 损坏 source=none")
    finally:
        nm._titles_path = real_titles_path
        nm.NEWS_SEED_PATH = real_seed_path
        nm.clear_cache()

    # ---- 4b 静态兜底：live 数据日期落后于静态时用静态（2026-12-20）----
    try:
        old_live = Path(tmpdir) / "old_live.json"
        old_live.write_text(json.dumps({
            "_meta": {"generated_at": "2026-12-20 12:00:00"},
            "dates": [{"date": "2026-11-14", "episodes": []}],
        }, ensure_ascii=False), encoding="utf-8")
        seed_ok = Path(tmpdir) / "seed_ok.json"
        seed_ok.write_text(json.dumps({
            "_meta": {"generated_at": "2026-12-20 12:00:00"},
            "dates": [{"date": "2026-12-20", "episodes": []}],
        }, ensure_ascii=False), encoding="utf-8")
        nm._titles_path = lambda: old_live
        nm.NEWS_SEED_PATH = seed_ok
        nm.clear_cache()
        ck(nm.load_latest_titles()["dates"][0]["date"] == "2026-12-20",
           "live数据日期落后时用静态兜底")
        # live 更新时仍用 live
        new_live = Path(tmpdir) / "new_live.json"
        new_live.write_text(json.dumps({
            "_meta": {}, "dates": [{"date": "2026-12-21", "episodes": []}],
        }, ensure_ascii=False), encoding="utf-8")
        nm._titles_path = lambda: new_live
        nm.clear_cache()
        ck(nm.load_latest_titles()["dates"][0]["date"] == "2026-12-21",
           "live数据更新时优先用live")
    finally:
        nm._titles_path = real_titles_path
        nm.NEWS_SEED_PATH = real_seed_path
        nm.clear_cache()

    # ---- 5 抓取模块 ----
    from data import fetch_zwtx_titles as fz
    ck(fz._clean_brief("本期节目主要内容：  A；B") == "A；B", "brief 前缀与空白清洗")
    ck(len(fz._clean_brief("本期节目主要内容：\n  A  B；C ").split("；")) == 2,
       "brief 保留分条结构")
    with patch.object(fz, "fetch_recent_episodes", return_value=list(FIXTURE_EPISODES)):
        rr = fz.refresh_live_titles()
    ck(rr.get("ok") is True and rr.get("episodes") == 2 and rr.get("dates") == 1,
       "refresh_live_titles 正常落盘（fixture）")
    ck(os.path.exists(rr["path"]), "输出文件存在")
    ck(not os.path.exists(rr["path"] + ".tmp"), "原子写无 .tmp 残留")
    saved = json.load(open(rr["path"], encoding="utf-8"))
    ck(saved["_meta"]["generated_by"] == "daily_pipeline" and saved["dates"][0]["date"] == "2026-11-14",
       "落盘结构：_meta + 按日分组")
    with patch.object(fz, "fetch_recent_episodes", return_value=[]):
        ck(fz.refresh_live_titles().get("ok") is False, "空期数返回 ok=False")
    with patch.object(fz, "fetch_recent_episodes", side_effect=RuntimeError("boom")):
        rr2 = fz.refresh_live_titles()
        ck(rr2.get("ok") is False and "RuntimeError" in rr2.get("error", ""),
           "抓取异常容错不抛出")

    # ---- 6 import 铁律 + 页面源码 ----
    imported = []
    for f in ROOT.rglob("*.py"):
        if f.name == "fetch_zwtx_titles.py" or "tests" in f.parts:
            continue
        try:
            txt = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line in txt.splitlines():
            st_ = line.strip()
            if st_.startswith("#"):
                continue
            # 只匹配真实 import 语句（行首 from/import），docstring 里的「禁止 import
            # 抓取模块」等说明文字不算（breadth 自检的宽松正则在措辞撞车时会误报）
            if re.search(r"^\s*(from|import)\s+\S*fetch_zwtx_titles", line):
                imported.append(str(f.relative_to(ROOT)))
    # 允许的 import 方：每日管线（管线步骤）+ 后台保鲜模块（由 app 后台任务调用，
    # 不参与页面渲染，架构上与 news_mapping 渲染路径隔离）。
    # 页面渲染路径 news_mapping.py / signal_perf.py 仍严格禁止 import（下方单独断言）。
    allowed = {
        "data\\daily_pipeline.py", "data/daily_pipeline.py",
        "dashboard\\components\\news_auto_refresh.py",
        "dashboard/components/news_auto_refresh.py",
    }
    illegal = [f for f in imported if f not in allowed]
    ck(not illegal, "页面渲染路径未 import 抓取模块（非法 %s）" % (illegal[:3] or "clean"))
    ck(any(f in allowed for f in imported), "每日管线确实 import 了抓取模块")
    # 渲染路径两个文件必须显式无 import（allowlist 放宽后仍需守住这条线）
    for render_rel in ("dashboard/components/news_mapping.py",
                       "dashboard/views/signal_perf.py"):
        rtxt = (ROOT / render_rel).read_text(encoding="utf-8")
        ck(not re.search(r"^\s*(from|import)\s+\S*fetch_zwtx_titles", rtxt, re.M),
           "渲染路径 %s 无抓取模块 import" % render_rel)
    page = (ROOT / "dashboard" / "views" / "signal_perf.py").read_text(encoding="utf-8")
    ck('"新闻对账"' in page, "页面含「新闻对账」页签")
    ck("不构成投资建议" in page, "页面含免责声明")
    pipe = (ROOT / "data" / "daily_pipeline.py").read_text(encoding="utf-8")
    ck("朝闻摘要" in pipe, "管线步骤含「朝闻摘要」日志标记")

    # ---- 7 mock 真机渲染 _render_news_recon ----
    from dashboard.views import signal_perf as view
    seen = {"dfs": [], "captions": [], "infos": [], "warnings": [], "md": []}

    stm = MagicMock()
    stm.markdown.side_effect = lambda s, **kw: seen["md"].append(str(s))
    stm.dataframe.side_effect = lambda df, **kw: seen["dfs"].append(df)
    stm.caption.side_effect = lambda s, **kw: seen["captions"].append(str(s))
    stm.info.side_effect = lambda s, **kw: seen["infos"].append(str(s))
    stm.warning.side_effect = lambda s, **kw: seen["warnings"].append(str(s))
    stm.text_area.return_value = ""          # 按钮类/输入类 mock 显式设假值（贴近真实）
    stm.button.return_value = False
    stm.expander.return_value.__enter__ = lambda s: None
    stm.expander.return_value.__exit__ = lambda s, *a: False

    with patch.object(view, "st", stm), \
         patch.object(view, "render_src_badge", lambda *a, **kw: None), \
         patch.object(view.nmap, "titles_source", return_value="live"), \
         patch.object(view.nmap, "load_latest_titles", return_value=FIXTURE_TITLES), \
         patch.object(view.nmap, "_sector_states", return_value=dict(FIXTURE_STATES)), \
         patch("data.build_stock_hist.load_stock_names", return_value=dict(FIXTURE_NAMES)), \
         patch("portfolio.industry_resolver.resolve_stock_industry_batch",
               return_value={"300750": ("电池", "881281")}):
        view._render_news_recon()

    html_tables = [s for s in seen["md"] if "<table" in s and "<thead" in s]
    ck(len(html_tables) >= 1, "mock 渲染：命中板块用 HTML 表格渲染")
    if html_tables:
        ht = html_tables[0]
        ck("命中新闻" in ht and "确认版状态" in ht and "机会版状态" in ht,
           "mock 渲染：表头含命中新闻+双版本状态列")
        ck("overflow-x:auto" in ht, "mock 渲染：表格可横向滚动")
        ck(not ({"买入", "卖出", "强度分", "排名", "建议"} & set(ht.split())),
           "mock 渲染：表内无买卖/打分列")
    expander_labels = [str(c.args[0]) for c in stm.expander.call_args_list if c.args]
    ck(not any("命中新闻全文" in x for x in expander_labels),
       "mock 渲染：不再用 expander 重复展示新闻（用户要求不重复）")
    ck(any("不构成投资建议" in c for c in seen["captions"] + seen["infos"]),
       "mock 渲染：页面展示免责口径")

    # ---- 8 防假绿：match_text 降级为恒空后必须退化 ----
    with patch.object(nm, "match_text", return_value=[]):
        deg = nm.build_recon(text=text)
    ck(deg["matched"] == [] and deg["companies"] == [],
       "防假绿：匹配逻辑降级后对账结果为空（否则自检是假绿）")

    finish()


if __name__ == "__main__":
    main()

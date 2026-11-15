"""朝闻天下文字摘要抓取（每日管线用，页面渲染路径禁止 import 本模块）。

数据源（2026-11-15 实测验证）：
  1) 栏目列表接口 api.cntv.cn/NewVideo/getVideoListByColumn（栏目 id 见 COLUMN_ID）
     返回最近 N 期整期节目（time / guid / title）。
  2) 期详情接口 api.cntv.cn/video/videoinfoByGuid?guid=...
     brief 字段即该期文字摘要（约 130-170 字，按「；」分隔多条新闻），
     无需下载视频、无需语音转写。

调用方约定（与 build_breadth_snapshot 相同的铁律）：
  - 每日管线（data/daily_pipeline.py）调用 refresh_live_titles()，合法且必须；
  - 页面渲染路径一律通过 dashboard/components/news_mapping.py 只读持久卷文件，
    禁止 import 本模块（页面渲染零外网依赖，抓取失败页面照常用旧数据）。

输出：PERSIST_DIR/news_zwtx/zwtx_latest.json（原子写），结构见 refresh_live_titles()。
CLI：python data/fetch_zwtx_titles.py  手动抓一次并打印摘要。
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime

COLUMN_ID = "TOPC1451558496100826"  # 央视网《朝闻天下》栏目 id（页面 JS 内嵌配置，实测有效）
LIST_API = "https://api.cntv.cn/NewVideo/getVideoListByColumn"
INFO_API = "https://api.cntv.cn/video/videoinfoByGuid"
SERVICE_ID = "tvcctv"

# brief 常见前缀与无关内容清洗
_BRIEF_PREFIX_RE = re.compile(r"^本期节目主要内容[\s:：]*")
_WS_RE = re.compile(r"\s+")


def _headers() -> dict:
    return {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"),
        "Referer": "https://tv.cctv.com/lm/zwtx",
    }


def _clean_brief(brief: str) -> str:
    """去掉前缀、压缩空白；保留「；」分条结构（映射层逐条匹配用）。"""
    if not brief:
        return ""
    text = _BRIEF_PREFIX_RE.sub("", brief.strip())
    text = _WS_RE.sub(" ", text)
    return text.strip()


def _out_dir() -> str:
    from config.settings import PERSIST_DIR
    return os.path.join(str(PERSIST_DIR), "news_zwtx")


def _out_path() -> str:
    return os.path.join(_out_dir(), "zwtx_latest.json")


def _fetch_json(url: str, params: dict, timeout: int = 15):
    import requests
    r = requests.get(url, params=params, headers=_headers(), timeout=timeout)
    r.raise_for_status()
    return r.json()


def fetch_recent_episodes(eps: int = 6) -> list:
    """抓最近 eps 期：返回 [{date, time, guid, title, brief, items}]，最新在前。

    items = brief 按「；」切分的新闻条目列表（已清洗）。
    任一期抓取失败该期跳过，不抛异常。
    """
    data = _fetch_json(LIST_API, {
        "id": COLUMN_ID, "n": int(eps), "sort": "desc", "p": 1,
        "mode": 0, "serviceId": SERVICE_ID,
    })
    raw = ((data or {}).get("data") or {}).get("list") or []
    episodes = []
    for it in raw:
        try:
            guid = it.get("guid") or ""
            title = (it.get("title") or "").strip()
            t = str(it.get("time") or "")  # "2026-11-15 08:00:00"
            date = t.split(" ")[0] if " " in t else t[:10]
            info = _fetch_json(INFO_API, {"guid": guid, "serviceId": SERVICE_ID})
            brief = _clean_brief(info.get("brief") or "")
            if not brief:
                continue
            items = [s.strip() for s in brief.split("；") if s.strip()]
            episodes.append({
                "date": date, "time": t, "guid": guid, "title": title,
                "brief": brief, "items": items,
            })
        except Exception:  # noqa: BLE001 单期失败跳过
            continue
    return episodes


def refresh_live_titles(eps: int = 6) -> dict:
    """每日管线入口：抓最近几期摘要 → 原子写持久卷 → 返回结果摘要。

    全容错：任何失败返回 ok=False + error，不抛异常、不阻断主管线。
    写入文件按「日期 → 该日全部档位」分组，最新日期在前（页面只读此文件）。
    """
    result = {"ok": False, "path": "", "episodes": 0, "dates": 0,
              "latest_date": "", "error": ""}
    try:
        episodes = fetch_recent_episodes(eps=eps)
        if not episodes:
            result["error"] = "no episodes fetched"
            return result
        by_date: dict = {}
        order: list = []
        for ep in episodes:
            d = ep["date"]
            if d not in by_date:
                by_date[d] = []
                order.append(d)
            by_date[d].append(ep)
        payload = {
            "_meta": {
                "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "generated_by": "daily_pipeline",
                "source": "央视网《朝闻天下》文字摘要（api.cntv.cn，非实时）",
                "column_id": COLUMN_ID,
                "dates": len(order),
                "episodes": len(episodes),
            },
            "dates": [
                {"date": d, "episodes": by_date[d]}
                for d in sorted(order, reverse=True)
            ],
        }
        out = _out_path()
        os.makedirs(os.path.dirname(out), exist_ok=True)
        tmp = out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, out)
        result.update(ok=True, path=out, episodes=len(episodes),
                      dates=len(order), latest_date=order[0] if order else "")
        return result
    except Exception as e:  # noqa: BLE001
        result["error"] = "%s: %s" % (type(e).__name__, e)
        return result


def main() -> int:
    print("抓取《朝闻天下》最近 6 期文字摘要 ...")
    r = refresh_live_titles()
    if not r.get("ok"):
        print("FAIL:", r.get("error"))
        return 1
    print("OK  期数=%s  日期数=%s  最新=%s" % (r["episodes"], r["dates"], r["latest_date"]))
    print("文件:", r["path"])
    with open(r["path"], encoding="utf-8") as f:
        data = json.load(f)
    for day in data["dates"][:2]:
        print("\n===", day["date"])
        for ep in day["episodes"]:
            print(" [%s] %s" % (ep["time"][11:16], ep["brief"][:100]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

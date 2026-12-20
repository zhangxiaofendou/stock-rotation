"""个股日线「种子包」：随仓库发布，云端启动即拥有全市场数据。

背景（2026-11-08 / 修于 11-15）
------------------------------
云端持久卷与本地不互通：``parquet_mirror`` 的 ``MIRROR_SUBDIRS`` 只有
``index_hist / indicators/rs / indicators/trend``，**不含 stock_hist / cache**。
后台抓取是 daemon 线程，会被重建杀掉、又受云端网络限制，连修三个卡点仍无法
保证「用户打开页面时数据一定在」。所以改成把数据随代码仓库发布。

**为什么必须分卷（2026-11-15 关键修复）**：ModelScope 创空间仓库有硬限制
``COMMIT_POLICY_CAPACITY_REJECTED`` —— 非 LFS 文件 > 10 MiB 一律拒绝推送。
部署仓沿用了 HF Spaces 模板的 ``.gitattributes``（``*.zip filter=lfs``），
导致 16MB 单包变成 133 字节 LFS 指针；Studio 重启 checkout 时 LFS 对象拉不到
会启动失败（``starting studio failed``），页面也拿不到真数据。
现改为**自动分卷，每卷 < 8 MiB，全部作为普通 git blob**，并显式取消 zip 的
LFS 过滤（见主仓/部署仓 ``.gitattributes``）。不依赖 LFS、不触发容量策略。

设计约束
--------
* **绝不覆盖**已有文件：云端可能已抓到更新数据，只补缺口。
* **幂等**：数量达标且索引/名称都在时直接返回，一次会话重复调用无副作用。
* **绝不阻断页面**：整段 try/except 包住，异常只记日志。
* 每只股票只留 ``date / close`` 两列 + 末 250 根（页面、周期索引、增量判断
  都只用这两列），parquet 用 snappy（兼容性最好，云端 pyarrow 任何版本都能读）。

命令行：``python -m data.seed_stock_data --build`` / ``--check``
"""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from config.logger import get_logger
from config.settings import PARQUET_DIR, PERSIST_DIR

logger = get_logger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SEED_DIR = PROJECT_ROOT / "data" / "seed"
SEED_PARTS_GLOB = "stock_data_part*.zip"
SEED_ZIP = SEED_DIR / "stock_data.zip"       # 旧单文件，仅兼容读取（已不再生成）

# ModelScope 限制非 LFS 单文件 <= 10 MiB；留足余量按 8 MiB 切卷。
MAX_PART_BYTES = 8 * 1024 * 1024
KEEP_COLUMNS = ["date", "close"]
KEEP_BARS = 250
MIN_STOCKS = 3000           # 与 app.FULL_MARKET_MIN_STOCKS 保持一致

_ZIP_STOCK_PREFIX = "stock_hist/"
_ZIP_INDEX = "stock_cycles.parquet"
_ZIP_NAMES = "stock_names.json"
_ZIP_MANIFEST = "seed_manifest.json"      # 种子包数据版本（打包时刻+数据末日）
_LOCAL_MANIFEST = "seed_applied_manifest.json"  # 持久卷已应用的种子包版本（PERSIST_DIR 下）


def _part_path(idx: int, base_dir: Path = None) -> Path:
    return (Path(base_dir) if base_dir else SEED_DIR) / f"stock_data_part{idx:02d}.zip"


def _iter_seed_parts():
    """按序号返回所有分卷；兼容仓库里残留的旧单文件。"""
    parts = sorted(SEED_DIR.glob(SEED_PARTS_GLOB)) if SEED_DIR.is_dir() else []
    if not parts and SEED_ZIP.exists():
        parts = [SEED_ZIP]
    return parts


def _seed_manifest(parts: list) -> dict:
    """读种子包第一卷的 manifest（generated_at/data_end）；旧包无 manifest 返回 {}。"""
    try:
        with zipfile.ZipFile(parts[0], "r") as z:
            if _ZIP_MANIFEST in z.namelist():
                return json.loads(z.read(_ZIP_MANIFEST).decode("utf-8"))
    except Exception:  # noqa: BLE001
        pass
    return {}


def _persist_manifest_path() -> Path:
    return Path(PERSIST_DIR) / _LOCAL_MANIFEST


def _read_applied_manifest() -> dict:
    try:
        p = _persist_manifest_path()
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_applied_manifest(m: dict) -> None:
    try:
        p = _persist_manifest_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _seed_names(parts: list) -> dict:
    """从种子包分卷中读出名称表 {code: name}（名称表只在一卷里）。"""
    for part in parts:
        try:
            with zipfile.ZipFile(part, "r") as z:
                if _ZIP_NAMES in z.namelist():
                    return json.loads(z.read(_ZIP_NAMES).decode("utf-8"))
        except Exception:  # noqa: BLE001
            continue
    return {}


def _names_stale(names_path: Path, seed_n: dict) -> bool:
    """现有名称表是否残缺（相对种子包）。

    2026-11-28 根因：云端持久卷残留早期残缺 stock_names.json（部分个股无名字，
    翻倍股卡片显示「300290（300290）」）。旧逻辑 `need_names = not names_path.exists()`
    只看文件存在与否 → 残缺旧表永远挡住种子包的新表。这里改成对比内容：
    现有表条数 < 种子表的 80% 即判过时（留出少量正常波动空间）。
    """
    try:
        if not seed_n:
            return False  # 种子包无名称表，无从判定，保守不覆盖
        if not names_path.exists():
            return True
        cur = json.loads(names_path.read_text(encoding="utf-8"))
        if not isinstance(cur, dict) or not cur:
            return True
        return len(cur) < len(seed_n) * 0.8
    except Exception:  # noqa: BLE001
        return False


def build_seed_zip(dest_dir: Path = None) -> dict:
    """扫描本地个股缓存，生成分卷种子包。返回统计字典。

    索引与名称表放在第一卷；每卷超过 ``MAX_PART_BYTES`` 自动开新卷。
    生成前会清掉旧的分卷与旧单文件，避免残留大文件被 git 推送。
    """
    import pandas as pd

    dest_dir = Path(dest_dir) if dest_dir else SEED_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    # 清理旧分卷/旧单文件；某些沙箱禁止 unlink（回收站不可用），
    # 清理失败不应中断生成——残留文件由部署侧 git rm 处理即可。
    for old in list(dest_dir.glob(SEED_PARTS_GLOB)) + [dest_dir / SEED_ZIP.name]:
        if old.exists():
            try:
                old.unlink()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"旧种子包清理失败（不影响生成）: {old.name}: {e}")

    src_dir = Path(PARQUET_DIR) / "stock_hist"
    files = sorted(src_dir.glob("*.parquet")) if src_dir.is_dir() else []
    idx_file = Path(PARQUET_DIR) / "cache" / "stock_cycles.parquet"
    names_file = Path(PERSIST_DIR) / _ZIP_NAMES
    # 计算种子包数据末日（抽样，供恢复端判断"持久卷是否比种子包旧"）
    import datetime as _dt
    data_end = ""
    try:
        probe = files[::max(1, len(files) // 40)][:40]
        for pf in probe:
            d = pd.read_parquet(pf, columns=["date"])
            if not d.empty:
                data_end = max(data_end, str(d["date"].max())[:10])
    except Exception:  # noqa: BLE001
        pass
    manifest = json.dumps({
        "generated_at": _dt.datetime.now().isoformat(timespec="seconds"),
        "data_end": data_end,
        "stocks": len(files),
    }, ensure_ascii=False).encode("utf-8")

    stats = {"stocks": 0, "index": False, "names": False,
             "parts": [], "bytes": 0, "dir": str(dest_dir), "data_end": data_end}

    part_idx, buf, zf, in_part = 1, io.BytesIO(), None, 0

    def _open():
        z = zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6)
        if part_idx == 1:                       # 元数据只放第一卷
            z.writestr(_ZIP_MANIFEST, manifest)
            if idx_file.exists():
                z.write(idx_file, _ZIP_INDEX)
                stats["index"] = True
            if names_file.exists():
                z.write(names_file, _ZIP_NAMES)
                stats["names"] = True
        return z

    def _flush():
        """把当前卷落盘；空卷（无任何条目）直接丢弃。"""
        nonlocal zf, buf, part_idx, in_part
        zf.close()
        if in_part > 0 or part_idx == 1 and (stats["index"] or stats["names"]):
            out = _part_path(part_idx, dest_dir)
            out.write_bytes(buf.getvalue())
            stats["parts"].append({"name": out.name, "bytes": out.stat().st_size})
            part_idx += 1
        buf = io.BytesIO()
        in_part = 0
        zf = _open()

    zf = _open()
    for f in files:
        try:
            df = pd.read_parquet(f, columns=KEEP_COLUMNS)
            if df.empty:
                continue
            b = io.BytesIO()
            df.tail(KEEP_BARS).to_parquet(b, index=False, compression="snappy")
            zf.writestr(_ZIP_STOCK_PREFIX + f.name, b.getvalue())
            stats["stocks"] += 1
            in_part += 1          # 每只股票都算一个条目，真实计数避免空卷
        except Exception as e:  # noqa: BLE001
            logger.warning(f"种子包跳过 {f.name}: {e}")
            continue

        if buf.tell() >= MAX_PART_BYTES:
            _flush()

    # 收尾：只有本卷确实写过股票才落盘；纯元数据空卷不生成
    zf.close()
    if in_part > 0:
        out = _part_path(part_idx, dest_dir)
        out.write_bytes(buf.getvalue())
        stats["parts"].append({"name": out.name, "bytes": out.stat().st_size})

    stats["bytes"] = sum(p["bytes"] for p in stats["parts"])
    if any(p["bytes"] > 10 * 1024 * 1024 for p in stats["parts"]):
        logger.warning("种子包存在超过 10 MiB 的分卷，ModelScope 会拒绝推送")
    logger.info(f"个股种子包生成完成：{stats['stocks']} 只 / {len(stats['parts'])} 卷 / "
                f"{stats['bytes'] / 1024 / 1024:.1f} MB / 索引 {stats['index']} / 名称 {stats['names']}")
    return stats


def restore_seed_if_needed(force: bool = False) -> dict:
    """云端启动时调用：个股缓存不足则从所有分卷释放，只补缺口、绝不覆盖。

    返回 ``{"status", "restored", "index", "names", "total", "parts"}``：
      - ``status="skip"``  已有数据足够，无需释放
      - ``status="ok"``    已释放（或部分释放）
      - ``status="no_seed"`` 仓库里没有种子包（本地开发正常情况）
    """
    result = {"status": "skip", "restored": 0, "index": False,
              "names": False, "total": 0, "parts": 0}
    try:
        parts = _iter_seed_parts()
        if not parts:
            result["status"] = "no_seed"
            return result

        stock_dir = Path(PARQUET_DIR) / "stock_hist"
        stock_dir.mkdir(parents=True, exist_ok=True)
        existing = sum(1 for _ in stock_dir.glob("*.parquet"))
        idx_path = Path(PARQUET_DIR) / "cache" / "stock_cycles.parquet"
        names_path = Path(PERSIST_DIR) / _ZIP_NAMES
        need_stocks = force or existing < MIN_STOCKS

        # 2026-11-19 根因修复：种子包自带 manifest（generated_at/data_end）。
        # 云端持久卷的旧个股文件（如种子包初版的 11-06 数据）此前因「绝不覆盖」
        # 永远不被更新，导致快照/账本跟着旧。现改为：当持久卷个股整体落后于
        # 种子包 data_end，且种子包版本比"已应用版本"新时，允许整体覆盖一次。
        # 保护：仅当持久卷确实整体落后才覆盖，避免降级云端更新的数据。
        overwrite = False
        per_file_refresh = False  # 仅「种子包比已应用版本新」时逐文件比对末日
        seed_m = _seed_manifest(parts)
        if seed_m and not force:
            applied = _read_applied_manifest()
            seed_gen = str(seed_m.get("generated_at") or "")
            applied_gen = str(applied.get("generated_at") or "")
            seed_end = str(seed_m.get("data_end") or "")
            if seed_gen > applied_gen and seed_end:
                # 2026-12-20 修复：不再用「整体采样 40 只、落后≥50%」决定要不要处理——
                # 该判定会漏掉「少数个股落后」（影视院线8只停12-14，整体只30%落后）。
                # 只要种子包比已应用版本新，就进入逐文件比对（下面会逐只比末日，
                # 只覆盖落后的，云端更新的不动），彻底消除局部陈旧死角。
                need_stocks = True
                per_file_refresh = True
                logger.info("种子包(%s)比已应用版本新，进入逐文件末日比对", seed_end)

        # 2026-11-15 根因修复：云端持久卷可能残留「只含部分股票」的旧周期索引
        # （11-11 前云端自己抓的），个股补齐后旧索引不刷新 → 页面「已扫描 0/40」。
        # 索引缺失**或明显过时**（行数远小于缓存文件数）时，用种子包里的
        # 全量索引覆盖——它与本轮恢复的个股集合同源，必然不差于云端旧索引。
        from data.build_stock_hist import cycle_index_stale
        # 索引缺失，或「索引行数远少于个股文件数（云端残留旧索引）」都需覆盖——
        # 否则云端恢复大量新股后页面仍扫到旧索引里的 0/N（2026-11-15 修）。
        # 显式传持久卷路径：cycle_index_stale 默认读模块常量，测试/云端会读错目录。
        need_index = force or not idx_path.exists() \
            or cycle_index_stale(idx_path, stock_dir)
        # 2026-11-28：名称表按「内容是否残缺」判定，而非仅看文件是否存在——
        # 云端残留的旧残缺 stock_names.json 会挡住种子包新表，导致翻倍股显示代码无名字。
        # 先读一次种子名称表（只在一卷），判定与写入共用，避免重复读盘
        seed_names_all = _seed_names(parts)
        need_names = force or _names_stale(names_path, seed_names_all) or overwrite
        if not (need_stocks or need_index or need_names):
            result["total"] = existing
            return result

        for part in parts:
            with zipfile.ZipFile(part, "r") as z:
                for info in z.infolist():
                    name = info.filename
                    if name.startswith(_ZIP_STOCK_PREFIX) and name.endswith(".parquet"):
                        if not need_stocks:
                            continue
                        target = stock_dir / name[len(_ZIP_STOCK_PREFIX):]
                        if target.exists() and not overwrite and not per_file_refresh:
                            continue  # 默认绝不覆盖云端已有的
                        if target.exists() and not overwrite and per_file_refresh:
                            # 2026-12-20 根因修复：整体采样判定（30%落后 < 50%阈值）会让
                            # 「少数个股落后」永远不被覆盖（如影视院线8只停在12-14，
                            # 而表格触发至今全—）。改为逐文件比对末日：种子包更新才覆盖，
                            # 落后的补、云端更新的不动。只读 date 列，成本可控。
                            try:
                                import io as _io
                                import pandas as _pd
                                cur_end = str(_pd.read_parquet(target, columns=["date"])["date"].max())[:10] \
                                    if target.stat().st_size else ""
                                seed_end_one = str(_pd.read_parquet(
                                    _io.BytesIO(z.read(name)), columns=["date"])["date"].max())[:10]
                                if seed_end_one <= cur_end:
                                    continue
                            except Exception:  # noqa: BLE001
                                continue  # 比对失败保守不动，绝不降级云端数据
                        payload = z.read(name)
                        target.write_bytes(payload)
                        result["restored"] += 1
                    elif name == _ZIP_INDEX and need_index:
                        # 过时/缺失的索引直接用种子包全量索引覆盖（need_index 已含 stale 判定）
                        idx_path.parent.mkdir(parents=True, exist_ok=True)
                        idx_path.write_bytes(z.read(name))
                        result["index"] = True
                        need_index = False    # 覆盖一次即可，避免跨卷重复写
                    elif name == _ZIP_NAMES and need_names:
                        # 2026-11-28：去掉 `not names_path.exists()` 限制——残缺旧表挡住新表。
                        # 合并策略：种子表打底 + 现有表覆盖（云端可能抓到更新的名字），
                        # 既不丢云端的新名字，又能补齐种子表里缺失的（如 300290/300277）。
                        names_path.parent.mkdir(parents=True, exist_ok=True)
                        merged = dict(seed_names_all)  # 种子表打底（已在函数开头读一次）
                        if names_path.exists():
                            try:
                                cur = json.loads(names_path.read_text(encoding="utf-8"))
                                if isinstance(cur, dict):
                                    merged.update(cur)  # 云端现有值优先
                            except Exception:  # noqa: BLE001
                                pass
                        names_path.write_text(
                            json.dumps(merged, ensure_ascii=False), encoding="utf-8")
                        result["names"] = True
            result["parts"] += 1

        result["total"] = sum(1 for _ in stock_dir.glob("*.parquet"))
        # 版本标记：本轮确实释放/覆盖过，就记录已应用的种子包版本，避免重复覆盖。
        # 2026-12-20 修复：逐文件比对模式下**不写标记**——旧逻辑只要补了任意一只就
        # 标记整包已应用；若后台中断只补2只，剩余落后个股永远不再补（用户截图8只只补2只）。
        # 比对本身幂等（已最新的会 continue 不写盘），代价是每会话启动时一次后台比对。
        if seed_m and not per_file_refresh and (result["restored"] or result["index"] or result["names"]):
            _write_applied_manifest(seed_m)
        # 幂等：本轮没有实际释放任何东西就返回 skip
        if result["restored"] or result["index"] or result["names"]:
            result["status"] = "ok"
            logger.info(f"个股种子包已释放：{result['parts']} 卷 / 新增 {result['restored']} 只 / "
                        f"索引 {result['index']} / 名称 {result['names']} / 现有 {result['total']} 只")
        else:
            result["status"] = "skip"
    except Exception as e:  # noqa: BLE001
        logger.warning(f"个股种子包释放失败（不影响页面）: {e}", exc_info=True)
        result["status"] = "error"
    return result


def main():
    import argparse
    ap = argparse.ArgumentParser(description="生成/检查个股日线种子包（分卷）")
    ap.add_argument("--build", action="store_true", help="重新生成种子包分卷")
    ap.add_argument("--check", action="store_true", help="检查种子包分卷内容")
    args = ap.parse_args()

    if args.build:
        print(json.dumps(build_seed_zip(), ensure_ascii=False, indent=2))
    elif args.check:
        parts = _iter_seed_parts()
        if not parts:
            print("种子包不存在")
            return
        total_stocks = 0
        has_idx = has_names = False
        for p in parts:
            with zipfile.ZipFile(p) as z:
                names = z.namelist()
            total_stocks += sum(1 for n in names if n.startswith(_ZIP_STOCK_PREFIX))
            has_idx = has_idx or _ZIP_INDEX in names
            has_names = has_names or _ZIP_NAMES in names
        print(json.dumps({
            "parts": [{"name": p.name, "bytes": p.stat().st_size} for p in parts],
            "stocks": total_stocks, "index": has_idx, "names": has_names,
            "all_under_10MiB": all(p.stat().st_size <= 10 * 1024 * 1024 for p in parts),
        }, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(restore_seed_if_needed(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

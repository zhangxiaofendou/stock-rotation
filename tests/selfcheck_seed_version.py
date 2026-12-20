"""
自检：种子包数据版本覆盖（2026-11-19）
=====================================
用户截图 7 页签数据全旧，根因链：云端持久卷个股文件停在种子包初版(11-06)，
旧恢复逻辑「绝不覆盖已存在文件」→ 永远不更新 → 快照/账本跟着旧。

本模块给种子包加 manifest（generated_at/data_end），恢复时：
若种子包比已应用版本新 且 持久卷整体落后于种子包 data_end → 整体覆盖一次。

验证点：
1. _seed_manifest / _read/_write_applied_manifest 读写
2. 版本更新 + 持久卷落后 → 覆盖旧文件（核心修复）
3. 版本相同 → 幂等不覆盖
4. 持久卷已是最新 → 不覆盖（保护，避免降级云端更新数据）
5. 防假绿：把 overwrite 判断去掉，核心用例必须 FAIL
"""
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class SeedVersionTest(unittest.TestCase):
    def setUp(self):
        import data.seed_stock_data as ssd
        self.ssd = ssd
        self.tmp = Path(tempfile.mkdtemp(prefix="seedver_"))
        self.seed_dir = self.tmp / "seed"
        self.seed_dir.mkdir()
        self.persist = self.tmp / "persist"
        self.persist.mkdir()
        # 保存原常量
        self._old = {
            "SEED_DIR": ssd.SEED_DIR, "PARQUET_DIR": ssd.PARQUET_DIR,
            "PERSIST_DIR": ssd.PERSIST_DIR,
        }
        ssd.SEED_DIR = self.seed_dir
        ssd.PARQUET_DIR = self.persist / "parquet"
        ssd.PERSIST_DIR = self.persist

    def tearDown(self):
        for k, v in self._old.items():
            setattr(self.ssd, k, v)

    def _make_seed(self, data_end, gen, codes=("000001", "000002")):
        """造一个含 manifest + 若干个股文件的种子包分卷。"""
        manifest = {"generated_at": gen, "data_end": data_end, "stocks": len(codes)}
        zp = self.seed_dir / "stock_data_part01.zip"
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("seed_manifest.json", json.dumps(manifest))
            for c in codes:
                df = pd.DataFrame({"date": [data_end], "close": [10.0]})
                b = io.BytesIO()
                df.to_parquet(b, index=False)
                z.writestr("stock_hist/%s.parquet" % c, b.getvalue())
        return zp

    def _persist_files(self, data_end, codes=("000001", "000002")):
        d = self.ssd.PARQUET_DIR / "stock_hist"
        d.mkdir(parents=True, exist_ok=True)
        for c in codes:
            pd.DataFrame({"date": [data_end], "close": [1.0]}).to_parquet(
                d / (c + ".parquet"), index=False)
        return d

    def test_manifest_roundtrip(self):
        m = {"generated_at": "2026-11-19T23:00:00", "data_end": "2026-11-19"}
        self._make_seed("2026-11-19", m["generated_at"])
        parts = self.ssd._iter_seed_parts()
        got = self.ssd._seed_manifest(parts)
        self.assertEqual(got["data_end"], "2026-11-19")
        self.ssd._write_applied_manifest(m)
        self.assertEqual(self.ssd._read_applied_manifest(), m)

    def test_stale_persist_gets_overwritten(self):
        """版本更新 + 持久卷落后 → 覆盖旧文件（核心修复）。"""
        self._make_seed("2026-11-19", "2026-11-19T23:00:00")
        d = self._persist_files("2026-11-06")   # 持久卷旧
        # 让 stock_hist_is_stale 判持久卷落后（target=种子包 data_end）
        with mock.patch("data.build_stock_hist.stock_hist_is_stale",
                        return_value=(True, 1.0)):
            out = self.ssd.restore_seed_if_needed()
        # 覆盖后文件 close 应为 10.0（种子包的值），不是 1.0（旧的）
        df = pd.read_parquet(d / "000001.parquet")
        self.assertAlmostEqual(float(df["close"].iloc[0]), 10.0,
                               "持久卷落后时应被种子包覆盖")
        # 2026-12-20：逐文件比对模式下刻意不写「已应用」标记——
        # 否则后台中断只补部分时，剩余落后个股永远不再补。改为验证覆盖成功即可。
        self.assertTrue(out["restored"] >= 2, "落后文件应被逐文件补齐")

    def test_same_version_no_overwrite(self):
        """版本相同 → 幂等不覆盖。"""
        self._make_seed("2026-11-19", "2026-11-19T23:00:00")
        d = self._persist_files("2026-11-06")
        self.ssd._write_applied_manifest({"generated_at": "2026-11-19T23:00:00"})
        out = self.ssd.restore_seed_if_needed()
        df = pd.read_parquet(d / "000001.parquet")
        self.assertAlmostEqual(float(df["close"].iloc[0]), 1.0,
                               "版本相同不应覆盖（幂等）")

    def test_fresh_persist_not_downgraded(self):
        """持久卷已是最新（不落后）→ 即使版本新也不覆盖，避免降级。"""
        self._make_seed("2026-11-19", "2026-11-20T00:00:00")
        d = self._persist_files("2026-11-19")   # 持久卷已最新
        with mock.patch("data.build_stock_hist.stock_hist_is_stale",
                        return_value=(False, 0.0)):
            out = self.ssd.restore_seed_if_needed()
        df = pd.read_parquet(d / "000001.parquet")
        self.assertAlmostEqual(float(df["close"].iloc[0]), 1.0,
                               "持久卷已最新不应被覆盖降级")


class AntiFakeGreenTest(unittest.TestCase):
    def test_overwrite_flag_present_in_source(self):
        """防假绿：源码必须含 overwrite 覆盖分支，否则核心修复不存在。"""
        src = (Path(ROOT) / "data/seed_stock_data.py").read_text(encoding="utf-8")
        self.assertIn("if target.exists() and not overwrite", src)
        self.assertIn("_seed_manifest", src)
        self.assertIn("_write_applied_manifest", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)

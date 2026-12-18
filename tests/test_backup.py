import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import gkd.settings as settings_mod
from gkd.backup import Backup, same_file
from gkd.settings import Settings


class MockDevice:
    def __init__(self, label="MockWiFi"):
        self.label = label
        self.now = 1_700_000_000
        self.files = {"roms": {}, "config": {}}
        self.contents = {}
        self.fetch_calls = []

    def list_saves(self, known, full):
        return self.now, {k: dict(v) for k, v in self.files.items()}

    def fetch_saves(self, items, staging):
        self.fetch_calls.append(list(items))
        got = {}
        for root, rel in items:
            p = staging / root / Path(*rel.split("/"))
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(self.contents[(root, rel)])
            got[(root, rel)] = p
        return got


class TestBackup(unittest.TestCase):
    def _make_backup(self, td, keep_versions=3):
        cfg = Path(td) / "settings.json"
        dest = Path(td) / "saves"
        with patch.object(settings_mod, "SETTINGS_FILE", cfg):
            s = Settings()
        s["dest"] = str(dest)
        s["settle"] = 10
        s["keep_versions"] = keep_versions
        s["full_every_hours"] = 24
        logs = []
        return Backup(s, logs.append), logs, dest

    def test_same_file_timezone_shifts(self):
        old = {"size": 1024, "mtime": 1_700_000_000}
        self.assertTrue(same_file(old, 1024, 1_700_000_000))
        self.assertTrue(same_file(old, 1024, 1_700_000_000 + 8 * 3600))
        self.assertTrue(same_file(old, 1024, 1_700_000_000 - 14 * 3600))
        self.assertFalse(same_file(old, 1024, 1_700_000_000 + 15 * 3600))
        self.assertFalse(same_file(old, 1024, 1_700_000_000 + 1800))
        self.assertFalse(same_file(old, 1025, 1_700_000_000))

    def test_incremental_backup_and_history_rotation(self):
        with tempfile.TemporaryDirectory() as td:
            bk, logs, dest = self._make_backup(td, keep_versions=3)
            dev = MockDevice()
            mtime0 = dev.now - 100

            # 1) Initial add
            dev.contents[("roms", "gba/zelda.srm")] = b"v0"
            dev.files["roms"]["gba/zelda.srm"] = (2, mtime0)
            res = bk.sync(dev, full=True)
            self.assertEqual((res["added"], res["updated"], res["deleted"]), (1, 0, 0))
            self.assertEqual((dest / "current" / "roms" / "gba" / "zelda.srm").read_bytes(), b"v0")

            # 2) Timezone shift only -> skipped without fetching
            dev.fetch_calls.clear()
            dev.files["roms"]["gba/zelda.srm"] = (2, mtime0 + 8 * 3600)
            res = bk.sync(dev, full=False)
            self.assertEqual((res["added"], res["updated"], res["deleted"]), (0, 0, 0))
            self.assertEqual(dev.fetch_calls, [])

            # 3) Update 5 times -> history rotates to keep_versions=3
            for i in range(1, 6):
                mt = mtime0 + 100 * i
                dev.now = mt + 100
                data = f"v{i}".encode()
                dev.contents[("roms", "gba/zelda.srm")] = data
                dev.files["roms"]["gba/zelda.srm"] = (len(data), mt)
                res = bk.sync(dev, full=False)
                self.assertEqual(res["updated"], 1)

            hist_dir = dest / "history" / "roms" / "gba" / "zelda.srm"
            hist_files = sorted(hist_dir.iterdir(), key=lambda p: p.name)
            self.assertEqual(len(hist_files), 3)
            self.assertEqual((dest / "current" / "roms" / "gba" / "zelda.srm").read_bytes(), b"v5")

    def test_mass_missing_guard_and_small_delete(self):
        with tempfile.TemporaryDirectory() as td:
            bk, logs, dest = self._make_backup(td, keep_versions=3)
            dev = MockDevice()
            mt = dev.now - 100

            # Seed 8 saves
            for i in range(8):
                rel = f"gba/game{i}.srm"
                payload = f"save{i}".encode()
                dev.contents[("roms", rel)] = payload
                dev.files["roms"][rel] = (len(payload), mt)
            bk.sync(dev, full=True)

            # Vanish all 8 at once -> guarded (8 > max(5, 8//2))
            dev.files["roms"].clear()
            res = bk.sync(dev, full=True)
            self.assertEqual(res["deleted"], 0)
            self.assertEqual(res["total"], 8)
            self.assertTrue(any("游戏卡没插好" in m for m in logs))

            # Remove only 1 save -> normal delete moves current copy to history
            for i in range(1, 8):
                rel = f"gba/game{i}.srm"
                payload = f"save{i}".encode()
                dev.files["roms"][rel] = (len(payload), mt)
            res = bk.sync(dev, full=True)
            self.assertEqual(res["deleted"], 1)
            self.assertEqual(res["total"], 7)
            self.assertFalse((dest / "current" / "roms" / "gba" / "game0.srm").exists())
            hist0 = list((dest / "history" / "roms" / "gba" / "game0.srm").iterdir())
            self.assertEqual(len(hist0), 1)
            self.assertIn("已删除", hist0[0].name)

    def test_cross_device_shared_dest_keeps_config_and_dedups_saves(self):
        with tempfile.TemporaryDirectory() as td:
            bk, logs, dest = self._make_backup(td, keep_versions=3)
            gkd_dev = MockDevice("WiFi：GKD Mini Plus")
            mt = gkd_dev.now - 100
            gkd_dev.contents[("roms", "gba/zelda.srm")] = b"save_data"
            gkd_dev.files["roms"]["gba/zelda.srm"] = (9, mt)
            gkd_dev.contents[("config", "ppsspp/PSP/SAVEDATA/DATA00.BIN")] = b"cfg_save"
            gkd_dev.files["config"]["ppsspp/PSP/SAVEDATA/DATA00.BIN"] = (8, mt)
            res1 = bk.sync(gkd_dev, full=True)
            self.assertEqual((res1["added"], res1["total"]), (2, 2))

            # BananaOS device has only "roms" root (config key is None) and same save with +8h TZ shift
            bn_dev = MockDevice("WiFi：RG DS Plus (BananaOS)")
            bn_dev.files = {"roms": {"gba/zelda.srm": (9, mt + 8 * 3600)}}
            bn_dev.contents = {("roms", "gba/zelda.srm"): b"save_data"}
            res2 = bk.sync(bn_dev, full=True)
            self.assertEqual((res2["added"], res2["updated"], res2["deleted"]), (0, 0, 0))
            self.assertEqual(res2["total"], 2)
            self.assertEqual(bn_dev.fetch_calls, [])
            self.assertTrue((dest / "current" / "config" / "ppsspp" / "PSP" / "SAVEDATA" / "DATA00.BIN").exists())

    def test_active_bananaos_syncs_gkd_with_config_and_rejects_config_restore(self):
        from gkd.device import SSHDevice
        from gkd.settings import make_roots

        with tempfile.TemporaryDirectory() as td:
            bk, logs, dest = self._make_backup(td, keep_versions=3)
            bk.s.set_active_device("rg-ds-plus")
            self.assertEqual([r["name"] for r in bk.s["roots"]], ["roms"])

            gkd_dev = MockDevice("WiFi：GKD Mini Plus")
            gkd_dev.roots = make_roots("rocknix")
            mt = gkd_dev.now - 100
            gkd_dev.contents[("config", "ppsspp/PSP/SAVEDATA/DATA00.BIN")] = b"cfg_save"
            gkd_dev.files["config"]["ppsspp/PSP/SAVEDATA/DATA00.BIN"] = (8, mt)

            res = bk.sync(gkd_dev, full=True)
            self.assertEqual((res["added"], res["total"]), (1, 1))
            self.assertTrue((dest / "current" / "config" / "ppsspp" / "PSP" / "SAVEDATA" / "DATA00.BIN").exists())

            bn_ssh = SSHDevice(bk.s, bk.s.get_device("rg-ds-plus"))
            with self.assertRaises(RuntimeError) as ctx1:
                bn_ssh.restore_save("config", "ppsspp/PSP/SAVEDATA/DATA00.BIN", b"cfg_save")
            self.assertIn("当前设备不支持该存档目录（config）", str(ctx1.exception))

            with self.assertRaises(RuntimeError) as ctx2:
                bn_ssh.delete_saves([("config", "ppsspp/PSP/SAVEDATA/DATA00.BIN")])
            self.assertIn("当前设备不支持该存档目录（config）", str(ctx2.exception))


if __name__ == "__main__":
    unittest.main()

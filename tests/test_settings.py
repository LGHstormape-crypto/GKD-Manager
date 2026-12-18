import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import gkd.settings as settings_mod
from gkd.settings import DEFAULTS, Settings


class TestSettings(unittest.TestCase):
    def test_defaults_and_properties(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            with patch.object(settings_mod, "SETTINGS_FILE", cfg):
                s = Settings()
                self.assertEqual(s["user"], DEFAULTS["user"])
                self.assertEqual(s["keep_versions"], 30)
                self.assertEqual(s.key_path, os.path.expanduser(DEFAULTS["key"]))
                self.assertIsInstance(s.dest, Path)
                self.assertIsNotNone(s.root("roms"))
                self.assertIsNotNone(s.root("config"))
                self.assertIsNone(s.root("nonexistent"))

    def test_atomic_save_and_reload(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            with patch.object(settings_mod, "SETTINGS_FILE", cfg):
                s = Settings()
                s["host"] = "192.168.1.99"
                s["keep_versions"] = 12
                s.save()
                self.assertTrue(cfg.exists())
                self.assertFalse(cfg.with_suffix(".tmp").exists())

                s2 = Settings()
                self.assertEqual(s2["host"], "192.168.1.99")
                self.assertEqual(s2["keep_versions"], 12)

    def test_corrupt_or_non_dict_json_falls_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            for bad_text in ("{broken json", "null", "[]"):
                cfg.write_text(bad_text, encoding="utf-8")
                with patch.object(settings_mod, "SETTINGS_FILE", cfg):
                    s = Settings()
                    self.assertEqual(s["host"], DEFAULTS["host"])
                    self.assertEqual(s["user"], DEFAULTS["user"])

    def test_legacy_migration_multi_device_switch_and_capabilities(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            # Legacy single-device JSON without "devices"
            cfg.write_text(
                '{"host": "192.168.31.82", "user": "root", "key": "~/.ssh/id_ed25519"}',
                encoding="utf-8",
            )
            with patch.object(settings_mod, "SETTINGS_FILE", cfg):
                s = Settings()
                devs = s.device_list()
                self.assertEqual([d["id"] for d in devs], ["gkd-mini-plus", "rg-ds-plus"])
                gkd = s.get_device("gkd-mini-plus")
                banana = s.get_device("rg-ds-plus")
                self.assertEqual(gkd["host"], "192.168.31.82")
                self.assertEqual(banana["os_kind"], "bananaos")
                self.assertEqual(banana["roms_path"], "/run/sd2/roms")
                self.assertEqual([r["name"] for r in banana["roots"]], ["roms"])

                self.assertTrue(s.supports_sysupdate(gkd))
                self.assertTrue(s.supports_keymap(gkd))
                self.assertFalse(s.supports_sysupdate(banana))
                self.assertFalse(s.supports_keymap(banana))

                # Switch active device -> top-level mirrors active device
                banana["host"] = "192.168.31.23"
                s.set_active_device("rg-ds-plus")
                self.assertEqual(s["host"], "192.168.31.23")
                self.assertEqual([r["name"] for r in s["roots"]], ["roms"])
                self.assertFalse(s.supports_sysupdate())
                self.assertFalse(s.supports_keymap())


if __name__ == "__main__":
    unittest.main()

import json
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import gkd.settings as settings_mod
import gkd.ui as ui_mod
from gkd.ui import App, Monitor


class TestUiSmoke(unittest.TestCase):
    def test_app_startup_device_switch_and_monitor_dicts(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_file = td_path / "settings.json"
            saves_dir = td_path / "saves"
            saves_dir.mkdir(parents=True, exist_ok=True)
            cfg_file.write_text(json.dumps({
                "dest": str(saves_dir),
                "web_enabled": False,
                "auto_backup": False,
                "host": "192.168.31.10",
                "devices": [
                    {
                        "id": "gkd-mini-plus",
                        "name": "GKD Mini Plus",
                        "model": "GKD Mini Plus",
                        "os_kind": "rocknix",
                        "host": "192.168.31.10",
                        "user": "root",
                        "key": "",
                        "roms_path": "/storage/roms",
                        "roots": settings_mod.make_roots("rocknix", "/storage/roms"),
                    },
                    {
                        "id": "rg-ds-plus",
                        "name": "RG DS Plus (BananaOS)",
                        "model": "RG DS Plus",
                        "os_kind": "bananaos",
                        "host": "192.168.31.23",
                        "user": "root",
                        "key": "",
                        "roms_path": "/run/sd2/roms",
                        "roots": settings_mod.make_roots("bananaos", "/run/sd2/roms"),
                    },
                ],
                "active_device": "gkd-mini-plus",
            }, ensure_ascii=False), encoding="utf-8")

            app = None
            try:
                with patch.object(settings_mod, "SETTINGS_FILE", cfg_file), \
                     patch.object(ui_mod, "cleanup_tmp"), \
                     patch.object(Monitor, "start"), \
                     patch.object(App, "apply_web"):
                    try:
                        app = App(minimized=True)
                    except tk.TclError as e:
                        self.skipTest(f"Tk display unavailable: {e}")
                    app.root.withdraw()

                    self.assertGreaterEqual(len(app.devices), 2)
                    self.assertEqual(app.device.device_id, "gkd-mini-plus")

                    # Switch to BananaOS device
                    bn_dev = next(d for d in app.devices if d.device_id == "rg-ds-plus")
                    app.device_var.set(bn_dev.label)
                    app.device_changed()
                    self.assertEqual(app.device.os_kind, "bananaos")

                    # BackupTab.toggle_auto must keep monitor.last_backup as a dict
                    app.settings["backup_on_connect"] = False
                    app.backup_tab.auto_var.set(True)
                    app.backup_tab.toggle_auto()
                    self.assertIsInstance(app.monitor.last_backup, dict)
                    self.assertIn("gkd-mini-plus", app.monitor.last_backup)
                    self.assertIn("rg-ds-plus", app.monitor.last_backup)

                    # LibraryTab.load_marks must check wifi_online[device_id]
                    app.library_tab.source = SimpleNamespace(platform="gba")
                    app.library_tab.fill = lambda: None
                    app.monitor.wifi_online[bn_dev.device_id] = False
                    app.library_tab.load_marks()
                    self.assertIn("掌机不在线", app.library_tab.status.cget("text"))

                    app.monitor.wifi_online[bn_dev.device_id] = True
                    with patch.object(app.worker, "submit", return_value=True) as mock_submit:
                        app.library_tab.load_marks()
                        mock_submit.assert_called_once()
                        self.assertIn("正在看掌机上已有哪些", app.library_tab.status.cget("text"))
            finally:
                if app is not None:
                    try:
                        app.root.destroy()
                    except tk.TclError:
                        pass


if __name__ == "__main__":
    unittest.main()

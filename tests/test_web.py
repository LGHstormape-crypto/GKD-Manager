import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import gkd.settings as settings_mod
from gkd.device import SSHDevice
from gkd.settings import Settings, make_device
from gkd.web import ApiError, WebServer


class _FakeWorker:
    def submit(self, label, job, key=None):
        job()
        return True


class _FakeBackup:
    def status(self):
        return None


class _FakeApp:
    def __init__(self, settings):
        self.settings = settings
        self.worker = _FakeWorker()
        self.backup_engine = _FakeBackup()
        self.systems = []
        self.logs = []

    def log(self, msg):
        self.logs.append(msg)


class _FakeReq:
    def __init__(self, body=None, query=None):
        self._body = body or {}
        self._query = query or {}

    def json(self):
        return self._body

    def arg(self, name, default=None):
        return self._query.get(name, default)


class TestWebMultiDevice(unittest.TestCase):
    def _make_server(self, td):
        cfg = Path(td) / "settings.json"
        with patch.object(settings_mod, "SETTINGS_FILE", cfg):
            s = Settings()
            s.get_device("gkd-mini-plus")["host"] = "192.168.31.10"
            s.get_device("rg-ds-plus")["host"] = "192.168.31.23"
            s.sync_active_fields()
            s.save()
            app = _FakeApp(s)
            return WebServer(app), s

    def test_status_cache_isolation_and_device_switch(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            with patch.object(settings_mod, "SETTINGS_FILE", cfg):
                web, s = self._make_server(td)

                def fake_dev():
                    return SSHDevice(s)

                web.device = fake_dev
                with patch.object(SSHDevice, "online", return_value=True), \
                     patch.object(SSHDevice, "free_space", side_effect=[(1000, 2000), (5000, 8000)]), \
                     patch.object(SSHDevice, "game_running", return_value=False):
                    st1 = web.api_status(_FakeReq())
                    self.assertEqual(st1["device_id"], "gkd-mini-plus")
                    self.assertEqual((st1["free"], st1["total"]), (1000, 2000))

                    res = web.api_device(_FakeReq({"id": "rg-ds-plus"}))
                    self.assertEqual(res["active"], "rg-ds-plus")
                    self.assertEqual(s["active_device"], "rg-ds-plus")

                    st2 = web.api_status(_FakeReq())
                    self.assertEqual(st2["device_id"], "rg-ds-plus")
                    self.assertEqual((st2["free"], st2["total"]), (5000, 8000))
                    self.assertFalse(st2["supports_keymap"])

                # When rg-ds-plus goes offline, it only reads its own cache, never gkd's
                with patch.object(SSHDevice, "online", return_value=False):
                    st2_off = web.api_status(_FakeReq())
                    self.assertEqual((st2_off["free"], st2_off["total"]), (5000, 8000))

    def test_devices_list_switch_validation_and_keymap_gating(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            with patch.object(settings_mod, "SETTINGS_FILE", cfg):
                web, s = self._make_server(td)
                s["devices"].append(make_device("unconfigured", "未填IP设备", "Other", "rocknix", host=""))
                s.save()

                listed = web.api_devices(_FakeReq())
                ids = [d["id"] for d in listed["devices"]]
                self.assertEqual(ids, ["gkd-mini-plus", "rg-ds-plus"])
                self.assertNotIn("unconfigured", ids)

                with self.assertRaises(ApiError) as ctx_bad:
                    web.api_device(_FakeReq({"id": "unconfigured"}))
                self.assertEqual(ctx_bad.exception.code, 400)

                web.api_device(_FakeReq({"id": "rg-ds-plus"}))
                with patch.object(SSHDevice, "online", return_value=True):
                    km_res = web.api_keymap(_FakeReq(query={"path": "gba/zelda.gba"}))
                    self.assertFalse(km_res["supported"])
                    self.assertIn("仅 ROCKNIX 机型可用", km_res["message"])

                    with self.assertRaises(ApiError) as ctx_km:
                        web.api_keymap_games(_FakeReq(query={"platform": "gba"}))
                self.assertEqual(ctx_km.exception.code, 409)
                self.assertIn("暂不支持键位编辑", ctx_km.exception.message)


if __name__ == "__main__":
    unittest.main()

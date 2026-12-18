import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import gkd.settings as settings_mod
from gkd.device import CardDevice, SSHDevice, resolve_card_base
from gkd.settings import Settings, make_device


class TestDeviceMultiLayout(unittest.TestCase):
    def _make_settings(self, td):
        cfg = Path(td) / "settings.json"
        with patch.object(settings_mod, "SETTINGS_FILE", cfg):
            return Settings()

    def test_card_device_root_vs_roms_subdir_layout(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._make_settings(td)
            root_card = Path(td) / "card_root"
            (root_card / "gba").mkdir(parents=True)
            (root_card / "bios").mkdir(parents=True)
            self.assertEqual(resolve_card_base(root_card), root_card)
            c1 = CardDevice(s, root_card, "GKD")
            self.assertEqual(c1.path("gba/game.srm"), root_card / "gba" / "game.srm")

            roms_card = Path(td) / "card_roms"
            (roms_card / "roms" / "gba").mkdir(parents=True)
            (roms_card / "roms" / "savestates").mkdir(parents=True)
            self.assertEqual(resolve_card_base(roms_card), roms_card / "roms")
            c2 = CardDevice(s, roms_card, "BANANA")
            self.assertEqual(c2.path("gba/game.srm"), roms_card / "roms" / "gba" / "game.srm")
            self.assertIn("(roms/)", c2.label)

    def test_ssh_device_refresh_games_by_os_kind(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._make_settings(td)
            rk_dev = SSHDevice(s, make_device("gkd", "GKD", "GKD", "rocknix", host="10.0.0.2"))
            with patch.object(rk_dev, "run", return_value="") as mock_run:
                res = rk_dev.refresh_games()
                self.assertEqual(res, "")
                mock_run.assert_called_once()
                self.assertIn("systemctl restart essway", mock_run.call_args[0][0])

            bn_dev = SSHDevice(s, make_device("bn", "RGDS", "RG DS Plus", "bananaos", host="10.0.0.3"))
            with patch.object(bn_dev, "run") as mock_run:
                res = bn_dev.refresh_games()
                self.assertIn("暂不支持", res)
                mock_run.assert_not_called()

    def test_ssh_empty_key_omits_dash_i(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._make_settings(td)
            dev_no_key = SSHDevice(s, make_device("bn", "RGDS", "RG DS Plus", "bananaos", host="10.0.0.3", key="  "))
            with patch("gkd.device.subprocess.Popen") as mock_popen:
                dev_no_key._ssh("echo ok")
                cmd_args = mock_popen.call_args[0][0]
                self.assertNotIn("-i", cmd_args)

            dev_with_key = SSHDevice(s, make_device("gkd", "GKD", "GKD", "rocknix", host="10.0.0.2", key="C:/keys/id_ed25519"))
            with patch("gkd.device.subprocess.Popen") as mock_popen:
                dev_with_key._ssh("echo ok")
                cmd_args = mock_popen.call_args[0][0]
                self.assertIn("-i", cmd_args)
                self.assertIn("C:/keys/id_ed25519", cmd_args)


if __name__ == "__main__":
    unittest.main()

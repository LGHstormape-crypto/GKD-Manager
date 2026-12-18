import unittest

from gkd.rules import wanted
from gkd.settings import CONFIG_RULES, ROMS_RULES


class TestRulesWanted(unittest.TestCase):
    def test_include_matches_case_insensitively(self):
        self.assertTrue(wanted(ROMS_RULES, "gba/Pokemon.SRM"))
        self.assertTrue(wanted(ROMS_RULES, "savestates/snes/mario.state"))
        self.assertTrue(wanted(ROMS_RULES, "savestates/rpgmz/RJ01549336/file1.rmmzsave"))
        self.assertTrue(wanted(ROMS_RULES, "rpgmaker/MyGame/www/save/file1.rpgsave"))
        self.assertTrue(wanted(ROMS_RULES, "savestates/rpgmz/MyGame/pmz_localstorage.json"))
        self.assertTrue(wanted(ROMS_RULES, "psp/PPSSPP/PSP/SAVEDATA/DATA00/SAVE.BIN"))
        self.assertTrue(wanted(CONFIG_RULES, "retroarch/saves/unused.cfg") is False)
        self.assertTrue(wanted(CONFIG_RULES, "flycast/data/vmu_save_A1.bin"))

    def test_exclude_takes_precedence_over_include(self):
        self.assertFalse(wanted(ROMS_RULES, "savestates/gba/game.zip"))
        self.assertFalse(wanted(ROMS_RULES, "gba/game.7z"))
        self.assertFalse(wanted(CONFIG_RULES, "flycast/data/emu.cfg"))
        self.assertFalse(wanted(CONFIG_RULES, "duckstation/memcards/debug.log"))

    def test_unmatched_file_returns_false(self):
        self.assertFalse(wanted(ROMS_RULES, "gba/readme.txt"))
        self.assertFalse(wanted(CONFIG_RULES, "retroarch/retroarch.cfg"))


if __name__ == "__main__":
    unittest.main()

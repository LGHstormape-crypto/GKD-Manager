import tempfile
import unittest
import zipfile
from pathlib import Path

from gkd.library import Item, Library, Source, dest_choices
from gkd.settings import DEFAULTS, Settings
from gkd.systems import load_systems


class TestLibraryRpgMaker(unittest.TestCase):
    def setUp(self):
        self.systems = load_systems()

    def test_load_systems_and_dest_choices_include_rpgmaker(self):
        self.assertIn("rpgmaker", self.systems)
        self.assertEqual(self.systems["rpgmaker"].label, "RPG Maker MV/MZ（rpgmaker）")
        choices = dest_choices(self.systems)
        folders = [folder for _, folder in choices]
        self.assertIn("rpgmaker", folders)
        self.assertLess(folders.index("rpgmaker"), 5)

    def test_mz_and_mv_root_scattered_files_get_prefix(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mz_zip = root / "CoolMZGame.zip"
            with zipfile.ZipFile(mz_zip, "w") as zf:
                zf.writestr("index.html", "<html></html>")
                zf.writestr("data/System.json", "{}")
                zf.writestr("js/rmmz_core.js", "")

            mv_zip = root / "CoolMVGame.zip"
            with zipfile.ZipFile(mv_zip, "w") as zf:
                zf.writestr("package.json", "{}")
                zf.writestr("www/index.html", "<html></html>")
                zf.writestr("www/data/System.json", "{}")

            with tempfile.TemporaryDirectory() as dest_td:
                s = Settings.__new__(Settings)
                dict.__init__(s, dict(DEFAULTS, dest=dest_td))
                lib = Library(s, self.systems, cache_file=Path(dest_td) / "library_cache.json")
                lib.exe = None

                for zp, stem, inner_json in (
                    (mz_zip, "CoolMZGame", "data/System.json"),
                    (mv_zip, "CoolMVGame", "www/data/System.json"),
                ):
                    st = zp.stat()
                    item = Item(zp.name, zp, False, st.st_size, int(st.st_mtime))
                    src = lib.source(item)
                    self.assertEqual(src.platform, "rpgmaker")
                    self.assertTrue(src.known)
                    self.assertEqual(src.games(), 1)
                    self.assertEqual(src.prefix, stem)
                    self.assertEqual(src.below(inner_json), f"{stem}/{inner_json}")
                    label, games = lib.summary(item)
                    self.assertEqual(label, "RPG Maker MV/MZ（rpgmaker）")
                    self.assertEqual(games, 1)

    def test_multi_game_collection_and_known_platform_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pack_dir = root / "RPGMakerPack"
            (pack_dir / "GameMV" / "www" / "data").mkdir(parents=True)
            (pack_dir / "GameMV" / "www" / "data" / "System.json").write_text("{}", encoding="utf-8")
            (pack_dir / "GameMZ" / "data").mkdir(parents=True)
            (pack_dir / "GameMZ" / "data" / "System.json").write_text("{}", encoding="utf-8")

            st = pack_dir.stat()
            item = Item(pack_dir.name, pack_dir, True, 0, int(st.st_mtime))
            entries = [
                ("GameMV/www/data/System.json", 2, False),
                ("GameMZ/data/System.json", 2, False),
            ]
            src = Source(item, entries, self.systems)
            self.assertEqual(src.platform, "rpgmaker")
            self.assertEqual(src.games(), 2)
            self.assertEqual(src.prefix, "")
            self.assertEqual(src.below("GameMV/www/data/System.json"), "GameMV/www/data/System.json")

            # Known unrelated platform name (e.g. gba.zip) should not be overridden
            gba_item = Item("gba.zip", root / "gba.zip", False, 100, 1)
            gba_src = Source(gba_item, [("data/System.json", 2, False)], self.systems)
            self.assertEqual(gba_src.platform, "gba")


if __name__ == "__main__":
    unittest.main()

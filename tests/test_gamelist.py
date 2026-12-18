import unittest
import xml.etree.ElementTree as ET

from gkd import gamelist


class MockGamelistDevice:
    def __init__(self, initial_files=None):
        self.files = dict(initial_files or {})
        self.deleted = []

    def read_bytes(self, rel):
        if rel not in self.files:
            raise FileNotFoundError(rel)
        return self.files[rel]

    def write_bytes(self, rel, data):
        self.files[rel] = data

    def delete(self, rel):
        self.deleted.append(rel)
        self.files.pop(rel, None)


SAMPLE_XML = b"""<?xml version="1.0"?>
<gameList>
\t<game>
\t\t<path>./Alpha.zip</path>
\t\t<name>Alpha Game</name>
\t\t<image>./images/alpha.png</image>
\t\t<marquee>./images/shared.png</marquee>
\t</game>
\t<game>
\t\t<path>./Beta.zip</path>
\t\t<name>Beta Game</name>
\t\t<image>./images/beta.png</image>
\t\t<marquee>./images/shared.png</marquee>
\t</game>
\t<folder>
\t\t<path>./sub</path>
\t\t<name>Sub Folder</name>
\t</folder>
\t<game>
\t\t<path>./sub/Gamma.zip</path>
\t\t<name>Gamma Game</name>
\t</game>
</gameList>
"""


class TestGamelist(unittest.TestCase):
    def test_names_parses_games_and_folders(self):
        dev = MockGamelistDevice({"gba/gamelist.xml": SAMPLE_XML})
        got = gamelist.names(dev, "gba")
        self.assertEqual(
            got,
            {
                "Alpha.zip": "Alpha Game",
                "Beta.zip": "Beta Game",
                "sub": "Sub Folder",
                "sub/Gamma.zip": "Gamma Game",
            },
        )
        self.assertEqual(gamelist.names(dev, "missing"), {})

    def test_remove_deletes_unshared_media_and_keeps_shared_media(self):
        dev = MockGamelistDevice({
            "gba/gamelist.xml": SAMPLE_XML,
            "gba/images/alpha.png": b"a",
            "gba/images/beta.png": b"b",
            "gba/images/shared.png": b"s",
        })
        removed = gamelist.remove(dev, "gba", ["Alpha.zip"])
        self.assertEqual(removed, 1)
        self.assertIn("gba/images/alpha.png", dev.deleted)
        self.assertNotIn("gba/images/shared.png", dev.deleted)
        self.assertIn("gba/images/shared.png", dev.files)

        names_after = gamelist.names(dev, "gba")
        self.assertNotIn("Alpha.zip", names_after)
        self.assertIn("Beta.zip", names_after)

    def test_rename_single_file_and_folder_prefix(self):
        dev = MockGamelistDevice({"gba/gamelist.xml": SAMPLE_XML})
        c1 = gamelist.rename(dev, "gba", "Alpha.zip", "AlphaNew.zip")
        self.assertEqual(c1, 1)
        c2 = gamelist.rename(dev, "gba", "sub", "pack")
        self.assertEqual(c2, 2)

        root = ET.fromstring(dev.files["gba/gamelist.xml"])
        paths = [e.findtext("path") for e in root if e.tag in ("game", "folder")]
        self.assertIn("./AlphaNew.zip", paths)
        self.assertIn("./pack", paths)
        self.assertIn("./pack/Gamma.zip", paths)
        self.assertNotIn("./sub/Gamma.zip", paths)


if __name__ == "__main__":
    unittest.main()

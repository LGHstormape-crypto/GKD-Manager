import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from gkd.sysupdate import DTB, UpdateError, check_local, find_packages, read_package


def _make_pkg(root: Path, name: str, kernel_data=b"KERNEL_BYTES", system_data=b"SYSTEM_BYTES", mtime=None):
    pkg_dir = root / name
    (pkg_dir / "device_trees").mkdir(parents=True, exist_ok=True)
    files = {
        "KERNEL": kernel_data,
        "SYSTEM": system_data,
        "boot.scr": b"BOOT_SCR",
        DTB: b"DTB_BYTES",
    }
    sums = []
    for rel, data in files.items():
        p = pkg_dir / rel
        p.write_bytes(data)
        sums.append(f"{hashlib.sha256(data).hexdigest()}  {rel}")
    for bin_name in ("KERNEL", "SYSTEM"):
        md5_hex = hashlib.md5(files[bin_name]).hexdigest()
        (pkg_dir / f"{bin_name}.md5").write_text(f"{md5_hex}  target/{bin_name}\n", encoding="ascii")
    (pkg_dir / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="ascii")
    if mtime is not None:
        os.utime(pkg_dir / "SYSTEM", (mtime, mtime))
    return pkg_dir


class TestSysUpdate(unittest.TestCase):
    def test_read_package_valid_missing_and_bad_md5(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg_dir = _make_pkg(root, "update-gkd40b")
            pkg = read_package(pkg_dir)
            self.assertEqual(pkg.name, "update-gkd40b")
            self.assertEqual(pkg.sizes["KERNEL"], len(b"KERNEL_BYTES"))
            self.assertEqual(pkg.sizes["SYSTEM"], len(b"SYSTEM_BYTES"))
            self.assertIn("boot.scr", pkg.sha256)
            self.assertIn(DTB, pkg.sha256)

            # Missing required file
            (pkg_dir / "SYSTEM").unlink()
            with self.assertRaises(UpdateError):
                read_package(pkg_dir)

            # Invalid .md5 format
            pkg_dir2 = _make_pkg(root, "update-bad-md5")
            (pkg_dir2 / "KERNEL.md5").write_text("bad_format_line\n", encoding="ascii")
            with self.assertRaises(UpdateError):
                read_package(pkg_dir2)

    def test_find_packages_sorted_by_mtime_desc(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _make_pkg(root, "update-old", mtime=1_700_000_100)
            _make_pkg(root, "update-new", mtime=1_700_000_900)
            (root / "not-a-package").mkdir()

            pkgs = find_packages(root)
            self.assertEqual([p.name for p in pkgs], ["update-new", "update-old"])

    def test_check_local_pass_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg_dir = _make_pkg(root, "update-ok")
            pkg = read_package(pkg_dir)
            check_local(pkg)

            # Tamper SYSTEM -> MD5 mismatch
            (pkg_dir / "SYSTEM").write_bytes(b"CORRUPTED_SYSTEM")
            with self.assertRaises(UpdateError) as ctx:
                check_local(pkg)
            self.assertIn("SYSTEM", str(ctx.exception))

            # Restore SYSTEM, tamper boot.scr -> SHA-256 mismatch
            (pkg_dir / "SYSTEM").write_bytes(b"SYSTEM_BYTES")
            (pkg_dir / "boot.scr").write_bytes(b"BAD_BOOT_SCR")
            with self.assertRaises(UpdateError) as ctx2:
                check_local(pkg)
            self.assertIn("boot.scr", str(ctx2.exception))


if __name__ == "__main__":
    unittest.main()

"""Package 掌机管家 as one folder with 掌机管家.exe (PyInstaller, one-dir, no console).

usage: python build_exe.py [output folder] [--release]      (default ./dist/掌机管家)
       --release: for other people - user settings, caches, and templates are excluded.

The output folder holds 掌机管家.exe, _internal/ (Python and the code), data/ (es_systems.cfg, the
phone page, Flycast input data, icon), tools/7-Zip/ (7z.exe and 7z.dll for the PC game library, copied from
C:\\Program Files\\7-Zip when present) and README.md. settings.json and keymap_cache.json are made
next to the exe when the program saves them; on the first build the ones from this source folder
are copied over, later builds never overwrite them. Run it again after changing the code.
"""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = "掌机管家"
KEEP = ["settings.json", "keymap_cache.json"]     # user state: copied once, never overwritten


def make_icon(path):
    """A small handheld: body, screen, D-pad, four buttons."""
    from PIL import Image, ImageDraw
    big = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    d = ImageDraw.Draw(big)
    d.rounded_rectangle((28, 8, 228, 248), radius=36, fill=(38, 99, 235))
    d.rounded_rectangle((52, 30, 204, 136), radius=10, fill=(15, 23, 42))
    d.rectangle((62, 40, 194, 126), fill=(125, 211, 252))
    d.rectangle((62, 176, 110, 192), fill=(241, 245, 249))       # D-pad
    d.rectangle((78, 160, 94, 208), fill=(241, 245, 249))
    for x, y in ((176, 164), (196, 184), (156, 184), (176, 204)):  # face buttons
        d.ellipse((x - 10, y - 10, x + 10, y + 10), fill=(241, 245, 249))
    big.save(path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])


def _force_rm(p: Path):
    if not p.exists():
        return
    if p.is_dir():
        def _onexc(func, path, err):
            try:
                Path(path).chmod(0o700)
                func(path)
            except OSError:
                raise err
        shutil.rmtree(p, onexc=_onexc)
    else:
        p.chmod(0o700)
        p.unlink()


def main():
    release = "--release" in sys.argv          # a copy for other people: none of this PC's settings
    args = [a for a in sys.argv[1:] if a != "--release"]
    out = Path(args[0]) if args else (HERE / "dist" / NAME)
    icon = HERE / "data" / "icon.ico"
    if not icon.exists():
        make_icon(icon)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
                        "--onedir", "--name", NAME, "--icon", str(icon),
                        "--paths", str(HERE), "--collect-submodules", "gkd",
                        "--distpath", str(tmp / "dist"), "--workpath", str(tmp / "work"),
                        "--specpath", str(tmp), str(HERE / "gkdmanager.pyw")], check=True)
        built = tmp / "dist" / NAME
        out.mkdir(parents=True, exist_ok=True)
        # replace the program parts safely: atomically rename to *.old first so a locked
        # file never leaves a half-deleted _internal/, then delete *.old after copying.
        internal_dir = out / "_internal"
        internal_old = out / "_internal.old"
        exe_file = out / f"{NAME}.exe"
        exe_old = out / f"{NAME}.exe.old"
        renamed = []
        try:
            _force_rm(internal_old)
            _force_rm(exe_old)
            if internal_dir.exists():
                internal_dir.rename(internal_old)
                renamed.append((internal_old, internal_dir))
            if exe_file.exists():
                exe_file.rename(exe_old)
                renamed.append((exe_old, exe_file))
        except OSError:
            for src, dst in reversed(renamed):
                try:
                    if src.exists() and not dst.exists():
                        src.rename(dst)
                except OSError:
                    pass
            sys.exit(f"{out} 里的掌机管家正在运行或文件被占用：先点“退出”关掉它，再打包。")

        try:
            shutil.copytree(built / "_internal", internal_dir)
            shutil.copy2(built / f"{NAME}.exe", exe_file)
        except BaseException:
            _force_rm(internal_dir)
            _force_rm(exe_file)
            for src, dst in reversed(renamed):
                if src.exists() and not dst.exists():
                    src.rename(dst)
            raise
        _force_rm(internal_old)
        _force_rm(exe_old)
    _force_rm(out / "data")
    shutil.copytree(HERE / "data", out / "data", dirs_exist_ok=True)
    shutil.copy2(HERE / "README.md", out / "README.md")
    # 7-Zip for the PC game library (the program looks in tools/7-Zip first, then Program Files)
    sevenzip = Path(r"C:\Program Files\7-Zip")
    if (sevenzip / "7z.exe").exists():
        target = out / "tools" / "7-Zip"
        target.mkdir(parents=True, exist_ok=True)
        for name in ("7z.exe", "7z.dll", "License.txt"):
            if (sevenzip / name).exists():
                shutil.copy2(sevenzip / name, target / name)
    else:
        print("note: 7-Zip not found in C:\\Program Files\\7-Zip; the packaged program needs 7-Zip installed for .7z/.rar")
    if release:
        for name in ("settings.json", "keymap_cache.json", "library_cache.json", "keymap_templates.json"):
            _force_rm(out / name)
    else:
        for name in KEEP:
            if (HERE / name).exists() and not (out / name).exists():
                shutil.copy2(HERE / name, out / name)
    print(f"done: {out / (NAME + '.exe')}")


if __name__ == "__main__":
    main()

"""PC game library: the vendor game pack on the PC (archives and plain folders) -> the handheld's game card.

Nothing in the library folder is ever changed: archives are only listed and read, selected files are
extracted into a temp folder under the backup destination (settings.dest/library-tmp) which is always
removed again. Inner paths are paths inside an archive (or below a plain folder), always "/"-separated.
"""
import json
import os
import posixpath
import re
import secrets
import shutil
import stat
import subprocess
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .device import NO_WINDOW, Cancelled
from .settings import APP_DIR
from .systems import MEDIA_DIRS, system_for

ARCHIVE_EXT = {".7z", ".zip", ".rar"}
CACHE_FILE = APP_DIR / "library_cache.json"
MARGIN = 64 << 20
NEED_7Z = "需要 7-Zip：请安装 7-Zip（www.7-zip.org）"
ROOT_LABEL = "游戏卡根目录（不放进平台文件夹）"
# folders and files inside a platform folder that are not games
NOT_GAME_DIRS = {d.lower() for d in MEDIA_DIRS} | {"image"}
NOT_GAME_FILES = {"gamelist.xml", "thumbs.db", ".ds_store"}
# script files of an NScripter (ONScripter) game: a folder holding one of them is one game
ONS_SCRIPTS = {"0.txt", "00.txt", "nscript.dat", "nscr_sec.dat", "nscript.___", "pscript.dat",
               "onscript.nt", "onscript.nt2", "onscript.nt3"}
RPGM_FOLDER = "rpgmaker"
# videos go to ES's media player system (mplayer = /storage/roms/mplayer, played with mpv)
VIDEO_FOLDER = "mplayer"
VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v", ".mpg", ".mpeg", ".ts",
             ".m2ts", ".3gp", ".vob", ".divx", ".ogm", ".asf", ".f4v"}
BAD_PART = re.compile(r'[\x00-\x1f\\:*?"<>|]')


def find_7z():
    """7z.exe: next to the program (tools/7-Zip), then Program Files, then PATH. None when not installed."""
    found = [APP_DIR / "tools" / "7-Zip" / "7z.exe"]
    for var in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        if os.environ.get(var):
            found.append(Path(os.environ[var]) / "7-Zip" / "7z.exe")
    found.append(Path(r"C:\Program Files\7-Zip\7z.exe"))
    for p in found:
        if p.is_file():
            return str(p)
    return shutil.which("7z") or shutil.which("7z.exe")


def clean_dest(platform, sub=""):
    """(platform folder, sub folder) as plain "/" paths on the card, or ValueError. platform "" = card root."""
    platform, sub = (platform or "").strip().rstrip("/"), (sub or "").strip().rstrip("/")
    for value, one in ((platform, True), (sub, False)):
        if not value:
            continue
        parts = value.split("/")
        if (one and len(parts) > 1) or any(p in ("", ".", "..") or BAD_PART.search(p) for p in parts):
            raise ValueError("目标文件夹的名字不对（不能有 .. \\ : * ? \" < > |）")
    return platform, sub


def dest_rel(platform, sub, rel):
    return "/".join(p for p in (platform, sub, rel) if p)


def _writable(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def remove_tree(path):
    shutil.rmtree(path, onexc=_writable) if Path(path).exists() else None


def cleanup_tmp(settings):
    """Leftovers of a transfer that was cut off (program closed): the temp folder is only ever scratch space."""
    remove_tree(Path(settings["dest"]) / "library-tmp")


@dataclass
class Item:
    name: str
    path: Path
    is_dir: bool
    size: int
    mtime: int
    volumes: list = field(default_factory=list)   # all part paths (main included) of a multi-volume archive


@dataclass
class Unit:
    """One thing to copy: a file or a folder (inner path in the source, or a local file) and where it goes."""
    inner: str
    dest_dir: str                  # folder on the card (relative to the card root)
    size: int
    files: list                    # [(inner path, dest rel path on the card, size)] of every file in it
    local: Path = None             # a file outside the source (whole-archive copy)
    is_dir: bool = False


@dataclass
class Plan:
    source: object                 # Source, or None for a whole-archive copy
    platform: str
    sub: str
    units: list
    clashes: list = field(default_factory=list)   # dest rel paths already on the card
    checked: bool = False

    @property
    def dest_files(self):
        return [(d, s) for u in self.units for _, d, s in u.files]

    @property
    def size(self):
        return sum(u.size for u in self.units)

    def active(self, skip):
        """The units to copy. When skipping, folders become single files and files already there are left out."""
        if not (skip and self.clashes):
            return self.units
        gone = set(self.clashes)
        return [Unit(inner, posixpath.dirname(dest), size, [(inner, dest, size)], u.local)
                for u in self.units for inner, dest, size in u.files if dest not in gone]


# ---------------------------------------------------------------- the opened archive / folder

class Source:
    """A listed archive or folder: files and folders by inner path, with sizes and a folder tree."""

    def __init__(self, item, entries, systems):
        self.item = item
        self.size = {}              # inner path -> size (folders: everything below)
        self.count = {}             # folder -> number of files below
        self.dirs = set()
        self.kids = {"": []}        # folder -> child paths
        files = {}
        for path, size, is_dir in entries:
            if is_dir:
                self._add_dir(path)
            else:
                files[path] = size
        for path, size in files.items():
            self.size[path] = size
            self._add_dir(posixpath.dirname(path))
            parent = posixpath.dirname(path)
            for d in self._ancestors(parent):
                self.size[d] = self.size.get(d, 0) + size
                self.count[d] = self.count.get(d, 0) + 1
            self.count[""] = self.count.get("", 0) + 1
            self.size[""] = self.size.get("", 0) + size
        for d in self.dirs:
            self.size.setdefault(d, 0)
            self.count.setdefault(d, 0)
        self.files = files
        for p in list(self.dirs) + list(files):
            self.kids.setdefault(posixpath.dirname(p), []).append(p)
        tops = self.kids[""]
        self.top = tops[0] if len(tops) == 1 and tops[0] in self.dirs else ""
        self.platform, self.known, self.strip = guess_platform(systems, item_stem(item), self.top)
        self.ons = 0                # number of ONScripter game folders (0: not an ONScripter source)
        self.rpgm = 0               # number of RPG Maker MV/MZ game folders (0: not an RPG Maker source)
        self.prefix = ""            # game folder added on the card when the script/game files sit at the very root
        dirs = ons_dirs(files)
        if dirs and ons_wanted(self.platform, self.known):
            if self.platform.lower() == "ons":      # the name already said ONScripter: keep the stripped top folder
                self.ons = len(dirs)
            else:
                self.platform, self.known, self.strip, self.ons = "ons", True, "", len(dirs)
            self.prefix = item_stem(item) if "" in dirs and not self.strip else ""
        if not self.ons:
            rm_dirs = rpgmaker_dirs(files)
            if rm_dirs and rpgmaker_wanted(self.platform, self.known):
                if self.platform.lower() == RPGM_FOLDER:
                    self.rpgm = len(rm_dirs)
                else:
                    self.platform, self.known, self.strip, self.rpgm = RPGM_FOLDER, True, "", len(rm_dirs)
                if "" in rm_dirs and not self.strip:
                    self.prefix = item_stem(item)
        if not self.ons and not self.rpgm and (self.platform == "" or not self.known) and mostly_videos(files.items()):
            self.platform, self.known, self.strip = VIDEO_FOLDER, True, ""
        self.label = platform_label(systems, self.platform, self.known)

    @staticmethod
    def _ancestors(path):
        while path:
            yield path
            path = posixpath.dirname(path)

    def _add_dir(self, path):
        for d in self._ancestors(path):
            if d in self.dirs:
                break
            self.dirs.add(d)

    def is_dir(self, path):
        return path in self.dirs

    def children(self, folder):
        """[(path, is_dir)] folders first, by name."""
        out = [(p, p in self.dirs) for p in self.kids.get(folder, [])]
        out.sort(key=lambda t: (not t[1], posixpath.basename(t[0]).lower()))
        return out

    def below(self, path):
        """The path as it is inside the platform folder (the archive's top platform folder removed)."""
        s = self.strip
        if s and path == s:
            rel = ""
        elif s and path.startswith(s + "/"):
            rel = path[len(s) + 1:]
        else:
            rel = path
        return posixpath.join(self.prefix, rel) if self.prefix else rel

    def files_under(self, path):
        if path in self.files:
            return [path]
        out, todo = [], [path]
        while todo:
            for p in self.kids.get(todo.pop(), []):
                if p in self.dirs:
                    todo.append(p)
                else:
                    out.append(p)
        return out

    def search(self, text, limit=500):
        text = text.lower()
        out = [p for p in list(self.dirs) + list(self.files) if text in posixpath.basename(p).lower()
               and self.below(p) != ""]
        out.sort(key=lambda p: (p not in self.dirs, p.lower()))
        return out[:limit]

    def games(self):
        return self.ons or self.rpgm or count_games(self.files)


def item_stem(item):
    return item.path.name if item.is_dir else file_stem(item.path.name)


def count_games(paths):
    n = 0
    for p in paths:
        parts = p.lower().split("/")
        if parts[-1] in NOT_GAME_FILES or any(d in NOT_GAME_DIRS for d in parts[:-1]):
            continue
        n += 1
    return n


def ons_dirs(paths):
    """Folders ("" = root) that directly contain an ONScripter script file."""
    found = {posixpath.dirname(p) for p in paths if posixpath.basename(p).lower() in ONS_SCRIPTS}

    def inside_other(d):
        while d:
            d = posixpath.dirname(d)
            if d in found:
                return True
        return False

    return {d for d in found if not inside_other(d)}      # a script folder inside another one is no own game


def mostly_videos(files):
    """Whether [(path, size)] is a pile of videos (at least one; videos are 90 % of the bytes)."""
    total = video = 0
    for path, size in files:
        total += size
        if Path(path).suffix.lower() in VIDEO_EXT:
            video += size or 1
    return video > 0 and video >= 0.9 * total


def ons_wanted(platform, known):
    """Whether the name-based guess found nothing, so script files may decide the platform."""
    return platform == "" or not known or platform.lower() == "ons"


def rpgmaker_dirs(paths):
    """Folders ("" = root) that contain an RPG Maker MV (www/data/System.json) or MZ (data/System.json) game."""
    found = set()
    for p in paths:
        low = p.lower()
        if low == "www/data/system.json":
            found.add("")
        elif low.endswith("/www/data/system.json"):
            found.add(p[:-len("/www/data/system.json")])
        elif low == "data/system.json":
            found.add("")
        elif low.endswith("/data/system.json"):
            parent = p[:-len("/data/system.json")]
            if not (parent.lower() == "www" or parent.lower().endswith("/www")):
                found.add(parent)

    def inside_other(d):
        while d:
            d = posixpath.dirname(d)
            if d in found:
                return True
        return False

    return {d for d in found if not inside_other(d)}


def rpgmaker_wanted(platform, known):
    """Whether RPG Maker detection may decide the platform (never override an unrelated known platform)."""
    return platform == "" or not known or platform.lower() in (RPGM_FOLDER, "rpgmz")


def guess_platform(systems, stem, top):
    """(handheld platform folder, whether ES knows it, top folder to strip). "" = the card root."""
    low = {k.lower(): k for k in systems}
    plat = low.get(stem.lower())
    if plat:
        return plat, True, top if top and top.lower() == plat.lower() else ""
    if top:
        return low.get(top.lower(), top), top.lower() in low, top
    return "", True, ""


def platform_label(systems, platform, known):
    if platform == "":
        return ROOT_LABEL
    if known:
        return system_for(systems, platform).label
    return f"{platform}（没认出平台）"


# ---------------------------------------------------------------- multi-volume archives

RE_Z = re.compile(r"^(.+)\.z(\d{2,})$", re.I)
RE_NUM = re.compile(r"^(.+)\.(7z|zip|rar)\.(\d{3,})$", re.I)
RE_PART = re.compile(r"^(.+)\.part(\d+)\.rar$", re.I)
RE_R = re.compile(r"^(.+)\.r(\d{2,})$", re.I)
IGNORABLE_EXT = {".txt", ".url", ".nfo", ".md5", ".sha1", ".sfv", ".jpg", ".png"}
IGNORABLE_SIZE = 1 << 20
IGNORABLE_NAMES = {"thumbs.db", "desktop.ini", ".ds_store"}   # written by Windows / macOS


@dataclass
class VolumeSet:
    main: str                      # file name of the volume to open
    parts: list                    # all file names, sorted (main included)
    stem: str                      # set name used for platform guessing
    missing: list = field(default_factory=list)   # names of parts missing in the numbering


def _gaps(nums, first, name):
    """name(n) for every number first..max(nums) that is not in nums."""
    return [name(n) for n in range(first, max(nums) + 1) if n not in nums]


def volume_sets(names):
    """Multi-volume archives among the file names of one directory: [VolumeSet] (case-insensitive)."""
    low = {n.lower(): n for n in names}
    groups = {}                    # (kind, key) -> {"stem", "nums": {number: file name}, "extra": file name}
    for n in names:
        for kind, rx in (("z", RE_Z), ("num", RE_NUM), ("part", RE_PART), ("r", RE_R)):
            m = rx.match(n)
            if not m:
                continue
            extra = None
            if kind == "z":
                stem, num, key = m.group(1), int(m.group(2)), m.group(1).lower()
                extra = low.get(key + ".zip")
            elif kind == "num":
                stem, num = m.group(1), int(m.group(3))
                key = (stem + "." + m.group(2)).lower()
            elif kind == "part":
                stem, num, key = m.group(1), int(m.group(2)), m.group(1).lower()
            else:
                stem, num, key = m.group(1), int(m.group(2)), m.group(1).lower()
                extra = low.get(key + ".rar")
            if kind in ("z", "r") and not extra:
                break
            g = groups.setdefault((kind, key), {"stem": stem, "nums": {}, "extra": extra})
            g["nums"][num] = n
            break
    out = []
    for (kind, key), g in groups.items():
        nums, stem = g["nums"], g["stem"]
        order = sorted(nums)
        first = nums[order[0]]
        if kind == "z":
            parts = [nums[k] for k in order] + [g["extra"]]
            out.append(VolumeSet(g["extra"], parts, stem, _gaps(nums, 1, lambda k: f"{stem}.z{k:02d}")))
        elif kind == "num":
            ext = RE_NUM.match(first).group(2)
            width = len(RE_NUM.match(first).group(3))
            parts = [nums[k] for k in order]
            out.append(VolumeSet(parts[0], parts, stem, _gaps(nums, 1, lambda k: f"{stem}.{ext}.{k:0{width}d}")))
        elif kind == "part":
            width = len(RE_PART.match(first).group(2))
            parts = [nums[k] for k in order]
            out.append(VolumeSet(parts[0], parts, stem, _gaps(nums, 1, lambda k: f"{stem}.part{k:0{width}d}.rar")))
        else:
            parts = [g["extra"]] + [nums[k] for k in order]
            out.append(VolumeSet(g["extra"], parts, stem, _gaps(nums, 0, lambda k: f"{stem}.r{k:02d}")))
    return out


def file_stem(name):
    """The archive's name without extension; volume names give the set name ("pc.7z.001" -> "pc")."""
    for rx in (RE_NUM, RE_PART):
        m = rx.match(name)
        if m:
            return m.group(1)
    return Path(name).stem


def volume_missing(item):
    """Names of the volumes a multi-volume item lacks (gaps in the numbering)."""
    sets = [v for v in volume_sets([p.name for p in item.volumes]) if v.main.lower() == item.path.name.lower()]
    return sets[0].missing if sets else []


# ---------------------------------------------------------------- listing

def _walk_folder(path):
    out = []
    base = Path(path)
    for dirpath, dirnames, filenames in os.walk(base):
        rel = Path(dirpath).relative_to(base).as_posix()
        rel = "" if rel == "." else rel + "/"
        for n in dirnames:
            out.append((rel + n, 0, True))
        for n in filenames:
            try:
                size = os.stat(os.path.join(dirpath, n)).st_size
            except OSError:
                size = 0
            out.append((rel + n, size, False))
    return out


def _fix_zip_name(info):
    name = info.filename
    if not info.flag_bits & 0x800:
        try:
            name = name.encode("cp437").decode("gbk")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return name


def _zip_entries(path):
    with zipfile.ZipFile(path) as zf:
        out = []
        for info in zf.infolist():
            name = _fix_zip_name(info)
            is_dir = name.endswith("/")
            out.append((name.strip("/"), 0 if is_dir else info.file_size, is_dir))
        return out


def _parse_slt(text):
    """Entries from `7z l -slt -ba` output: records separated by blank lines."""
    out = []
    for block in re.split(r"\r?\n\r?\n", text):
        fields = {}
        for line in block.splitlines():
            k, sep, v = line.partition(" = ")
            if sep:
                fields[k.strip()] = v
        path = fields.get("Path")
        if not path:
            continue
        attrs = (fields.get("Attributes") or "").split()
        first = attrs[0] if attrs else ""
        is_dir = fields.get("Folder") == "+" or first.startswith("d") or (first.isupper() and "D" in first)
        try:
            size = int(fields.get("Size") or 0)
        except ValueError:
            size = 0
        path = path.replace("\\", "/").strip("/")
        if path:
            out.append((path, 0 if is_dir else size, is_dir))
    return out


def _7z_entries(exe, path):
    p = subprocess.run([exe, "l", "-slt", "-ba", "-sccUTF-8", str(path)], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    text = p.stdout.decode("utf-8", errors="replace")
    entries = _parse_slt(text)
    if p.returncode >= 2 or (p.returncode and not entries):
        err = (p.stderr or p.stdout).decode("utf-8", errors="replace").strip().splitlines()
        raise RuntimeError(f"读不了这个压缩包（{Path(path).name}）：{err[-1] if err else p.returncode}")
    return entries


# ---------------------------------------------------------------- the card side

def handheld_listing(dev, platform):
    """{path below the platform folder: is_dir} of what is on the card now (empty when the folder is missing)."""
    base = dev.path(platform)
    out = {}
    if dev.kind == "card":
        if not Path(base).is_dir():
            return out
        for dirpath, dirnames, filenames in os.walk(base):
            rel = Path(dirpath).relative_to(base).as_posix()
            rel = "" if rel == "." else rel + "/"
            for n in dirnames:
                out[rel + n] = True
            for n in filenames:
                out[rel + n] = False
        return out
    import shlex
    q = shlex.quote(base)
    text = dev.run(f"[ -d {q} ] && find {q} -mindepth 1 -exec stat -c '%F|%n' {{}} +; true")
    cut = len(base) + 1
    for line in text.splitlines():
        kind, _, path = line.partition("|")
        if path.startswith(base + "/"):
            out[path[cut:]] = kind == "directory"
    return out


def existing_paths(dev, rels):
    """The subset of card paths (relative to the card root) that exist already."""
    rels = list(rels)
    if dev.kind == "card":
        return {r for r in rels if dev.path(r).exists()}
    found = set()
    for i in range(0, len(rels), 1500):
        chunk = rels[i:i + 1500]
        body = "".join(dev.path(r) + "\n" for r in chunk)
        text = dev.run("while IFS= read -r f; do [ -e \"$f\" ] && printf '%s\\n' \"$f\"; done "
                       f"<<'__GKD__'\n{body}__GKD__\ntrue")
        there = set(text.splitlines())
        found.update(r for r in chunk if dev.path(r) in there)
    return found


def remove_on_card(dev, rels):
    """Best-effort rm -f of files (card-relative paths) that a cancelled copy left behind."""
    rels = list(rels)
    if dev.kind == "card":
        for r in rels:
            try:
                p = dev.path(r)
                os.chmod(p, stat.S_IWRITE)
                p.unlink()
            except OSError:
                pass
        return
    for i in range(0, len(rels), 1500):
        body = "".join(dev.path(r) + "\n" for r in rels[i:i + 1500])
        dev.run("while IFS= read -r f; do rm -f -- \"$f\"; done "
                f"<<'__GKD__'\n{body}__GKD__\nsync")


def _scan(directory):
    """[(name, is_dir, stat)] of a directory; entries that cannot be read are left out."""
    out = []
    try:
        with os.scandir(directory) as it:
            for e in it:
                try:
                    out.append((e.name, e.is_dir(), e.stat()))
                except OSError:
                    continue
    except OSError:
        pass
    return out


def _volume_item(name, directory, vs):
    paths = [Path(directory) / n for n in vs.parts]
    stats = []
    for p in paths:
        try:
            stats.append(p.stat())
        except OSError:
            pass
    if not stats:
        return None
    return Item(name, Path(directory) / vs.main, False, sum(st.st_size for st in stats),
                int(max(st.st_mtime for st in stats)), paths)


def _wrapped_archive(entries):
    """(file name, VolumeSet or None) when a folder holds just one archive (or volume set) plus small
    ignorable files and no sub-folders; else None."""
    if any(d for _, d, _ in entries):
        return None
    files = {n: st for n, _, st in entries}
    sets = volume_sets(list(files))
    used = {n.lower() for v in sets for n in v.parts}
    units = [(v.main, v) for v in sets]
    for n, st in files.items():
        ext = Path(n).suffix.lower()
        if n.lower() in used:
            continue
        if ext in ARCHIVE_EXT:
            units.append((n, None))
        elif not (ext in IGNORABLE_EXT and st.st_size < IGNORABLE_SIZE) and n.lower() not in IGNORABLE_NAMES:
            return None
    return units[0] if len(units) == 1 else None


def _make_item(path, name=None, vs=None):
    """The library Item of a top-level file or folder (None when it is not shown). A volume set's main file
    gets its VolumeSet in vs; a folder holding just one archive is listed as that archive."""
    path = Path(path)
    name = name or path.name
    try:
        st = path.stat()
        is_dir = path.is_dir()
    except OSError:
        return None
    if is_dir:
        found = _wrapped_archive(_scan(path))
        if found:
            main, vset = found
            if vset:
                return _volume_item(name, path, vset)
            st = (path / main).stat()
            return Item(name, path / main, False, st.st_size, int(st.st_mtime))
        return Item(name, path, True, 0, int(st.st_mtime))
    if vs:
        return _volume_item(name, path.parent, vs)
    if path.suffix.lower() in ARCHIVE_EXT:
        return Item(name, path, False, st.st_size, int(st.st_mtime))
    return None


# ---------------------------------------------------------------- the library

class Library:
    """Lists the library folder, opens archives (cached) and runs transfers. Thread-safe enough for the
    desktop worker and the phone web server to share one instance."""

    def __init__(self, settings, systems, cache_file=CACHE_FILE):
        self.settings = settings
        self.systems = systems
        self.cache_file = Path(cache_file)
        self.lock = threading.RLock()
        self._cache = None
        self.sources = {}       # path -> (signature, Source)
        self.on_card = {}       # (device label, platform) -> {rel: is_dir}
        self.exe = find_7z()

    # ---- folder

    @property
    def root(self):
        return Path(self.settings["library_dir"])

    def items(self):
        if not str(self.settings["library_dir"]).strip():
            raise RuntimeError("还没有选电脑游戏库文件夹。\n请在“设置”里选一下，或点“换文件夹…”。")
        root = self.root
        if not root.is_dir():
            raise RuntimeError(f"找不到电脑游戏库文件夹：{root}\n请在“设置”里选一下，或点“换文件夹…”。")
        entries = _scan(root)
        sets = volume_sets([n for n, d, _ in entries if not d])
        hidden = {n.lower() for v in sets for n in v.parts if n != v.main}
        mains = {v.main: v for v in sets}
        out = []
        for n, _, _ in entries:
            if n.startswith(".") or n.lower() in hidden:
                continue
            it = _make_item(root / n, n, mains.get(n))
            if it:
                out.append(it)
        out.sort(key=lambda i: (i.is_dir, i.name.lower()))
        return out

    def item(self, name):
        """The library item called name (one file name, no path), or ValueError."""
        if not isinstance(name, str) or not name or name in (".", "..") or "/" in name or "\\" in name \
                or ":" in name or name.startswith("."):
            raise ValueError("这个文件不在游戏库里")
        path = self.root / name
        try:
            inside = path.resolve().parent == self.root.resolve() or self.root.resolve() in path.resolve().parents
        except OSError:
            inside = False
        it = None
        if inside and path.exists():
            if path.is_file():
                sets = volume_sets([n for n, d, _ in _scan(path.parent) if not d])
                if not any(name.lower() == p.lower() and p != v.main for v in sets for p in v.parts):
                    it = _make_item(path, name, next((v for v in sets if v.main == name), None))
            else:
                it = _make_item(path, name)
        if it is None:
            raise ValueError("这个文件不在游戏库里")
        return it

    def can_open(self, item):
        """None when the item can be listed here, else the text to show the user."""
        if item.is_dir:
            return None
        if not self.exe and (len(item.volumes) > 1 or item.path.suffix.lower() != ".zip"):
            return NEED_7Z
        gone = volume_missing(item) if item.volumes else []
        if gone:
            return f"分卷不全：缺少 {gone[0]}（下载完成或补齐后再打开）"
        return None

    # ---- cache

    def _load(self):
        if self._cache is None:
            try:
                self._cache = json.loads(self.cache_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._cache = {}
        return self._cache

    def _save(self):
        tmp = self.cache_file.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self._cache, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, self.cache_file)
        except OSError:
            pass

    @staticmethod
    def _sig(item):
        return item.size, item.mtime

    def cached(self, item):
        """The cache record of an archive if it is still valid, else None."""
        if item.is_dir:
            return None
        with self.lock:
            rec = self._load().get(str(item.path))
        if rec and (rec["size"], rec["mtime"]) == self._sig(item):
            return rec
        return None

    def entries(self, item):
        if item.is_dir:
            return _walk_folder(item.path)
        rec = self.cached(item)
        if rec:
            return [(p, s, bool(d)) for p, s, d in rec["entries"]]
        if item.path.suffix.lower() == ".zip" and not self.exe and len(item.volumes) < 2:
            entries = _zip_entries(item.path)
        elif not self.exe:
            raise RuntimeError(NEED_7Z)
        else:
            entries = _7z_entries(self.exe, item.path)
        with self.lock:
            self._load()[str(item.path)] = {
                "size": item.size, "mtime": item.mtime, "games": self._games(item, [p for p, _, d in entries if not d]),
                "entries": [[p, s, int(d)] for p, s, d in entries]}
            self._save()
        return entries

    def _games(self, item, files):
        tops = {p.split("/")[0] for p in files}
        top = next(iter(tops)) if len(tops) == 1 and all("/" in p for p in files) else ""
        plat, known = guess_platform(self.systems, item_stem(item), top)[:2]
        dirs = ons_dirs(files)
        if dirs and ons_wanted(plat, known):
            return len(dirs)
        rm_dirs = rpgmaker_dirs(files)
        if rm_dirs and rpgmaker_wanted(plat, known):
            return len(rm_dirs)
        return count_games(files)

    def source(self, item, force=False):
        """The listed Source of an archive or folder (slow the first time for a big archive: use a worker)."""
        key = str(item.path)
        with self.lock:
            have = self.sources.get(key)
            if have and have[0] == self._sig(item) and not force and (not item.is_dir or time.time() - have[2] < 60):
                return have[1]
            if force and item.is_dir is False:
                self._load().pop(key, None)
            src = Source(item, self.entries(item), self.systems)
            self.sources[key] = (self._sig(item), src, time.time())
            return src

    def summary(self, item):
        """What the library list shows without listing anything: (platform label, games or None, whether sure)."""
        rec = self.cached(item)
        top = ""
        if rec:
            tops = {p.split("/")[0] for p, _, _ in rec["entries"]}
            top = next(iter(tops)) if len(tops) == 1 else ""
        plat, known, _ = guess_platform(self.systems, item_stem(item), top if rec else "")
        if rec and ons_dirs(p for p, _, d in rec["entries"] if not d) and ons_wanted(plat, known):
            plat, known = "ons", True
        elif rec and rpgmaker_dirs(p for p, _, d in rec["entries"] if not d) and rpgmaker_wanted(plat, known):
            plat, known = RPGM_FOLDER, True
        elif rec and (plat == "" or not known) and mostly_videos((p, s) for p, s, d in rec["entries"] if not d):
            plat, known = VIDEO_FOLDER, True
        if not rec and not known:
            return "（打开后确认）", None
        if not rec:
            return platform_label(self.systems, plat, known), None
        return platform_label(self.systems, plat, known), rec.get("games")

    # ---- what is on the handheld

    def marks(self, dev, platform, fresh=False):
        """{path below the platform folder: is_dir} on the card; cached for the session."""
        key = (dev.label, platform)
        with self.lock:
            if not fresh and key in self.on_card:
                return self.on_card[key]
        data = handheld_listing(dev, platform)
        with self.lock:
            self.on_card[key] = data
        return data

    def forget_marks(self):
        with self.lock:
            self.on_card.clear()

    # ---- planning

    def plan(self, source, selected, platform, sub=""):
        """What a transfer of the selected inner paths would copy (no device needed). ValueError if empty."""
        platform, sub = clean_dest(platform, sub)
        sel = []
        for p in sorted(set(selected), key=lambda p: (p.count("/"), p)):
            if p not in source.files and p not in source.dirs:
                raise ValueError(f"压缩包里没有：{p}")
            if not any(p == s or p.startswith(s + "/") for s in sel):
                sel.append(p)
        units = []
        for p in sel:
            if source.below(p) == "":                 # the platform folder itself: take what is in it
                units += [self._unit(source, c, platform, sub) for c, _ in source.children(p)]
            else:
                units.append(self._unit(source, p, platform, sub))
        if not units:
            raise ValueError("先选要传的游戏")
        return Plan(source, platform, sub, units)

    @staticmethod
    def _unit(source, path, platform, sub):
        rel = source.below(path)
        files = [(f, dest_rel(platform, sub, source.below(f)), source.size[f]) for f in source.files_under(path)]
        return Unit(path, dest_rel(platform, sub, posixpath.dirname(rel)), sum(f[2] for f in files), files,
                    None, path in source.dirs)

    def plan_archive(self, item, platform, sub=""):
        """A plan that copies the archive file itself, not unpacked."""
        if item.is_dir:
            raise ValueError("文件夹不能当作压缩包整个传")
        if len(item.volumes) > 1:
            raise ValueError("分卷压缩包不能原样复制到掌机：请打开它，选要的游戏传输（会先解压）")
        platform, sub = clean_dest(platform, sub)
        d = dest_rel(platform, sub, "")
        return Plan(None, platform, sub, [Unit(item.name, d, item.size, [("", dest_rel(platform, sub, item.path.name),
                                                                           item.size)], item.path)])

    def check(self, dev, plan):
        """Fill plan.clashes: paths that are on the card already. Returns plan."""
        plan.clashes = sorted(existing_paths(dev, [r for r, _ in plan.dest_files]))
        plan.checked = True
        return plan

    # ---- running

    def run_transfer(self, dev, plan, skip, progress=None, cancel=None, log=None):
        """Extract (archives) to a temp folder, copy to the device, clean up. Returns the number of files copied.

        skip=True leaves out files that are on the card already. Raises Cancelled when cancel() says so."""
        log = log or (lambda m: None)
        cancel = cancel or (lambda: False)
        progress = progress or (lambda *a: None)
        units = plan.active(skip)
        if not units:
            return 0
        total = sum(u.size for u in units)
        free, _ = dev.free_space()
        if total > free - MARGIN:
            raise RuntimeError(f"游戏卡空间不够：需要 {_human(total)}，只剩 {_human(free)}")
        src = plan.source
        extract = [u for u in units if u.local is None and src is not None and not src.item.is_dir]
        tmp = None
        try:
            if extract:
                tmp = Path(self.settings["dest"]) / "library-tmp" / secrets.token_hex(6)
                tmp.mkdir(parents=True, exist_ok=True)
                need = sum(u.size for u in extract)
                if need > shutil.disk_usage(tmp).free - MARGIN:
                    raise RuntimeError(f"电脑硬盘空间不够：解压需要 {_human(need)}，"
                                       f"{tmp.drive or tmp.anchor} 只剩 {_human(shutil.disk_usage(tmp).free)}")
                out = tmp / "files"
                out.mkdir()
                self._extract(src.item, [u.inner for u in extract], need, out, tmp, progress, cancel)
                missing = [u.inner for u in extract if not (out.joinpath(*u.inner.split("/"))).exists()]
                if missing:
                    raise RuntimeError(f"解压后没有找到：{missing[0]}（文件名里可能有 Windows 不能用的符号）")
            groups = {}
            for u in units:
                if u.local is not None:
                    local = u.local
                elif src.item.is_dir:
                    local = src.item.path.joinpath(*u.inner.split("/"))
                else:
                    local = out.joinpath(*u.inner.split("/"))
                groups.setdefault(u.dest_dir, []).append((local, u))
            done = 0

            def shift(base):
                return lambda d, t, speed, name: progress(base + d, total, speed, "传输中 " + name)

            try:
                for dest, group in groups.items():
                    dev.upload([g[0] for g in group], dest, shift(done), cancel)
                    done += sum(g[1].size for g in group)
                    progress(done, total, 0, "传输中")
            except BaseException:
                # a half-copied transfer: remove what this run added (never files that were there before)
                gone = set(plan.clashes)
                try:
                    remove_on_card(dev, [f[1] for u in units for f in u.files if f[1] not in gone])
                except Exception as e:
                    log(f"没能清理掌机上传到一半的文件：{e}")
                raise
            return sum(len(u.files) for u in units)
        finally:
            if tmp:
                remove_tree(tmp)
            self.forget_marks()

    def _extract(self, item, inner, total, out, work, progress, cancel):
        if cancel():
            raise Cancelled()
        if self.exe:
            return self._extract_7z(item, inner, total, out, work, progress, cancel)
        if item.path.suffix.lower() == ".zip" and len(item.volumes) < 2:
            return self._extract_zip(item, inner, total, out, progress, cancel)
        raise RuntimeError(NEED_7Z)

    def _extract_7z(self, item, inner, total, out, work, progress, cancel):
        lst = work / "list.txt"
        lst.write_text("\n".join(p.replace("/", "\\") for p in inner) + "\n", encoding="utf-8")
        args = [self.exe, "x", str(item.path), "-o" + str(out), "-y", "-bsp1", "-bso0", "-sccUTF-8", "-scsUTF-8",
                "-spd", "-i@" + str(lst)]
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                creationflags=NO_WINDOW)
        state = {"pct": 0, "tail": ""}
        start = time.time()

        def reader():
            while True:
                chunk = proc.stdout.read1(512)
                if not chunk:
                    return
                text = chunk.decode("utf-8", errors="replace")
                state["tail"] = (state["tail"] + text)[-1500:]
                m = re.findall(r"(\d{1,3})%", text)
                if m:
                    state["pct"] = min(100, int(m[-1]))

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        last = -1
        try:
            while proc.poll() is None:
                if cancel():
                    proc.kill()
                    proc.wait()
                    raise Cancelled()
                if state["pct"] != last:
                    last = state["pct"]
                    done = total * last // 100
                    progress(done, total, done / max(time.time() - start, 0.001), "解压中 " + item.name)
                time.sleep(0.1)
        except BaseException:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            raise
        t.join(2)
        if proc.returncode != 0:
            lines = [l.strip() for l in re.sub(r"\s*\d{1,3}%\s*", "\n", state["tail"]).splitlines() if l.strip()]
            raise RuntimeError(f"解压失败（{item.name}）：{lines[-1] if lines else proc.returncode}")
        progress(total, total, total / max(time.time() - start, 0.001), "解压中 " + item.name)

    def _extract_zip(self, item, inner, total, out, progress, cancel):
        want = set(inner)
        done, start, last = 0, time.time(), 0.0
        base = out.resolve()
        with zipfile.ZipFile(item.path) as zf:
            for info in zf.infolist():
                name = _fix_zip_name(info).strip("/")
                if not any(name == w or name.startswith(w + "/") for w in want):
                    continue
                target = (out / Path(*name.split("/"))).resolve()
                if base not in target.parents and target != base:
                    raise RuntimeError(f"压缩包里的路径不安全：{name}")
                if _fix_zip_name(info).endswith("/"):
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as fi, open(target, "wb") as fo:
                    while chunk := fi.read(1 << 20):
                        if cancel():
                            raise Cancelled()
                        fo.write(chunk)
                        done += len(chunk)
                        now = time.time()
                        if now - last > 0.2:
                            last = now
                            progress(done, total, done / max(now - start, 0.001), "解压中 " + item.name)
        progress(total, total, total / max(time.time() - start, 0.001), "解压中 " + item.name)


def _human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def dest_choices(systems):
    """[(label, folder)] of handheld platform folders to pick from, the card root first."""
    pinned = (VIDEO_FOLDER, RPGM_FOLDER)
    head = [(ROOT_LABEL, "")] + [
        (system_for(systems, k).label, k) for k in pinned if k in systems or k == VIDEO_FOLDER
    ]
    rows = [(system_for(systems, k).label, k) for k in systems if k not in pinned]
    rows.sort(key=lambda r: r[1].lower())
    return head + rows

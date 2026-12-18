"""Per-game button mapping ("游戏键位"): which emulator a game uses and its mapping, templates, editing.

API used by the desktop tab and the phone page (all take a device and work over SSH/WiFi only):
  list_games(device, platform, systems)      -> [{"file", "title"}]
  describe(device, platform, file)           -> {emulator, supported, message, file, exists, rows, targets, templates, ...}
  apply_template(device, platform, file, id) -> describe() after the change
  save(device, platform, file, rows, options)-> describe() after the change
  reset(device, platform, file)              -> describe() after deleting the per-game file
Backends: keymap_retroarch (per-game remap), keymap_flycast, keymap_yabasanshiro (per-game files from gkd34,
one file for all Saturn games before), keymap_mupen64plus (per-game ini files, gkd34 and later only).
A row is {"id", "name", "target", "label"}: the handheld's button, what it does now (target id), its label.
Every write backs the old file up to /storage/gkd_backup/keymaps and refuses while a game is running.
"""
import json
import os
import posixpath
import re
import shlex
import secrets
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from . import gamelist, keymap_flycast, keymap_mupen64plus, keymap_retroarch, keymap_yabasanshiro
from . import keymap_base as base
from .keymap_base import KeymapError, need_wifi
from .settings import APP_DIR
from .systems import MEDIA_DIRS, NOT_GAMES, system_for

NEED_WIFI = base.NEED_WIFI
__all__ = ["NEED_WIFI", "KeymapError", "list_games", "describe", "apply_template", "save", "reset", "clear_cache",
           "set_platform_default", "template_list", "template_save", "template_rename", "template_delete"]
TEMPLATES_FILE = APP_DIR / "keymap_templates.json"      # the user's own templates (next to the exe when packaged)
KINDS = ("flycast-arcade", "flycast-dc", "retroarch", "yabasanshiro", "mupen64plus")
TARGET_RE = re.compile(r"^[A-Za-z0-9_+-]{0,40}$")
NAME_MAX = 30
DPAD_VALUES = ("", "0", "1", "2")

ES_SYSTEMS = ["/storage/.config/emulationstation/es_systems.cfg", "/usr/share/emulationstation/es_systems.cfg"]
SYSTEM_CFG = "/storage/.config/system/configs/system.cfg"
CORE_INFO = "/tmp/cores/{core}_libretro.info"
ROMS = "/storage/roms"
CONFIG_TTL, ES_TTL = 20, 300
CORE_DIRS = ["/storage/.config/retroarch/config", "/storage/remappings"]
CASE_FIXES = {"Neko Project II Kai": "Neko Project II kai"}
EMULATOR_NAMES = {"ppsspp": "PPSSPP", "mupen64plus": "Mupen64Plus", "yabasanshiro": "YabaSanshiro",
                  "drastic": "DraStic", "duckstation": "DuckStation", "melonds": "melonDS", "aethersx2": "AetherSX2",
                  "dolphin": "Dolphin", "flycast": "Flycast", "scummvm": "ScummVM", "openbor": "OpenBOR",
                  "moonlight": "Moonlight", "citra": "Citra", "vita3k": "Vita3K"}
_cache = {}
_lock = threading.Lock()


def clear_cache():
    with _lock:
        _cache.clear()


def _cached(device, name, ttl, load):
    key = (getattr(device, "label", ""), name)
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and (ttl is None or now - hit[0] < ttl):
            return hit[1]
    value = load()
    with _lock:
        _cache[key] = (now, value)
    return value


# ---------------------------------------------------------------- user templates

_tlock = threading.Lock()


def _read_templates():
    try:
        data = json.loads(TEMPLATES_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for r in data.get("templates", []) if isinstance(data, dict) else []:
        if isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("name"), str)                 and r.get("kind") in KINDS and isinstance(r.get("rows"), dict):
            r.setdefault("options", {})
            r.setdefault("updated", 0)
            out.append(r)
    return out


def _write_templates(records):
    tmp = TEMPLATES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"templates": records}, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, TEMPLATES_FILE)


def template_list(kind=None):
    """The user's templates (of one kind, or all)."""
    with _tlock:
        return [r for r in _read_templates() if kind is None or r["kind"] == kind]


def _clean_name(name):
    name = name.strip() if isinstance(name, str) else ""
    if not 1 <= len(name) <= NAME_MAX:
        raise KeymapError(f"模板名字要 1 到 {NAME_MAX} 个字")
    return name


def _clash(records, kind, name, skip=None):
    low = name.casefold()
    if any(r["kind"] == kind and r["id"] != skip and r["name"].casefold() == low for r in records):
        raise KeymapError("已经有同名的模板了，换一个名字")


def _clean_rows(rows):
    if isinstance(rows, list):
        if not all(isinstance(r, dict) for r in rows):
            raise KeymapError("设置不对")
        rows = {r.get("id"): r.get("target") for r in rows}
    if not isinstance(rows, dict) or len(rows) > 64:
        raise KeymapError("设置不对")
    out = {}
    for pid, target in rows.items():
        if pid not in base.PHYSICAL_NAME:
            raise KeymapError("按键不对")
        if not isinstance(target, str) or not TARGET_RE.match(target):
            raise KeymapError("设置不对")
        out[pid] = target
    return out


def _clean_options(kind, options):
    if options is None:
        return {}
    if not isinstance(options, dict):
        raise KeymapError("设置不对")
    out = {}
    for k, v in options.items():
        allowed = DPAD_VALUES if k == "analog_dpad" else keymap_retroarch.JOY_VALUES if k == "np2_joymode" else ()
        if kind != "retroarch" or v not in allowed:
            raise KeymapError("设置不对")
        out[k] = v
    return out


def template_save(kind, rows, options, name, id=None):
    """Create a template (id None) or overwrite the one with this id; returns the record."""
    if kind not in KINDS:
        raise KeymapError("设置不对")
    name = _clean_name(name)
    rows, options = _clean_rows(rows), _clean_options(kind, options)
    with _tlock:
        records = _read_templates()
        old = None
        if id is not None:
            old = next((r for r in records if r["id"] == id), None)
            if old is None:
                raise KeymapError("找不到这个模板")
            if old["kind"] != kind:
                raise KeymapError("设置不对")
        _clash(records, kind, name, skip=id)
        rec = {"id": id or "u" + secrets.token_hex(4), "name": name, "kind": kind, "rows": rows,
               "options": options, "updated": int(time.time())}
        if old is not None:
            records[records.index(old)] = rec
        else:
            while any(r["id"] == rec["id"] for r in records):
                rec["id"] = "u" + secrets.token_hex(4)
            records.append(rec)
        _write_templates(records)
    return rec


def template_rename(id, name):
    name = _clean_name(name)
    with _tlock:
        records = _read_templates()
        rec = next((r for r in records if r["id"] == id), None)
        if rec is None:
            raise KeymapError("找不到这个模板")
        _clash(records, rec["kind"], name, skip=id)
        rec["name"] = name
        rec["updated"] = int(time.time())
        _write_templates(records)
    return rec


def template_delete(id):
    with _tlock:
        records = _read_templates()
        rest = [r for r in records if r["id"] != id]
        if len(rest) == len(records):
            raise KeymapError("找不到这个模板")
        _write_templates(rest)


def _kind(g, module):
    if module is keymap_flycast:
        return "flycast-" + keymap_flycast.kind_of(g.platform)
    if module is keymap_yabasanshiro:
        return "yabasanshiro"
    if module is keymap_mupen64plus:
        return "mupen64plus"
    return "retroarch" if module is keymap_retroarch else ""


@dataclass
class Game:
    device: object
    platform: str
    file: str               # path below the platform folder
    title: str = ""
    emulator: str = ""
    core: str = ""
    corename: str = ""


# ---------------------------------------------------------------- which emulator

def _es_systems(device):
    def load():
        for path in ES_SYSTEMS:
            data = base.read_file(device, path)
            if data:
                break
        else:
            try:
                data = (APP_DIR / "data" / "es_systems.cfg").read_bytes()
            except OSError:
                return {}
        out = {}
        for s in ET.fromstring(data).findall("system"):
            name = s.findtext("name")
            folder = (s.findtext("path") or "").rstrip("/").rsplit("/", 1)[-1] or name
            emus = []
            for e in s.findall("emulators/emulator"):
                cores = [c.text.strip() for c in e.findall("cores/core") if c.text]
                default = next((c.text.strip() for c in e.findall("cores/core")
                                if c.get("default") == "true" and c.text), cores[0] if cores else "")
                emus.append((e.get("name"), cores, default))
            entry = {"name": name, "emulators": emus}
            out[name] = entry
            out.setdefault(folder, entry)
        return out
    return _cached(device, "es", ES_TTL, load)


def _system_cfg(device):
    """({system: {property: value}}, {(system, game file): {property: value}})"""
    def load():
        text = base.read_text(device, SYSTEM_CFG) or ""
        plain, per = {}, {}
        for line in text.split("\n"):
            m = re.match(r'^([\w\-]+)\["(.+)"\]\.([\w.\-]+)=(.*)$', line)
            if m:
                per.setdefault((m.group(1), m.group(2)), {})[m.group(3)] = m.group(4).strip()
                continue
            m = re.match(r"^([\w\-]+)\.([\w.\-]+)=(.*)$", line)
            if m:
                plain.setdefault(m.group(1), {})[m.group(2)] = m.group(3).strip()
        return plain, per
    return _cached(device, "system.cfg", CONFIG_TTL, load)


def which_emulator(device, platform, file):
    """(emulator name, core) for a game: its own setting, else the platform's, else the default."""
    es = _es_systems(device).get(platform)
    if not es or not es["emulators"]:
        return "", ""
    plain, per = _system_cfg(device)
    sysset = plain.get(platform, {})
    gameset = per.get((platform, posixpath.basename(file))) or per.get((platform, file)) or {}

    def owner(core):
        return next((n for n, cores, _ in es["emulators"] if core in cores), None)

    emu = gameset.get("emulator") or (owner(gameset["core"]) if gameset.get("core") else None) \
        or sysset.get("emulator") or (owner(sysset["core"]) if sysset.get("core") else None) \
        or es["emulators"][0][0]
    cores, default = next(((c, d) for n, c, d in es["emulators"] if n == emu), ([], ""))
    core = gameset.get("core") or (sysset.get("core") if sysset.get("core") in cores else "") or default
    return emu, core


def core_name(device, core):
    """The core's "corename" (the remap folder), read from its info file on the handheld."""
    def load():
        text = base.read_text(device, CORE_INFO.format(core=core))
        m = re.search(r'^\s*corename\s*=\s*"(.*)"', text or "", re.M)
        return _folder_case(device, m.group(1)) if m else ""
    return _cached(device, "core:" + core, None, load) or ""


def _folder_case(device, name):
    """RetroArch names the config and remap folders after the library name, which can differ from the info file
    only by letter case: use the spelling of an existing folder."""
    def load():
        out = device.run("ls -1 " + " ".join(CORE_DIRS) + " 2>/dev/null; true")
        return [line.strip() for line in out.splitlines() if line.strip()]
    for folder in _cached(device, "core-folders", CONFIG_TTL, load):
        if folder.casefold() == name.casefold():
            return folder
    return CASE_FIXES.get(name, name)


def _check(platform, file):
    bad = KeymapError("路径不对")
    if not isinstance(platform, str) or not platform or "/" in platform or platform in NOT_GAMES \
            or platform.startswith((".", "@")):
        raise bad
    if not isinstance(file, str) or not file or file.startswith("/") or "\\" in file \
            or any(p in ("", ".", "..") for p in file.split("/")) or any(ord(c) < 32 for c in file):
        raise bad


def _game(device, platform, file, title=""):
    _check(platform, file)
    need_wifi(device)
    emu, core = which_emulator(device, platform, file)
    g = Game(device, platform, file, title or posixpath.splitext(posixpath.basename(file))[0], emu, core)
    return g


def _backend(g):
    """(module, "") or (None, why not)."""
    if not g.emulator:
        return None, "这个平台暂时不支持设置键位"
    if g.emulator == "flycast" and g.platform in keymap_flycast.PLATFORMS:
        return keymap_flycast, ""
    if g.emulator == "retroarch":
        if not g.core:
            return None, "找不到这个游戏用的模拟器核心"
        g.corename = core_name(g.device, g.core)
        if not g.corename:
            return None, f"找不到模拟器核心 {g.core} 的信息，暂时不能设置键位"
        return keymap_retroarch, ""
    if g.emulator == "yabasanshiro" and g.platform in ("saturn",):
        return keymap_yabasanshiro, ""
    if g.emulator == "mupen64plus" and g.platform == "n64":
        return keymap_mupen64plus, ""
    name = EMULATOR_NAMES.get(g.emulator, g.emulator)
    return None, f"这个游戏用的是独立模拟器（{name}），暂时还不能设置键位，以后支持。"


def _wrap(g, module, why, data=None):
    out = {"title": g.title, "kind": _kind(g, module) if module else "", "platform": g.platform, "gamefile": g.file, "supported": module is not None,
           "message": why, "emulator": "", "file": "", "exists": False, "rows": [], "targets": [], "templates": [],
           "options": [], "warnings": []}
    if module is None:
        out["emulator"] = EMULATOR_NAMES.get(g.emulator, g.emulator) or "未知"
    if data:
        out.update(data)
        out["supported"] = module is not None and not data.get("message")
    return out


# ---------------------------------------------------------------- listing

def list_games(device, platform, systems=None, names=None):
    """[{"file": path below the platform folder, "title": display name}], sorted by title."""
    _check(platform, "x")
    need_wifi(device)
    exts = set()
    if systems is not None:
        exts = system_for(systems, platform).extensions
    skip = " -o ".join(f"-name '{m}'" for m in sorted(MEDIA_DIRS))
    root = f"{ROMS}/{platform}"
    out = device.run(f"find {shlex.quote(root)} -maxdepth 4 \\( {skip} -o -name '.*' \\) -prune -o -type f -print; true")
    if names is None:
        names = gamelist.names(device, platform)
    games = []
    for line in out.splitlines():
        if not line.startswith(root + "/"):
            continue
        rel = line[len(root) + 1:]
        name = posixpath.basename(rel)
        if name == "gamelist.xml" or "/." in "/" + rel:
            continue
        if exts and posixpath.splitext(name)[1].lower() not in exts:
            continue
        if not exts and posixpath.splitext(name)[1].lower() in (".srm", ".sav", ".mcd", ".state", ".xml", ".txt"):
            continue
        games.append({"file": rel, "title": names.get(rel) or posixpath.splitext(name)[0]})
    games.sort(key=lambda g: (g["title"].lower(), g["file"]))
    return games


# ---------------------------------------------------------------- api

def describe(device, platform, file, title="", systems=None):
    g = _game(device, platform, file, title)
    module, why = _backend(g)
    if module is None:
        return _wrap(g, None, why)
    return _wrap(g, module, "", module.describe(g, template_list(_kind(g, module))))


def apply_template(device, platform, file, tid, title=""):
    g = _game(device, platform, file, title)
    module, why = _backend(g)
    if module is None:
        raise KeymapError(why)
    base.need_idle(device)
    user = template_list(_kind(g, module))
    record = None
    if isinstance(tid, str) and tid.startswith("u"):
        record = next((r for r in user if r["id"] == tid), None)
        if record is None:
            raise KeymapError("找不到这个模板")
    return _wrap(g, module, "", module.apply_template(g, tid, record, user))


def save(device, platform, file, rows, options=None, title=""):
    g = _game(device, platform, file, title)
    module, why = _backend(g)
    if module is None:
        raise KeymapError(why)
    if not isinstance(rows, list) or len(rows) > 64 or not all(isinstance(r, dict) for r in rows):
        raise KeymapError("设置不对")
    base.need_idle(device)
    return _wrap(g, module, "", module.save(g, rows, options if isinstance(options, dict) else None,
                                                template_list(_kind(g, module))))


def set_platform_default(device, platform, file, tid, title=""):
    """Make a RetroArch template the default of the game's core (every game of the platform without its own file)."""
    g = _game(device, platform, file, title)
    module, why = _backend(g)
    if module is not keymap_retroarch:
        raise KeymapError(why or "这个游戏不是用 RetroArch 的")
    base.need_idle(device)
    return _wrap(g, module, "", module.set_core_default(g, tid, template_list(_kind(g, module))))


def reset(device, platform, file, title=""):
    g = _game(device, platform, file, title)
    module, why = _backend(g)
    if module is None:
        raise KeymapError(why)
    base.need_idle(device)
    return _wrap(g, module, "", module.reset(g, template_list(_kind(g, module))))

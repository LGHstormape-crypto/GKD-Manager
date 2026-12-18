"""Button mapping for Sega Saturn games in the standalone YabaSanshiro.

/storage/.config/yabasanshiro/keymapv2.json holds one entry per pad, keyed "<index>_<device name>_<guid>"; each entry
maps the Saturn keys (a b c x y z l r start select up down left right analogx ...) to {"id", "type", "value"}.
The emulator itself only reads that one file, so it is shared by every Saturn game.

From gkd34 start_yabasanshiro.sh also takes keymaps/<game file>.json: a whole keymapv2.json for one game, put in
place while that game runs (the shared file waits in keymapv2.shared.json, keymapv2.active names the game's file).
On such a system this module edits the game's own file; on older systems it edits the shared file.
Only the entries of the built-in pad (retrogame_joypad) are changed; entries of other pads stay as they are.
Start, Select (the emulator's menu button), the D-pad and the analog entries are fixed to the emulator's default.
"""
import json
import posixpath
import shlex
import xml.etree.ElementTree as ET

from . import keymap_base as base
from .keymap_base import KeymapError, row

CONFIG = "/storage/.config/yabasanshiro"
KEYMAP = CONFIG + "/keymapv2.json"
STASH = CONFIG + "/keymapv2.shared.json"
ACTIVE = CONFIG + "/keymapv2.active"
OWN_DIR = CONFIG + "/keymaps"
INPUT_CFG = CONFIG + "/input.cfg"
START_SCRIPT = "/usr/bin/start_yabasanshiro.sh"
PAD = "retrogame_joypad"
FALLBACK_GUID = "03009b4d4b4800000111000000010000"
SATURN = [("a", "A 键"), ("b", "B 键"), ("c", "C 键"), ("x", "X 键"), ("y", "Y 键"), ("z", "Z 键"),
          ("l", "L 扳机"), ("r", "R 扳机")]
SATURN_LABEL = dict(SATURN)
EDITABLE_NUMS = (0, 1, 2, 3, 4, 5, 6, 7, 11, 12)
# the editable rows, in base.PHYSICAL order
EDITABLE = [pid for pid in base.PHYSICAL_IDS if pid in {f"b{i}" for i in EDITABLE_NUMS}]
# physical button -> Saturn key, what the emulator generates without a keymap file
DEFAULT = {"b3": "a", "b0": "b", "b1": "c", "b2": "x", "b4": "y", "b5": "z", "b6": "l", "b7": "r"}
SIX = {"b0": "a", "b1": "b", "b5": "c", "b3": "x", "b2": "y", "b4": "z", "b6": "l", "b7": "r"}
FIXED = {"start": ("button", 9), "select": ("button", 8), "up": ("button", 13), "down": ("button", 14),
         "left": ("button", 15), "right": ("button", 16),
         "analogx": ("axis", 0), "analogy": ("axis", 1), "analogleft": ("axis", 4), "analogright": ("axis", 5)}
NONE_ENTRY = {"id": -1, "type": "", "value": -999}
SHARED_NOTE = "所有土星游戏共用这一套键位（系统更新到 gkd34 以后才能给单个游戏设键位）：改了以后每个土星游戏都会变。"
NO_OWN_NOTE = "这个游戏还没有专用键位，现在用的是所有土星游戏共用的键位。在这里保存或应用模板只改这个游戏。"
SHARED_CHANGED = "共用键位被改过（在没有专用键位的游戏里改键造成的），不是系统原始键位；可以用模板“共用键位恢复原始”改回。"
BROKEN = "土星键位文件损坏，可以点“恢复默认”重建"
SIX_ABOUT = "B、A、R1 是土星下排 A B C；Y、X、L1 是上排 X Y Z；L2、R2 是 L、R"
DEFAULT_ABOUT = "Y→A、B→B、A→C、X→X、L1→Y、R1→Z、L2→L、R2→R"
# a run of start_yabasanshiro.sh that never ended (power loss): the same steps as its gkd_keymap_restore
RESTORE = (f'own="$(cat {ACTIVE})"; '
           f'if [ -n "$own" ] && [ -e {KEYMAP} ] && ! cmp -s {KEYMAP} {STASH}; then cp -f {KEYMAP} "$own"; fi; '
           f'if [ -e {STASH} ]; then mv -f {STASH} {KEYMAP}; else rm -f {KEYMAP}; fi; rm -f {ACTIVE}; sync')


def targets():
    return [{"id": "", "label": "不用", "group": ""}] + \
           [{"id": k, "label": label, "group": "土星的按键"} for k, label in SATURN]


def _full(m):
    """A complete {editable physical id: target} from a partial one."""
    return {pid: m.get(pid, "") for pid in EDITABLE}


def _rows(m):
    return [row(pid, m[pid], SATURN_LABEL.get(m[pid], "不用")) for pid in EDITABLE]


def _entry_item(spec):
    typ, num = spec
    return {"id": num, "type": typ, "value": 1 if typ == "button" else 0}


def _entry(m):
    """The pad entry a mapping gives."""
    out = {}
    for key, _ in SATURN:
        pid = next((p for p in EDITABLE if m.get(p) == key), None)
        out[key] = {"id": int(pid[1:]), "type": "button", "value": 1} if pid else dict(NONE_ENTRY)
    for key, spec in FIXED.items():
        out[key] = _entry_item(spec)
    return out


def own_path(game):
    """The game's own file: start_yabasanshiro.sh names it after the game file without its folders."""
    return posixpath.join(OWN_DIR, posixpath.basename(game.file) + ".json")


def _load(game, path):
    """The file as a dict, or None when it is missing."""
    text = base.read_text(game.device, path)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        raise KeymapError(BROKEN)
    if not isinstance(data, dict):
        raise KeymapError(BROKEN)
    return data


def _pad_keys(data):
    return sorted(k for k in data if f"_{PAD}_" in k) if data else []


def _read(data):
    """(has a built-in pad entry, {editable physical id: target}, [warnings]) of a keymap file's contents."""
    keys = _pad_keys(data)
    if not keys or not isinstance(data[keys[0]], dict):
        return False, _full(DEFAULT), []
    entry = data[keys[0]]
    m, warns = {}, []
    for key, label in SATURN:
        v = entry.get(key)
        num = v.get("id") if isinstance(v, dict) else None
        if num is None or num == -1:
            continue
        if v.get("type") == "button" and isinstance(num, int) and f"b{num}" in EDITABLE:
            pid = f"b{num}"
            if pid in m:
                warns.append(f"机身 {base.PHYSICAL_NAME[pid]} 同时对应土星的 {SATURN_LABEL[m[pid]]}和{label}"
                             f"（在游戏里改键造成的）：这里只显示 {SATURN_LABEL[m[pid]]}，"
                             f"{label}要另外选一个机身键，否则保存后它就没有键了")
            else:
                m[pid] = key
        else:
            warns.append(f"土星的 {label} 现在用的是不能在这里改的按键，保存后会变成没有对应的机身键")
    return True, _full(m), warns


def _guid(game):
    text = base.read_text(game.device, INPUT_CFG)
    if text:
        try:
            for c in ET.fromstring(text.encode("utf-8")).iter("inputConfig"):
                if c.get("deviceName") == PAD and c.get("deviceGUID"):
                    return c.get("deviceGUID")
        except ET.ParseError:
            pass
    return FALLBACK_GUID


def _check(m):
    valid = {t["id"] for t in targets()}
    seen = set()
    for pid, t in m.items():
        if t not in valid:
            raise KeymapError("目标不对")
        if t:
            if t in seen:
                raise KeymapError(f"土星的每个按键只能对应一个机身键：{SATURN_LABEL[t]} 选了两次")
            seen.add(t)


def _write(game, path, data, m):
    """Write the file at path: data (other pads, player1/2 ...) with the built-in pad entries set to m."""
    m = _full(m)
    _check(m)
    data = json.loads(json.dumps(data)) if data else {}
    entry = _entry(m)
    keys = _pad_keys(data)
    if not keys:
        keys = [f"0_{PAD}_{_guid(game)}"]
    for k in keys:
        data[k] = json.loads(json.dumps(entry))
    base.write_file(game.device, path, json.dumps(data, indent=2, sort_keys=True) + "\n")


class State:
    """What the handheld has for one Saturn game, read once."""

    def __init__(self, game):
        self.game = game
        q = shlex.quote
        out = game.device.run(f"grep -q keymapv2.active {q(START_SCRIPT)} 2>/dev/null && echo per; "
                              f"[ -e {q(ACTIVE)} ] && echo active; true").split()
        self.per_game = "per" in out
        active = "active" in out
        if active and not game.device.game_running():
            game.device.run(RESTORE)          # left by a game that never ended: undo it first
            active = False
        # while a game with its own file runs, the shared file waits in the stash
        self.shared_path = STASH if active else KEYMAP
        self.shared = _load(game, self.shared_path)
        self.shared_has, self.shared_map, self.shared_warns = _read(self.shared)
        self.path = own_path(game) if self.per_game else None
        self.own = _load(game, self.path) if self.per_game else None

    @property
    def exists(self):
        return self.own is not None if self.per_game else self.shared_has

    def current(self):
        """({physical id: target}, [warnings]) the game plays with now."""
        if self.own is not None:
            _, m, warns = _read(self.own)
            return m, warns
        return self.shared_map, self.shared_warns

    def shared_changed(self):
        return self.shared_map != _full(DEFAULT)

    def write_own(self, m):
        _write(self.game, self.path, self.own if self.own is not None else self.shared, m)

    def write_shared(self, m):
        _write(self.game, KEYMAP, self.shared, m)


def _lines(m, current):
    return [f"{base.PHYSICAL_NAME[pid]} → {SATURN_LABEL.get(m[pid], '不用')}" for pid in EDITABLE
            if m[pid] != current[pid]]


def _user_map(record):
    m = _full(DEFAULT)
    for pid, t in (record.get("rows") or {}).items():
        if pid in EDITABLE and t in {x["id"] for x in targets()}:
            m[pid] = t
    return _unique(m)


def _unique(m):
    """A mapping where each Saturn key is used once (the later row loses a repeated one)."""
    seen = set()
    for pid in EDITABLE:
        t = m[pid]
        if t and t in seen:
            m[pid] = ""
        elif t:
            seen.add(t)
    return m


def _templates(st):
    """[(id, name, about, mapping, preview)] offered now."""
    cur, _ = st.current()
    if not st.per_game:
        out = [("default", "默认（系统原始键位）", DEFAULT_ABOUT, _full(DEFAULT)),
               ("six", "六键（下排 A B C）", SIX_ABOUT, _full(SIX))]
        return [(tid, n, a, m, _lines(m, cur) or ["现在用的就是这套键位"]) for tid, n, a, m in out]
    shared = st.shared_map
    if st.own is not None:
        pre = ["删除这个游戏专用的键位文件，改用共用键位"] + _lines(shared, cur)
    else:
        pre = ["现在用的就是共用键位"]
    out = [("default", "共用键位", "不用专用键位，和其他土星游戏一样", shared, pre)]
    if st.shared_changed():
        m = _full(DEFAULT)
        out.append(("original", "系统原始键位", DEFAULT_ABOUT, m, _lines(m, cur) or ["现在用的就是这套键位"]))
    m = _full(SIX)
    out.append(("six", "六键（下排 A B C）", SIX_ABOUT, m, _lines(m, cur) or ["现在用的就是这套键位"]))
    if st.shared_changed():
        out.append(("shared-reset", "共用键位恢复原始", "把共用键位改回系统原始键位（不改这个游戏的专用键位）",
                    _full(DEFAULT), ["所有没有专用键位的土星游戏都会变："] + _lines(_full(DEFAULT), shared)))
    return out


def describe(game, user=()):
    st = State(game)
    cur, warns = st.current()
    if st.per_game:
        notes = ([] if st.own is not None else [NO_OWN_NOTE]) + ([SHARED_CHANGED] if st.shared_changed() else [])
    else:
        notes = [SHARED_NOTE]
    out = {"emulator": "YabaSanshiro 独立版", "supported": True, "file": st.path or KEYMAP, "exists": st.exists,
           "shared": not st.per_game, "rows": _rows(cur), "targets": targets(), "options": [],
           "warnings": notes + warns, "templates": [], "message": ""}
    if cur["b4"] != DEFAULT["b4"] and cur["b4"] != "":
        out["warnings"].append(base.HOTKEY_NOTE)
    for tid, name, about, m, preview in _templates(st):
        out["templates"].append({"id": tid, "name": name, "about": about, "preview": preview,
                                 "rows": _rows(m), "options": {}})
    default = _full(DEFAULT)
    for rec in user:
        m = _user_map(rec)
        preview = _lines(m, default) or ["和默认键位一样"]
        if m["b4"] != DEFAULT["b4"] and m["b4"] != "":
            preview.append(base.HOTKEY_NOTE)
        out["templates"].append({"id": rec["id"], "name": rec["name"], "about": "我的模板", "mine": True,
                                 "preview": preview, "rows": _rows(m), "options": {}})
    return out


def _put(st, m):
    """Write a whole mapping where this system keeps the game's mapping."""
    if st.per_game:
        st.write_own(m)
    else:
        st.write_shared(m)


def apply_template(game, tid, record=None, user=()):
    st = State(game)
    if record is not None:
        _put(st, _user_map(record))
        return describe(game, user)
    offered = {t[0]: t[3] for t in _templates(st)}
    if tid not in offered:
        raise KeymapError("没有这个模板")
    if tid == "default" and st.per_game:
        return reset(game, user)
    if tid == "shared-reset":
        st.write_shared(_full(DEFAULT))
    else:
        _put(st, offered[tid])
    return describe(game, user)


def save(game, rows, options=None, user=()):
    st = State(game)
    m, _ = st.current()
    m = dict(m)
    for r in rows:
        pid, t = r.get("id"), r.get("target")
        if pid not in base.PHYSICAL_NAME:
            raise KeymapError("按键不对")
        if not isinstance(t, str):
            raise KeymapError("设置不对")
        if pid not in EDITABLE:
            raise KeymapError("这个键不能改")
        m[pid] = t
    _put(st, m)
    return describe(game, user)


def reset(game, user=()):
    st = State(game)
    if st.per_game:
        base.remove_file(game.device, st.path)
    else:
        st.write_shared(_full(DEFAULT))
    return describe(game, user)

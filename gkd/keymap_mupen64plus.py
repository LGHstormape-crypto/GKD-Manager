"""Button mapping for N64 games in the standalone Mupen64Plus.

start_mupen64plus.sh copies an input auto-config ini to /tmp/mupen64plus/InputAutoCfg.ini for every game: the system
file default.ini, or /storage/.config/mupen64plus/custominput.ini when the EmulationStation setting
input_configuration is "custom". From gkd34 it also takes keymaps/<game file>.ini when that file exists and is not empty.
This module writes the game's own file: the shared ini with the section of the built-in pad (retrogame_joypad) changed;
every other section and line stays as it is. The stick (X Axis, Y Axis), the pak switches and the other settings of
the section are fixed. The plugin reads at most one button(n) and one axis(n+/n-) per N64 key.
"""
import posixpath
import re
import shlex

from . import keymap_base as base
from .keymap_base import KeymapError, row

CONFIG = "/storage/.config/mupen64plus"
OWN_DIR = CONFIG + "/keymaps"
CUSTOM = CONFIG + "/custominput.ini"
SYSTEM_INI = "/usr/local/share/mupen64plus/default.ini"
START_SCRIPT = "/usr/bin/start_mupen64plus.sh"
SECTION = "retrogame_joypad"
NEED_UPDATE = "N64 的键位要系统更新到 gkd34 以后才能设置"
NO_OWN_NOTE = "这个游戏还没有专用键位，现在用的是所有 N64 游戏共用的键位。在这里保存或应用模板只改这个游戏。"
N64 = [("a", "A Button", "A 键"), ("b", "B Button", "B 键"), ("z", "Z Trig", "Z 扳机"), ("l", "L Trig", "L 键"),
       ("r", "R Trig", "R 键"), ("start", "Start", "Start"),
       ("cu", "C Button U", "C 上"), ("cd", "C Button D", "C 下"), ("cl", "C Button L", "C 左"),
       ("cr", "C Button R", "C 右"),
       ("du", "DPad U", "十字键 上"), ("dd", "DPad D", "十字键 下"), ("dl", "DPad L", "十字键 左"),
       ("dr", "DPad R", "十字键 右")]
N64_LABEL = {k: label for k, _, label in N64}
N64_KEY = {k: key for k, key, _ in N64}
KEY_ID = {key: k for k, key, _ in N64}
EDITABLE_BUTTONS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 14, 15, 16)
EDITABLE_AXES = ("a2-", "a2+", "a3-", "a3+")
# the editable rows, in base.PHYSICAL order
EDITABLE = [pid for pid in base.PHYSICAL_IDS if pid in {f"b{i}" for i in EDITABLE_BUTTONS} or pid in EDITABLE_AXES]
# the system default mapping
DEFAULT = {"b0": "a", "b3": "b", "b6": "z", "b5": "r", "b4": "l", "b9": "start", "b13": "du", "b14": "dd",
           "b15": "dl", "b16": "dr", "a2+": "cr", "a2-": "cl", "a3+": "cd", "a3-": "cu"}
ZR = dict(DEFAULT, b5="z", b7="r", b6="")
DEFAULT_SECTION = """[retrogame_joypad]
plugged = True
mouse = False
AnalogDeadzone = 0,0
AnalogPeak = 32768,32768
DPad R = button(16)
DPad L = button(15)
DPad D = button(14)
DPad U = button(13)
Start = button(9)
Z Trig = button(6)
B Button = button(3)
A Button = button(0)
C Button R = axis(2+)
C Button L = axis(2-)
C Button D = axis(3+)
C Button U = axis(3-)
R Trig = button(5)
L Trig = button(4)
Mempak switch =
Rumblepak switch =
# Analog axis configuration mappings
X Axis = axis(0-,0+)
Y Axis = axis(1-,1+)
"""
LINE_RE = re.compile(r"^([^=;#\[\s][^=]*?)\s*=\s*(.*?)\s*$")
BUTTON_RE = re.compile(r"button\((\d+)\)")
AXIS_RE = re.compile(r"axis\((\d+)([+-])\)")


def targets():
    return [{"id": "", "label": "不用", "group": ""}] + \
           [{"id": k, "label": label, "group": "N64 的按键"} for k, _, label in N64]


def _full(m):
    """A complete {editable physical id: target} from a partial one."""
    return {pid: m.get(pid, "") for pid in EDITABLE}


def _rows(m):
    return [row(pid, m[pid], N64_LABEL.get(m[pid], "不用")) for pid in EDITABLE]


def _kind(pid):
    return "button" if pid.startswith("b") else "axis"


def _section_range(lines):
    """(first line after the header, end) of the built-in pad's section, or None."""
    start = next((i for i, ln in enumerate(lines) if ln.strip() == f"[{SECTION}]"), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].strip().startswith("[")), len(lines))
    return start + 1, end


def _parse_value(value):
    """([editable physical ids], ok) of a key's value: at most one button and one axis can be edited here."""
    value = value.strip()
    buttons = BUTTON_RE.findall(value)
    axes = AXIS_RE.findall(value)
    rest = AXIS_RE.sub("", BUTTON_RE.sub("", value)).strip()
    pids = []
    ok = not rest
    for n in buttons[:1]:
        if int(n) in EDITABLE_BUTTONS:
            pids.append(f"b{n}")
        else:
            ok = False
    for n, sign in axes[:1]:
        if f"a{n}{sign}" in EDITABLE_AXES:
            pids.append(f"a{n}{sign}")
        else:
            ok = False
    return pids, ok, len(buttons) > 1 or len(axes) > 1


def _read(text):
    """(has the pad's section, {editable physical id: target}, [warnings]) of an ini file's contents."""
    lines = text.split("\n") if text else []
    rng = _section_range(lines)
    if rng is None:
        return False, _full(DEFAULT), []
    values = {}
    for ln in lines[rng[0]:rng[1]]:
        mt = LINE_RE.match(ln)
        if mt and mt.group(1) in KEY_ID:
            values.setdefault(KEY_ID[mt.group(1)], mt.group(2))
    m, warns = {}, []
    for k, _, label in N64:
        if k not in values:
            continue
        pids, ok, many = _parse_value(values[k])
        if not ok:
            warns.append(f"N64 的 {label} 现在用的是不能在这里改的按键，保存后会变成没有对应的机身键")
        if many:
            warns.append(f"N64 的 {label} 原来对应了多个同类的按键，这里只显示第一个，保存后其余的会去掉")
        for pid in pids:
            if pid in m:
                warns.append(f"机身 {base.PHYSICAL_NAME[pid]} 同时对应 N64 的 {N64_LABEL[m[pid]]}和{label}："
                             f"这里只显示 {N64_LABEL[m[pid]]}，{label}要另外选一个机身键，否则保存后它就没有键了")
            else:
                m[pid] = k
    return True, _full(m), warns


def _check(m):
    valid = {t["id"] for t in targets()}
    count = {}
    for pid, t in m.items():
        if t not in valid:
            raise KeymapError("目标不对")
        if t:
            n = count[(t, _kind(pid))] = count.get((t, _kind(pid)), 0) + 1
            if n > 1:
                what = "按键" if _kind(pid) == "button" else "摇杆方向"
                raise KeymapError(f"N64 的每个键最多对应一个机身按键和一个摇杆方向：{N64_LABEL[t]} 选了两个{what}")


def _value(m, key):
    srcs = [pid for pid in EDITABLE if m.get(pid) == key]
    srcs.sort(key=lambda p: _kind(p) != "button")
    return " ".join(f"button({p[1:]})" if _kind(p) == "button" else f"axis({p[1:]})" for p in srcs)


def _apply(text, m):
    """The ini text with the pad's N64 key lines set to the mapping m; all other lines are kept."""
    if _section_range(text.split("\n")) is None:
        text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + DEFAULT_SECTION
    lines = text.split("\n")
    first, end = _section_range(lines)
    done = set()
    for i in range(first, end):
        mt = LINE_RE.match(lines[i])
        if mt and mt.group(1) in KEY_ID:
            k = KEY_ID[mt.group(1)]
            lines[i] = f"{N64_KEY[k]} = {_value(m, k)}"
            done.add(k)
    at = end
    while at > first and not lines[at - 1].strip():
        at -= 1
    lines[at:at] = [f"{key} = {_value(m, k)}" for k, key, _ in N64 if k not in done]
    return "\n".join(lines)


def own_path(game):
    """The game's own file: start_mupen64plus.sh names it after the game file without its folders."""
    return posixpath.join(OWN_DIR, posixpath.basename(game.file) + ".ini")


def _uses_custom(game):
    from . import keymap
    plain, per = keymap._system_cfg(game.device)
    mine = per.get(("n64", posixpath.basename(game.file))) or per.get(("n64", game.file)) or {}
    value = mine.get("input_configuration") or plain.get("n64", {}).get("input_configuration")
    return value == "custom"


class State:
    """What the handheld has for one N64 game, read once."""

    def __init__(self, game):
        self.game = game
        out = game.device.run(f"grep -qF mupen64plus/keymaps {shlex.quote(START_SCRIPT)} 2>/dev/null && echo per; true")
        self.supported = "per" in out.split()
        self.path = own_path(game)
        self.own = self.shared_text = None
        self.shared_has, self.shared_map, self.shared_warns = False, _full(DEFAULT), []
        if not self.supported:
            return
        text = base.read_text(game.device, CUSTOM) if _uses_custom(game) else None
        if text is None:
            text = base.read_text(game.device, SYSTEM_INI) or ""
        self.shared_text = text
        self.shared_has, self.shared_map, self.shared_warns = _read(text)
        self.own = base.read_text(game.device, self.path)

    @property
    def exists(self):
        return self.own is not None

    def current(self):
        """({physical id: target}, [warnings]) the game plays with now."""
        if self.own is not None:
            _, m, warns = _read(self.own)
            return m, warns
        return self.shared_map, self.shared_warns

    def write_own(self, m):
        m = _full(m)
        _check(m)
        text = self.own if self.own is not None else self.shared_text
        base.write_file(self.game.device, self.path, _apply(text, m))


def _need(st):
    if not st.supported:
        raise KeymapError(NEED_UPDATE)


def _lines(m, current):
    return [f"{base.PHYSICAL_NAME[pid]} → {N64_LABEL.get(m[pid], '不用')}" for pid in EDITABLE
            if m[pid] != current[pid]]


def _unique(m):
    """A mapping where each N64 key has one button and one stick direction (the later row loses a repeat)."""
    seen = set()
    for pid in EDITABLE:
        t = m[pid]
        if t and (t, _kind(pid)) in seen:
            m[pid] = ""
        elif t:
            seen.add((t, _kind(pid)))
    return m


def _user_map(record):
    m = _full(DEFAULT)
    valid = {x["id"] for x in targets()}
    for pid, t in (record.get("rows") or {}).items():
        if pid in EDITABLE and t in valid:
            m[pid] = t
    return _unique(m)


def _templates(st):
    """[(id, name, about, mapping, preview)] offered now."""
    cur, _ = st.current()
    if st.own is not None:
        pre = ["删除这个游戏专用的键位文件，改用共用键位"] + _lines(st.shared_map, cur)
    else:
        pre = ["现在用的就是共用键位"]
    m = _full(ZR)
    return [("default", "共用键位", "不用专用键位，和其他 N64 游戏一样", st.shared_map, pre),
            ("zr", "Z 在 R1、R 在 R2", "Z 扳机放到 R1，R 键放到 R2，L2 不用", m,
             _lines(m, cur) or ["现在用的就是这套键位"])]


def describe(game, user=()):
    st = State(game)
    out = {"emulator": "Mupen64Plus 独立版", "supported": True, "file": st.path, "exists": st.exists,
           "shared": False, "rows": [], "targets": [], "options": [], "warnings": [], "templates": [], "message": ""}
    if not st.supported:
        out["message"] = NEED_UPDATE
        return out
    cur, warns = st.current()
    out["rows"] = _rows(cur)
    out["targets"] = targets()
    out["warnings"] = ([] if st.own is not None else [NO_OWN_NOTE]) + warns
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


def apply_template(game, tid, record=None, user=()):
    st = State(game)
    _need(st)
    if record is not None:
        st.write_own(_user_map(record))
        return describe(game, user)
    offered = {t[0]: t[3] for t in _templates(st)}
    if tid not in offered:
        raise KeymapError("没有这个模板")
    if tid == "default":
        return reset(game, user)
    st.write_own(offered[tid])
    return describe(game, user)


def save(game, rows, options=None, user=()):
    st = State(game)
    _need(st)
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
    st.write_own(m)
    return describe(game, user)


def reset(game, user=()):
    st = State(game)
    _need(st)
    base.remove_file(game.device, st.path)
    return describe(game, user)

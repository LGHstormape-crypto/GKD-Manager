"""Button mapping for the standalone Flycast (Dreamcast, NAOMI, NAOMI 2, Atomiswave).

Every game may have its own file in /storage/.config/flycast/mappings (SDL_retrogame_joypad_<gameId>[_arcade].cfg).
Without one Flycast uses SDL_retrogame_joypad[_arcade].cfg, which this module never changes. The [combo]
(hotkeys) and [emulator] blocks of a per-game file are always copied from that default file.
"""
import json
import posixpath
import re
import threading

from . import keymap_base as base
from .keymap_base import KeymapError, PHYSICAL, PHYSICAL_IDS, row
from .settings import APP_DIR

DATA = APP_DIR / "data" / "flycast_arcade_inputs.json"
CACHE_FILE = APP_DIR / "keymap_cache.json"      # game ids found by reading the game files (they never change)
MAPS = "/storage/.config/flycast/mappings"
GAMEIDS = "/storage/.config/flycast/gameids.txt"
ROMS = "/storage/roms"
PLATFORMS = {"dreamcast": "dc", "naomi": "arcade", "naomi2": "arcade", "atomiswave": "arcade"}
UNKNOWN_ID = "这个游戏要先在掌机上启动一次才能设置键位（系统更新到 gkd28 以后）"
SECTION_ORDER = ["analog", "combo", "digital", "emulator"]
ARCADE_NAMES = {"btn_a": "按钮 1", "btn_b": "按钮 2", "btn_c": "按钮 3", "btn_x": "按钮 4", "btn_y": "按钮 5",
                "btn_z": "按钮 6", "btn_dpad2_left": "按钮 7", "btn_dpad2_right": "按钮 8", "btn_d": "投币",
                "btn_start": "开始", "btn_dpad1_up": "方向 上", "btn_dpad1_down": "方向 下",
                "btn_dpad1_left": "方向 左", "btn_dpad1_right": "方向 右", "btn_dpad2_down": "测试键",
                "btn_dpad2_up": "服务键", "btn_trigger_right": "右踏板（油门）", "btn_trigger_left": "左踏板（刹车）",
                "btn_analog_left": "摇杆 向左", "btn_analog_right": "摇杆 向右", "btn_analog_up": "摇杆 向上",
                "btn_analog_down": "摇杆 向下", "axis2_left": "第二摇杆 向左", "axis2_right": "第二摇杆 向右",
                "axis2_up": "第二摇杆 向上", "axis2_down": "第二摇杆 向下", "btn_menu": "Flycast 菜单",
                "btn_escape": "退出游戏"}
DC_NAMES = {"btn_a": "A 键", "btn_b": "B 键", "btn_x": "X 键", "btn_y": "Y 键", "btn_trigger_left": "L 扳机",
            "btn_trigger_right": "R 扳机", "btn_dpad1_up": "十字键 上", "btn_dpad1_down": "十字键 下",
            "btn_dpad1_left": "十字键 左", "btn_dpad1_right": "十字键 右", "btn_analog_left": "摇杆 向左",
            "btn_analog_right": "摇杆 向右", "btn_analog_up": "摇杆 向上", "btn_analog_down": "摇杆 向下",
            "btn_start": "Start", "btn_menu": "Flycast 菜单", "btn_trigger2_left": "L2（备用扳机）",
            "btn_trigger2_right": "R2（备用扳机）", "btn_c": "C 键（DC 手柄没有）", "btn_z": "Z 键（DC 手柄没有）",
            "axis2_left": "第二摇杆 向左", "axis2_right": "第二摇杆 向右", "axis2_up": "第二摇杆 向上",
            "axis2_down": "第二摇杆 向下", "btn_escape": "退出游戏"}
DC_TARGETS = ["btn_a", "btn_b", "btn_x", "btn_y", "btn_trigger_left", "btn_trigger_right", "btn_analog_left",
              "btn_analog_right", "btn_analog_up", "btn_analog_down", "btn_dpad1_up", "btn_dpad1_down",
              "btn_dpad1_left", "btn_dpad1_right", "btn_start", "btn_menu"]
ARCADE_GENERIC = ["btn_a", "btn_b", "btn_c", "btn_x", "btn_y", "btn_z", "btn_d", "btn_start", "btn_dpad1_up",
                  "btn_dpad1_down", "btn_dpad1_left", "btn_dpad1_right", "btn_trigger_right", "btn_trigger_left",
                  "btn_analog_left", "btn_analog_right", "btn_analog_up", "btn_analog_down", "axis2_left",
                  "axis2_right", "axis2_up", "axis2_down", "btn_dpad2_down", "btn_dpad2_up", "btn_menu"]

# ---------------------------------------------------------------- names

ZH_PHRASES = [
    ("STEERING WHEEL", "方向盘"), ("HANDLE BAR", "车把"), ("HANDLEBAR", "车把"), ("HANDLE", "方向盘"),
    ("STEERING", "方向盘"), ("STEER", "方向盘"), ("WHEEL", "方向盘"), ("ACCELERATOR", "油门"), ("ACCEL", "油门"),
    ("GAS PEDAL", "油门"), ("GAS", "油门"), ("THROTTLE LEVER", "油门杆"), ("THROTTLE", "油门"),
    ("THRUST LEVER", "推力杆"), ("BRAKE PEDAL", "刹车"), ("FRONT BRAKE", "前刹"), ("REAR BRAKE", "后刹"),
    ("BRAKE", "刹车"), ("SHIFT L/H", "换挡（高/低）"), ("SHIFT R", "倒挡"), ("SHIFT", "换挡"), ("VIEW CHANGE", "切换视角"), ("VIEW", "视角"), ("HORN", "喇叭"),
    ("START", "开始"), ("COIN", "投币"), ("TEST", "测试"), ("SERVICE", "服务"), ("DRIVE GEAR", "前进挡"),
    ("REVERSE GEAR", "倒挡"), ("REVERSE", "倒挡"), ("GEAR UP", "升挡"), ("GEAR DOWN", "降挡"), ("GEAR", "挡位"),
    ("LIGHT PUNCH", "轻拳"), ("MEDIUM PUNCH", "中拳"), ("HEAVY PUNCH", "重拳"), ("STRONG PUNCH", "强拳"),
    ("LIGHT KICK", "轻脚"), ("MEDIUM KICK", "中脚"), ("HEAVY KICK", "重脚"), ("STRONG KICK", "强脚"),
    ("LIGHT ATTACK", "轻攻击"), ("HEAVY ATTACK", "重攻击"), ("WEAK ATTACK", "弱攻击"),
    ("MEDIUM ATTACK", "中攻击"), ("STRONG ATTACK", "强攻击"), ("LIGHT SLASH", "轻斩"), ("MEDIUM SLASH", "中斩"),
    ("STRONG SLASH", "重斩"), ("PUNCH", "拳"), ("KICK", "踢"), ("GUARD", "防御"), ("ATTACK", "攻击"),
    ("SHOT", "射击"), ("SHOOT", "射击"), ("FIRE", "开火"), ("TRIGGER", "扳机"), ("BOMB", "炸弹"), ("JUMP", "跳跃"),
    ("SPECIAL", "必杀"), ("SWORD", "剑"), ("SHIELD", "盾"), ("LASER", "激光"), ("SPEED", "速度"),
    ("BOOST", "加速"), ("DODGE", "闪避"), ("SWAP", "换人"), ("ASSIST", "支援"), ("THROW", "投技"),
    ("GRAPPLE", "抓取"), ("SUPPORT", "支援"), ("CHARGE", "蓄力"), ("BLADE", "刀"), ("HOLD", "抓住"),
    ("MOVE", "移动"), ("TARGET", "锁定"), ("BUTTON", "按钮"), ("LEFT", "左"), ("RIGHT", "右"), ("UP", "上"),
    ("DOWN", "下"), ("PEDAL", "踏板"), ("LEVER", "拉杆"), ("RUDDER", "方向舵"), ("ELEVATOR", "升降舵"),
    ("AILERON", "副翼"), ("ROLL", "翻滚"), ("PITCH", "俯仰"), ("YAW", "偏航"), ("SELECT", "选择"),
    ("ENTER", "确定"), ("RELOAD", "换弹"), ("LURE", "鱼饵"), ("CAST", "抛竿"), ("REEL SPEED", "收线速度"),
    ("ZOOM IN", "放大"), ("ZOOM OUT", "缩小"), ("PASS", "传球"), ("LONG PASS", "长传"), ("SHORT PASS", "短传"),
    ("SMASH", "扣杀"), ("ROTATE", "旋转"), ("SLASH", "斩"), ("TURBO", "连发"), ("TRIGGER", "扳机"),
]
_ZH = [(re.compile(r"(?<![A-Za-z])" + re.escape(en) + r"(?![A-Za-z])", re.I), zh)
       for en, zh in sorted(ZH_PHRASES, key=lambda p: -len(p[0]))]


def zh_name(name):
    """Chinese for the common arcade control names; anything unknown stays as the game writes it."""
    out = name.strip()
    hits = 0
    for rx, zh in _ZH:
        out, n = rx.subn(zh, out)
        hits += n
    return out if hits else name.strip()


# ---------------------------------------------------------------- the mapping file

def _entry(line):
    m = re.match(r"\s*bind\d+\s*=\s*([^:]+):([^:\s]+)(?::(.*))?$", line)
    return [m.group(1).strip(), m.group(2), m.group(3)] if m else None


class FlycastMap:
    """A mapping file. [analog] and [digital] are lists of [code, key, extra]; other blocks stay as raw lines."""

    def __init__(self, sections=None):
        self.sections = sections or []

    @classmethod
    def parse(cls, text):
        sections, cur = [], None
        for line in text.replace("\r\n", "\n").split("\n"):
            s = line.strip()
            if not s:
                continue
            if s.startswith("[") and s.endswith("]"):
                cur = [s[1:-1], []]
                sections.append(cur)
            elif cur is not None:
                if cur[0] in ("analog", "digital"):
                    e = _entry(s)
                    cur[1].append(e if e else s)
                else:
                    cur[1].append(s)
        return cls(sections)

    def copy(self):
        return FlycastMap([[n, [list(i) if isinstance(i, list) else i for i in items]] for n, items in self.sections])

    def to_text(self):
        blocks = []
        for name, items in self.sections:
            lines, n = [], 0
            for item in items:
                if isinstance(item, list):
                    code, key, extra = item
                    lines.append(f"bind{n} = {code}:{key}" + (f":{extra}" if extra is not None else ""))
                    n += 1
                else:
                    lines.append(item)
            blocks.append("\n".join([f"[{name}]"] + lines))
        return "\n\n".join(blocks) + "\n"

    def block(self, name):
        for n, items in self.sections:
            if n == name:
                return items
        return None

    def _create(self, name):
        items = []
        pos = len(self.sections)
        rank = SECTION_ORDER.index(name)
        for i, (n, _) in enumerate(self.sections):
            if n in SECTION_ORDER and SECTION_ORDER.index(n) > rank:
                pos = i
                break
        self.sections.insert(pos, [name, items])
        return items

    @staticmethod
    def _split(pid):
        return ("analog", pid[1:]) if pid.startswith("a") else ("digital", pid[1:])

    def rows(self):
        """{physical id: key} (the first bind wins when a button is bound twice)."""
        out = {}
        for name, prefix in (("analog", "a"), ("digital", "b")):
            for item in self.block(name) or []:
                if isinstance(item, list):
                    out.setdefault(prefix + item[0], item[1])
        return out

    def set_rows(self, changes):
        """Apply {physical id: key or ""}; everything else in the file stays as it is."""
        for pid, key in changes.items():
            section, code = self._split(pid)
            items = self.block(section)
            if items is None:
                if not key:
                    continue
                items = self._create(section)
            hits = [i for i in items if isinstance(i, list) and i[0] == code]
            if not key:
                for h in hits:
                    items.remove(h)
            elif hits:
                hits[0][1], hits[0][2] = key, None
                for h in hits[1:]:
                    items.remove(h)
            else:
                items.append([code, key, None])

    @classmethod
    def build(cls, rows, default):
        """A new file: the given binds plus the [combo] and [emulator] blocks of the default file."""
        m = cls()
        for name in SECTION_ORDER:
            if name in ("analog", "digital"):
                continue
            src = default.block(name)
            if src is not None:
                m.sections.append([name, list(src)])
        m.set_rows({pid: key for pid, key in rows.items() if key})
        for name in ("analog", "digital"):
            items = m.block(name)
            if items is not None:
                items.sort(key=lambda i: (int(re.sub(r"\D", "", i[0]) or 0), i[0].endswith("+")))
        m.sections.sort(key=lambda s: SECTION_ORDER.index(s[0]) if s[0] in SECTION_ORDER else 9)
        return m


# ---------------------------------------------------------------- game data

_DATA = None
_LOCK = threading.Lock()


def arcade_data():
    global _DATA
    with _LOCK:
        if _DATA is None:
            try:
                _DATA = json.loads(DATA.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                _DATA = {"inputs": {}, "games": {}}
        return _DATA


def game_info(short):
    """What the game's controls are called: {"title", "buttons": [(key, name)], "axes": [(name, type, axis, inverted)]}"""
    data = arcade_data()
    g = data["games"].get(short.lower())
    if g is None:
        return None
    inputs = data["inputs"].get(g[3]) or {"buttons": [], "axes": []}
    return {"title": g[0], "parent": g[1], "rom": g[2], "buttons": [tuple(b) for b in inputs["buttons"]],
            "axes": [tuple(a) for a in inputs["axes"]], "known": bool(g[3])}


def named_buttons(info):
    """The game's own controls in the order Flycast lists them (the coin, start and test inputs have no name)."""
    return [(k, zh_name(n)) for k, n in (info["buttons"] if info else []) if n]


def axis_keys(axis, kind):
    """Flycast keys behind a game axis: full axes give two directions, half axes one pedal."""
    if kind == "half":
        return {4: [("btn_trigger_right", "")], 5: [("btn_trigger_left", "")]}.get(axis, [])
    return {0: [("btn_analog_left", "向左"), ("btn_analog_right", "向右")],
            1: [("btn_analog_up", "向上"), ("btn_analog_down", "向下")],
            2: [("axis2_left", "向左"), ("axis2_right", "向右")],
            3: [("axis2_up", "向上"), ("axis2_down", "向下")]}.get(axis, [])


def arcade_labels(info):
    """{flycast key: label} with the game's own names first."""
    labels = dict(ARCADE_NAMES)
    own = {}
    if info:
        for key, name in named_buttons(info):
            own.setdefault(key, name)
        for name, kind, axis, _inv in info["axes"]:
            if not name:
                continue
            for key, word in axis_keys(axis, kind):
                own.setdefault(key, f"{zh_name(name)} {word}".strip())
    labels.update(own)
    return labels, set(own)


def targets_for(kind, info, present=()):
    """Dropdown entries [{id, label, group}], "" (no action) first."""
    out = [{"id": "", "label": "无（不响应）", "group": ""}]
    if kind == "dc":
        out += [{"id": k, "label": DC_NAMES[k], "group": "掌机手柄"} for k in DC_TARGETS]
        labels = DC_NAMES
    else:
        labels, own = arcade_labels(info)
        mine = [k for k in dict.fromkeys(_own_order(info) if info else []) if k in own]
        out += [{"id": k, "label": labels[k], "group": "这个游戏的操作"} for k in mine]
        out += [{"id": k, "label": labels[k], "group": "通用"} for k in ARCADE_GENERIC if k not in mine]
    have = {t["id"] for t in out}
    for key in present:
        if key and key not in have:
            have.add(key)
            out.append({"id": key, "label": labels.get(key, f"其他（{key}）"), "group": "其他"})
    return out


def _own_order(info):
    order = [k for k, _ in named_buttons(info)]
    for name, kind, axis, _inv in info["axes"]:
        if name:
            order += [k for k, _ in axis_keys(axis, kind)]
    return order


# ---------------------------------------------------------------- templates

def _dpad(rows):
    rows.update({"b13": "btn_dpad1_up", "b14": "btn_dpad1_down", "b15": "btn_dpad1_left", "b16": "btn_dpad1_right"})


def drive_rows(info):
    """Wheel on the left stick, pedals on the right stick up/down and R2/L2, the game's buttons on A B Y X R1."""
    rows = {}
    axes = {(kind, axis) for name, kind, axis, _ in info["axes"]}
    if ("full", 0) in axes:
        rows.update({"a0-": "btn_analog_left", "a0+": "btn_analog_right"})
    if ("half", 4) in axes:
        rows.update({"a3-": "btn_trigger_right", "b7": "btn_trigger_right"})
    if ("half", 5) in axes:
        rows.update({"a3+": "btn_trigger_left", "b6": "btn_trigger_left"})
    free_left_y = ("full", 1) not in axes
    if ("full", 1) in axes:
        rows.update({"a1-": "btn_analog_up", "a1+": "btn_analog_down"})
    if ("full", 2) in axes:
        rows.update({"a2-": "axis2_left", "a2+": "axis2_right"})
    if ("full", 3) in axes:
        if free_left_y:
            rows.update({"a1-": "axis2_up", "a1+": "axis2_down"})
        elif "a3-" not in rows and "a3+" not in rows:
            rows.update({"a3-": "axis2_up", "a3+": "axis2_down"})
    # The game's buttons by what they do (same layout as the hand-made 18 Wheeler / Crazy Taxi /
    # Jambo / Wave Runner maps): forward gear / shift / lever up on A and R1, reverse or lever down
    # on B (on Y when B is the horn), horn B, view X; anything else on the slots still free.
    raw = [(k, (n or "").upper()) for k, n in (info["buttons"] if info else [])
           if n and k not in ("btn_start", "btn_d")]
    has_horn = any("HORN" in n for _, n in raw)
    placed, rest = {}, []
    for key, name in raw:
        if "REVERSE" in name or name in ("SHIFT R",) or "LEVER DOWN" in name:
            pid = "b3" if has_horn else "b0"
        elif "HORN" in name:
            pid = "b0"
        elif "VIEW" in name:
            pid = "b2"
        elif "SHIFT" in name or "DRIVE" in name or "GEAR" in name or "LEVER UP" in name:
            pid = "b1"
        else:
            rest.append(key)
            continue
        if pid in placed:
            rest.append(key)
            continue
        placed[pid] = key
    if "b1" in placed:
        placed["b5"] = placed["b1"]          # R1 = the same gear / shift key, easier to hold
    for pid in ["b1", "b0", "b3", "b2", "b5"]:
        if pid not in placed and rest:
            placed[pid] = rest.pop(0)
    if "b1" not in placed and ("half", 4) in axes:
        placed["b1"] = "btn_trigger_right"   # no gear: A doubles as the throttle (Wave Runner)
    rows.update(placed)
    skipped = rest
    rows.update({"b8": "btn_d", "b9": "btn_start"})
    _dpad(rows)
    return rows, skipped


def fight_rows():
    """Six NAOMI buttons: Y X R1 on the top row, B A R2 below; the left stick works like the D-pad."""
    rows = {"b3": "btn_a", "b2": "btn_b", "b5": "btn_c", "b0": "btn_x", "b1": "btn_y", "b7": "btn_z",
            "b8": "btn_d", "b9": "btn_start",
            "a0-": "btn_dpad1_left", "a0+": "btn_dpad1_right", "a1-": "btn_dpad1_up", "a1+": "btn_dpad1_down",
            "a2-": "axis2_left", "a2+": "axis2_right", "a3-": "axis2_up", "a3+": "axis2_down"}
    _dpad(rows)
    return rows


def twin_rows():
    """Virtual-On style: left stick = left lever, right stick = right lever, as the system's own VONOT mapping."""
    rows = {"b0": "btn_a", "b1": "btn_b", "b2": "btn_c", "b3": "btn_x", "b4": "btn_a", "b5": "btn_c", "b6": "btn_b",
            "b7": "btn_x", "b8": "btn_d", "b9": "btn_start",
            "a0-": "btn_dpad1_left", "a0+": "btn_dpad1_right", "a1-": "btn_dpad1_up", "a1+": "btn_dpad1_down",
            "a2-": "btn_dpad2_left", "a2+": "btn_dpad2_right", "a3-": "btn_y", "a3+": "btn_z"}
    _dpad(rows)
    return rows


def fps_rows(default_rows):
    """DC "modern FPS": the Sonic Adventure (MK-51000) file the user made; right stick = the Dreamcast stick."""
    rows = dict(default_rows)
    for pid in [p for p in rows if p.startswith("a")]:
        del rows[pid]
    rows.update({"a0-": "btn_x", "a0+": "btn_b", "a1-": "btn_y", "a1+": "btn_a", "a2-": "btn_analog_left",
                 "a2+": "btn_analog_right", "a3-": "btn_analog_up", "a3+": "btn_analog_down"})
    return rows


def template_list(kind, info):
    """[(id, name, one line of what it is for)] offered for this game."""
    out = [("default", "默认", "不用专门的键位，和其他游戏一样")]
    if kind == "dc":
        out.append(("fps", "现代 FPS（双摇杆）", "右摇杆当游戏里的摇杆，左摇杆当 A/B/X/Y 四个键"))
        return out
    axes = {(kind_, axis) for _n, kind_, axis, _ in (info["axes"] if info else [])}
    if ("full", 0) in axes and any(k == "half" for k, _ in axes):
        out.append(("drive", "开车（方向盘）", "左摇杆转向，右摇杆上下或 R2/L2 当油门刹车"))
    if not axes:
        out.append(("fight6", "格斗 6 键", "Y X R1 是上排三个键，B A R2 是下排三个键"))
    if info and any(k == "btn_dpad2_left" for k, n in info["buttons"] if n):
        out.append(("twin", "双摇杆", "左右摇杆各控制一根操纵杆"))
    return out


def build_template(tid, kind, info, default_rows):
    """({physical id: key}, notes)"""
    if tid == "drive" and info:
        rows, skipped = drive_rows(info)
        labels, _ = arcade_labels(info)
        notes = [f"有 {len(skipped)} 个功能放不下（{'、'.join(labels[k] for k in skipped)}），可以点“编辑”手动设置。"] \
            if skipped else []
        return rows, notes
    if tid == "fight6":
        return fight_rows(), []
    if tid == "twin":
        return twin_rows(), []
    if tid == "fps":
        return fps_rows(default_rows), []
    raise KeymapError("没有这个模板")


# ---------------------------------------------------------------- game id

def _rom_path(platform, rel):
    return posixpath.join(ROMS, platform, rel)


def _load_cache():
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_cache(cache):
    try:
        CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=0), encoding="utf-8")
    except OSError:
        pass


def printable(raw):
    """A game id from header bytes: trailing spaces cut, leading spaces kept; None if it is not plain text."""
    if not raw or any(b < 0x20 or b > 0x7e for b in raw):
        return None
    text = raw.decode("ascii").rstrip(" ")
    return text if text and "/" not in text and "\\" not in text else None


def _hex_bytes(out):
    try:
        return bytes(int(x, 16) for x in out.split())
    except ValueError:
        return b""


def _q(path):
    import shlex
    return shlex.quote(path)


def listed_names(out):
    """File names from `unzip -l`."""
    names = []
    for line in out.splitlines():
        m = re.match(r"^\s*\d+\s+\d\d-\d\d-\d{4}\s+\d\d:\d\d\s+(.+?)\s*$", line)
        if m:
            names.append(m.group(1))
    return names


def pick_rom(names, short):
    """The program ROM of a NAOMI zip: the one Flycast's table names first, else *.ic22 / *.ic11 / the first *.ic*."""
    lower = {n.lower(): n for n in names}
    info = game_info(short)
    seen = set()
    while info and info["title"] not in seen:
        seen.add(info["title"])
        if info["rom"].lower() in lower:
            return lower[info["rom"].lower()]
        info = game_info(info["parent"]) if info["parent"] else None
    for ext in (".ic22", ".ic11"):
        for low, n in lower.items():
            if low.endswith(ext):
                return n
    ics = [n for n in names if re.search(r"\.ic\d+", n, re.I)]
    return ics[0] if ics else (names[0] if names else None)


def naomi_id(device, platform, rel):
    path = _rom_path(platform, rel)
    if not rel.lower().endswith(".zip"):
        return None
    out = device.run(f"unzip -l {_q(path)} 2>/dev/null; true")
    entry = pick_rom(listed_names(out), posixpath.basename(rel)[:-4])
    if not entry:
        return None
    out = device.run(f"unzip -p {_q(path)} {_q(entry)} 2>/dev/null | dd bs=1 skip=48 count=32 2>/dev/null | "
                     f"od -An -v -tx1; true")
    return printable(_hex_bytes(out))


def dc_id(device, platform, rel):
    path = _rom_path(platform, rel)
    low = rel.lower()
    if low.endswith(".gdi"):
        text = (read_or_none(device, path) or b"").decode("utf-8", errors="replace")
        track = None
        for line in text.splitlines()[1:]:
            m = re.match(r'\s*\d+\s+(\d+)\s+(\d)\s+\d+\s+"?(.+?)"?\s+\d+\s*$', line)
            if m and m.group(2) == "4":
                track = (m.group(1), m.group(3))
                if m.group(1) == "45000":
                    break
        if not track:
            return None
        path = posixpath.join(posixpath.dirname(path), track[1])
    elif not low.endswith(".cdi"):
        return None
    script = (f'f={_q(path)}; T=""; command -v timeout >/dev/null 2>&1 && T="timeout 25"; '
              f"off=$($T grep -a -b -o -m1 -F 'SEGA SEGAKATANA' \"$f\" 2>/dev/null | head -n1 | cut -d: -f1); "
              f'[ -n "$off" ] && dd if="$f" bs=1 skip=$((off+64)) count=10 2>/dev/null | od -An -v -tx1; true')
    return printable(_hex_bytes(device.run(script)))


def read_or_none(device, path):
    return base.read_file(device, path)


def parse_gameids(text, path):
    """gameids.txt lines are "<rom path>\\t<gameId>"."""
    for line in text.replace("\r\n", "\n").split("\n"):
        p, sep, gid = line.partition("\t")
        if sep and p == path and gid.strip():
            return gid.rstrip()
    return None


def game_id(device, platform, rel, kind):
    path = _rom_path(platform, rel)
    text = base.read_text(device, GAMEIDS)
    if text:
        found = parse_gameids(text, path)
        if found:
            return found
    stat = device.run(f"stat -c '%s %Y' {_q(path)} 2>/dev/null; true").strip()
    key = f"{path}|{stat}"
    cache = _load_cache()
    if stat and cache.get(key):
        return cache[key]
    gid = dc_id(device, platform, rel) if kind == "dc" else naomi_id(device, platform, rel)
    if gid and stat:
        cache[key] = gid
        _save_cache(cache)
    return gid


# ---------------------------------------------------------------- public (called by keymap.py)

def kind_of(platform):
    return PLATFORMS[platform]


def map_path(kind, gid):
    return posixpath.join(MAPS, f"SDL_retrogame_joypad_{gid}" + ("_arcade" if kind == "arcade" else "") + ".cfg")


def default_path(kind):
    return posixpath.join(MAPS, "SDL_retrogame_joypad" + ("_arcade" if kind == "arcade" else "") + ".cfg")


class Loaded:
    """Everything describe/apply/save need about one game, read once."""

    def __init__(self, game):
        self.game = game
        self.kind = kind_of(game.platform)
        self.short = posixpath.splitext(posixpath.basename(game.file))[0]
        self.info = game_info(self.short) if self.kind == "arcade" else None
        self.gid = game_id(game.device, game.platform, game.file, self.kind)
        self.path = map_path(self.kind, self.gid) if self.gid else None
        self.default_file = default_path(self.kind)
        text = base.read_text(game.device, self.default_file)
        if text is None:
            raise KeymapError("找不到掌机上的默认键位文件，先在掌机上用一次手柄设置后再试")
        self.default = FlycastMap.parse(text)
        own = base.read_text(game.device, self.path) if self.path else None
        self.exists = own is not None
        self.map = FlycastMap.parse(own) if own is not None else self.default.copy()

    def labels(self):
        return DC_NAMES if self.kind == "dc" else arcade_labels(self.info)[0]

    def targets(self):
        keys = list(self.map.rows().values()) + list(self.default.rows().values())
        return targets_for(self.kind, self.info, keys)

    def rows(self, mapping=None):
        mapping = self.map.rows() if mapping is None else mapping
        labels = self.labels()
        return [row(pid, mapping.get(pid, ""), labels.get(mapping.get(pid, ""), mapping.get(pid, "") and
                                                          f"其他（{mapping[pid]}）") or "") for pid in PHYSICAL_IDS]

    def preview(self, mapping):
        labels = self.labels()
        default = self.default.rows()
        lines = []
        for pid, name in PHYSICAL:
            new, old = mapping.get(pid, ""), default.get(pid, "")
            if new != old:
                lines.append(f"{name} → {labels.get(new, new) if new else '无'}")
        return lines or ["和默认键位一样"]

    def warnings(self, mapping):
        old = self.default.rows().get(base.L1, "")
        new = mapping.get(base.L1, "")
        return [base.HOTKEY_NOTE] if new and new != old else []


def user_template(ld, record):
    """(whole mapping {physical id: key}, [missing target labels]) a user template gives for this game.
    It starts from the default file; a row whose target this game does not offer stays at the default."""
    valid = {t["id"] for t in ld.targets()}
    mapping = dict(ld.default.rows())
    names = DC_NAMES if ld.kind == "dc" else ARCADE_NAMES
    missing = []
    for pid, key in (record.get("rows") or {}).items():
        if pid not in base.PHYSICAL_NAME:
            continue
        if key and key not in valid:
            label = names.get(key, key)
            if label not in missing:
                missing.append(label)
            continue
        if key:
            mapping[pid] = key
        else:
            mapping.pop(pid, None)
    return mapping, missing


def user_entry(ld, record):
    mapping, missing = user_template(ld, record)
    preview = ld.preview(mapping)
    if missing:
        preview.append("（这个游戏没有：" + "、".join(missing) + "）")
    return {"id": record["id"], "name": record["name"], "about": "我的模板", "mine": True,
            "preview": preview + ld.warnings(mapping), "rows": ld.rows(mapping), "options": {}}


def describe(game, user=()):
    ld = Loaded(game)
    out = {"emulator": "Flycast（独立版）", "supported": True, "gameId": ld.gid, "file": ld.path, "exists": ld.exists,
           "rows": [], "targets": [], "templates": [], "options": [], "warnings": [], "message": ""}
    if not ld.gid:
        out["message"] = UNKNOWN_ID
        return out
    mapping = ld.map.rows()
    out["rows"] = ld.rows(mapping)
    out["targets"] = ld.targets()
    out["warnings"] = ld.warnings(mapping) if ld.exists else []
    if ld.info:
        out["gameName"] = ld.info["title"]
    for tid, name, about in template_list(ld.kind, ld.info):
        if tid == "default":
            preview = ["删除这个游戏专用的键位文件，改回默认键位"] if ld.exists else ["现在用的就是默认键位"]
            rows = ld.default.rows()
        else:
            rows, notes = build_template(tid, ld.kind, ld.info, ld.default.rows())
            preview = ld.preview(rows) + notes + ld.warnings(rows)
        # rows: the whole mapping the template gives, so the editor can load it, change it and save
        out["templates"].append({"id": tid, "name": name, "about": about, "preview": preview,
                                 "rows": ld.rows(rows), "options": {}})
    out["templates"] += [user_entry(ld, r) for r in user]
    return out


def apply_template(game, tid, record=None, user=()):
    ld = Loaded(game)
    if not ld.gid:
        raise KeymapError(UNKNOWN_ID)
    if record is not None:
        mapping, _missing = user_template(ld, record)
        base.write_file(game.device, ld.path, FlycastMap.build(mapping, ld.default).to_text())
        return describe(game, user)
    if tid == "default":
        return reset(game, user)
    if tid not in [t[0] for t in template_list(ld.kind, ld.info)]:
        raise KeymapError("这个游戏没有这个模板")
    rows, _notes = build_template(tid, ld.kind, ld.info, ld.default.rows())
    base.write_file(game.device, ld.path, FlycastMap.build(rows, ld.default).to_text())
    return describe(game, user)


def save(game, rows, options=None, user=()):
    ld = Loaded(game)
    if not ld.gid:
        raise KeymapError(UNKNOWN_ID)
    changes = base.diff_rows(rows, ld.rows())
    valid = {t["id"] for t in ld.targets()}
    for pid, key in changes.items():
        if key not in valid:
            raise KeymapError("目标不对")
    if not changes:
        return describe(game, user)
    m = ld.map.copy()
    m.set_rows(changes)
    base.write_file(game.device, ld.path, m.to_text())
    return describe(game, user)


def reset(game, user=()):
    ld = Loaded(game)
    if not ld.gid:
        raise KeymapError(UNKNOWN_ID)
    base.remove_file(game.device, ld.path)
    return describe(game, user)

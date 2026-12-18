"""Button mapping for games that run in RetroArch: one remap file per game.

/storage/remappings/<core name>/<game file name without extension>.rmp holds lines such as
`input_player1_btn_b = "8"` (pressing the handheld's B gives the libretro button with that number).
RetroArch's autoconfig maps the handheld's buttons to the same-named RetroPad buttons, so the key is the physical
button. Only the lines this module manages are changed; any other line of an existing file is kept.
Core and folder remaps are never touched, but a game without its own file starts from the core's remap, because
RetroArch reads only one remap file per game.
The computer cores (PC-98, MSX, DOS) can also send keyboard keys: `input_player1_key_<pad output> = "<RETROK code>"`
works only when the port's device is a keyboard (`input_libretro_device_p1`), and the key belongs to the RetroPad
output. A physical input that sends a key therefore uses an output the core ignores: its own when that is free,
else another one ("parking": `btn`/`stk` line to that output plus the key line on it).
"""
import copy
import posixpath
import re

from . import keymap_base as base
from .keymap_base import KeymapError, PHYSICAL, PHYSICAL_IDS, row

REMAPS = "/storage/remappings"
NOTHING = "-1"
DPAD_KEY = "input_player1_analog_dpad_mode"
DEVICE_KEY = "input_libretro_device_p1"
KEY_PREFIX = "input_player1_key_"       # the old way: keys on player 1 (dropped on the next write)
DEVICE2_KEY = "input_libretro_device_p2"
KEY_P2 = "input_player2_key_"
OVERRIDE_KEYS = ["audio_mute", "cheat_index_minus", "cheat_index_plus", "cheat_toggle", "desktop_menu_toggle",
                 "exit_emulator", "fps_toggle", "frame_advance", "game_focus_toggle", "grab_mouse_toggle",
                 "hold_fast_forward", "hold_slowmotion", "load_state", "menu_toggle", "movie_record_toggle",
                 "netplay_game_watch", "pause_toggle", "reset", "rewind", "save_state", "screenshot",
                 "send_debug_info", "shader_next", "shader_prev", "state_slot_decrease", "state_slot_increase",
                 "toggle_fast_forward", "toggle_fullscreen", "volume_down", "volume_up"]
CONFIGS = "/storage/.config/retroarch/config"
# physical button index -> (rmp key, libretro id it gives by default)
BUTTON_KEYS = {0: ("b", 0), 1: ("a", 8), 2: ("x", 9), 3: ("y", 1), 4: ("l", 10), 5: ("r", 11), 6: ("l2", 12),
               7: ("r2", 13), 8: ("select", 2), 9: ("start", 3), 11: ("l3", 14), 12: ("r3", 15), 13: ("up", 4),
               14: ("down", 5), 15: ("left", 6), 16: ("right", 7)}
STICK_KEYS = {"a0-": "stk_l_x-", "a0+": "stk_l_x+", "a1-": "stk_l_y-", "a1+": "stk_l_y+",
              "a2-": "stk_r_x-", "a2+": "stk_r_x+", "a3-": "stk_r_y-", "a3+": "stk_r_y+"}
DEFAULT_ID = {f"b{i}": str(v[1]) for i, v in BUTTON_KEYS.items()}      # what a button does without a remap
ARCADE = {"arcade", "mame", "fbn", "fbneo", "fba", "cps1", "cps2", "cps3", "neogeo"}

# What the console calls each libretro button, per group of platforms (the rest keep the RetroPad names).
RETROPAD = {"0": "B", "1": "Y", "2": "Select", "3": "Start", "4": "十字键 上", "5": "十字键 下", "6": "十字键 左",
            "7": "十字键 右", "8": "A", "9": "X", "10": "L", "11": "R", "12": "L2", "13": "R2", "14": "L3",
            "15": "R3"}
LABELS = {
    "psx": {"0": "× 叉", "8": "○ 圈", "1": "□ 方", "9": "△ 三角", "10": "L1", "11": "R1", "12": "L2", "13": "R2",
            "14": "L3", "15": "R3"},
    "md": {"1": "A", "0": "B", "8": "C", "10": "X", "9": "Y", "11": "Z", "2": "Mode", "3": "Start"},
    "pce": {"8": "I", "0": "II", "2": "Select", "3": "Run"},
    "ngp": {"8": "A", "0": "B", "3": "Option"},
    "arcade": {"0": "按钮 1", "8": "按钮 2", "1": "按钮 3", "9": "按钮 4", "10": "按钮 5", "11": "按钮 6",
               "2": "投币", "3": "开始"},
    "nes": {"0": "B", "8": "A", "2": "Select", "3": "Start"},
    "gb": {"0": "B", "8": "A", "2": "Select", "3": "Start"},
}
GROUPS = {
    "psx": "psx", "megadrive": "md", "genesis": "md", "megadrive-japan": "md", "genh": "md", "megadriveh": "md",
    "pcengine": "pce", "pcenginecd": "pce", "tg16": "pce", "tg16cd": "pce", "supergrafx": "pce",
    "ngp": "ngp", "ngpc": "ngp", "nes": "nes", "famicom": "nes", "fds": "nes", "nesh": "nes",
    "gb": "gb", "gbc": "gb", "gbh": "gb", "gbch": "gb",
}
GROUPS.update({p: "arcade" for p in ARCADE})

# Cores that get keyboard targets (by corename, lower case) -> kind
KEY_CORES = {"neko project ii kai": "pc98", "bluemsx": "msx", "dosbox-pure": "dos"}
KEY_GROUP = "键盘"
_KEYS = [("273", "方向键 上"), ("274", "方向键 下"), ("276", "方向键 左"), ("275", "方向键 右"), ("13", "回车"),
         ("32", "空格"), ("27", "Esc"), ("9", "Tab"), ("8", "退格"), ("304", "左 Shift"), ("306", "左 Ctrl"),
         ("308", "左 Alt"), ("278", "Home"), ("279", "End"), ("280", "PageUp"), ("281", "PageDown"),
         ("277", "Insert"), ("127", "Delete")]
_KEYS += [(str(281 + i), f"F{i}") for i in range(1, 11)]
_KEYS += [(str(97 + i), f"{chr(65 + i)} 键") for i in range(26)]
_KEYS += [(str(48 + i), f"数字 {i}") for i in range(10)]
_KEYS += [(str(256 + i), f"小键盘 {i}") for i in range(10)]
_KEYS += [("271", "小键盘 回车"), ("270", "小键盘 +"), ("269", "小键盘 -"), ("268", "小键盘 *"),
          ("267", "小键盘 /"), ("266", "小键盘 .")]
KEY_LABELS = {"k" + c: l for c, l in _KEYS}
MSX_KEYS = {"k308": "左 Alt（MSX 的 GRAPH）", "k279": "End（MSX 的 STOP）", "k280": "PageUp（MSX 的 SELECT）"}
# np2kai: option value -> RetroPad id, and the defaults of the options this module reads
PAD_ID = {"A": "8", "B": "0", "X": "9", "Y": "1", "L1": "10", "L2": "12", "R1": "11", "R2": "13", "L3": "14",
          "R3": "15", "Start": "3", "Select": "2"}
JOY_CHOICES = [("", "不改"), ("OFF", "关（只用键盘和鼠标）"), ("Atari Joypad", "PC-98 摇杆"), ("Mouse", "十字键当鼠标")]
JOY_VALUES = [k for k, _ in JOY_CHOICES]
JOY_KEY_MODES = ("Arrows", "Arrows 3button", "Keypad", "Keypad 3button", "Manual Keyboard", "Keypad Fighting")
NP2_DEFAULTS = {"np2kai_joymode": "OFF", "np2kai_joynp2menu": "L2", "np2kai_stick2mouse": "R-stick",
                "np2kai_stick2mouse_shift": "R1"}
PAD_NAMES = dict(RETROPAD, **{"10": "L1", "11": "R1"})
DPAD_CHOICES = [("", "不改（用系统设置）"), ("0", "关"), ("1", "左摇杆当十字键"), ("2", "右摇杆当十字键")]


def key_label(t):
    return KEY_LABELS.get(t, "")


def np2_value(opts, name):
    return opts.get(name, NP2_DEFAULTS[name])


def np2_labels(table, opts):
    for i in range(16):
        table[str(i)] = f"{PAD_NAMES[str(i)]}（PC-98 不用）"
    mode = np2_value(opts, "np2kai_joymode")
    if mode == "Mouse":
        for i in "4567":
            table[i] = f"{PAD_NAMES[i]}（移动鼠标）"
        table["0"], table["8"] = "B（鼠标左键）", "A（鼠标右键）"
    elif mode == "Atari Joypad":
        for i, d in zip("4567", ("上", "下", "左", "右")):
            table[i] = f"PC-98 摇杆 {d}"
        table["8"], table["0"] = "摇杆 按钮 1", "摇杆 按钮 2"
        table["9"], table["1"] = "X（摇杆模式下可能有用）", "Y（摇杆模式下可能有用）"
    elif mode in JOY_KEY_MODES:
        for i in "4567" + "01238" + "91011":
            table[i] = f"{PAD_NAMES[i]}（核心按“手柄模式”当键盘键）"
    menu = np2_value(opts, "np2kai_joynp2menu")
    if menu in PAD_ID:
        table[PAD_ID[menu]] = "NP2 菜单"
    stick = np2_value(opts, "np2kai_stick2mouse")
    if stick in ("R-stick", "L-stick"):
        shift = np2_value(opts, "np2kai_stick2mouse_shift")
        shift_id = PAD_ID.get(shift) if shift in ("L1", "L2", "R1", "R2") else None
        if shift_id:
            table[shift_id] = f"{shift}（加鼠标左键 = 右键）"
        table["15" if stick == "R-stick" else "14"] = f"鼠标左键（按住 {shift} 时是右键）" if shift_id else "鼠标左键"


def np2_note(opts, m):
    """What the handheld's buttons do for the PC-98 mouse and menu, from the mapping m {physical id: target}."""
    def who(outs):
        pids = [p for p in PHYSICAL_IDS if m.get(p) in outs]
        dpad = ["b13", "b14", "b15", "b16"]
        if all(p in pids for p in dpad):
            pids = [p for p in pids if p not in dpad] + ["dpad"]
        return "、".join("十字键" if p == "dpad" else base.PHYSICAL_NAME[p].split("（")[0] for p in pids)

    left, right, parts = set(), set(), []
    mode = np2_value(opts, "np2kai_joymode")
    if mode == "Mouse":
        left.add("0")
        right.add("8")
        if who({"4", "5", "6", "7"}):
            parts.append(f"{who({'4', '5', '6', '7'})} 移动鼠标")
    stick = np2_value(opts, "np2kai_stick2mouse")
    shift_note = ""
    if stick in ("R-stick", "L-stick"):
        side = "a2" if stick == "R-stick" else "a0"
        if any(m.get(p) == "" for p in PHYSICAL_IDS if p.startswith((side, "a3" if side == "a2" else "a1"))):
            parts.append(f"{'右' if stick == 'R-stick' else '左'}摇杆移动鼠标")
        click = "15" if stick == "R-stick" else "14"
        left.add(click)
        shift = np2_value(opts, "np2kai_stick2mouse_shift")
        if shift in ("L1", "L2", "R1", "R2") and who({PAD_ID[shift]}) and who({click}):
            shift_note = f"按住 {who({PAD_ID[shift]})} 再按 {who({click})} 也是右键"
    if who(left):
        parts.append(f"左键 {who(left)}")
    if who(right):
        parts.append(f"右键 {who(right)}")
    if shift_note:
        parts.append(shift_note)
    menu = np2_value(opts, "np2kai_joynp2menu")
    if menu in PAD_ID and who({PAD_ID[menu]}):
        parts.append(f"{who({PAD_ID[menu]})} 打开 NP2 菜单（软盘、硬盘、重置）")
    return ("PC-98 的鼠标：" + "；".join(parts) if parts else "PC-98") + "。键盘键可以在下面分配。"


def msx_labels(table):
    for i in range(16):
        table[str(i)] = f"{PAD_NAMES[str(i)]}（MSX 不用）"
    for i, d in zip("4567", ("上", "下", "左", "右")):
        table[i] = f"{PAD_NAMES[i]}（MSX 摇杆 {d}）"
    table["8"], table["0"] = "A（MSX 摇杆按钮 1）", "B（MSX 摇杆按钮 2）"
    for i in "193":
        table[i] = f"{PAD_NAMES[i]}（MSX 摇杆按钮 3～6，很少用）"
    table["2"] = "屏幕键盘（开/关）"


def dos_labels(table, device):
    if device not in ("769", "771", "513", "515"):
        return
    generic = device in ("769", "513")
    for i in range(16):
        table[str(i)] = f"{PAD_NAMES[str(i)]}（DOSBox-pure 默认键盘键）" if generic else f"{PAD_NAMES[str(i)]}（不响应）"
    table.update({"10": "鼠标左键", "11": "鼠标右键", "9": "鼠标中键", "12": "鼠标加速", "13": "鼠标减速"})


def label_table(platform, kind="", opts=None, device=""):
    table = dict(RETROPAD)
    table.update(LABELS.get(GROUPS.get(platform, ""), {}))
    if kind == "pc98":
        np2_labels(table, opts or {})
    elif kind == "msx":
        msx_labels(table)
    elif kind == "dos":
        dos_labels(table, device)
    if kind:
        table.update(KEY_LABELS)
        if kind == "msx":
            table.update(MSX_KEYS)
    table[NOTHING] = "无（不响应）"
    return table


def rmp_path(corename, file):
    stem = posixpath.splitext(posixpath.basename(file))[0]
    return posixpath.join(REMAPS, corename, stem + ".rmp")


def core_rmp_path(corename):
    return posixpath.join(REMAPS, corename, corename + ".rmp")


# ---------------------------------------------------------------- the file

def parse(text):
    """[(key, value) or raw line] in file order."""
    items = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if not line.strip():
            continue
        m = re.match(r'^\s*([^=\s]+)\s*=\s*"?(.*?)"?\s*$', line)
        items.append((m.group(1), m.group(2)) if m else line)
    return items


def render(items):
    return "".join((f'{i[0]} = "{i[1]}"\n' if isinstance(i, tuple) else i + "\n") for i in items)


def values(items):
    return {i[0]: i[1] for i in items if isinstance(i, tuple)}


def key_of(pid):
    return f"input_player1_{STICK_KEYS[pid]}" if pid in STICK_KEYS else f"input_player1_btn_{BUTTON_KEYS[int(pid[1:])][0]}"


def phys_name(pid):
    """The name RetroArch uses for this physical input in `input_player<N>_key_<name>`."""
    return STICK_KEYS[pid][4:] if pid in STICK_KEYS else BUTTON_KEYS[int(pid[1:])][0]


def uses_keys(items):
    return any(isinstance(i, tuple) and i[0].startswith(KEY_P2) and i[1].isdigit() for i in items)


def old_keys(items):
    return any(isinstance(i, tuple) and i[0].startswith(KEY_PREFIX) for i in items)


def mapping(items):
    """{physical id: target id}: a key on player 2 is the target, else a button without a line does its own job and a
    stick without a line stays a stick ("")."""
    vals = values(items)
    out = {}
    for pid in PHYSICAL_IDS:
        code = vals.get(KEY_P2 + phys_name(pid), "")
        v = vals.get(key_of(pid))
        out[pid] = "k" + code if code.isdigit() else (v if v is not None else DEFAULT_ID.get(pid, ""))
    return out


def set_value(items, key, value):
    """Set, or with None remove, one key; a new key goes at the end."""
    for i, it in enumerate(items):
        if isinstance(it, tuple) and it[0] == key:
            if value is None:
                del items[i]
            else:
                items[i] = (key, value)
            return
    if value is not None:
        items.append((key, value))


def apply_changes(items, changes):
    """changes {physical id: target}: a button put back to its own job loses its line; a key target switches the
    physical input off for player 1 and gives the key to player 2."""
    for pid, target in changes.items():
        name = KEY_P2 + phys_name(pid)
        if target.startswith("k"):
            set_value(items, key_of(pid), NOTHING)
            set_value(items, name, target[1:])
        else:
            set_value(items, name, None)
            set_value(items, key_of(pid), None if target == DEFAULT_ID.get(pid, "") else target)


def drop_old(items, ld):
    """Lines of the old way (keys on player 1) go; the player 1 device goes back to the core remap's."""
    if old_keys(items):
        items[:] = [i for i in items if not (isinstance(i, tuple) and i[0].startswith(KEY_PREFIX))]
        set_value(items, DEVICE_KEY, values(ld.base_items).get(DEVICE_KEY))


def fix_ports(items):
    """Player 2 is the keyboard while any key is used."""
    if uses_keys(items):
        set_value(items, DEVICE2_KEY, "3")
    elif values(items).get(DEVICE2_KEY) == "3":
        set_value(items, DEVICE2_KEY, None)


def override_path(corename):
    return posixpath.join(CONFIGS, corename, corename + ".cfg")


def ensure_override(game):
    """The core's config override: player 2 reads the handheld's pad and RetroArch's own hotkeys are off, so the
    keys we send do not trigger them. Lines are only added or corrected, never removed."""
    path = override_path(game.corename)
    items = parse(base.read_text(game.device, path) or "")
    before = list(items)
    set_value(items, "input_player2_joypad_index", "0")
    for k in OVERRIDE_KEYS:
        set_value(items, "input_" + k, "nul")
    if items != before:
        base.write_file(game.device, path, render(items))


KEY_TEMPLATES = {
    "pc98": [("pc98_steam", "Steam 风格", "R1 左键，L1 / R2 右键，L2 NP2 菜单，A 空格，B 回车，X Z，Y X，L3 Shift，"
                                        "Start Esc，Select F1，左摇杆和十字键都是方向键，右摇杆鼠标"),
             ("pc98_keys", "方向键 + 回车空格",
              "十字键当方向键，A 回车，B 空格，X Esc，Y Shift，Start F1，Select F2（鼠标和 NP2 菜单不变）"),
             ("pc98_numpad", "小键盘方向", "十字键当小键盘 8 2 4 6，其余同上")],
    "msx": [("msx_keys", "MSX 全键盘", "十字键当方向键，A 空格，B M，X 回车，Y Esc，Start F1，R2 F5（Select 还是屏幕键盘）"),
            ("msx_mix", "摇杆 + 常用键", "十字键和 A B 还是 MSX 摇杆，X 空格，Y M，Start F1，R2 F5，R1 回车，L2 Esc")],
    "dos": [("dos_keys", "方向键 + 回车空格", "十字键当方向键，A 回车，B 空格，Y Esc，Start F1，Select Tab（鼠标不变）")],
}
TEMPLATE_IDS = {t[0] for ts in KEY_TEMPLATES.values() for t in ts}
ARROWS = {"b13": "k273", "b14": "k274", "b15": "k276", "b16": "k275"}


def template_list(platform, kind=""):
    out = [("default", "默认", "不用专门的键位，和其他游戏一样"),
           ("swap_ab", "A/B 互换", "掌机的 A 键和 B 键功能对调"),
           ("swap_xy", "X/Y 互换", "掌机的 X 键和 Y 键功能对调")]
    if platform in ARCADE:
        out.append(("fight6", "格斗 6 键（街机/FBNeo/MAME）", "Y X R1 是上排三个键，B A R2 是下排三个键"))
    out.append(("stick_dpad", "摇杆当十字键", "左摇杆也可以当十字键用"))
    out += KEY_TEMPLATES.get(kind, [])
    return out


def template_changes(tid):
    """({physical id: target}, {option: value}) a template sets on top of the default."""
    if tid == "swap_ab":
        return {"b1": "0", "b0": "8"}, {}
    if tid == "swap_xy":
        return {"b2": "1", "b3": "9"}, {}
    if tid == "fight6":
        return {"b3": "1", "b2": "9", "b5": "10", "b0": "0", "b1": "8", "b7": "11"}, {}
    if tid == "stick_dpad":
        return {}, {"analog_dpad": "1"}
    pc98 = {"b1": "k13", "b0": "k32", "b2": "k27", "b3": "k304", "b9": "k282", "b8": "k283"}
    if tid == "pc98_steam":
        rows = dict(ARROWS, b5="0", b4="8", b7="8", b11="k304", b9="k27", b8="k282", b1="k32", b0="k13", b2="k122",
                    b3="k120")
        rows.update({"a0-": "k276", "a0+": "k275", "a1-": "k273", "a1+": "k274"})
        return rows, {"np2_joymode": "Mouse", "analog_dpad": "0"}
    if tid == "pc98_keys":
        return dict(ARROWS, **pc98), {}
    if tid == "pc98_numpad":
        return dict(pc98, b13="k264", b14="k258", b15="k260", b16="k262"), {}
    if tid == "msx_keys":
        return dict(ARROWS, b1="k32", b0="k109", b2="k13", b3="k27", b9="k282", b7="k286"), {}
    if tid == "msx_mix":
        return {"b2": "k32", "b3": "k109", "b9": "k282", "b7": "k286", "b5": "k13", "b6": "k27"}, {}
    if tid == "dos_keys":
        return dict(ARROWS, b1="k13", b0="k32", b3="k27", b9="k282", b8="k9"), {}
    raise KeymapError("没有这个模板")


# ---------------------------------------------------------------- public (called by keymap.py)

def targets(platform, kind="", table=None):
    table = table or label_table(platform, kind)
    out = [{"id": "", "label": "保持摇杆原样", "group": "", "only": "stick"},
           {"id": NOTHING, "label": table[NOTHING], "group": ""}]
    out += [{"id": str(i), "label": table[str(i)], "group": "游戏里的按键"} for i in range(16)]
    if kind:
        out += [{"id": k, "label": table[k], "group": KEY_GROUP} for k in KEY_LABELS]
    return out


class Loaded:
    def __init__(self, game):
        self.game = game
        self.path = rmp_path(game.corename, game.file)
        self.kind = KEY_CORES.get((game.corename or "").casefold(), "")
        text = base.read_text(game.device, self.path)
        self.exists = text is not None
        core = base.read_text(game.device, core_rmp_path(game.corename))
        self.core_exists = core is not None
        self.base_items = parse(core) if core is not None else []
        self.items = parse(text) if text is not None else list(self.base_items)
        self.old = old_keys(self.items)
        self.opts = self.np2_options() if self.kind == "pc98" else {}
        self.relabel()

    def relabel(self):
        self.labels = label_table(self.game.platform, self.kind, self.opts, values(self.items).get(DEVICE_KEY, ""))

    def np2_options(self):
        """np2kai's options: the game's own .opt file, else the core's."""
        for path in self.np2_paths():
            text = base.read_text(self.game.device, path)
            if text is not None:
                return values(parse(text))
        return {}

    def np2_paths(self):
        stem = posixpath.splitext(posixpath.basename(self.game.file))[0]
        folder = posixpath.join(CONFIGS, self.game.corename)
        return posixpath.join(folder, stem + ".opt"), posixpath.join(folder, self.game.corename + ".opt")

    def with_joymode(self, mode):
        """A copy that behaves as if np2kai_joymode were `mode` (the options are not written here)."""
        if self.kind != "pc98" or not mode or mode not in JOY_VALUES:
            return self
        c = copy.copy(self)
        c.opts = dict(self.opts, np2kai_joymode=mode)
        c.relabel()
        return c

    def joymode(self):
        return np2_value(self.opts, "np2kai_joymode")

    def targets(self):
        return targets(self.game.platform, self.kind, self.labels)

    def rows(self, items=None):
        m = mapping(self.items if items is None else items)
        out = []
        for pid in PHYSICAL_IDS:
            t = m[pid]
            if t.startswith("k"):
                text = self.labels.get(t, f"键盘键（{t[1:]}）")
            else:
                text = self.labels.get(t, f"其他（{t}）") if t else "保持摇杆原样"
            out.append(row(pid, t, text))
        return out

    def option(self, items=None):
        v = values(self.items if items is None else items).get(DPAD_KEY, "")
        return {"id": "analog_dpad", "name": "摇杆当十字键", "value": v,
                "choices": [{"id": k, "label": l} for k, l in DPAD_CHOICES]}

    def joy_option(self):
        m = self.joymode()
        return {"id": "np2_joymode", "name": "PC-98 手柄模式", "value": m if m in JOY_VALUES else "",
                "choices": [{"id": k, "label": l} for k, l in JOY_CHOICES]}

    def all_options(self):
        return [self.option()] + ([self.joy_option()] if self.kind == "pc98" else [])

    def option_values(self, items=None):
        out = {"analog_dpad": values(self.items if items is None else items).get(DPAD_KEY, "")}
        if self.kind == "pc98":
            out["np2_joymode"] = self.joy_option()["value"]
        return out

    def preview(self, tid, current=None):
        changes, opts = template_changes(tid)
        lines = [f"{base.PHYSICAL_NAME[pid]} → {self.labels.get(t, t)}" for pid, t in changes.items()
                 if t != DEFAULT_ID.get(pid, "")]
        joy = opts.get("np2_joymode")
        if joy and joy != current:
            lines.append("PC-98 手柄模式 → " + dict(JOY_CHOICES)[joy])
        if opts.get("analog_dpad") == "0":
            lines.append("摇杆不当十字键")
        elif opts.get("analog_dpad"):
            lines.append("左摇杆当十字键用")
        notes = [base.HOTKEY_NOTE] if "b4" in changes else []
        return (lines or ["和默认键位一样"]) + notes

    def notes(self):
        """Warnings about the core and about the keys in the file."""
        out = []
        if self.kind == "pc98":
            out.append(np2_note(self.opts, mapping(self.items)))
        elif self.kind == "dos":
            out.append("DOSBox-pure 也可以在游戏里按 L3 打开它自己的按键映射（每个游戏单独保存）；"
                       "键盘键由第二玩家发出，鼠标和默认键盘键不受影响。")
        elif self.kind == "msx":
            out.append("Select 打开 MSX 屏幕键盘，可以输入任何键。")
        if self.old:
            out.append("这个键位文件是旧写法，保存一次就会改成新写法")
        return out


def user_items(ld, record, platform):
    """(ld with the template's joymode, file lines) a user template gives: the default plus the template's rows."""
    options = record.get("options") or {}
    ld = ld.with_joymode(options.get("np2_joymode"))
    valid = {t["id"] for t in ld.targets()}
    items = template_items(ld, "default")
    changes = {}
    for pid, t in (record.get("rows") or {}).items():
        if pid in base.PHYSICAL_NAME and t in valid and (t != "" or pid in STICK_KEYS):
            changes[pid] = t
    dpad = options.get("analog_dpad")
    if dpad in [k for k, _ in DPAD_CHOICES]:
        set_value(items, DPAD_KEY, dpad if dpad != "" else None)
    apply_changes(items, changes)
    fix_ports(items)
    return ld, items


def user_entry(ld, record, platform):
    entry = {"id": record["id"], "name": record["name"], "about": "我的模板", "mine": True}
    try:
        ld, items = user_items(ld, record, platform)
    except KeymapError as e:
        return dict(entry, preview=["（" + str(e) + "）"], rows=ld.rows(), options=ld.option_values())
    table = ld.labels
    default = {pid: DEFAULT_ID.get(pid, "") for pid in PHYSICAL_IDS}
    new = mapping(items)
    lines = [f"{base.PHYSICAL_NAME[pid]} → {table.get(new[pid], new[pid]) if new[pid] else '保持摇杆原样'}"
             for pid in PHYSICAL_IDS if new[pid] != default[pid]]
    if values(items).get(DPAD_KEY) == "1":
        lines.append("左摇杆当十字键用")
    elif values(items).get(DPAD_KEY) == "2":
        lines.append("右摇杆当十字键用")
    elif values(items).get(DPAD_KEY) == "0":
        lines.append("摇杆不当十字键")
    valid = {t["id"] for t in ld.targets()}
    missing = []
    for pid, t in (record.get("rows") or {}).items():
        if pid in base.PHYSICAL_NAME and not (t in valid and (t != "" or pid in STICK_KEYS)):
            label = table.get(t) or key_label(t) or t or "（空）"
            if label not in missing:
                missing.append(label)
    preview = lines or ["和默认键位一样"]
    if missing:
        preview.append("（这个游戏没有：" + "、".join(missing) + "）")
    if new["b4"] != DEFAULT_ID["b4"] and new["b4"] != NOTHING:
        preview.append(base.HOTKEY_NOTE)
    options = ld.option_values(items)
    if ld.kind == "pc98":
        options["np2_joymode"] = (record.get("options") or {}).get("np2_joymode", "")
    return dict(entry, preview=preview, rows=ld.rows(items), options=options)


def describe(game, user=()):
    ld = Loaded(game)
    name = game.corename or game.core
    out = {"emulator": f"RetroArch（{name}）", "supported": True, "file": ld.path, "exists": ld.exists,
           "rows": ld.rows(), "targets": ld.targets(), "options": ld.all_options(), "warnings": ld.notes(),
           "templates": [], "message": ""}
    cur = mapping(ld.items)
    if cur["b4"] != DEFAULT_ID["b4"] and cur["b4"] != NOTHING:
        out["warnings"].append(base.HOTKEY_NOTE)
    for tid, tname, about in template_list(game.platform, ld.kind):
        where = "这个平台的默认键位" if ld.core_exists else "默认键位"
        ldt = template_ld(ld, tid)
        if tid == "default":
            preview = [f"删除这个游戏专用的键位文件，改回{where}"] if ld.exists else [f"现在用的就是{where}"]
        else:
            preview = ldt.preview(tid, ld.joymode())
        try:
            items = template_items(ld, tid)
        except KeymapError as e:
            preview, items, ldt = [f"（放不下：{e}）"], ld.items, ld
        # rows / options: the whole mapping the template gives, so the editor can load it, change it and save
        out["templates"].append({"id": tid, "name": tname, "about": about, "preview": preview,
                                 "rows": ldt.rows(items), "options": ldt.option_values(items)})
    out["templates"] += [user_entry(ld, r, game.platform) for r in user]
    return out


def template_items(ld, tid):
    """The file lines a template gives: it starts from the default (managed lines dropped, the core remap's put back)."""
    managed_keys = {key_of(p) for p in PHYSICAL_IDS} | {DPAD_KEY, DEVICE2_KEY}

    def managed(k):
        return k in managed_keys or k.startswith(KEY_P2)

    items = list(ld.items)
    drop_old(items, ld)
    items = [i for i in items if not (isinstance(i, tuple) and managed(i[0]))]
    items += [i for i in ld.base_items if isinstance(i, tuple) and managed(i[0])]
    if tid != "default":
        changes, opts = template_changes(tid)
        if opts.get("analog_dpad") is not None:
            set_value(items, DPAD_KEY, opts["analog_dpad"])
        apply_changes(items, changes)
    fix_ports(items)
    return items


def template_ld(ld, tid):
    """The game as it is once the template's joymode is set (labels and ignored outputs follow it)."""
    if tid not in TEMPLATE_IDS:
        return ld
    return ld.with_joymode(template_changes(tid)[1].get("np2_joymode"))


def write_joymode(game, ld, mode):
    """Set np2kai_joymode in the game's own core options file (copied from the core's when the game has none)."""
    path, core_path = ld.np2_paths()
    text = base.read_text(game.device, path)
    if text is None:
        text = base.read_text(game.device, core_path) or ""
    items = parse(text)
    set_value(items, "np2kai_joymode", mode)
    base.write_file(game.device, path, render(items))


def _write(game, ld, items):
    if not any(isinstance(i, tuple) for i in items):
        base.remove_file(game.device, ld.path)    # nothing left to remap
    else:
        base.write_file(game.device, ld.path, render(items))


def apply_template(game, tid, record=None, user=()):
    ld = Loaded(game)
    if record is not None:
        ld2, items = user_items(ld, record, game.platform)
        _write(game, ld, items)
        if uses_keys(items):
            ensure_override(game)
        joy = (record.get("options") or {}).get("np2_joymode")
        if ld.kind == "pc98" and joy in JOY_VALUES[1:] and joy != ld.joymode():
            write_joymode(game, ld, joy)
        return describe(game, user)
    if tid == "default":
        return reset(game, user)
    if tid not in [t[0] for t in template_list(game.platform, ld.kind)]:
        raise KeymapError("这个游戏没有这个模板")
    items = template_items(ld, tid)
    _write(game, ld, items)
    if uses_keys(items):
        ensure_override(game)
    joy = template_changes(tid)[1].get("np2_joymode") if tid in TEMPLATE_IDS else None
    if ld.kind == "pc98" and joy and joy != ld.joymode():
        write_joymode(game, ld, joy)
    return describe(game, user)


def save(game, rows, options=None, user=()):
    ld = Loaded(game)
    valid = {t["id"] for t in ld.targets()}
    changes = base.diff_rows(rows, ld.rows())
    for pid, t in changes.items():
        if t not in valid or (t == "" and pid not in STICK_KEYS):
            raise KeymapError("目标不对")
    joy = None
    for oid, val in (options or {}).items():
        if oid == "np2_joymode" and ld.kind == "pc98" and val in JOY_VALUES:
            joy = val if val and val != ld.joymode() else None
        elif oid != "analog_dpad" or val not in [k for k, _ in DPAD_CHOICES]:
            raise KeymapError("设置不对")
    items = [i for i in ld.items]
    drop_old(items, ld)
    if (options or {}).get("analog_dpad") is not None:
        val = options["analog_dpad"]
        set_value(items, DPAD_KEY, val if val != "" else None)
    apply_changes(items, changes)
    fix_ports(items)
    if items != ld.items:
        _write(game, ld, items)
    if uses_keys(items):
        ensure_override(game)
    if joy:
        write_joymode(game, ld, joy)
    return describe(game, user)


def set_core_default(game, tid, user=()):
    """Make a template the platform's default: written to the core's remap (and, for np2kai, the core's options),
    starting from the current core remap; the game's own file is not touched."""
    ld = Loaded(game)
    if tid not in [t[0] for t in template_list(game.platform, ld.kind)]:
        raise KeymapError("这个游戏没有这个模板")
    core = copy.copy(ld)
    core.items = list(ld.base_items)
    if ld.kind == "pc98":
        text = base.read_text(game.device, ld.np2_paths()[1])
        core.opts = values(parse(text)) if text is not None else {}
    core.relabel()
    items = template_items(core, tid)
    path = core_rmp_path(game.corename)
    if any(isinstance(i, tuple) for i in items):
        base.write_file(game.device, path, render(items))
    else:
        base.remove_file(game.device, path)
    if uses_keys(items):
        ensure_override(game)
    joy = template_changes(tid)[1].get("np2_joymode") if tid in TEMPLATE_IDS else None
    if ld.kind == "pc98" and joy:
        core_opt = ld.np2_paths()[1]
        opts = parse(base.read_text(game.device, core_opt) or "")
        set_value(opts, "np2kai_joymode", joy)
        base.write_file(game.device, core_opt, render(opts))
    return describe(game, user)


def reset(game, user=()):
    ld = Loaded(game)
    base.remove_file(game.device, ld.path)
    return describe(game, user)

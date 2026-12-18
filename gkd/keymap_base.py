"""Shared pieces of the per-game button mapping: the handheld's physical inputs, device file helpers, backups.

All device access goes through the Device API; paths here are absolute on the handheld (SSHDevice.path keeps an
absolute path as it is). Only WiFi (SSH) devices can change these files, the game card does not hold them.
"""
import posixpath
import time

KEEP_BACKUPS = 20
BACKUP_ROOT = "/storage/gkd_backup/keymaps"
NEED_WIFI = "键位设置只能在 WiFi 模式下修改"
GAME_RUNNING = "先退出游戏再改键位"
HOTKEY_NOTE = "注意：L1 也是掌机的系统快捷键（L1+Select+Start、L1+A、L1+X、L1+Y），游戏里用 L1 可能会误触，最好换到别的键。"

# The handheld's raw pad buttons (SDL index) and sticks, in the order they are listed to the user.
# F2 (10, hotkey key) and F1 (17, menu key) are never assigned.
BUTTONS = [(0, "B（下）"), (1, "A（右）"), (2, "X（上）"), (3, "Y（左）"), (4, "L1"), (5, "R1"), (6, "L2"), (7, "R2"),
           (8, "Select"), (9, "Start"), (11, "L3（侧键）"), (12, "R3（侧键）"), (13, "十字键 上"), (14, "十字键 下"),
           (15, "十字键 左"), (16, "十字键 右")]
STICKS = [("a0-", "左摇杆 向左"), ("a0+", "左摇杆 向右"), ("a1-", "左摇杆 向上"), ("a1+", "左摇杆 向下"),
          ("a2-", "右摇杆 向左"), ("a2+", "右摇杆 向右"), ("a3-", "右摇杆 向上"), ("a3+", "右摇杆 向下")]
PHYSICAL = [(f"b{i}", name) for i, name in BUTTONS] + STICKS
PHYSICAL_IDS = [pid for pid, _ in PHYSICAL]
PHYSICAL_NAME = dict(PHYSICAL)
L1 = "b4"


class KeymapError(Exception):
    """A message meant for the user (Chinese, plain words)."""


def need_wifi(device):
    if getattr(device, "kind", "") != "wifi":
        raise KeymapError(NEED_WIFI)


def need_idle(device):
    if device.game_running():
        raise KeymapError(GAME_RUNNING)


def read_file(device, path):
    """The bytes of a file on the handheld, or None when it does not exist."""
    try:
        return device.read_bytes(path)
    except FileNotFoundError:
        return None


def read_text(device, path):
    data = read_file(device, path)
    return None if data is None else data.decode("utf-8", errors="replace").replace("\r\n", "\n")


def backup_file(device, path, now=None):
    """Copy an existing file to /storage/gkd_backup/keymaps/<timestamp>/... before it is changed or deleted."""
    data = read_file(device, path)
    if data is None:
        return None
    t = time.time() if now is None else now
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(t)) + f"-{int(t * 1000) % 1000:03d}"
    rel = path[len("/storage/"):] if path.startswith("/storage/") else path.lstrip("/")
    dest = posixpath.join(BACKUP_ROOT, stamp, rel)
    device.write_bytes(dest, data)
    prune_backups(device)
    return dest


def prune_backups(device):
    try:
        names = sorted(e.name for e in device.listdir(BACKUP_ROOT) if e.is_dir)
    except (OSError, RuntimeError):
        return
    for old in names[:-KEEP_BACKUPS]:
        device.delete(posixpath.join(BACKUP_ROOT, old))


def write_file(device, path, text):
    """Back up the old file, then write the new text."""
    need_idle(device)
    backup_file(device, path)
    device.write_bytes(path, text.encode("utf-8"))


def remove_file(device, path):
    """Back up and delete; True when there was a file."""
    need_idle(device)
    if backup_file(device, path) is None:
        return False
    device.delete(path)
    return True


def row(pid, target, label):
    return {"id": pid, "name": PHYSICAL_NAME[pid], "target": target, "label": label}


def diff_rows(rows, current):
    """{physical id: new target} for the rows whose target differs from the current mapping."""
    now = {r["id"]: r["target"] for r in current}
    out = {}
    for r in rows:
        pid = r.get("id")
        if pid not in PHYSICAL_NAME:
            raise KeymapError("按键不对")
        target = r.get("target")
        if not isinstance(target, str):
            raise KeymapError("设置不对")
        if now.get(pid, "") != target:
            out[pid] = target
    return out

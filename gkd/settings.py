"""Settings stored as settings.json next to the program."""
import copy
import json
import os
import sys
from pathlib import Path

# Packaged (PyInstaller, build_exe.py): settings and data/ live next to 掌机管家.exe.
FROZEN = getattr(sys, "frozen", False)
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent.parent
SETTINGS_FILE = APP_DIR / "settings.json"

OS_KINDS = ("rocknix", "bananaos")
OS_LABELS = {"rocknix": "ROCKNIX", "bananaos": "BananaOS"}

ROMS_RULES = {
    "name": "roms",
    "path": "/storage/roms",
    "quick_depth": 3,
    "deep": ["savestates", "savefiles", "saves", "bios/dc", "psp", "MINIPLUS/nds", "MINIPLUS/ppsspp"],
    "prune": ["images", "videos", "manuals", "downloads", "themes", "cheats", "shaders",
              "System Volume Information"],
    "include": [
        "savestates/*", "savefiles/*", "saves/*",
        "*.srm", "*.sav", "*.sv", "*.rtc", "*.fs",
        "*.eep", "*.mpk", "*.sra", "*.fla",
        "*.mcd", "*.mcr", "*.mc",
        "*.dsv", "*.dss", "*.ml[0-9]",
        "*.lsd",
        "*.rpgsave", "*.rmmzsave", "pmz_localstorage.json",
        "*.state", "*.state[0-9]", "*.state[0-9][0-9]", "*.state.auto", "*.state*.png", "*.auto",
        "psp/PPSSPP/PSP/SAVEDATA/*", "psp/PPSSPP/PSP/PPSSPP_STATE/*",
        "psp/PSP/SAVEDATA/*", "psp/PSP/PPSSPP_STATE/*",
        "bios/dc/vmu_save_*",
    ],
    "exclude": ["*.zip", "*.7z", "*.chd", "*.iso", "*.cso", "*.pbp"],
}

CONFIG_RULES = {
    "name": "config",
    "path": "/storage/.config",
    "deep": [],
    "prune": ["cache", ".cache", "shaders", "overlays", "assets", "locale", "pipewire", "wireplumber",
              "syncthing"],
    "include": [
        "flycast/data/*",
        "drastic/backup/*", "drastic/savestates/*",
        "ppsspp/PSP/SAVEDATA/*", "ppsspp/PSP/PPSSPP_STATE/*",
        "duckstation/memcards/*", "duckstation/savestates/*",
        "mupen64plus/save/*",
    ],
    "exclude": ["*.log", "*.cfg", "*.ini"],
}


def default_roms_path(os_kind):
    return "/run/sd2/roms" if os_kind == "bananaos" else "/storage/roms"


def make_roots(os_kind, roms_path=None, base_roms_rule=None, base_config_rule=None):
    rpath = (roms_path or default_roms_path(os_kind)).rstrip("/") or "/"
    roms = copy.deepcopy(base_roms_rule or ROMS_RULES)
    roms["name"] = "roms"
    roms["path"] = rpath
    if os_kind == "bananaos":
        # BananaOS does not use ROCKNIX /storage/.config; keep only roms root so full scans never delete GKD config saves.
        return [roms]
    cfg = copy.deepcopy(base_config_rule or CONFIG_RULES)
    cfg["name"] = "config"
    return [roms, cfg]


def make_device(dev_id, name, model, os_kind="rocknix", host="", user="root",
                key="~/.ssh/gkd_ed25519", roms_path=None, roots=None):
    os_kind = os_kind if os_kind in OS_KINDS else "rocknix"
    rpath = (roms_path or default_roms_path(os_kind)).rstrip("/") or "/"
    if roots is None:
        roots = make_roots(os_kind, rpath)
    return {
        "id": dev_id,
        "name": name,
        "model": model,
        "os_kind": os_kind,
        "host": host,
        "user": user,
        "key": key,
        "roms_path": rpath,
        "roots": roots,
    }


DEFAULTS = {
    "host": "",                    # synced with the active device
    "user": "root",
    "key": "~/.ssh/gkd_ed25519",
    "dest": (APP_DIR / "saves").as_posix(),
    "auto_backup": False,
    "backup_on_connect": True,     # back up once each time the handheld comes online
    "backup_every_min": 120,       # then again every N minutes while it stays online (0 = never)
    "full_every_hours": 24,        # walk the whole card at most this often
    "check_every_sec": 60,         # how often to look whether the handheld is online
    "settle": 20,
    "keep_versions": 30,
    "max_size_mb": 128,
    "close_to_taskbar": True,
    "update_dir": "",              # folder with the system update packages
    "library_dir": "",             # the PC game library (one archive per platform)
    "web_enabled": False,          # phone web interface (same WiFi)
    "web_port": 8790,
    "web_pin": "",                 # 6 digits, made the first time the web interface is enabled
    "roots": [copy.deepcopy(ROMS_RULES), copy.deepcopy(CONFIG_RULES)],
    "active_device": "gkd-mini-plus",
    "devices": [],
}


class Settings(dict):
    def __init__(self):
        super().__init__(copy.deepcopy(DEFAULTS))
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):      # 文件内容不是对象（如 null）时忽略，别让启动崩掉
                self.update(saved)
        except (OSError, ValueError):
            pass
        self._migrate_devices()

    def _migrate_devices(self):
        devices = self.get("devices")
        if not isinstance(devices, list) or not devices:
            legacy_roots = self.get("roots")
            roms_rule = None
            cfg_rule = None
            if isinstance(legacy_roots, list):
                roms_rule = next((r for r in legacy_roots if isinstance(r, dict) and r.get("name") == "roms"), None)
                cfg_rule = next((r for r in legacy_roots if isinstance(r, dict) and r.get("name") == "config"), None)
            rpath = (roms_rule or {}).get("path") or "/storage/roms"
            gkd = make_device(
                "gkd-mini-plus", "GKD Mini Plus", "GKD Mini Plus", "rocknix",
                host=self.get("host", ""), user=self.get("user", "root"),
                key=self.get("key", "~/.ssh/gkd_ed25519"), roms_path=rpath,
                roots=make_roots("rocknix", rpath, roms_rule, cfg_rule),
            )
            banana = make_device(
                "rg-ds-plus", "RG DS Plus (BananaOS)", "RG DS Plus", "bananaos",
                host="", user="root", key=self.get("key", "~/.ssh/gkd_ed25519"),
                roms_path="/run/sd2/roms",
            )
            self["devices"] = [gkd, banana]
            self["active_device"] = gkd["id"]
        else:
            norm = []
            for idx, raw in enumerate(devices):
                if not isinstance(raw, dict):
                    continue
                os_kind = raw.get("os_kind") if raw.get("os_kind") in OS_KINDS else "rocknix"
                rpath = raw.get("roms_path")
                roots = raw.get("roots")
                if not rpath and isinstance(roots, list):
                    rr = next((r for r in roots if isinstance(r, dict) and r.get("name") == "roms"), None)
                    rpath = (rr or {}).get("path")
                rpath = (rpath or default_roms_path(os_kind)).rstrip("/") or "/"
                if not isinstance(roots, list) or not roots:
                    roots = make_roots(os_kind, rpath)
                norm.append({
                    "id": str(raw.get("id") or f"device-{idx + 1}"),
                    "name": str(raw.get("name") or raw.get("model") or f"掌机 {idx + 1}"),
                    "model": str(raw.get("model") or raw.get("name") or ""),
                    "os_kind": os_kind,
                    "host": str(raw.get("host") or ""),
                    "user": str(raw.get("user") or "root"),
                    "key": str(raw.get("key") or "~/.ssh/gkd_ed25519"),
                    "roms_path": rpath,
                    "roots": roots,
                })
            if not norm:
                norm = [make_device("gkd-mini-plus", "GKD Mini Plus", "GKD Mini Plus", "rocknix")]
            self["devices"] = norm
        self.sync_active_fields()

    def device_list(self):
        return self["devices"]

    def get_device(self, device_id=None):
        target = device_id or self.get("active_device")
        for d in self["devices"]:
            if d["id"] == target:
                return d
        return self["devices"][0]

    def set_active_device(self, device_id):
        dev = self.get_device(device_id)
        self["active_device"] = dev["id"]
        self.sync_active_fields()
        return dev

    def sync_active_fields(self):
        dev = self.get_device()
        self["active_device"] = dev["id"]
        self["host"] = dev["host"]
        self["user"] = dev["user"]
        self["key"] = dev["key"]
        self["roots"] = dev["roots"]

    def supports_sysupdate(self, dev=None):
        d = dev if isinstance(dev, dict) else self.get_device()
        return d.get("os_kind", "rocknix") == "rocknix"

    def supports_keymap(self, dev=None):
        d = dev if isinstance(dev, dict) else self.get_device()
        return d.get("os_kind", "rocknix") == "rocknix"

    def save(self):
        dev = self.get_device()
        for k in ("host", "user", "key", "roots"):
            if k in self and self[k] is not None:
                dev[k] = self[k]
        self.sync_active_fields()
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, SETTINGS_FILE)

    @property
    def key_path(self):
        return os.path.expanduser(self["key"])

    @property
    def dest(self):
        return Path(self["dest"])

    def root(self, name, dev=None):
        roots = dev["roots"] if isinstance(dev, dict) else self["roots"]
        return next((r for r in roots if r["name"] == name), None)

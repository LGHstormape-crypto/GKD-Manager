"""Platform folders: names and ROM extensions from ROCKNIX's es_systems.cfg, Chinese labels."""
import xml.etree.ElementTree as ET

from .settings import APP_DIR

ES_SYSTEMS = APP_DIR / "data" / "es_systems.cfg"

CHINESE = {
    "3do": "3DO", "3ds": "任天堂 3DS", "amiga": "Amiga", "amigacd32": "Amiga CD32",
    "amstradcpc": "Amstrad CPC", "arcade": "街机", "arduboy": "Arduboy",
    "atari2600": "雅达利 2600", "atari5200": "雅达利 5200", "atari7800": "雅达利 7800",
    "atari800": "雅达利 800", "atarijaguar": "雅达利美洲豹", "atarilynx": "雅达利 Lynx",
    "atarist": "雅达利 ST", "atomiswave": "Atomiswave 街机", "c64": "Commodore 64",
    "colecovision": "ColecoVision", "cps1": "CPS1 街机", "cps2": "CPS2 街机", "cps3": "CPS3 街机",
    "daphne": "激光影碟街机", "doom": "毁灭战士", "dreamcast": "世嘉 DC", "easyrpg": "RPG Maker",
    "famicom": "红白机（日版）", "fbn": "FinalBurn Neo 街机", "fds": "FC 磁碟机",
    "gameandwatch": "Game & Watch", "gamecube": "任天堂 GameCube", "gamegear": "世嘉 Game Gear",
    "gb": "Game Boy", "gba": "Game Boy Advance", "gbah": "GBA（汉化）", "gbc": "Game Boy Color",
    "gbch": "GBC（汉化）", "gbh": "GB（汉化）", "genesis": "世嘉 Genesis（美版 MD）",
    "genh": "MD（汉化）", "ggh": "Game Gear（汉化）", "intellivision": "Intellivision",
    "j2me": "Java 手机游戏", "mame": "MAME 街机", "mastersystem": "世嘉 Master System",
    "megacd": "世嘉 Mega CD", "megadrive": "世嘉 MD", "megadrive-japan": "世嘉 MD（日版）",
    "megadriveh": "MD（汉化）", "megaduck": "Mega Duck", "moonlight": "Moonlight 串流",
    "msx": "MSX", "msx2": "MSX2", "n64": "任天堂 64", "n64dd": "N64 磁碟机", "naomi": "NAOMI 街机",
    "nds": "任天堂 DS", "neocd": "Neo Geo CD", "neogeo": "Neo Geo", "nes": "红白机 FC/NES",
    "nesh": "FC（汉化）", "ngp": "Neo Geo Pocket", "ngpc": "Neo Geo Pocket Color",
    "ons": "ONScripter 视觉小说", "openbor": "OpenBOR 清版动作", "pc": "DOS 电脑游戏", "pc-8800": "NEC PC-8801",
    "pc-9800": "NEC PC-98", "pcengine": "PC Engine", "pcenginecd": "PC Engine CD", "pcfx": "PC-FX",
    "pico-8": "PICO-8", "pokemini": "Pokémon Mini", "ports": "移植游戏（Ports）", "ps2": "PS2",
    "psp": "PSP", "pspminis": "PSP Minis", "psx": "PS1", "rpgmaker": "RPG Maker MV/MZ",
    "rpgmz": "RPG Maker（启动器）", "satellaview": "Satellaview",
    "saturn": "世嘉土星", "scummvm": "ScummVM 冒险游戏", "sega32x": "世嘉 32X", "segacd": "世嘉 CD",
    "sfc": "超任 SFC（日版）", "sg-1000": "世嘉 SG-1000", "snes": "超任 SNES", "snesh": "超任（汉化）",
    "snesmsu1": "超任 MSU-1", "st-v": "世嘉 ST-V 街机", "sufami": "Sufami Turbo",
    "supergrafx": "SuperGrafx", "supervision": "Watara Supervision", "tg16": "TurboGrafx-16",
    "tg16cd": "TurboGrafx-CD", "tic-80": "TIC-80", "vectrex": "Vectrex", "videopac": "Videopac",
    "virtualboy": "Virtual Boy", "wonderswan": "WonderSwan", "wonderswancolor": "WonderSwan Color",
    "mplayer": "视频", "x68000": "X68000", "zxspectrum": "ZX Spectrum", "bios": "BIOS 文件", "savestates": "即时存档",
}

# Folders on the card that hold no games, or belong to the stock OS / Android.
NOT_GAMES = {"bios", "savestates", "screenshots", "backups", "update", "bezels", "cheat", "roms", "MINIPLUS",
             "Alarms", "Android", "Audiobooks", "BGM", "DCIM", "Documents", "Download", "Movies", "Music",
             "Notifications", "Pictures", "Podcasts", "Recordings", "Ringtones", "LOST.DIR", "FOUND.000",
             "@eaDir", "@tmp", "System Volume Information"}

# Files and folders inside a platform folder that are not games.
MEDIA_DIRS = {"images", "videos", "manuals", "media", "downloaded_images", "downloaded_videos"}


class System:
    def __init__(self, name, fullname, extensions):
        self.name = name
        self.fullname = fullname
        self.extensions = extensions

    @property
    def label(self):
        cn = CHINESE.get(self.name)
        return f"{cn}（{self.name}）" if cn else f"{self.fullname}（{self.name}）"


def load_systems():
    systems = {}
    try:
        root = ET.parse(ES_SYSTEMS).getroot()
    except (OSError, ET.ParseError):
        return systems
    for s in root.findall("system"):
        name = s.findtext("name")
        path = (s.findtext("path") or "").rstrip("/").rsplit("/", 1)[-1] or name
        exts = {e.lower() for e in (s.findtext("extension") or "").split()}
        systems[path] = System(path, s.findtext("fullname") or name, exts)
    if "rpgmaker" not in systems:
        systems["rpgmaker"] = System("rpgmaker", "RPG Maker MV/MZ", set())
    return systems


def system_for(systems, folder):
    return systems.get(folder) or System(folder, CHINESE.get(folder, folder), set())

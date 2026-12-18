"""GKD 掌机管家: back up game saves and manage games on the GKD Mini Plus, over WiFi or a card reader.

Start with pythonw (no console window). --minimized starts in the taskbar (used at Windows logon).
"""
import ctypes
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gkd.ui import App  # noqa: E402


def main():
    # One copy at a time: two copies backing up together would fight over the backup folder.
    ctypes.windll.kernel32.CreateMutexW(None, False, "GKDManagerSingleInstance")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        ctypes.windll.user32.MessageBoxW(None, "GKD 掌机管家已经在运行了（看看任务栏）。", "GKD 掌机管家", 0x40)
        return
    App(minimized="--minimized" in sys.argv).run()


if __name__ == "__main__":
    main()

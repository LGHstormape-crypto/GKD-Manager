"""Tk user interface."""
import os
import posixpath
import queue
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import gamelist, keymap, sysupdate
from .backup import BUSY, Backup
from .device import CardDevice, Cancelled, SSHDevice, find_cards
from .library import Library, cleanup_tmp, clean_dest, dest_choices, guess_platform, item_stem
from .settings import APP_DIR, CONFIG_RULES, OS_KINDS, ROMS_RULES, Settings, default_roms_path, make_device, make_roots
from .systems import MEDIA_DIRS, NOT_GAMES, load_systems, system_for
from .web import WebServer, web_urls

FONT = ("Microsoft YaHei UI", 10)
STARTUP_LINK = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup/GKD 掌机管家.lnk"


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def when(t):
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")


class Worker:
    """Runs device jobs one at a time off the UI thread; results come back on the UI thread."""

    def __init__(self, app):
        self.app = app
        self.jobs = queue.Queue()
        self.pending = set()
        threading.Thread(target=self._loop, daemon=True).start()

    def submit(self, label, fn, done=None, error=None, key=None):
        if key and key in self.pending:
            return False
        if key:
            self.pending.add(key)
        self.jobs.put((label, fn, done, error, key))
        return True

    def _loop(self):
        while True:
            label, fn, done, error, key = self.jobs.get()
            self.app.call(self.app.set_busy, label)
            try:
                result = fn()
            except Exception as e:  # shown to the user, the worker keeps going
                self.app.call(error or self.app.show_error, e)
            else:
                if done:
                    self.app.call(done, result)
            finally:
                self.pending.discard(key)
                self.app.call(self.app.set_busy, None)


class Monitor(threading.Thread):
    """Watches for the handheld(s) on WiFi and for game cards in a reader; starts automatic backups."""

    def __init__(self, app):
        super().__init__(daemon=True)
        self.app = app
        self.wifi_online = {}
        self.cards = None
        self.last_backup = {}
        self.retry = {}
        self.backed_cards = set()
        self.wake = threading.Event()

    def run(self):
        next_wifi = 0.0
        while True:
            now = time.time()
            cards = find_cards()
            if cards != self.cards:
                self.cards = cards
                self.app.call(self.app.update_devices)
            s = self.app.settings
            if now >= next_wifi:
                next_wifi = now + max(15, s["check_every_sec"])
                changed = False
                for cfg in list(s.device_list()):
                    dev_id = cfg["id"]
                    ssh_dev = SSHDevice(s, cfg)
                    online = ssh_dev.online() if cfg.get("host", "").strip() else False
                    prev = self.wifi_online.get(dev_id)
                    if online != prev:
                        self.wifi_online[dev_id] = online
                        changed = True
                        if online:
                            self.app.call(self.app.log, f"掌机已连上 WiFi：{cfg.get('name', dev_id)}（{cfg['host']}）")
                            if s.supports_sysupdate(cfg) and dev_id == s.get("active_device"):
                                self.app.call(self.app.update_tab.device_online)
                            self.last_backup[dev_id] = 0.0 if s["backup_on_connect"] else now
                    if online and s["auto_backup"]:
                        every = s["backup_every_min"] * 60
                        last = self.last_backup.get(dev_id, 0.0)
                        if self.retry.get(dev_id) or last == 0.0 or (every and now - last >= every):
                            self.app.call(self.app.backup, ssh_dev, False, True)
                if changed:
                    self.app.call(self.app.update_devices)
            present = {d for d, _ in cards}
            self.backed_cards &= present
            if s["auto_backup"]:
                for drive, volume in cards:
                    if drive not in self.backed_cards:
                        self.backed_cards.add(drive)
                        self.app.call(self.app.backup, CardDevice(s, drive, volume), False, True)
            self.wake.wait(3)
            self.wake.clear()

    def backup_done(self, result, device_id=None):
        retry = result == BUSY or bool(result and result.get("skipped"))
        if device_id:
            self.retry[device_id] = retry
            self.last_backup[device_id] = time.time()


class App:
    def __init__(self, minimized=False):
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
        self.settings = Settings()
        self.systems = load_systems()
        self.root = tk.Tk()
        self.root.title("掌机管家")
        self.root.geometry("1180x760")
        self.root.minsize(900, 600)
        self.root.option_add("*Font", FONT)
        style = ttk.Style(self.root)
        style.configure(".", font=FONT)
        style.configure("Treeview", rowheight=int(self.root.winfo_fpixels("1i") * 0.27))
        style.configure("Status.TLabel", foreground="#666")
        self.ui_calls = queue.Queue()
        self.cancel_flag = False
        self.log_file = None

        cleanup_tmp(self.settings)
        self.library = Library(self.settings, self.systems)
        self.backup_engine = Backup(self.settings, self.log)
        self.worker = Worker(self)
        self.web = WebServer(self)
        self._build()
        self.monitor = Monitor(self)
        self.root.after(50, self._pump)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.monitor.start()
        self.backup_tab.refresh()
        self.apply_web()
        if minimized:
            self.root.iconify()

    # ------------------------------------------------------------ plumbing

    def call(self, fn, *args):
        self.ui_calls.put((fn, args))

    def _pump(self):
        try:
            while True:
                fn, args = self.ui_calls.get_nowait()
                fn(*args)
        except queue.Empty:
            pass
        self.root.after(50, self._pump)

    def log(self, msg):
        """Thread-safe: shows the line in the log panel and appends it to gkdmanager.log."""
        line = f"{datetime.now():%H:%M:%S} {msg}"
        try:
            self.settings.dest.mkdir(parents=True, exist_ok=True)
            with open(self.settings.dest / "gkdmanager.log", "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d} {line}\n")
        except OSError:
            pass
        self.call(self.backup_tab.add_log, line)

    def show_error(self, e):
        self.log(f"出错：{e}")
        messagebox.showerror("出错了", str(e), parent=self.root)

    def set_busy(self, label):
        if label:
            self.busy_label.config(text=label)
            self.progress.config(mode="indeterminate")
            self.progress.start(15)
        else:
            self.busy_label.config(text="")
            self.progress.stop()
            self.progress.config(mode="determinate", value=0)
            self.cancel_button.pack_forget()

    def set_progress(self, done, total, speed, name):
        self.progress.stop()
        self.progress.config(mode="determinate", maximum=max(total, 1), value=done)
        left = (total - done) / speed if speed > 0 else 0
        self.busy_label.config(text=f"{name[-40:]}  {human(done)}/{human(total)}  {human(speed)}/s  "
                                    f"剩余约 {int(left // 60)} 分 {int(left % 60)} 秒")

    # ------------------------------------------------------------ layout

    def _build(self):
        top = ttk.Frame(self.root, padding=(10, 8, 10, 4))
        top.pack(fill="x")
        ttk.Label(top, text="设备：").pack(side="left")
        self.device_var = tk.StringVar()
        self.device_box = ttk.Combobox(top, textvariable=self.device_var, state="readonly", width=34)
        self.device_box.pack(side="left")
        self.device_box.bind("<<ComboboxSelected>>", lambda e: self.device_changed())
        self.device_state = ttk.Label(top, text="", width=16)
        self.device_state.pack(side="left", padx=8)
        ttk.Button(top, text="退出", command=self.quit).pack(side="right")
        self.cancel_button = ttk.Button(top, text="取消", command=self.cancel)
        self.progress = ttk.Progressbar(top, length=180)
        self.progress.pack(side="right", padx=6)
        self.busy_label = ttk.Label(top, text="", style="Status.TLabel")
        self.busy_label.pack(side="right")

        self.devices = [SSHDevice(self.settings, cfg) for cfg in self.settings.device_list()]
        self.tabs = ttk.Notebook(self.root)
        self.tabs.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        self.backup_tab = BackupTab(self)
        self.games_tab = GamesTab(self)
        self.library_tab = LibraryTab(self)
        self.update_tab = UpdateTab(self)
        self.settings_tab = SettingsTab(self)
        self.tabs.add(self.backup_tab.frame, text="  存档备份  ")
        self.tabs.add(self.games_tab.frame, text="  游戏管理  ")
        self.tabs.add(self.library_tab.frame, text="  电脑游戏库  ")
        self.tabs.add(self.update_tab.frame, text="  系统更新  ")
        self.tabs.add(self.settings_tab.frame, text="  设置  ")
        self.tabs.bind("<<NotebookTabChanged>>", lambda e: self.tab_changed())
        self.update_devices()

    def update_devices(self):
        s = self.settings
        monitor = getattr(self, "monitor", None)
        cards = (monitor.cards or []) if monitor else []
        wifi_devs = [SSHDevice(s, cfg) for cfg in s.device_list()]
        self.devices = wifi_devs + [CardDevice(s, d, v) for d, v in cards]
        labels = [d.label for d in self.devices]
        current = self.device_var.get()
        self.device_box.config(values=labels)
        if current not in labels:
            if cards:
                self.device_var.set(labels[-1])
            else:
                active_id = s.get("active_device")
                active_dev = next((d for d in wifi_devs if d.device_id == active_id), wifi_devs[0])
                self.device_var.set(active_dev.label)
            self.device_changed()
        self.show_device_state()

    def show_device_state(self, _online=None):
        dev = self.device
        if dev.kind == "card":
            self.device_state.config(text="● 已插入", foreground="#1a7f37")
            return
        monitor = getattr(self, "monitor", None)
        online = monitor.wifi_online.get(dev.device_id) if monitor else None
        if online:
            self.device_state.config(text="● 在线", foreground="#1a7f37")
        elif online is None:
            self.device_state.config(text="● 检查中…", foreground="#888")
        else:
            self.device_state.config(text="● 离线", foreground="#b42318")

    @property
    def device(self):
        if not getattr(self, "devices", None):
            return SSHDevice(self.settings)
        label = self.device_var.get()
        return next((d for d in self.devices if d.label == label), self.devices[0])

    def device_changed(self):
        dev = self.device
        if dev.kind == "wifi":
            self.settings.set_active_device(dev.device_id)
        self.show_device_state()
        current = self.tabs.select()
        if current == str(self.games_tab.frame):
            self.games_tab.load_platforms()
        elif current == str(self.library_tab.frame):
            self.library_tab.device_changed()
        elif current == str(self.update_tab.frame):
            self.update_tab.shown()

    def tab_changed(self):
        current = self.tabs.select()
        if current == str(self.games_tab.frame) and not self.games_tab.loaded_for == self.device.label:
            self.games_tab.load_platforms()
        elif current == str(self.library_tab.frame):
            self.library_tab.shown()
        elif current == str(self.update_tab.frame):
            self.update_tab.shown()

    def ready(self, device=None):
        device = device or self.device
        if device.kind == "wifi":
            online = self.monitor.wifi_online.get(device.device_id)
            if online is False:
                messagebox.showinfo("掌机不在线", f"连不上 {device.host}。确认掌机已开机并连上 WiFi，"
                                                  f"或者在“设置”里改掌机 IP。", parent=self.root)
                return False
        return True

    def cancel(self):
        self.cancel_flag = True

    def run_copy(self, label, fn, done, error=None):
        """Start a cancellable copy job with a progress bar."""
        self.cancel_flag = False
        self.cancel_button.pack(side="right")
        self.worker.submit(label, lambda: fn(lambda *a: self.call(self.set_progress, *a), lambda: self.cancel_flag),
                           done, error or self._copy_error)

    def _copy_error(self, e):
        if isinstance(e, Cancelled):
            self.log("已取消")
            self.games_tab.after_copy_cancel()
        else:
            self.show_error(e)

    # ------------------------------------------------------------ backup

    def backup(self, device, full=False, auto=False):
        def job():
            try:
                return self.backup_engine.sync(device, full)
            except Exception as e:
                self.backup_engine.fail(device, e)
                raise

        def done(result):
            if auto:
                self.monitor.backup_done(result, getattr(device, "device_id", None))
            self.backup_tab.refresh()

        def error(e):
            if auto:
                self.monitor.backup_done(None, getattr(device, "device_id", None))
                self.log(f"自动备份出错：{e}")
                self.backup_tab.refresh()
            else:
                self.show_error(e)

        if not auto and not self.ready(device):
            return
        self.worker.submit("自动备份中…" if auto else "备份中…", job, done, error, key=("backup", device.label))

    # ------------------------------------------------------------ window

    def on_close(self):
        if self.settings["auto_backup"] and self.settings["close_to_taskbar"]:
            self.root.iconify()
            self.log("窗口已最小化，自动备份继续在后台运行（点“退出”才会关闭）")
        else:
            self.quit()

    def apply_web(self):
        """Start, restart or stop the phone web interface to match the settings."""
        s = self.settings
        if not s["web_enabled"]:
            if self.web.running:
                self.web.stop()
                self.log("手机访问已关闭")
            return
        if self.web.running and self.web.port == s["web_port"]:
            return
        self.web.ensure_pin()
        try:
            self.web.start()
        except OSError as e:
            self.log(f"手机访问没能开启：{e}")
            messagebox.showerror("手机访问", f"端口 {s['web_port']} 打不开（可能被别的程序占用了），换一个端口试试。",
                                 parent=self.root)
            return
        urls = web_urls(self.web.port)
        self.log("手机访问已开启：" + ("  ".join(urls) if urls else f"端口 {self.web.port}（没找到电脑的局域网地址）"))

    def quit(self):
        self.web.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


# ================================================================ save backup tab

class BackupTab:
    def __init__(self, app):
        self.app = app
        f = self.frame = ttk.Frame(app.tabs, padding=10)
        bar = ttk.Frame(f)
        bar.pack(fill="x")
        ttk.Button(bar, text="立即备份", command=lambda: app.backup(app.device)).pack(side="left")
        ttk.Button(bar, text="完整扫描整张卡", command=lambda: app.backup(app.device, True)).pack(side="left", padx=6)
        ttk.Button(bar, text="打开备份文件夹", command=self.open_folder).pack(side="left")
        self.auto_var = tk.BooleanVar(value=app.settings["auto_backup"])
        ttk.Checkbutton(bar, text="自动备份", variable=self.auto_var, command=self.toggle_auto).pack(side="left", padx=16)
        self.auto_desc = ttk.Label(bar, style="Status.TLabel")
        self.auto_desc.pack(side="left")
        self.last = ttk.Label(f, text="", padding=(0, 8, 0, 4))
        self.last.pack(fill="x")

        search = ttk.Frame(f)
        search.pack(fill="x", pady=(0, 4))
        ttk.Label(search, text="搜索存档：").pack(side="left")
        self.query = tk.StringVar()
        self.query.trace_add("write", lambda *a: self.fill())
        ttk.Entry(search, textvariable=self.query, width=30).pack(side="left")
        self.recent_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(search, text="只看最近 90 天改过的", variable=self.recent_var,
                        command=self.fill).pack(side="left", padx=12)
        self.deleted_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(search, text="显示掌机上已删除的", variable=self.deleted_var,
                        command=self.refresh).pack(side="left")
        self.count = ttk.Label(search, style="Status.TLabel")
        self.count.pack(side="right")

        pane = ttk.PanedWindow(f, orient="vertical")
        pane.pack(fill="both", expand=True)
        box = ttk.Frame(pane)
        cols = ("path", "size", "mtime", "versions")
        self.tree = ttk.Treeview(box, columns=cols, show="headings", selectmode="extended")
        for c, text, w, anchor in (("path", "存档", 560, "w"), ("size", "大小", 90, "e"),
                                   ("mtime", "最后修改", 150, "center"), ("versions", "历史版本", 80, "center")):
            self.tree.heading(c, text=text, command=lambda c=c: self.sort_by(c))
            self.tree.column(c, width=w, anchor=anchor, stretch=c == "path")
        sb = ttk.Scrollbar(box, command=self.tree.yview)
        self.tree.config(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.tree.bind("<Double-1>", lambda e: self.show_versions())
        self.tree.bind("<Delete>", lambda e: self.delete_selected())
        pane.add(box, weight=3)

        logbox = ttk.Frame(pane)
        actions = ttk.Frame(logbox)
        actions.pack(fill="x", pady=4)
        ttk.Button(actions, text="历史版本 / 恢复到掌机…", command=self.show_versions).pack(side="left")
        ttk.Label(actions, text="（双击存档也可以）", style="Status.TLabel").pack(side="left", padx=6)
        ttk.Button(actions, text="清理历史版本…", command=lambda: ClearHistoryDialog(self)).pack(side="right")
        ttk.Button(actions, text="从掌机删除选中存档…", command=self.delete_selected).pack(side="right", padx=6)
        ttk.Label(actions, text="按住 Ctrl / Shift 可以多选", style="Status.TLabel").pack(side="right", padx=6)
        self.logtext = tk.Text(logbox, height=8, state="disabled", wrap="none", font=("Microsoft YaHei UI", 9))
        self.logtext.pack(fill="both", expand=True)
        pane.add(logbox, weight=1)
        self.rows = []
        self.sort = ("mtime", True)
        self.describe_auto()

    def add_log(self, line):
        self.logtext.config(state="normal")
        self.logtext.insert("end", line + "\n")
        if int(self.logtext.index("end").split(".")[0]) > 2000:
            self.logtext.delete("1.0", "500.0")
        self.logtext.see("end")
        self.logtext.config(state="disabled")

    def describe_auto(self):
        s = self.app.settings
        if not s["auto_backup"]:
            text = "（关闭：只在点按钮时备份）"
        else:
            parts = []
            if s["backup_on_connect"]:
                parts.append("掌机连上 WiFi 或插入读卡器时备份一次")
            if s["backup_every_min"]:
                parts.append(f"在线期间每 {s['backup_every_min']} 分钟一次")
            text = "（" + "，".join(parts or ["已开启"]) + "；玩游戏时不扫描）"
        self.auto_desc.config(text=text)

    def toggle_auto(self):
        self.app.settings["auto_backup"] = self.auto_var.get()
        self.app.settings.save()
        self.app.settings_tab.load()
        self.describe_auto()
        self.app.log("自动备份已" + ("开启" if self.auto_var.get() else "关闭"))
        if self.auto_var.get():
            if self.app.settings["backup_on_connect"]:
                self.app.monitor.last_backup.clear()
            else:
                now = time.time()
                for cfg in self.app.settings.device_list():
                    if (cfg.get("host") or "").strip():
                        self.app.monitor.last_backup[cfg["id"]] = now
            self.app.monitor.backed_cards.clear()
            self.app.monitor.wake.set()

    def open_folder(self):
        dest = self.app.settings.dest
        dest.mkdir(parents=True, exist_ok=True)
        os.startfile(dest)

    def refresh(self):
        st = self.app.backup_engine.status()
        if st:
            ok = "成功" if st.get("ok") else "失败"
            self.last.config(text=f"最近一次备份：{st['time'][:4]}-{st['time'][4:6]}-{st['time'][6:8]} "
                                  f"{st['time'][9:11]}:{st['time'][11:13]}  {st.get('device', '')}  {ok}  {st['result']}")
        else:
            self.last.config(text="还没有备份过")
        self.rows = self.app.backup_engine.saves(deleted=self.deleted_var.get())
        self.fill()

    def fill(self):
        q = self.query.get().strip().lower()
        recent = self.recent_var.get()
        cutoff = time.time() - 90 * 86400
        rows = [r for r in self.rows if (not q or q in r[1].lower()) and (not recent or r[3] >= cutoff)]
        key, rev = self.sort
        idx = {"path": 1, "size": 2, "mtime": 3, "versions": 4}[key]
        rows.sort(key=lambda r: r[idx], reverse=rev)
        self.tree.delete(*self.tree.get_children())
        for root, rel, size, mtime, n, gone in rows:
            label = rel if root == "roms" else f"[系统卡] {rel}"
            label = f"[已删除] {label}" if gone else label
            self.tree.insert("", "end", iid=f"{root}|{rel}", values=(label, human(size), when(mtime), n or ""))
        self.count.config(text=f"显示 {len(rows)} / 共 {len(self.rows)} 个")

    def sort_by(self, col):
        key, rev = self.sort
        self.sort = (col, not rev if key == col else col in ("mtime", "size", "versions"))
        self.fill()

    def show_versions(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("历史版本", "先在列表里选一个存档", parent=self.app.root)
            return
        root, rel = sel[0].split("|", 1)
        VersionsDialog(self.app, root, rel)

    def delete_selected(self):
        gone = {f"{r[0]}|{r[1]}" for r in self.rows if r[5]}
        items = [tuple(i.split("|", 1)) for i in self.tree.selection() if i not in gone]
        if not items:
            messagebox.showinfo("删除存档", "先在列表里选要删除的存档（掌机上已删除的不用再删）", parent=self.app.root)
            return
        dev = self.app.device
        if dev.kind != "wifi" and any(r != "roms" for r, _ in items):
            messagebox.showinfo("删除存档", "选中的存档有的在系统卡上，只能通过 WiFi 删除", parent=self.app.root)
            return
        if not self.app.ready(dev):
            return
        names = [rel for _, rel in items]
        if not messagebox.askyesno(
                "从掌机删除存档", f"从掌机（{dev.label}）上删除这 {len(items)} 个存档？\n\n" + "\n".join(names[:12])
                + ("\n…" if len(names) > 12 else "") + "\n\n删除前会先备份一次。电脑上的备份不会删除，会移到历史版本里，"
                "勾选“显示掌机上已删除的”可以找到并恢复。", icon="warning", parent=self.app.root):
            return
        self.app.worker.submit("删除存档中…", lambda: self.app.backup_engine.delete(dev, items),
                               lambda r: self.refresh())


class ClearHistoryDialog:
    """Delete old versions on the PC, for the selected saves or for all of them."""

    def __init__(self, tab):
        self.tab, self.app = tab, tab.app
        engine = self.app.backup_engine
        self.items = [tuple(i.split("|", 1)) for i in tab.tree.selection()]
        sel_n, sel_size = engine.history_usage(self.items) if self.items else (0, 0)
        all_n, all_size = engine.history_usage()
        if not all_n:
            messagebox.showinfo("清理历史版本", "没有历史版本可以清理", parent=self.app.root)
            return
        w = self.win = tk.Toplevel(self.app.root)
        w.title("清理历史版本")
        w.transient(self.app.root)
        w.resizable(False, False)
        f = ttk.Frame(w, padding=14)
        f.pack(fill="both")
        ttk.Label(f, text="删除电脑上保存的旧版本存档，腾出硬盘空间。每个存档的最新备份会保留。").pack(anchor="w")
        self.which = tk.StringVar(value="selected" if sel_n else "all")
        rb = ttk.Radiobutton(f, variable=self.which, value="selected",
                             text=f"只清理选中的 {len(self.items)} 个存档（{sel_n} 个版本，{human(sel_size)}）")
        rb.pack(anchor="w", pady=(10, 2))
        if not sel_n:
            rb.state(["disabled"])
        ttk.Radiobutton(f, variable=self.which, value="all",
                        text=f"清理全部存档（{all_n} 个版本，{human(all_size)}）").pack(anchor="w")
        ttk.Label(f, text="注意：删除后不能恢复。掌机上已删除的存档只剩历史版本，清理后就彻底没有了。",
                  style="Status.TLabel", wraplength=460).pack(anchor="w", pady=(10, 0))
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(12, 0))
        ttk.Button(bar, text="取消", command=w.destroy).pack(side="right")
        ttk.Button(bar, text="删除", command=self.run).pack(side="right", padx=6)
        w.grab_set()

    def run(self):
        items = self.items if self.which.get() == "selected" else None
        self.win.destroy()
        self.app.worker.submit("清理历史版本中…", lambda: self.app.backup_engine.clear_history(items),
                               lambda r: self.tab.refresh())


class VersionsDialog:
    def __init__(self, app, root, rel):
        self.app, self.root_name, self.rel = app, root, rel
        w = self.win = tk.Toplevel(app.root)
        w.title(f"历史版本 - {rel.rsplit('/', 1)[-1]}")
        w.geometry("640x420")
        w.transient(app.root)
        ttk.Label(w, text=rel, padding=10, wraplength=600).pack(fill="x")
        cols = ("label", "size", "mtime")
        self.tree = ttk.Treeview(w, columns=cols, show="headings", selectmode="browse")
        for c, text, width in (("label", "版本", 260), ("size", "大小", 100), ("mtime", "文件时间", 170)):
            self.tree.heading(c, text=text)
            self.tree.column(c, width=width, anchor="w" if c == "label" else "center")
        self.tree.pack(fill="both", expand=True, padx=10)
        self.versions = app.backup_engine.versions(root, rel)
        for i, (label, path) in enumerate(self.versions):
            st = path.stat()
            shown = label if label == "当前" else f"{label[:4]}-{label[4:6]}-{label[6:8]} {label[9:11]}:{label[11:13]}:{label[13:15]}{label[15:]}"
            self.tree.insert("", "end", iid=str(i), values=(shown, human(st.st_size), when(st.st_mtime)))
        if self.versions:
            self.tree.selection_set("0")
        bar = ttk.Frame(w, padding=10)
        bar.pack(fill="x")
        ttk.Button(bar, text="恢复到掌机", command=self.restore).pack(side="left")
        ttk.Button(bar, text="在文件夹中显示", command=self.reveal).pack(side="left", padx=6)
        ttk.Button(bar, text="关闭", command=w.destroy).pack(side="right")
        ttk.Label(w, text="恢复前会先把掌机上现在的存档备份成一个历史版本，恢复错了也能再恢复回来。",
                  style="Status.TLabel", padding=(10, 0, 10, 10)).pack(fill="x")

    def selected(self):
        sel = self.tree.selection()
        return self.versions[int(sel[0])] if sel else None

    def reveal(self):
        v = self.selected()
        if v:
            subprocess.Popen(["explorer", "/select,", str(v[1])])

    def restore(self):
        v = self.selected()
        if not v:
            return
        dev = self.app.device
        if self.root_name != "roms" and dev.kind != "wifi":
            messagebox.showinfo("恢复", "这个存档在系统卡上，只能通过 WiFi 恢复", parent=self.win)
            return
        if not self.app.ready(dev):
            return
        if not messagebox.askyesno("恢复到掌机", f"把这个版本写回掌机（{dev.label}）？\n\n{self.rel}\n版本：{v[0]}",
                                   parent=self.win):
            return
        self.app.worker.submit("恢复中…", lambda: self.app.backup_engine.restore(dev, self.root_name, self.rel, v[1]),
                               lambda r: (self.app.backup_tab.refresh(),
                                          messagebox.showinfo("恢复", "已恢复到掌机", parent=self.app.root)))
        self.win.destroy()


# ================================================================ games tab

class GamesTab:
    def __init__(self, app):
        self.app = app
        self.loaded_for = None
        self.platform = None
        self.cwd = ""          # path below the platform folder
        self.names = {}
        self.entries = []
        f = self.frame = ttk.Frame(app.tabs, padding=10)
        left = ttk.Frame(f)
        left.pack(side="left", fill="y")
        ttk.Label(left, text="平台").pack(anchor="w")
        self.ptree = ttk.Treeview(left, columns=("n",), show="tree headings", selectmode="browse", height=20)
        self.ptree.heading("#0", text="平台")
        self.ptree.heading("n", text="数量")
        self.ptree.column("#0", width=260)
        self.ptree.column("n", width=60, anchor="e")
        psb = ttk.Scrollbar(left, command=self.ptree.yview)
        self.ptree.config(yscrollcommand=psb.set)
        self.ptree.pack(side="left", fill="y", expand=True)
        psb.pack(side="left", fill="y")
        self.ptree.bind("<<TreeviewSelect>>", lambda e: self.platform_selected())
        self.empty_var = tk.BooleanVar(value=False)

        right = ttk.Frame(f, padding=(10, 0, 0, 0))
        right.pack(side="left", fill="both", expand=True)
        nav = ttk.Frame(right)
        nav.pack(fill="x")
        ttk.Button(nav, text="↑ 上一级", command=self.go_up).pack(side="left")
        self.where = ttk.Label(nav, text="", padding=(8, 0))
        self.where.pack(side="left")
        self.space = ttk.Label(nav, style="Status.TLabel")
        self.space.pack(side="right")
        self.refresh_es = ttk.Button(nav, text="让掌机刷新游戏列表", command=self.refresh_handheld)
        self.refresh_es.pack(side="right", padx=8)

        cols = ("name", "file", "size", "mtime")
        pane = ttk.PanedWindow(right, orient="horizontal")
        pane.pack(fill="both", expand=True, pady=6)
        box = ttk.Frame(pane)
        pane.add(box, weight=3)
        self.keys = KeyPanel(app, pane)
        pane.add(self.keys.frame, weight=2)
        self.tree = ttk.Treeview(box, columns=cols, show="headings", selectmode="extended")
        for c, text, w, anchor in (("name", "游戏", 220, "w"), ("file", "文件名", 150, "w"),
                                   ("size", "大小", 70, "e"), ("mtime", "修改时间", 110, "center")):
            self.tree.heading(c, text=text)
            self.tree.column(c, width=w, minwidth=60, anchor=anchor, stretch=c == "name")
        sb = ttk.Scrollbar(box, command=self.tree.yview)
        self.tree.config(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.tree.bind("<Double-1>", self.open_item)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.selection_changed())
        self.tree.bind("<Delete>", lambda e: self.delete())

        bar = ttk.Frame(right)
        bar.pack(fill="x")
        ttk.Button(bar, text="添加游戏文件…", command=self.add_files).pack(side="left")
        ttk.Button(bar, text="添加游戏文件夹…", command=self.add_folder).pack(side="left", padx=6)
        ttk.Button(bar, text="新建文件夹", command=self.new_folder).pack(side="left")
        ttk.Button(bar, text="删除选中", command=self.delete).pack(side="left", padx=6)
        ttk.Button(bar, text="刷新", command=self.reload).pack(side="left")
        self.all_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="显示全部文件", variable=self.all_var, command=self.fill).pack(side="left", padx=10)
        self.hint = ttk.Label(right, style="Status.TLabel", padding=(0, 6, 0, 0),
                              text="提示：添加或删除后，掌机要重新读取游戏列表（或重启）才会显示变化。删除游戏不会删除它的存档。")
        self.hint.pack(fill="x")

    # platforms

    def load_platforms(self):
        dev = self.app.device
        self.loaded_for = dev.label
        self.ptree.delete(*self.ptree.get_children())
        self.tree.delete(*self.tree.get_children())
        self.platform, self.cwd = None, ""
        self.where.config(text="")
        self.keys.show_hint(keymap.NEED_WIFI if dev.kind != "wifi" else "选一个游戏查看和修改键位")
        if dev.kind == "wifi":
            self.refresh_es.pack(side="right", padx=8, before=self.space)
        else:
            self.refresh_es.pack_forget()
        if dev.kind == "wifi" and self.app.monitor.wifi_online.get(dev.device_id) is False:
            self.where.config(text="掌机不在线")
            return

        def job():
            return platform_counts(dev), dev.free_space()

        def done(r):
            counts, (free, total) = r
            self.space.config(text=f"游戏卡剩余 {human(free)} / {human(total)}")
            rows = []
            for name, n in counts.items():
                if name in NOT_GAMES or name.startswith((".", "@")) or n == 0:
                    continue
                rows.append((system_for(self.app.systems, name).label, name, n))
            for label, name, n in sorted(rows, key=lambda r: r[1].lower()):
                self.ptree.insert("", "end", iid=name, text=label, values=(n,))

        self.app.worker.submit("读取平台…", job, done)

    def platform_selected(self):
        sel = self.ptree.selection()
        if not sel:
            return
        self.platform, self.cwd = sel[0], ""
        self.keys.show_hint()
        self.reload(names=True)

    # listing

    def rel(self, name=""):
        parts = [self.platform] + ([self.cwd] if self.cwd else []) + ([name] if name else [])
        return "/".join(parts)

    def reload(self, names=False):
        if not self.platform:
            return
        dev = self.app.device
        platform, cwd = self.platform, self.cwd

        def job():
            nm = gamelist.names(dev, platform) if names else None
            return nm, dev.listdir(self.rel()), dev.free_space()

        def done(r):
            nm, entries, (free, total) = r
            if (platform, cwd) != (self.platform, self.cwd):
                return
            if nm is not None:
                self.names = nm
            self.entries = entries
            self.space.config(text=f"游戏卡剩余 {human(free)} / {human(total)}")
            self.fill()

        self.app.worker.submit("读取游戏…", job, done)

    def fill(self):
        self.tree.delete(*self.tree.get_children())
        if not self.platform:
            return
        system = system_for(self.app.systems, self.platform)
        self.where.config(text=f"{system.label}  /{self.rel()}")
        show_all = self.all_var.get()
        dirs, files = [], []
        for e in self.entries:
            if e.name.startswith("."):
                continue
            if e.is_dir:
                if show_all or e.name not in MEDIA_DIRS:
                    dirs.append(e)
            elif (show_all or not system.extensions or Path(e.name).suffix.lower() in system.extensions
                  or (self.platform == "ons" and self.cwd)):   # inside an ONScripter game folder: all files
                files.append(e)
        for e in sorted(dirs, key=lambda e: e.name.lower()) + sorted(files, key=lambda e: e.name.lower()):
            key = f"{self.cwd}/{e.name}" if self.cwd else e.name
            name = self.names.get(key) or (e.name if e.is_dir else Path(e.name).stem)
            self.tree.insert("", "end", iid=e.name, values=(("📁 " if e.is_dir else "") + name,
                                                             "" if name == e.name else e.name,
                                                             "" if e.is_dir else human(e.size), when(e.mtime)))

    def selection_changed(self):
        """One game file selected: show its key mapping; folders and several items: a hint."""
        sel = self.tree.selection()
        entry = next((e for e in self.entries if len(sel) == 1 and e.name == sel[0]), None)
        if self.app.device.kind != "wifi":
            return self.keys.show_hint(keymap.NEED_WIFI)
        if entry is None or entry.is_dir or not self.platform:
            return self.keys.show_hint()
        rel = f"{self.cwd}/{entry.name}" if self.cwd else entry.name
        shown = self.keys.game
        if shown and self.keys.platform == self.platform and shown["file"] == rel:
            return
        self.keys.show_game(self.platform, rel, self.names.get(rel) or Path(entry.name).stem)

    def open_item(self, event):
        item = self.tree.identify_row(event.y)
        e = next((e for e in self.entries if e.name == item), None)
        if e and e.is_dir:
            self.cwd = f"{self.cwd}/{e.name}" if self.cwd else e.name
            self.keys.show_hint()
            self.reload()

    def go_up(self):
        if self.cwd:
            self.cwd = self.cwd.rsplit("/", 1)[0] if "/" in self.cwd else ""
            self.reload()

    # changes

    def _check_target(self):
        if not self.platform:
            messagebox.showinfo("游戏管理", "先在左边选一个平台", parent=self.app.root)
            return False
        return self.app.ready()

    def add_files(self):
        if not self._check_target():
            return
        system = system_for(self.app.systems, self.platform)
        types = [("游戏文件", " ".join(f"*{e}" for e in sorted(system.extensions)))] if system.extensions else []
        files = filedialog.askopenfilenames(parent=self.app.root, title=f"添加到 {system.label}",
                                            filetypes=types + [("所有文件", "*.*")])
        if files:
            self.upload(list(files))

    def add_folder(self):
        if not self._check_target():
            return
        folder = filedialog.askdirectory(parent=self.app.root, title="选择游戏文件夹（整个文件夹会复制过去）")
        if folder:
            self.upload([folder])

    def upload(self, sources):
        dev = self.app.device
        system = system_for(self.app.systems, self.platform)
        odd = [Path(s).name for s in sources if Path(s).is_file() and system.extensions
               and Path(s).suffix.lower() not in system.extensions]
        if odd and not messagebox.askyesno(
                "文件类型", f"{system.label} 通常不认这些文件：\n" + "\n".join(odd[:8])
                + "\n\n支持的格式：" + " ".join(sorted(system.extensions)) + "\n\n仍然添加吗？", parent=self.app.root):
            return
        size = 0
        for s in map(Path, sources):
            size += s.stat().st_size if s.is_file() else sum(p.stat().st_size for p in s.rglob("*") if p.is_file())
        existing = {e.name for e in self.entries}
        clash = [Path(s).name for s in sources if Path(s).name in existing]
        if clash and not messagebox.askyesno("已存在", "这些已经在卡上了，要覆盖吗？\n" + "\n".join(clash[:8]),
                                             parent=self.app.root):
            return
        dest = self.rel()
        new_items = [f"{dest}/{Path(s).name}" for s in sources if Path(s).name not in existing]
        self._new_items = new_items

        def job(progress, cancel):
            free, _ = dev.free_space()
            if size > free - (64 << 20):
                raise RuntimeError(f"游戏卡空间不够：需要 {human(size)}，只剩 {human(free)}")
            dev.upload(sources, dest, progress, cancel)
            return len(sources)

        def done(n):
            self.app.log(f"已添加 {n} 项到 {dest}（{human(size)}）")
            self.reload()
            if dev.kind == "wifi":
                self.offer_refresh()

        self.app.log(f"开始复制 {human(size)} 到 {dev.label} /{dest}")
        self.app.run_copy("复制中…", job, done)

    def after_copy_cancel(self):
        """Remove what a cancelled copy left half-written (only items that did not exist before)."""
        dev = self.app.device
        items = getattr(self, "_new_items", [])

        def job():
            for rel in items:
                dev.delete(rel)

        self.app.worker.submit("清理未复制完的文件…", job, lambda r: self.reload())

    def new_folder(self):
        if not self._check_target():
            return
        name = simple_input(self.app.root, "新建文件夹", "文件夹名称：")
        if not name:
            return
        if any(c in name for c in '\\/:*?"<>|'):
            messagebox.showerror("新建文件夹", '名称里不能有 \\ / : * ? " < > |', parent=self.app.root)
            return
        dev = self.app.device
        self.app.worker.submit("新建文件夹…", lambda: dev.mkdir(self.rel(name)), lambda r: self.reload())

    def delete(self):
        sel = list(self.tree.selection())
        if not sel or not self._check_target():
            return
        names = [self.tree.item(i, "values")[0] for i in sel]
        if not messagebox.askyesno(
                "删除游戏", f"从游戏卡上永久删除这 {len(sel)} 项？删除后不能恢复。\n\n" + "\n".join(names[:12])
                + ("\n…" if len(names) > 12 else "") + "\n\n（存档不会被删除，也已备份在电脑上）",
                icon="warning", parent=self.app.root):
            return
        dev = self.app.device
        platform, cwd = self.platform, self.cwd
        rels = [self.rel(n) for n in sel]

        def job():
            if dev.game_running():
                raise RuntimeError("掌机上正在玩游戏，先退出游戏再删除")
            for r in rels:
                dev.delete(r)
            below = [(f"{cwd}/{n}" if cwd else n) for n in sel]
            return gamelist.remove(dev, platform, below)

        def done(dropped):
            self.app.log(f"已删除 {len(rels)} 项" + (f"，并从游戏列表移除 {dropped} 条" if dropped else ""))
            self.reload(names=True)
            if dev.kind == "wifi":
                self.offer_refresh()

        self.app.worker.submit("删除中…", job, done)

    def offer_refresh(self):
        # Only a hint: the user refreshes by hand when all changes are done (no prompt after each one).
        self.app.log("改好后点“让掌机刷新游戏列表”，掌机上才会显示变化")

    def refresh_handheld(self, confirm=True):
        dev = self.app.device
        if dev.kind != "wifi" or not self.app.ready(dev):
            return
        if confirm and not messagebox.askyesno("游戏列表", "让掌机重新读取游戏列表？掌机界面会重新启动几秒钟。",
                                               parent=self.app.root):
            return

        def job():
            if dev.game_running():
                raise RuntimeError("掌机上正在玩游戏，先退出游戏")
            return dev.refresh_games()

        def done(msg):
            if msg:
                self.app.log(msg)
                messagebox.showinfo("游戏列表", msg, parent=self.app.root)
            else:
                self.app.log("掌机界面已重启，游戏列表已更新")

        self.app.worker.submit("掌机重新读取游戏列表…", job, done)


def platform_counts(dev):
    """{platform folder: number of entries that are not gamelist/media}"""
    if dev.kind == "wifi":
        skip = "|".join(["gamelist.xml"] + sorted(MEDIA_DIRS))
        out = dev.run(f"cd {dev.roms} && for d in */; do d=${{d%/}}; n=0; for f in \"$d\"/*; do "
                      f"[ -e \"$f\" ] || continue; case \"${{f##*/}}\" in {skip}) ;; *) n=$((n+1));; esac; done; "
                      f"echo \"$n|$d\"; done")
        counts = {}
        for line in out.splitlines():
            n, name = line.split("|", 1)
            counts[name] = int(n)
        return counts
    counts = {}
    for e in os.scandir(dev.base):
        if e.is_dir():
            try:
                counts[e.name] = sum(1 for x in os.scandir(e.path)
                                     if x.name != "gamelist.xml" and x.name not in MEDIA_DIRS)
            except OSError:
                counts[e.name] = 0
    return counts


def simple_input(parent, title, prompt, initial=""):
    win = tk.Toplevel(parent)
    win.title(title)
    win.transient(parent)
    win.resizable(False, False)
    ttk.Label(win, text=prompt, padding=(12, 12, 12, 4)).pack(anchor="w")
    var = tk.StringVar(value=initial)
    entry = ttk.Entry(win, textvariable=var, width=36)
    entry.pack(padx=12)
    entry.focus_set()
    entry.select_range(0, "end")
    result = []

    def ok(*_):
        result.append(var.get().strip())
        win.destroy()

    bar = ttk.Frame(win, padding=12)
    bar.pack(fill="x")
    ttk.Button(bar, text="确定", command=ok).pack(side="right")
    ttk.Button(bar, text="取消", command=win.destroy).pack(side="right", padx=6)
    win.bind("<Return>", ok)
    win.grab_set()
    parent.wait_window(win)
    return result[0] if result else ""


# ================================================================ PC game library tab

def ask_overwrite(parent, clashes):
    """覆盖 / 跳过 / 取消 for the files that are on the card already: "overwrite", "skip" or None."""
    win = tk.Toplevel(parent)
    win.title("掌机上已经有这些文件")
    win.transient(parent)
    win.resizable(False, False)
    shown = "\n".join(clashes[:10]) + (f"\n…（共 {len(clashes)} 个）" if len(clashes) > 10 else "")
    ttk.Label(win, text=f"这 {len(clashes)} 个文件已经在掌机上了：\n\n{shown}\n\n"
                        "覆盖：用电脑上的文件替换。\n跳过：保留掌机上的，只传新的。",
              padding=14, justify="left").pack(anchor="w")
    result = []
    bar = ttk.Frame(win, padding=(14, 0, 14, 14))
    bar.pack(fill="x")

    def pick(v):
        result.append(v)
        win.destroy()

    ttk.Button(bar, text="取消", command=win.destroy).pack(side="right")
    ttk.Button(bar, text="跳过", command=lambda: pick("skip")).pack(side="right", padx=6)
    ttk.Button(bar, text="覆盖", command=lambda: pick("overwrite")).pack(side="right")
    win.grab_set()
    parent.wait_window(win)
    return result[0] if result else None


class DestDialog:
    """Which handheld platform folder (and sub-folder) a transfer goes to."""

    def __init__(self, app, title, summary, platform, known, sub="", note=""):
        self.app = app
        self.result = None
        self.choices = dest_choices(app.systems)
        self.by_label = dict(self.choices)
        self.by_folder = {f: l for l, f in self.choices}
        win = self.win = tk.Toplevel(app.root)
        win.title(title)
        win.transient(app.root)
        win.resizable(False, False)
        ttk.Label(win, text=summary, padding=(14, 14, 14, 6), justify="left", wraplength=520).pack(anchor="w")
        form = ttk.Frame(win, padding=(14, 0))
        form.pack(fill="x")
        ttk.Label(form, text="放到掌机的哪个平台：").grid(row=0, column=0, sticky="w", pady=3)
        self.plat_var = tk.StringVar(value=self.by_folder.get(platform, platform))
        box = ttk.Combobox(form, textvariable=self.plat_var, values=[l for l, _ in self.choices], width=42)
        box.grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(form, text="再放进文件夹（可不填）：").grid(row=1, column=0, sticky="w", pady=3)
        self.sub_var = tk.StringVar(value=sub)
        ttk.Entry(form, textvariable=self.sub_var, width=44).grid(row=1, column=1, sticky="w", padx=6)
        self.where = ttk.Label(win, padding=(14, 8, 14, 0), justify="left", wraplength=520)
        self.where.pack(anchor="w")
        if note or not known:
            ttk.Label(win, style="Status.TLabel", padding=(14, 6, 14, 0), wraplength=520, justify="left",
                      text=note or "没认出这个压缩包是哪个平台，先放进同名文件夹，需要的话请在上面改。"
                      ).pack(anchor="w")
        bar = ttk.Frame(win, padding=14)
        bar.pack(fill="x")
        ttk.Button(bar, text="开始传输", command=self.ok).pack(side="right")
        ttk.Button(bar, text="取消", command=win.destroy).pack(side="right", padx=6)
        self.plat_var.trace_add("write", lambda *a: self.show())
        self.sub_var.trace_add("write", lambda *a: self.show())
        self.show()
        win.bind("<Return>", lambda e: self.ok())
        win.grab_set()
        app.root.wait_window(win)

    def value(self):
        text = self.plat_var.get().strip()
        platform = self.by_label.get(text, text)
        return clean_dest(platform, self.sub_var.get())

    def show(self):
        try:
            platform, sub = self.value()
        except ValueError as e:
            self.where.config(text=str(e), foreground="#b42318")
            return
        base = str(self.app.device.path("")).replace("\\", "/").rstrip("/")
        self.where.config(text="将放到：" + "/".join(p for p in (base, platform, sub) if p) + "/…", foreground="")

    def ok(self):
        try:
            self.result = self.value()
        except ValueError as e:
            messagebox.showerror("目标文件夹", str(e), parent=self.win)
            return
        self.win.destroy()


class LibraryTab:
    """The vendor game pack on the PC: browse archives and folders, copy what you pick to the handheld."""

    def __init__(self, app):
        self.app = app
        self.lib = app.library
        self.loaded = None          # library folder the left list shows
        self.item = None
        self.source = None
        self.cwd = ""
        self.marks = None
        self.items = {}
        f = self.frame = ttk.Frame(app.tabs, padding=10)
        left = ttk.Frame(f)
        left.pack(side="left", fill="y")
        ttk.Label(left, text="电脑上的游戏包").pack(anchor="w")
        self.ltree = ttk.Treeview(left, columns=("plat", "size", "n"), show="tree headings", selectmode="browse",
                                  height=20)
        for c, text, w, anchor in (("#0", "压缩包 / 文件夹", 150, "w"), ("plat", "平台", 170, "w"),
                                   ("size", "大小", 70, "e"), ("n", "游戏数", 60, "e")):
            self.ltree.heading(c, text=text)
            self.ltree.column(c, width=w, minwidth=40, anchor=anchor, stretch=False)
        lsb = ttk.Scrollbar(left, command=self.ltree.yview)
        self.ltree.config(yscrollcommand=lsb.set)
        self.ltree.pack(side="left", fill="y", expand=True)
        lsb.pack(side="left", fill="y")
        self.ltree.bind("<<TreeviewSelect>>", lambda e: self.item_selected())

        right = ttk.Frame(f, padding=(10, 0, 0, 0))
        right.pack(side="left", fill="both", expand=True)
        nav = ttk.Frame(right)
        nav.pack(fill="x")
        ttk.Button(nav, text="↑ 上一级", command=self.go_up).pack(side="left")
        self.crumbs = ttk.Frame(nav)
        self.crumbs.pack(side="left", padx=8)
        ttk.Button(nav, text="换文件夹…", command=self.change_folder).pack(side="right")
        ttk.Button(nav, text="刷新", command=self.refresh).pack(side="right", padx=6)
        find = ttk.Frame(right)
        find.pack(fill="x", pady=(6, 0))
        ttk.Label(find, text="搜索：").pack(side="left")
        self.search_var = tk.StringVar()
        ttk.Entry(find, textvariable=self.search_var, width=30).pack(side="left")
        self.search_var.trace_add("write", lambda *a: self.fill())
        self.status = ttk.Label(find, style="Status.TLabel", padding=(12, 0))
        self.status.pack(side="left")

        box = ttk.Frame(right)
        box.pack(fill="both", expand=True, pady=6)
        self.tree = ttk.Treeview(box, columns=("size", "n", "have"), show="tree headings", selectmode="extended")
        for c, text, w, anchor in (("#0", "名称", 380, "w"), ("size", "大小", 80, "e"),
                                   ("n", "里面的文件", 90, "e"), ("have", "掌机上", 100, "center")):
            self.tree.heading(c, text=text)
            self.tree.column(c, width=w, minwidth=50, anchor=anchor, stretch=c == "#0")
        sb = ttk.Scrollbar(box, command=self.tree.yview)
        self.tree.config(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.tree.bind("<Double-1>", self.open_item)
        self.tree.tag_configure("have", foreground="#1a7f37")

        bar = ttk.Frame(right)
        bar.pack(fill="x")
        ttk.Button(bar, text="传到掌机", command=self.transfer).pack(side="left")
        ttk.Button(bar, text="整个压缩包传到掌机（不解压）", command=self.transfer_archive).pack(side="left", padx=6)
        ttk.Button(bar, text="打开所在文件夹", command=self.reveal).pack(side="left")
        self.hint = ttk.Label(right, style="Status.TLabel", padding=(0, 6, 0, 0), wraplength=800, justify="left",
                              text="先在左边选一个压缩包，再在右边选游戏（按住 Ctrl / Shift 可以多选），点“传到掌机”。"
                                   "电脑上的游戏库只读，不会被改动。")
        self.hint.pack(fill="x")

    # ------------------------------------------------------------ the list of archives

    def shown(self):
        folder = self.app.settings["library_dir"]
        if self.loaded != folder:
            self.load_items()
        elif self.source:
            self.load_marks()

    def settings_changed(self):
        self.loaded = None
        if self.app.tabs.select() == str(self.frame):
            self.shown()

    def device_changed(self):
        self.shown()

    def refresh(self):
        self.lib.sources.clear()
        self.loaded = None
        self.load_items()

    def change_folder(self):
        p = filedialog.askdirectory(parent=self.app.root, initialdir=self.app.settings["library_dir"],
                                    title="选择电脑游戏库文件夹（里面放着各平台的压缩包）")
        if not p:
            return
        s = self.app.settings
        s["library_dir"] = p
        s.save()
        self.app.settings_tab.vars["library_dir"].set(p)
        self.loaded = None
        self.load_items()

    def load_items(self):
        folder = self.app.settings["library_dir"]
        self.loaded = folder
        self.item = self.source = self.marks = None
        self.ltree.delete(*self.ltree.get_children())
        self.tree.delete(*self.tree.get_children())
        self.show_crumbs()
        self.status.config(text="")

        def job():
            items = self.lib.items()
            return [(i, self.lib.summary(i)) for i in items]

        def done(rows):
            self.items = {i.name: i for i, _ in rows}
            for i, (label, games) in rows:
                self.ltree.insert("", "end", iid=i.name, text=("📁 " if i.is_dir else "") + i.name + (f"（{len(i.volumes)} 个分卷）" if len(i.volumes) > 1 else ""),
                                  values=(label, "文件夹" if i.is_dir else human(i.size),
                                          "" if games is None else games))
            if not rows:
                self.status.config(text="这个文件夹里没有压缩包")

        def error(e):
            self.loaded = None
            self.status.config(text=str(e).splitlines()[0])
            self.app.log(f"电脑游戏库：{e}")

        self.app.worker.submit("读取电脑游戏库…", job, done, error)

    def item_selected(self):
        sel = self.ltree.selection()
        item = self.items.get(sel[0]) if sel else None
        if not item or (self.item and self.item.name == item.name):
            return
        self.item, self.source, self.marks, self.cwd = item, None, None, ""
        self.search_var.set("")
        self.tree.delete(*self.tree.get_children())
        self.show_crumbs()
        need = self.lib.can_open(item)
        if need:
            self.status.config(text=need)
            messagebox.showinfo("电脑游戏库", need, parent=self.app.root)
            return
        self.status.config(text="")

        def job():
            return self.lib.source(item)

        def done(src):
            if self.item is not item:
                return
            self.source = src
            self.cwd = src.strip
            self.ltree.set(item.name, "plat", src.label)
            self.ltree.set(item.name, "n", src.games())
            self.fill()
            self.load_marks()

        def error(e):
            if self.item is item:
                self.item = None
            self.app.show_error(e)

        self.app.worker.submit(f"读取 {item.name} 的目录…（大的压缩包要几秒钟，只在第一次）", job, done, error)

    # ------------------------------------------------------------ what is on the handheld

    def load_marks(self):
        src = self.source
        self.marks = None
        if not src:
            return
        dev = self.app.device
        if src.platform == "":
            self.status.config(text="这是放在游戏卡根目录的文件，不检查掌机上有没有")
            return self.fill()
        if dev.kind == "wifi" and self.app.monitor.wifi_online.get(dev.device_id) is not True:
            self.status.config(text="掌机不在线，看不到哪些已经在掌机上")
            return self.fill()
        self.status.config(text="正在看掌机上已有哪些…")

        def job():
            return self.lib.marks(dev, src.platform)

        def done(marks):
            if src is self.source and dev.label == self.app.device.label:
                self.marks = marks
                self.status.config(text="")
                self.fill()

        def error(e):
            self.app.log(f"电脑游戏库：读不了掌机上的游戏（{e}）")
            if src is self.source:
                self.status.config(text="没能读到掌机上的游戏，看不到哪些已经在掌机上")

        self.app.worker.submit("看看掌机上已有哪些…", job, done, error)

    # ------------------------------------------------------------ browsing

    def show_crumbs(self):
        for w in self.crumbs.winfo_children():
            w.destroy()
        if not self.item:
            return
        parts = [("", self.item.name)]
        path = ""
        for p in (self.cwd.split("/") if self.cwd else []):
            path = f"{path}/{p}" if path else p
            parts.append((path, p))
        for i, (path, name) in enumerate(parts):
            if i:
                ttk.Label(self.crumbs, text="›").pack(side="left")
            ttk.Button(self.crumbs, text=name, style="Toolbutton", command=lambda p=path: self.goto(p)
                       ).pack(side="left")

    def goto(self, path):
        self.cwd = path
        self.search_var.set("")
        self.fill()

    def go_up(self):
        if self.source and self.cwd:
            self.goto(self.cwd.rsplit("/", 1)[0] if "/" in self.cwd else "")

    def open_item(self, event):
        item = self.tree.identify_row(event.y)
        if self.source and item and self.source.is_dir(item):
            self.goto(item)

    def fill(self):
        self.tree.delete(*self.tree.get_children())
        self.show_crumbs()
        src = self.source
        if not src:
            return
        query = self.search_var.get().strip()
        if query:
            paths = src.search(query)
        else:
            paths = [p for p, _ in src.children(self.cwd)]
        for p in paths:
            is_dir = src.is_dir(p)
            rel = src.below(p)
            name = (rel or p) if query else posixpath.basename(p)
            have = self.marks is not None and rel != "" and rel in self.marks
            self.tree.insert("", "end", iid=p, text=("📁 " if is_dir else "") + name,
                             values=(human(src.size.get(p, 0)), f"{src.count.get(p, 0)} 个" if is_dir else "",
                                     "掌机上已有" if have else ""), tags=("have",) if have else ())
        if query and len(paths) >= 500:
            self.status.config(text="找到的太多了，只显示前 500 个，请多输几个字")

    # ------------------------------------------------------------ transfers

    def reveal(self):
        if not self.item:
            return
        if self.item.is_dir:
            os.startfile(self.item.path)
        else:
            subprocess.Popen(["explorer", "/select,", str(self.item.path)])

    def transfer(self):
        sel = list(self.tree.selection())
        if not self.source:
            messagebox.showinfo("电脑游戏库", "先在左边选一个压缩包", parent=self.app.root)
            return
        if not sel:
            messagebox.showinfo("电脑游戏库", "先在右边选要传的游戏或文件夹（按住 Ctrl / Shift 可以多选）",
                                parent=self.app.root)
            return
        src = self.source
        dev = self.app.device
        if not self.app.ready(dev):
            return
        try:
            probe = self.lib.plan(src, sel, src.platform, "")
        except ValueError as e:
            messagebox.showinfo("电脑游戏库", str(e), parent=self.app.root)
            return
        n = sum(len(u.files) for u in probe.units)
        names = [posixpath.basename(p) for p in sel]
        summary = (f"从 {self.item.name} 传 {len(sel)} 项（共 {n} 个文件，{human(probe.size)}）到掌机：\n"
                   + "\n".join(names[:6]) + ("\n…" if len(names) > 6 else ""))
        dlg = DestDialog(self.app, "传到掌机", summary, src.platform, src.known)
        if dlg.result is None:
            return
        platform, sub = dlg.result
        try:
            plan = self.lib.plan(src, sel, platform, sub)
        except ValueError as e:
            messagebox.showinfo("电脑游戏库", str(e), parent=self.app.root)
            return
        self.start(dev, plan, f"{self.item.name} 的 {len(sel)} 项")

    def transfer_archive(self):
        item = self.item
        if not item or item.is_dir:
            messagebox.showinfo("电脑游戏库", "先在左边选一个压缩包（文件夹请用“传到掌机”）", parent=self.app.root)
            return
        dev = self.app.device
        if not self.app.ready(dev):
            return
        src = self.source
        platform = src.platform if src else guess_platform(self.app.systems, item_stem(item), "")[0]
        known = src.known if src else bool(platform)
        summary = (f"把压缩包 {item.name}（{human(item.size)}）原样复制到掌机，不解压。\n"
                   "适合要保持 .zip 的游戏文件；一般的游戏请选里面的文件，用“传到掌机”。")
        dlg = DestDialog(self.app, "整个压缩包传到掌机", summary, platform, known)
        if dlg.result is None:
            return
        try:
            plan = self.lib.plan_archive(item, *dlg.result)
        except ValueError as e:
            messagebox.showinfo("电脑游戏库", str(e), parent=self.app.root)
            return
        self.start(dev, plan, item.name)

    def start(self, dev, plan, what):
        def job():
            return self.lib.check(dev, plan)

        def checked(p):
            skip = False
            if p.clashes:
                answer = ask_overwrite(self.app.root, p.clashes)
                if answer is None:
                    return
                skip = answer == "skip"
                if skip and len(p.clashes) >= len(p.dest_files):
                    messagebox.showinfo("电脑游戏库", "这些文件都已经在掌机上了，没有要传的。", parent=self.app.root)
                    return
            self.run(dev, p, skip, what)

        self.app.worker.submit("检查掌机上的空间和同名文件…", job, checked)

    def run(self, dev, plan, skip, what):
        self.app.log(f"开始传输 {what} 到 {dev.label}（{human(plan.size)}）")

        def job(progress, cancel):
            return self.lib.run_transfer(dev, plan, skip, progress, cancel, self.app.log)

        def done(n):
            self.app.log(f"已传到掌机：{what}，共 {n} 个文件")
            self.marks = None
            self.app.games_tab.loaded_for = None
            self.load_marks()
            if dev.kind == "wifi":
                self.app.games_tab.offer_refresh()

        def error(e):
            if isinstance(e, Cancelled):
                self.app.log("已取消，电脑上的临时文件已清理，掌机上传到一半的文件已删除")
                self.marks = None
                self.load_marks()
            else:
                self.app.show_error(e)

        self.app.run_copy("解压并传输中…", job, done, error)


# ================================================================ key panel (inside the games tab)

TPL_HINT = "载入模板…"
TPL_SEP = "—— 我的模板 ——"


class KeyPanel:
    """The 键位 panel of 游戏管理: the mapping of the selected game file, edited in place, plus my templates."""
    WRAP = 380

    def __init__(self, app, parent):
        self.app = app
        self.platform = None
        self.game = None            # {"file": path below the platform folder, "title"} of the shown game
        self.data = None            # keymap.describe() of that game
        self.edit_vars, self.edit_ids, self.opt_vars = {}, {}, {}
        right = self.frame = ttk.LabelFrame(parent, text="键位", padding=8)
        self.title_var = tk.StringVar(value="选一个游戏查看和修改键位")
        ttk.Label(right, textvariable=self.title_var, font=("Microsoft YaHei UI", 11, "bold"), wraplength=self.WRAP,
                  justify="left").pack(anchor="w")
        self.info_var = tk.StringVar()
        ttk.Label(right, textvariable=self.info_var, style="Status.TLabel", wraplength=self.WRAP,
                  justify="left").pack(anchor="w", pady=(2, 0))
        self.warn_var = tk.StringVar()
        ttk.Label(right, textvariable=self.warn_var, foreground="#b54708", wraplength=self.WRAP,
                  justify="left").pack(anchor="w")

        line = ttk.Frame(right)
        line.pack(fill="x", pady=(6, 0))
        self.tpl_var = tk.StringVar(value=TPL_HINT)
        self.tpl_items = []          # what the dropdown lists: a template dict, or None for the separator
        self.loaded = None           # the template last chosen in the dropdown
        self.tpl_box = ttk.Combobox(line, textvariable=self.tpl_var, state="readonly", width=30)
        self.tpl_box.pack(side="left")
        self.tpl_box.bind("<<ComboboxSelected>>", lambda e: self.template_chosen())
        self.note_var = tk.StringVar()
        ttk.Label(right, textvariable=self.note_var, style="Status.TLabel", wraplength=self.WRAP,
                  justify="left").pack(anchor="w", pady=(3, 0))

        # the buttons and the preview are packed first (at the bottom) so a short window keeps them
        ttk.Label(right, style="Status.TLabel", padding=(0, 4, 0, 0), wraplength=self.WRAP, justify="left",
                  text="改键位前请先退出掌机上的游戏，每次修改前掌机上都会备份旧文件。"
                       "模板只存在这台电脑上，不需要连掌机。").pack(side="bottom", fill="x")
        bar = ttk.Frame(right)
        bar.pack(side="bottom", fill="x", pady=(6, 0))
        self.btns = {}
        for i, (key, text, cmd) in enumerate((
                ("save", "保存到游戏", self.save_edit), ("undo", "撤销修改", self.undo_edit),
                ("new", "存为新模板…", self.template_new), ("update", "更新模板", self.template_update),
                ("rename", "改名…", self.template_rename), ("delete", "删除模板…", self.template_delete),
                ("apply", "直接应用", self.apply_template), ("reset", "恢复默认…", self.reset))):
            b = self.btns[key] = ttk.Button(bar, text=text, command=cmd)
            b.grid(row=i // 3, column=i % 3, sticky="w", padx=(0, 6), pady=2)
        self.preview = tk.Text(right, height=4, width=40, state="disabled", relief="flat", background="#f6f6f6",
                               font=FONT)
        self.preview.pack(side="bottom", fill="x")

        self.body = ttk.Frame(right)
        self.body.pack(fill="both", expand=True, pady=6)
        self.edit_canvas = tk.Canvas(self.body, highlightthickness=0, width=300, height=120)
        self.edit_inner = ttk.Frame(self.edit_canvas)
        self.edit_sb = ttk.Scrollbar(self.body, command=self.edit_canvas.yview)
        self.edit_canvas.config(yscrollcommand=self.edit_sb.set)
        self.edit_canvas.create_window((0, 0), window=self.edit_inner, anchor="nw")
        self.edit_inner.bind("<Configure>", lambda e: self.edit_canvas.config(scrollregion=self.edit_canvas.bbox("all")))
        self.edit_sb.pack(side="right", fill="y")
        self.edit_canvas.pack(side="left", fill="both", expand=True)
        self.update_buttons()

    # ------------------------------------------------------------ which game

    def clear_detail(self, title="选一个游戏查看和修改键位"):
        self.game, self.data = None, None
        self.loaded, self.tpl_items = None, []
        self.title_var.set(title)
        self.info_var.set("")
        self.warn_var.set("")
        self.note_var.set("")
        self.tpl_box.config(values=[])
        self.tpl_var.set(TPL_HINT)
        self.clear_editor()
        self.set_preview("")
        self.update_buttons()

    def show_hint(self, text="选一个游戏查看和修改键位"):
        self.platform = None
        self.clear_detail(text)

    def show_game(self, platform, file, title):
        """Read and show the mapping of one game file (path below the platform folder)."""
        dev = self.app.device
        if dev.kind != "wifi":
            return self.show_hint(keymap.NEED_WIFI)
        if not self.app.settings.supports_keymap(dev.dev_cfg):
            return self.show_hint(f"当前设备（{dev.dev_cfg.get('name', dev.os_kind)}）暂不支持键位编辑，仅 ROCKNIX 机型可用")
        if self.app.monitor.wifi_online.get(dev.device_id) is False:
            return self.show_hint("掌机不在线")
        self.platform = platform
        game = {"file": file, "title": title}
        self.clear_detail(title)
        self.game = game
        self.info_var.set("正在读取…")

        def job():
            return keymap.describe(dev, platform, file, title)

        def done(data):
            if self.game is game:
                self.show_data(data)

        def error(e):
            if self.game is game:
                self.info_var.set("")
                self.warn_var.set(str(e) if isinstance(e, keymap.KeymapError) else f"读取键位失败：{e}")

        self.app.worker.submit("读取键位…", job, done, error)

    def show_data(self, data):
        self.data = data
        self.loaded = None
        self.title_var.set(data["title"])
        self.note_var.set("")
        if not data["supported"]:
            self.info_var.set(f"模拟器：{data['emulator'] or '—'}")
            self.warn_var.set(data["message"])
            self.tpl_items = []
            self.tpl_box.config(values=[])
            self.tpl_var.set(TPL_HINT)
            self.clear_editor()
            self.set_preview("")
            self.update_buttons()
            return
        state = "这个游戏有专用的键位文件" if data["exists"] else "现在用的是默认键位（还没有专用键位）"
        if data.get("shared"):
            state = "所有土星游戏共用一套键位"
        name = f"  ·  游戏：{data['gameName']}" if data.get("gameName") else ""
        self.info_var.set(f"模拟器：{data['emulator']}{name}\n{state}")
        self.warn_var.set("\n".join(data["warnings"]))
        self.fill_templates()
        self.start_edit()

    def fill_templates(self, select_id=None):
        """Refill the dropdown from self.data (built-ins, a separator, then the user's); keep/choose one."""
        templates = (self.data or {}).get("templates", [])
        mine = [t for t in templates if t.get("mine")]
        self.tpl_items = [t for t in templates if not t.get("mine")] + ([None] + mine if mine else [])
        self.tpl_box.config(values=[t["name"] if t else TPL_SEP for t in self.tpl_items])
        if select_id is None and self.loaded:
            select_id = self.loaded["id"]
        self.loaded = next((t for t in templates if t["id"] == select_id), None)
        self.tpl_var.set(self.loaded["name"] if self.loaded else TPL_HINT)
        if self.loaded:
            self.tpl_box.current(next(i for i, t in enumerate(self.tpl_items) if t and t["id"] == self.loaded["id"]))
        self.show_preview()
        self.update_buttons()

    def template_chosen(self):
        i = self.tpl_box.current()
        t = self.tpl_items[i] if 0 <= i < len(self.tpl_items) else None
        if t is None:                     # the separator: back to what was chosen
            self.tpl_var.set(self.loaded["name"] if self.loaded else TPL_HINT)
            return
        self.load_template(t)

    def show_preview(self):
        t = self.loaded
        self.set_preview(f"{t['about']}\n" + "\n".join(t["preview"]) if t else "")

    def set_preview(self, text):
        self.preview.config(state="normal")
        self.preview.delete("1.0", "end")
        self.preview.insert("1.0", text)
        self.preview.config(state="disabled")

    def update_buttons(self):
        ok = bool(self.data and self.data["supported"])
        mine = bool(ok and self.loaded and self.loaded.get("mine"))
        for key in ("save", "undo", "new", "reset"):
            self.btns[key].config(state="normal" if ok else "disabled")
        self.btns["apply"].config(state="normal" if ok and self.loaded else "disabled")
        for key in ("update", "rename", "delete"):
            if mine:
                self.btns[key].grid()
            else:
                self.btns[key].grid_remove()
        self.tpl_box.config(state="readonly" if ok else "disabled")

    def failed(self, e):
        if isinstance(e, keymap.KeymapError):
            self.app.log(f"键位：{e}")
            messagebox.showinfo("游戏键位", str(e), parent=self.app.root)
        else:
            self.app.show_error(e)

    def changed(self, data, what):
        self.app.log(f"键位：{data['title']} {what}")
        self.show_data(data)

    # ------------------------------------------------------------ actions on the game

    def apply_template(self):
        t, g = self.loaded, self.game
        if not t or not g:
            return
        if not messagebox.askyesno("应用模板", f"给“{g['title']}”应用模板“{t['name']}”？\n\n" + "\n".join(t["preview"]) +
                                   "\n\n旧的键位文件会先在掌机上备份。", parent=self.app.root):
            return
        dev, platform = self.app.device, self.platform

        def job():
            return keymap.apply_template(dev, platform, g["file"], t["id"], g["title"])

        self.app.worker.submit("应用键位模板…", job, lambda d: self.game is g and self.changed(d, f"应用模板 {t['name']}"),
                               self.failed)

    def reset(self):
        g = self.game
        if not g:
            return
        if (self.data or {}).get("shared"):
            ask = "把土星键位改回系统原始键位？所有土星游戏都会变。\n旧的键位文件会先在掌机上备份。"
        else:
            ask = f"删除“{g['title']}”专用的键位，改回默认键位？\n旧的键位文件会先在掌机上备份。"
        if not messagebox.askyesno("恢复默认", ask, parent=self.app.root):
            return
        dev, platform = self.app.device, self.platform

        def job():
            return keymap.reset(dev, platform, g["file"], g["title"])

        self.app.worker.submit("恢复默认键位…", job, lambda d: self.game is g and self.changed(d, "恢复默认键位"),
                               self.failed)

    # ------------------------------------------------------------ the editor

    def clear_editor(self):
        for w in self.edit_inner.winfo_children():
            w.destroy()
        self.edit_vars, self.edit_ids, self.opt_vars = {}, {}, {}

    def load_template(self, t):
        """Put the chosen template into the editor; nothing is written until 保存到游戏."""
        if not self.data or not self.data["supported"]:
            return
        self.loaded = t
        self.start_edit(t.get("rows"), t.get("options"))
        self.show_preview()
        self.update_buttons()
        self.note_var.set(f"已载入模板“{t['name']}”，点“保存到游戏”才会写到掌机")

    def undo_edit(self):
        """Back to the game's current mapping."""
        if self.data and self.data["supported"]:
            self.loaded = None
            self.tpl_var.set(TPL_HINT)
            self.note_var.set("")
            self.start_edit()
            self.show_preview()
            self.update_buttons()

    def start_edit(self, rows=None, values=None):
        data = self.data
        if not data or not data["supported"]:
            return
        rows = rows or data["rows"]
        self.clear_editor()
        label_of = {t["id"]: t["label"] for t in data["targets"]}
        for i, r in enumerate(rows):
            stick = r["id"].startswith("a")
            options = [t for t in data["targets"] if t.get("only") != "stick" or stick]
            if r["target"] and r["target"] not in {t["id"] for t in options}:
                options = options + [{"id": r["target"], "label": r["label"] or r["target"]}]
            ttk.Label(self.edit_inner, text=r["name"], width=12).grid(row=i, column=0, sticky="w", pady=1)
            var = tk.StringVar(value=label_of.get(r["target"], r["label"]))
            ttk.Combobox(self.edit_inner, textvariable=var, values=[t["label"] for t in options], state="readonly",
                         width=26).grid(row=i, column=1, sticky="w", padx=6)
            self.edit_vars[r["id"]] = var
            self.edit_ids[r["id"]] = {t["label"]: t["id"] for t in options}
        for j, o in enumerate(data.get("options", [])):
            at = len(rows) + j
            ttk.Label(self.edit_inner, text=o["name"], width=12).grid(row=at, column=0, sticky="w", pady=4)
            labels = {c["label"]: c["id"] for c in o["choices"]}
            value = (values or {}).get(o["id"], o["value"]) if values is not None else o["value"]
            var = tk.StringVar(value=next((c["label"] for c in o["choices"] if c["id"] == value),
                                          o["choices"][0]["label"]))
            ttk.Combobox(self.edit_inner, textvariable=var, values=list(labels), state="readonly",
                         width=26).grid(row=at, column=1, sticky="w", padx=6)
            self.opt_vars[o["id"]] = (var, labels)
        self.edit_canvas.yview_moveto(0)

    def collect(self):
        """(rows [{id, target}], options {id: value}) as the dropdowns show them."""
        rows = [{"id": pid, "target": self.edit_ids[pid].get(var.get(), "")} for pid, var in self.edit_vars.items()]
        options = {oid: labels.get(var.get(), "") for oid, (var, labels) in self.opt_vars.items()}
        return rows, options

    def save_edit(self):
        g, platform, dev = self.game, self.platform, self.app.device
        if not g:
            return
        rows, options = self.collect()

        def job():
            return keymap.save(dev, platform, g["file"], rows, options, g["title"])

        self.app.worker.submit("保存键位…", job, lambda d: self.game is g and self.changed(d, "保存键位"), self.failed)

    # ------------------------------------------------------------ my templates (no handheld needed)

    def refresh_templates(self, select_id, note):
        """Re-read the game's template list (labels and previews are per game); the editor stays as it is."""
        g, dev, platform = self.game, self.app.device, self.platform
        self.loaded = None

        def job():
            return keymap.describe(dev, platform, g["file"], g["title"])

        def done(data):
            if self.game is not g or not data["supported"]:
                return
            self.data["templates"] = data["templates"]
            self.fill_templates(select_id)
            self.note_var.set(note)

        self.app.worker.submit("读取键位…", job, done, self.failed)

    def template_new(self):
        if not self.data or not self.data["supported"]:
            return
        name = simple_input(self.app.root, "存为新模板", "给这个模板起个名字（最多 30 个字）：",
                            f"{self.game['title']} 的键位"[:30])
        if not name:
            return
        rows, options = self.collect()
        try:
            rec = keymap.template_save(self.data["kind"], rows, options, name)
        except keymap.KeymapError as e:
            return self.failed(e)
        self.app.log(f"键位：存为模板“{rec['name']}”")
        self.refresh_templates(rec["id"], f"已存为模板“{rec['name']}”，同类游戏也可以载入")

    def template_update(self):
        t = self.loaded
        if not t or not t.get("mine") or not messagebox.askyesno(
                "更新模板", f"用现在的设置覆盖模板“{t['name']}”？", parent=self.app.root):
            return
        rows, options = self.collect()
        try:
            rec = keymap.template_save(self.data["kind"], rows, options, t["name"], t["id"])
        except keymap.KeymapError as e:
            return self.failed(e)
        self.app.log(f"键位：更新模板“{rec['name']}”")
        self.refresh_templates(rec["id"], f"已更新模板“{rec['name']}”")

    def template_rename(self):
        t = self.loaded
        if not t or not t.get("mine"):
            return
        name = simple_input(self.app.root, "模板改名", "新的名字（最多 30 个字）：", t["name"])
        if not name or name == t["name"]:
            return
        try:
            rec = keymap.template_rename(t["id"], name)
        except keymap.KeymapError as e:
            return self.failed(e)
        self.app.log(f"键位：模板“{t['name']}”改名为“{rec['name']}”")
        self.refresh_templates(rec["id"], f"已改名为“{rec['name']}”")

    def template_delete(self):
        t = self.loaded
        if not t or not t.get("mine") or not messagebox.askyesno(
                "删除模板", f"删除模板“{t['name']}”？不会影响已经保存到游戏里的键位。", parent=self.app.root):
            return
        try:
            keymap.template_delete(t["id"])
        except keymap.KeymapError as e:
            return self.failed(e)
        self.app.log(f"键位：删除模板“{t['name']}”")
        self.refresh_templates(None, f"已删除模板“{t['name']}”")
        self.tpl_var.set(TPL_HINT)


# ================================================================ system update tab

class UpdateTab:
    """System update over WiFi (see sysupdate.py)."""
    SPEED = 3 << 20   # bytes/s, for the time estimate

    def __init__(self, app):
        self.app = app
        self.state = None
        self.packages = []
        self.current_pkg = None     # package identified by md5 (or None)
        self.busy = False           # a flow (check/upload/install) is running
        self.verifying = False
        self.rebooting = False
        self.known_pending = False
        f = self.frame = ttk.Frame(app.tabs, padding=12)

        box = ttk.LabelFrame(f, text="掌机当前系统", padding=8)
        box.pack(fill="x")
        self.info_var = tk.StringVar(value="还没有读取。点“刷新”。")
        ttk.Label(box, textvariable=self.info_var, justify="left").pack(anchor="w")
        self.ident_var = tk.StringVar()
        ttk.Label(box, textvariable=self.ident_var, style="Status.TLabel").pack(anchor="w")
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(6, 0))
        self.refresh_button = ttk.Button(row, text="刷新", command=self.refresh)
        self.refresh_button.pack(side="left")
        self.ident_button = ttk.Button(row, text="核对是哪个版本（约 30 秒）", command=self.identify)
        self.ident_button.pack(side="left", padx=8)

        pk = ttk.LabelFrame(f, text="更新包", padding=8)
        pk.pack(fill="both", expand=True, pady=8)
        top = ttk.Frame(pk)
        top.pack(fill="x")
        ttk.Label(top, text="更新包所在文件夹：").pack(side="left")
        self.dir_var = tk.StringVar(value=app.settings["update_dir"])
        ttk.Entry(top, textvariable=self.dir_var, width=48).pack(side="left", padx=6)
        ttk.Button(top, text="选择…", command=self.browse).pack(side="left")
        ttk.Button(top, text="重新查找", command=self.refresh_packages).pack(side="left", padx=6)
        self.tree = ttk.Treeview(pk, columns=("name", "date", "size"), show="headings", selectmode="browse", height=8)
        for col, text, w in (("name", "名称", 380), ("date", "日期", 150), ("size", "大小", 100)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, anchor="w")
        bar = ttk.Scrollbar(pk, orient="vertical", command=self.tree.yview)
        self.tree.config(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y", pady=(6, 0))
        self.tree.pack(fill="both", expand=True, pady=(6, 0))
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.update_buttons())

        act = ttk.LabelFrame(f, text="更新", padding=8)
        act.pack(fill="x")
        self.state_var = tk.StringVar()
        ttk.Label(act, textvariable=self.state_var, wraplength=900, justify="left").pack(anchor="w")
        row = ttk.Frame(act)
        row.pack(fill="x", pady=(6, 0))
        self.start_button = ttk.Button(row, text="开始更新…", command=self.start)
        self.reboot_button = ttk.Button(row, text="现在重启安装", command=self.reboot_now)
        self.withdraw_button = ttk.Button(row, text="撤销这次更新", command=self.withdraw)

        ttk.Label(f, style="Status.TLabel", wraplength=1000, justify="left",
                  text="WiFi 更新只替换系统（KERNEL、SYSTEM 和设备树），不改引导程序，存档、设置和游戏都保留。"
                       "更新时请插上充电器或保证电量 30% 以上。").pack(anchor="w", pady=(8, 0))
        self.refresh_packages()
        self.update_buttons()

    # ------------------------------------------------------------ helpers

    def visible(self):
        try:
            return self.app.tabs.index("current") == self.app.tabs.index(self.frame)
        except tk.TclError:
            return False

    def selected(self):
        sel = self.tree.selection()
        if not sel:
            return None
        return next((p for p in self.packages if p.name == sel[0]), None)

    def browse(self):
        d = filedialog.askdirectory(initialdir=self.dir_var.get() or None, parent=self.app.root)
        if d:
            self.dir_var.set(d)
            self.refresh_packages()

    def current_name(self):
        cur = (self.state or {}).get("current", "").split()
        return cur[0] if cur else None

    def same_as_device(self, pkg):
        """Is this package the one the handheld runs (identified by md5, or the kept 'current' record)?"""
        if pkg is None:
            return False
        if self.current_pkg is not None:
            return self.current_pkg.name == pkg.name
        return self.current_name() == pkg.name.replace(" ", "_")

    def refresh_packages(self):
        d = self.dir_var.get().strip()
        if d != self.app.settings["update_dir"]:
            self.app.settings["update_dir"] = d
            try:
                self.app.settings.save()
            except OSError:
                pass
        keep = self.selected().name if self.selected() else None
        try:
            self.packages = sysupdate.find_packages(d) if d else []
        except (OSError, RuntimeError) as e:
            self.packages = []
            self.app.log(f"读取更新包文件夹出错：{e}")
        self.tree.delete(*self.tree.get_children())
        for p in self.packages:
            mark = "（掌机当前）" if self.same_as_device(p) else ""
            try:
                self.tree.insert("", "end", iid=p.name, values=(p.name + mark, when(p.mtime), human(p.size)))
            except (OSError, tk.TclError):
                pass
        ids = self.tree.get_children()
        pick = keep if keep in ids else (ids[0] if ids else None)
        if pick:
            self.tree.selection_set(pick)
        self.update_buttons()

    def set_busy(self, busy):
        self.busy = busy
        self.update_buttons()

    def _wifi_dev(self):
        dev = self.app.device
        return dev if dev.kind == "wifi" else SSHDevice(self.app.settings)

    def update_buttons(self):
        for b in (self.start_button, self.reboot_button, self.withdraw_button):
            b.pack_forget()
        dev = self._wifi_dev()
        if not self.app.settings.supports_sysupdate(dev.dev_cfg):
            self.state_var.set(f"当前设备（{dev.dev_cfg.get('name', dev.os_kind)}）不支持 ROCKNIX WiFi 系统更新")
            self.start_button.pack(side="left")
            self.start_button.config(state="disabled")
            self.refresh_button.config(state="disabled")
            self.ident_button.config(state="disabled")
            return
        st = self.state
        locked = self.busy or self.verifying
        enabled = "disabled" if locked else "normal"
        if st is not None and st.get("queued"):
            name = (st.get("pending") or "").split()[:1]
            self.state_var.set(f"更新已准备好，下次开机时安装（{name[0] if name else '?'}）")
            self.reboot_button.pack(side="left")
            self.withdraw_button.pack(side="left", padx=8)
            self.reboot_button.config(state=enabled)
            self.withdraw_button.config(state=enabled)
        else:
            if not locked and not self.rebooting:
                self.state_var.set("")
            self.start_button.pack(side="left")
            ok = not locked and self.selected() is not None
            self.start_button.config(state="normal" if ok else "disabled")
        self.refresh_button.config(state="disabled" if self.busy else "normal")
        self.ident_button.config(state="disabled" if self.busy else "normal")

    # ------------------------------------------------------------ reading state

    def shown(self):
        self.refresh_packages()
        dev = self._wifi_dev()
        if not self.app.settings.supports_sysupdate(dev.dev_cfg):
            self.info_var.set("当前选中的设备不是 ROCKNIX 系统，不支持此页功能；请切回 ROCKNIX 设备。")
            self.update_buttons()
            return
        if self.app.monitor.wifi_online.get(dev.device_id):
            self.refresh()

    def device_online(self):
        self.rebooting = False
        if self.visible() or self.known_pending:
            self.refresh()

    def refresh(self):
        if self.busy:
            return
        dev = self._wifi_dev()
        if not self.app.settings.supports_sysupdate(dev.dev_cfg):
            self.info_var.set("当前选中的设备不是 ROCKNIX 系统，不支持 ROCKNIX WiFi 系统更新。")
            self.update_buttons()
            return
        self.app.worker.submit("读取掌机状态…", lambda: sysupdate.device_state(dev), self.got_state,
                               self.state_error, key="update-state")

    def state_error(self, e):
        self.app.log(f"读取掌机状态失败：{e}")
        if self.visible():
            self.info_var.set("读取不到掌机状态。确认掌机已开机并连上 WiFi，然后点“刷新”。")

    def got_state(self, st):
        self.state = st
        self.known_pending = bool(st.get("pending"))
        lines = [f"系统版本：{st.get('version', '?')}" + (f"（{st['build']}）" if st.get("build") else "")]
        if st.get("system_mtime"):
            lines.append(f"系统文件日期：{when(st['system_mtime'])}")
        if self.current_name():
            t = st["current"].split()
            date = f"（{when(int(t[4]))}）" if len(t) > 4 and t[4].isdigit() else ""
            lines.append(f"WiFi 更新的版本：{t[0]}{date}")
        if st.get("battery") is not None:
            charging = "（充电中）" if st.get("battery_status") in ("Charging", "Full") else ""
            lines.append(f"电量 {st['battery']}%{charging}")
        self.info_var.set("\n".join(lines))
        self.refresh_packages()
        if st.get("pending") and not st.get("queued") and not self.verifying:
            self.verify(st["pending"])

    def identify(self):
        dev = self._wifi_dev()
        if not self.app.settings.supports_sysupdate(dev.dev_cfg) or not self.app.ready(dev):
            return
        packages = list(self.packages)

        def done(pkg):
            self.current_pkg = pkg
            self.ident_var.set(f"掌机正在用：{pkg.name}" if pkg else "和电脑上的更新包都不一样")
            self.app.log(self.ident_var.get())
            self.refresh_packages()

        self.app.worker.submit("核对版本…（约 30 秒）", lambda: sysupdate.identify(dev, packages), done,
                               key="update-identify")

    def verify(self, pending):
        self.verifying = True
        self.update_buttons()
        dev = self._wifi_dev()
        name = pending.split()[0]

        def done(result):
            self.verifying = False
            self.known_pending = False
            ok, got = result
            if ok:
                self.app.log(f"更新完成：{name}")
                messagebox.showinfo("系统更新", f"更新完成：{name}", parent=self.app.root)
            else:
                self.app.log(f"更新没有装上：{name}（掌机上的校验值 {got}）")
                messagebox.showwarning("系统更新", "这次更新没有装上，掌机还在用原来的系统，存档和设置不受影响。"
                                                  "可以再试一次。", parent=self.app.root)
            self.current_pkg = None
            self.refresh()

        def error(e):
            self.verifying = False
            self.app.show_error(e)
            self.update_buttons()

        self.app.worker.submit("核对更新结果…", lambda: sysupdate.verify_installed(dev, pending), done, error,
                               key="update-verify")

    # ------------------------------------------------------------ update flow

    def start(self):
        pkg = self.selected()
        dev = self._wifi_dev()
        if pkg is None or self.busy or not self.app.settings.supports_sysupdate(dev.dev_cfg) or not self.app.ready(dev):
            return
        self.set_busy(True)

        def done(st):
            self.state = st
            problems = sysupdate.preflight(pkg, st)
            if problems:
                messagebox.showwarning("现在还不能更新", "\n\n".join(problems), parent=self.app.root)
                self.set_busy(False)
                return
            self.confirm(dev, pkg, st)

        def error(e):
            self.set_busy(False)
            self.app.show_error(e)

        self.app.worker.submit("读取掌机状态…", lambda: sysupdate.device_state(dev), done, error)

    def confirm(self, dev, pkg, st):
        left = sysupdate.remaining_upload(pkg, st)
        minutes = max(1, round(left / self.SPEED / 60))
        text = (f"更新到：{pkg.name}\n\n"
                f"会通过 WiFi 把系统传到掌机（约 {human(left)}，大约 {minutes} 分钟）。"
                f"存档、设置和游戏都会保留。\n\n"
                f"传完后掌机先打包约 3 分钟，再重启安装，屏幕显示更新进度约 5 分钟，期间不要关机、不要拔电。")
        notes = sysupdate.warnings(pkg, st)
        if notes:
            text += "\n\n注意：\n" + "\n".join(notes)
        if self.same_as_device(pkg):
            text += "\n\n掌机现在用的就是这个版本。要重新安装一遍吗？"
        else:
            text += "\n\n现在开始吗？"
        if not messagebox.askyesno("开始更新", text, parent=self.app.root):
            self.set_busy(False)
            return
        self.check_local(dev, pkg)

    def failed(self, e):
        if isinstance(e, Cancelled):
            self.app.log("已取消上传。已上传部分会保留，再点“开始更新”会接着传")
        else:
            self.app.show_error(e)
            self.app.log("已上传部分会保留，再点“开始更新”会接着传")
        self.set_busy(False)
        self.refresh()

    def check_local(self, dev, pkg):
        self.app.log(f"检查更新包：{pkg.name}")
        self.app.run_copy("检查更新包…", lambda prog, cancel: sysupdate.check_local(pkg, prog, cancel),
                          lambda _: self.upload(dev, pkg), self.failed)

    def upload(self, dev, pkg):
        def job(prog, cancel):
            st = sysupdate.device_state(dev)    # may have changed while the dialog was open
            problems = sysupdate.preflight(pkg, st)
            if problems:
                raise sysupdate.UpdateError("\n".join(problems))
            self.app.log(f"开始上传 {pkg.name}，还要传 {human(sysupdate.remaining_upload(pkg, st))}")
            sysupdate.upload(dev, pkg, st, prog, cancel)

        self.app.run_copy("上传系统…", job, lambda _: self.queue(dev, pkg), self.failed)

    def queue(self, dev, pkg):
        def done(_):
            self.app.log(f"{pkg.name} 已传到掌机并校验通过，等待重启安装")
            self.known_pending = True
            self.set_busy(False)
            self.ask_reboot(dev)

        def error(e):
            self.set_busy(False)
            self.app.show_error(e)
            self.refresh()

        self.app.worker.submit("准备安装…", lambda: sysupdate.queue_install(dev, pkg), done, error)

    def ask_reboot(self, dev):
        if messagebox.askyesno("更新已准备好", "已经准备好。现在重启掌机安装吗？\n（选“否”则下次开机时自动安装）",
                               parent=self.app.root):
            self.do_reboot(dev)
        else:
            self.refresh()

    def reboot_now(self):
        dev = self._wifi_dev()
        if self.busy or not self.app.settings.supports_sysupdate(dev.dev_cfg) or not self.app.ready(dev):
            return
        self.ask_reboot(dev)

    def do_reboot(self, dev):
        """Reboot after checking whether a game is running (its unsaved progress would be lost)."""
        def go(st):
            if st.get("game_running") == "yes" and not messagebox.askyesno(
                    "掌机正在玩游戏", "掌机上有游戏正在运行，重启会关掉游戏，没保存的进度会丢失。\n\n还要现在重启吗？",
                    parent=self.app.root):
                self.refresh()
                return
            self.set_busy(True)

            def done(_):
                self.app.log("已让掌机重启，开机后自动安装更新")
                self.rebooting = True
                self.set_busy(False)
                self.state_var.set("掌机正在重启并安装更新，完成后会自动重新连上…")

            def error(e):
                self.set_busy(False)
                self.app.show_error(e)

            self.app.worker.submit("重启掌机…", lambda: sysupdate.reboot(dev), done, error)

        self.app.worker.submit("读取掌机状态…", lambda: sysupdate.device_state(dev), go)

    def withdraw(self):
        dev = self._wifi_dev()
        if self.busy or not self.app.settings.supports_sysupdate(dev.dev_cfg) or not self.app.ready(dev):
            return
        if not messagebox.askyesno("撤销更新", "撤销后，下次开机不会安装这个更新。已上传的文件会留在掌机上，"
                                              "以后再更新不用重新传。\n\n确定撤销吗？", parent=self.app.root):
            return

        def done(_):
            self.app.log("已撤销这次更新")
            self.known_pending = False
            self.refresh()

        self.app.worker.submit("撤销更新…", lambda: sysupdate.withdraw(dev), done)


# ================================================================ settings tab

class SettingsTab:
    DEVICE_FIELDS = [
        ("name", "设备名称", "例如 GKD Mini Plus / RG DS Plus"),
        ("model", "设备型号", ""),
        ("host", "掌机 IP 地址", "建议在路由器里给掌机固定这个 IP"),
        ("user", "用户名", ""),
        ("key", "SSH 密钥文件", ""),
        ("roms_path", "掌机游戏目录路径", "ROCKNIX 默认 /storage/roms；BananaOS 默认 /run/sd2/roms"),
    ]
    FIELDS = [
        ("dest", "备份保存位置", str, ""),
        ("library_dir", "电脑游戏库文件夹", str, "放着各平台游戏压缩包的文件夹（“电脑游戏库”页用）"),
        ("backup_every_min", "在线期间每隔多少分钟再备份", int, "0 = 只在连上时备份一次"),
        ("full_every_hours", "每隔多少小时完整扫描整张卡", int, "完整扫描能找到深层文件夹里的新存档"),
        ("check_every_sec", "每隔多少秒检查掌机是否在线", int, "最少 15 秒"),
        ("keep_versions", "每个存档最多保留几个历史版本", int, ""),
        ("max_size_mb", "大于多少 MB 的文件不当存档", int, ""),
    ]
    CHECKS = [
        ("backup_on_connect", "掌机连上 WiFi 或插入读卡器时自动备份一次"),
        ("close_to_taskbar", "开着自动备份时，关闭窗口只最小化（继续在后台备份）"),
    ]

    def __init__(self, app):
        self.app = app
        f = self.frame = ttk.Frame(app.tabs, padding=16)
        form = ttk.Frame(f)
        form.pack(fill="x")
        self.vars = {}
        self.dev_vars = {}
        self._editing_id = None

        ttk.Label(form, text="配置机型").grid(row=0, column=0, sticky="w", pady=3)
        dev_bar = ttk.Frame(form)
        dev_bar.grid(row=0, column=1, columnspan=3, sticky="w", padx=8, pady=3)
        self.dev_pick_var = tk.StringVar()
        self.dev_pick = ttk.Combobox(dev_bar, textvariable=self.dev_pick_var, state="readonly", width=28)
        self.dev_pick.pack(side="left")
        self.dev_pick.bind("<<ComboboxSelected>>", lambda e: self.switch_device())
        ttk.Button(dev_bar, text="新增机型", command=self.add_device).pack(side="left", padx=6)
        self.del_dev_btn = ttk.Button(dev_bar, text="删除当前", command=self.delete_device)
        self.del_dev_btn.pack(side="left")

        ttk.Label(form, text="系统类型").grid(row=1, column=0, sticky="w", pady=3)
        self.os_var = tk.StringVar()
        self.os_box = ttk.Combobox(form, textvariable=self.os_var, values=list(OS_KINDS), state="readonly", width=16)
        self.os_box.grid(row=1, column=1, sticky="w", padx=8, pady=3)
        self.os_box.bind("<<ComboboxSelected>>", lambda e: self.os_changed())
        ttk.Label(form, text="rocknix 支持键位与 WiFi 更新；bananaos 专注存档/游戏传输", style="Status.TLabel").grid(
            row=1, column=3, sticky="w", padx=8)

        row = 2
        for key, label, note in self.DEVICE_FIELDS:
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=3)
            var = self.dev_vars[key] = tk.StringVar()
            ttk.Entry(form, textvariable=var, width=42).grid(row=row, column=1, sticky="w", padx=8)
            if key == "key":
                ttk.Button(form, text="选择…", command=lambda k=key: self.browse(k)).grid(row=row, column=2, sticky="w")
            if note:
                ttk.Label(form, text=note, style="Status.TLabel").grid(row=row, column=3, sticky="w", padx=8)
            row += 1

        for key, label, _, note in self.FIELDS:
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=3)
            var = self.vars[key] = tk.StringVar()
            ttk.Entry(form, textvariable=var, width=42).grid(row=row, column=1, sticky="w", padx=8)
            if key in ("dest", "library_dir"):
                ttk.Button(form, text="选择…", command=lambda k=key: self.browse(k)).grid(row=row, column=2, sticky="w")
            if note:
                ttk.Label(form, text=note, style="Status.TLabel").grid(row=row, column=3, sticky="w", padx=8)
            row += 1
        r = row
        for key, label in self.CHECKS:
            var = self.vars[key] = tk.BooleanVar()
            ttk.Checkbutton(form, text=label, variable=var).grid(row=r, column=0, columnspan=4, sticky="w", pady=3)
            r += 1
        self.startup_var = tk.BooleanVar(value=STARTUP_LINK.exists())
        ttk.Checkbutton(form, text="登录 Windows 时自动启动（最小化）", variable=self.startup_var,
                        command=self.toggle_startup).grid(row=r, column=0, columnspan=4, sticky="w", pady=3)

        web = ttk.LabelFrame(f, text="手机管理（用手机浏览器管理掌机，电脑要开着本程序）", padding=8)
        web.pack(fill="x", pady=(12, 0))
        self.web_var = tk.BooleanVar()
        ttk.Checkbutton(web, text="允许手机访问（同一 WiFi 下用手机浏览器打开）", variable=self.web_var
                        ).grid(row=0, column=0, columnspan=4, sticky="w", pady=2)
        ttk.Label(web, text="端口").grid(row=1, column=0, sticky="w", pady=2)
        self.port_var = tk.StringVar()
        ttk.Entry(web, textvariable=self.port_var, width=8).grid(row=1, column=1, sticky="w", padx=8)
        ttk.Label(web, text="PIN（手机上要输入）").grid(row=1, column=2, sticky="w", padx=(16, 0))
        self.pin_label = ttk.Label(web, font=("Consolas", 12, "bold"))
        self.pin_label.grid(row=1, column=3, sticky="w", padx=8)
        ttk.Button(web, text="换一个 PIN", command=self.new_pin).grid(row=1, column=4, sticky="w")
        self.web_urls = ttk.Label(web)
        self.web_urls.grid(row=2, column=0, columnspan=5, sticky="w", pady=2)
        ttk.Label(web, style="Status.TLabel", text="第一次开启时，Windows 可能会问是否允许 Python 访问网络："
                  "请选“专用网络”并点允许。").grid(row=3, column=0, columnspan=5, sticky="w")

        rules = ttk.LabelFrame(f, text="存档识别规则（高级，一行一个，* 可以匹配任意字符）", padding=8)
        rules.pack(fill="both", expand=True, pady=12)
        ttk.Label(rules, text="游戏卡上算作存档的文件：").grid(row=0, column=0, sticky="w")
        ttk.Label(rules, text="排除：").grid(row=0, column=1, sticky="w", padx=(12, 0))
        self.include = tk.Text(rules, height=9, width=60, font=("Consolas", 10))
        self.include.grid(row=1, column=0, sticky="nsew")
        self.exclude = tk.Text(rules, height=9, width=30, font=("Consolas", 10))
        self.exclude.grid(row=1, column=1, sticky="nsew", padx=(12, 0))
        rules.columnconfigure(0, weight=2)
        rules.columnconfigure(1, weight=1)
        rules.rowconfigure(1, weight=1)

        bar = ttk.Frame(f)
        bar.pack(fill="x")
        ttk.Button(bar, text="保存设置", command=self.save).pack(side="left")
        ttk.Button(bar, text="测试连接", command=self.test).pack(side="left", padx=6)
        ttk.Button(bar, text="恢复默认规则", command=self.default_rules).pack(side="left")
        self.dirty_label = ttk.Label(bar, text="", foreground="#c2410c")
        self.dirty_label.pack(side="left", padx=12)

        self._loading = False
        self._dirty = False
        for var in list(self.vars.values()) + list(self.dev_vars.values()) + [self.os_var, self.web_var, self.port_var]:
            var.trace_add("write", self._on_field_change)
        self.include.bind("<<Modified>>", self._on_rules_modified)
        self.exclude.bind("<<Modified>>", self._on_rules_modified)
        self.load()

    def _mark_dirty(self):
        if self._loading or self._dirty:
            return
        self._dirty = True
        self.dirty_label.config(text="有未保存的修改，请点“保存设置”或“测试连接”生效")

    def _clear_dirty(self):
        self._dirty = False
        self.include.edit_modified(False)
        self.exclude.edit_modified(False)
        self.dirty_label.config(text="")

    def _on_field_change(self, *_):
        self._mark_dirty()

    def _on_rules_modified(self, event):
        w = event.widget
        if w.edit_modified():
            w.edit_modified(False)
            self._mark_dirty()

    def _refresh_dev_picker(self):
        devs = self.app.settings.device_list()
        labels = [f"{d['name']} ({d['os_kind']})" for d in devs]
        self.dev_pick.config(values=labels)
        cur = self.app.settings.get_device(self._editing_id)
        self._editing_id = cur["id"]
        self.dev_pick_var.set(f"{cur['name']} ({cur['os_kind']})")
        self.del_dev_btn.config(state="normal" if len(devs) > 1 else "disabled")

    def _load_device_fields(self, dev):
        self._editing_id = dev["id"]
        self.os_var.set(dev.get("os_kind", "rocknix"))
        for key, _, _ in self.DEVICE_FIELDS:
            self.dev_vars[key].set(str(dev.get(key, "")))
        roms = self.app.settings.root("roms", dev) or ROMS_RULES
        self._set(self.include, roms["include"])
        self._set(self.exclude, roms["exclude"])

    def os_changed(self):
        os_kind = self.os_var.get()
        cur_roms = self.dev_vars["roms_path"].get().strip()
        if cur_roms in ("", "/storage/roms", "/run/sd2/roms"):
            self.dev_vars["roms_path"].set(default_roms_path(os_kind))

    def switch_device(self):
        idx = self.dev_pick.current()
        devs = self.app.settings.device_list()
        if 0 <= idx < len(devs):
            self._loading = True
            try:
                dev = self.app.settings.set_active_device(devs[idx]["id"])
                self._load_device_fields(dev)
                self._refresh_dev_picker()
                self._clear_dirty()
            finally:
                self._loading = False
            self.app.update_devices()

    def add_device(self):
        s = self.app.settings
        n = len(s.device_list()) + 1
        new_id = f"device-{n}"
        existing = {d["id"] for d in s.device_list()}
        while new_id in existing:
            n += 1
            new_id = f"device-{n}"
        dev = make_device(new_id, f"新掌机 {n}", "", "bananaos", key=s.get("key", "~/.ssh/gkd_ed25519"))
        s.device_list().append(dev)
        self._loading = True
        try:
            s.set_active_device(new_id)
            self._load_device_fields(dev)
            self._refresh_dev_picker()
        finally:
            self._loading = False
        self._mark_dirty()
        self.app.update_devices()

    def delete_device(self):
        s = self.app.settings
        devs = s.device_list()
        if len(devs) <= 1:
            return
        cur = s.get_device(self._editing_id)
        if not messagebox.askyesno("删除机型", f"确定删除设备配置“{cur['name']}”吗？（不会删除电脑上的备份）",
                                   parent=self.app.root):
            return
        devs[:] = [d for d in devs if d["id"] != cur["id"]]
        self._loading = True
        try:
            nxt = s.set_active_device(devs[0]["id"])
            self._load_device_fields(nxt)
            self._refresh_dev_picker()
        finally:
            self._loading = False
        self._mark_dirty()
        self.app.update_devices()

    def load(self):
        self._loading = True
        try:
            s = self.app.settings
            dev = s.get_device()
            self._load_device_fields(dev)
            self._refresh_dev_picker()
            for key, _, _, _ in self.FIELDS:
                self.vars[key].set(str(s[key]))
            for key, _ in self.CHECKS:
                self.vars[key].set(bool(s[key]))
            self.web_var.set(bool(s["web_enabled"]))
            self.port_var.set(str(s["web_port"]))
            self.show_web()
            self._clear_dirty()
        finally:
            self._loading = False

    def show_web(self):
        s = self.app.settings
        self.pin_label.config(text=s["web_pin"] or "（开启后自动生成）")
        urls = web_urls(s["web_port"])
        if not self.app.web.running:
            self.web_urls.config(text="手机访问还没开启")
        elif urls:
            self.web_urls.config(text="手机浏览器打开：" + "   或   ".join(urls))
        else:
            self.web_urls.config(text="没找到电脑的局域网地址，请确认电脑已连上家里的 WiFi 或网线")

    def new_pin(self):
        pin = self.app.web.new_pin()
        self.show_web()
        self.app.log("手机访问的 PIN 已更换，手机需要重新登录")
        return pin

    @staticmethod
    def _set(text, lines):
        text.delete("1.0", "end")
        text.insert("1.0", "\n".join(lines))

    @staticmethod
    def _lines(text):
        return [l.strip() for l in text.get("1.0", "end").splitlines() if l.strip()]

    def browse(self, key):
        if key in ("dest", "library_dir"):
            p = filedialog.askdirectory(parent=self.app.root, initialdir=self.vars[key].get())
            if p:
                self.vars[key].set(p)
        else:
            p = filedialog.askopenfilename(parent=self.app.root, initialdir=os.path.expanduser("~/.ssh"))
            if p:
                self.dev_vars[key].set(p)

    def save(self):
        s = self.app.settings
        try:
            for key, label, kind, _ in self.FIELDS:
                value = self.vars[key].get().strip()
                s[key] = kind(value)
                if kind is int and s[key] < 0:
                    raise ValueError(label)
        except ValueError:
            messagebox.showerror("设置", f"“{label}”要填一个不小于 0 的数字", parent=self.app.root)
            return
        for key, _ in self.CHECKS:
            s[key] = self.vars[key].get()
        try:
            port = int(self.port_var.get().strip())
            if not 1024 <= port <= 65535:
                raise ValueError(port)
        except ValueError:
            messagebox.showerror("设置", "“手机访问的端口”要填 1024 到 65535 之间的数字", parent=self.app.root)
            return

        dev = s.get_device(self._editing_id)
        os_kind = self.os_var.get() if self.os_var.get() in OS_KINDS else "rocknix"
        for key, _, _ in self.DEVICE_FIELDS:
            dev[key] = self.dev_vars[key].get().strip()
        dev["name"] = dev["name"] or dev["model"] or dev["id"]
        dev["os_kind"] = os_kind
        dev["roms_path"] = (dev["roms_path"] or default_roms_path(os_kind)).rstrip("/") or "/"
        old_roms = s.root("roms", dev)
        old_cfg = s.root("config", dev)
        dev["roots"] = make_roots(os_kind, dev["roms_path"], old_roms, old_cfg)
        roms = s.root("roms", dev)
        roms["include"] = self._lines(self.include)
        roms["exclude"] = self._lines(self.exclude)
        s.set_active_device(dev["id"])

        s["web_enabled"] = self.web_var.get()
        s["web_port"] = port
        s.save()
        self._refresh_dev_picker()
        self._clear_dirty()
        self.app.library_tab.settings_changed()
        self.app.apply_web()
        self.show_web()
        self.app.backup_tab.describe_auto()
        self.app.monitor.wifi_online.pop(dev["id"], None)
        self.app.update_devices()
        self.app.update_tab.shown()
        self.app.monitor.wake.set()
        self.app.log("设置已保存")

    def default_rules(self):
        self._set(self.include, ROMS_RULES["include"])
        self._set(self.exclude, ROMS_RULES["exclude"])

    def test(self):
        self.save()
        dev = SSHDevice(self.app.settings)

        def job():
            if not dev.online():
                raise RuntimeError(f"连不上 {dev.host}:22，掌机没开机、没连 WiFi，或者 IP 不对")
            free, total = dev.free_space()
            return free, total

        self.app.worker.submit("测试连接…", job, lambda r: messagebox.showinfo(
            "测试连接", f"连接成功（{dev.dev_cfg.get('name', '')}）。游戏卡剩余 {human(r[0])} / {human(r[1])}",
            parent=self.app.root))

    def toggle_startup(self):
        if self.startup_var.get():
            if getattr(sys, "frozen", False):     # packaged: 掌机管家.exe
                exe, args = sys.executable, "--minimized"
            else:
                pyw = Path(sys.executable).with_name("pythonw.exe")
                exe = str(pyw) if pyw.exists() else shutil.which("pythonw") or sys.executable
                args = f'"{APP_DIR / "gkdmanager.pyw"}" --minimized'
            ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK);"
                  "$s.TargetPath=$env:EXE;$s.Arguments=$env:ARGS;$s.WorkingDirectory=$env:DIR;$s.Save()")
            env = dict(os.environ, LNK=str(STARTUP_LINK), EXE=exe, ARGS=args, DIR=str(APP_DIR))
            subprocess.run(["powershell", "-NoProfile", "-Command", ps], env=env,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            self.app.log("已设置登录 Windows 时自动启动")
        else:
            STARTUP_LINK.unlink(missing_ok=True)
            self.app.log("已取消自动启动")

"""Phone-friendly web interface. The PC hosts it and manages the handheld for the phone (same WiFi).

Every device job goes through the App's Worker, so the phone and the desktop never use the handheld at once.
"""
import hmac
import ipaddress
import json
import posixpath
import re
import secrets
import shutil
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from . import gamelist, keymap
from .backup import BUSY
from .device import Cancelled, SSHDevice
from .library import clean_dest, dest_choices
from .settings import APP_DIR
from .systems import CHINESE, MEDIA_DIRS, NOT_GAMES, system_for

INDEX = APP_DIR / "data" / "web.html"
VERSION = "1.0"
SESSION_SECONDS = 7 * 86400
LOGIN_TRIES, LOGIN_WINDOW = 5, 300
SPACE_MARGIN = 64 << 20
OFFLINE = "掌机不在线，确认掌机已开机并连上 WiFi"
PRIVATE_NETS = [ipaddress.ip_network(n) for n in
                ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")]
BAD_NAME = re.compile(r'[\x00-\x1f\\/:*?"<>|]')
FILE_DOWNLOAD_MAX = 1 << 30     # largest file the phone may download
DRIVE = re.compile(r"^[A-Za-z]:")


class ApiError(Exception):
    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


def is_private_ip(ip):
    """True for loopback and home-network addresses; anything else is refused."""
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_loopback or any(addr in n for n in PRIVATE_NETS)


def lan_ips():
    """The PC's private IPv4 addresses (not loopback or link-local), the one used for the default route first."""
    found = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # sends nothing; just picks the outgoing interface
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        found += [a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError:
        pass
    out = []
    for ip in found:
        addr = ipaddress.ip_address(ip)
        if addr.is_private and not addr.is_loopback and not addr.is_link_local and ip not in out:
            out.append(ip)
    return out


def web_urls(port):
    return [f"http://{ip}:{port}" for ip in lan_ips()]


def clean_rel(value, empty=False):
    """A relative "/" path with no "..", no leading "/" and no backslashes, or ApiError."""
    bad = ApiError(400, "路径不对")
    if not isinstance(value, str) or len(value) > 1024:
        raise bad
    if value == "" and empty:
        return ""
    if value.startswith("/") or "\\" in value or any(ord(c) < 32 for c in value):
        raise bad
    for part in value.split("/"):
        if part in ("", ".", "..") or DRIVE.match(part):
            raise bad
    return value


def clean_dir(value):
    """A folder inside a platform folder (platform[/subdir...])."""
    value = clean_rel(value)
    parts = value.split("/")
    if parts[0] in NOT_GAMES or parts[0].startswith((".", "@")) or any(p in MEDIA_DIRS for p in parts):
        raise ApiError(400, "这个文件夹不能在手机上管理")
    return value


def clean_name(value):
    """One file or folder name (no path)."""
    if not isinstance(value, str) or not value or len(value) > 255 or "/" in value:
        raise ApiError(400, "文件名不对")
    clean_rel(value)
    if value.startswith(".") or value in MEDIA_DIRS or value == "gamelist.xml":
        raise ApiError(400, "这个文件不能在手机上管理")
    return value


def clean_upload_name(value):
    """A file name that is also safe to create on this Windows PC."""
    clean_name(value)
    if BAD_NAME.search(value) or value.endswith((" ", ".")):
        raise ApiError(400, "文件名里有不能用的符号")
    return value


def short_label(systems, folder):
    """Chinese platform name without the folder in brackets."""
    return CHINESE.get(folder) or system_for(systems, folder).fullname


def stamp_text(label):
    """20260101-120000 -> 2026-01-01 12:00:00 (anything after it is kept)."""
    if re.match(r"\d{8}-\d{6}", label):
        return f"{label[:4]}-{label[4:6]}-{label[6:8]} {label[9:11]}:{label[11:13]}:{label[13:15]}{label[15:]}"
    return label


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # on Windows this would let another program share the port

    def handle_error(self, request, client_address):
        pass  # dropped connections are normal on a phone; pythonw has no stderr anyway


class WebServer:
    """Owns the HTTP server. `app` needs settings, systems, worker, backup_engine, log and call."""

    def __init__(self, app):
        self.app = app
        self.httpd = None
        self.port = None
        self.sessions = {}      # token -> expiry
        self.fails = {}         # ip -> [times of wrong PINs]
        self.lock = threading.Lock()
        self.cache = {}
        self.page = None
        self.lib_jobs = {}      # id -> state of a library transfer started from the phone

    # ------------------------------------------------------------ life cycle

    @property
    def running(self):
        return self.httpd is not None

    def start(self):
        self.stop()
        port = int(self.app.settings["web_port"])
        shutil.rmtree(self.app.settings.dest / "web-upload", ignore_errors=True)
        # Windows lets 0.0.0.0:port bind even when another program holds 127.0.0.1:port; probe that
        # first so a clash is reported instead of the two programs splitting the traffic.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", socket.SO_REUSEADDR),
                             1 if hasattr(socket, "SO_EXCLUSIVEADDRUSE") else 0)
            probe.bind(("127.0.0.1", port))
        self.httpd = _Server(("0.0.0.0", port), self._handler())
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
            self.port = None
        self.clear_sessions()

    def clear_sessions(self):
        with self.lock:
            self.sessions.clear()

    def ensure_pin(self):
        s = self.app.settings
        if not re.fullmatch(r"\d{6}", str(s["web_pin"])):
            self.new_pin()
        return s["web_pin"]

    def new_pin(self):
        s = self.app.settings
        s["web_pin"] = f"{secrets.randbelow(10**6):06d}"
        s.save()
        self.clear_sessions()
        return s["web_pin"]

    def device(self):
        """The handheld over WiFi. Tests replace this."""
        return SSHDevice(self.app.settings)

    # ------------------------------------------------------------ sessions

    def login(self, ip, pin):
        now = time.time()
        with self.lock:
            tries = [t for t in self.fails.get(ip, []) if now - t < LOGIN_WINDOW]
            if len(tries) >= LOGIN_TRIES:
                self.fails[ip] = tries
                raise ApiError(429, "试错次数太多，请 5 分钟后再试")
            good = str(self.app.settings["web_pin"])
            if good and isinstance(pin, str) and hmac.compare_digest(pin.encode(), good.encode()):
                self.fails.pop(ip, None)
                token = secrets.token_hex(24)
                self.sessions[token] = now + SESSION_SECONDS
                return token
            tries.append(now)
            self.fails[ip] = tries
        raise ApiError(403, "PIN 不对")

    def valid_session(self, token):
        with self.lock:
            expiry = self.sessions.get(token or "")
            if expiry and expiry < time.time():
                del self.sessions[token]
                return False
            return bool(expiry)

    def logout(self, token):
        with self.lock:
            self.sessions.pop(token or "", None)

    # ------------------------------------------------------------ device jobs

    def run(self, label, fn, timeout=120, key=None):
        """Run fn(device) in the App's worker and wait for it. Raises what fn raised."""
        dev = self.device()
        if not dev.online():
            raise ApiError(503, OFFLINE)
        box, done = {}, threading.Event()

        def job():
            with self.lock:
                if box.get("abandoned"):    # the phone already got a timeout: never run it late
                    return
                box["started"] = True
            try:
                box["result"] = fn(dev)
            except BaseException as e:
                box["error"] = e
            finally:
                done.set()

        if not self.app.worker.submit(label, job, key=key):
            raise ApiError(409, "正在处理上一个请求，稍后再试")
        if not done.wait(timeout):
            with self.lock:
                started = box.get("started")
                box["abandoned"] = True
            if not started:
                raise ApiError(503, "电脑正忙着别的任务（比如备份），这次没有执行，稍后再试")
            raise ApiError(504, "掌机太久没有响应，稍后在电脑上看看进度")
        if "error" in box:
            raise box["error"]
        return box["result"]

    def log(self, msg):
        self.app.log(f"手机：{msg}")

    # ------------------------------------------------------------ API

    def _cache_key(self, dev):
        return (getattr(dev, "device_id", ""), getattr(dev, "host", ""))

    def api_status(self, req):
        dev = self.device()
        online = dev.online()
        info = {
            "online": online,
            "device_id": getattr(dev, "device_id", ""),
            "host": getattr(dev, "host", ""),
            "device_name": dev.dev_cfg.get("name", ""),
            "os_kind": dev.os_kind,
            "supports_keymap": self.app.settings.supports_keymap(dev.dev_cfg),
            "version": VERSION,
            "busy": False,
        }
        ck = self._cache_key(dev)
        if online:
            def job(d):
                free, total = d.free_space()
                return {"free": free, "total": total, "running": d.game_running()}
            try:
                self.cache[ck] = self.run("手机查看状态…", job, timeout=8, key="web-status")
            except ApiError:
                info["busy"] = True
            except Exception:
                pass
        info.update(self.cache.get(ck) or {})
        info["backup"] = self._backup_status()
        return info

    def api_devices(self, req):
        s = self.app.settings
        devices = [
            {
                "id": d.get("id", ""),
                "name": d.get("name", ""),
                "model": d.get("model", ""),
                "os_kind": d.get("os_kind", "rocknix"),
                "host": d.get("host", ""),
                "supports_keymap": s.supports_keymap(d),
            }
            for d in s.device_list()
            if (d.get("host") or "").strip()
        ]
        return {"active": s.get("active_device", ""), "devices": devices}

    def api_device(self, req):
        dev_id = (req.json().get("id") or "").strip()
        s = self.app.settings
        d = next((x for x in s.device_list() if x.get("id") == dev_id), None)
        if not d or not (d.get("host") or "").strip():
            raise ApiError(400, "找不到该设备或未配置掌机 IP")
        s.set_active_device(dev_id)
        s.save()
        self.cache.pop((dev_id, d.get("host", "")), None)
        return {
            "active": dev_id,
            "device": {
                "id": d.get("id", ""),
                "name": d.get("name", ""),
                "model": d.get("model", ""),
                "os_kind": d.get("os_kind", "rocknix"),
                "host": d.get("host", ""),
                "supports_keymap": s.supports_keymap(d),
            },
        }

    def _backup_status(self):
        st = self.app.backup_engine.status()
        if not st:
            return None
        t = st.get("time", "")
        return {"time": stamp_text(t)[:16] if t else "", "ok": bool(st.get("ok")),
                "result": st.get("result", ""), "device": st.get("device", "")}

    def api_platforms(self, req):
        from .ui import platform_counts

        def job(dev):
            return platform_counts(dev), dev.free_space()

        counts, (free, total) = self.run("手机读取平台…", job)
        rows = []
        for name, n in counts.items():
            if name in NOT_GAMES or name.startswith((".", "@")) or n == 0:
                continue
            system = system_for(self.app.systems, name)
            rows.append({"folder": name, "label": short_label(self.app.systems, name), "count": n,
                         "extensions": sorted(system.extensions)})
        rows.sort(key=lambda r: r["folder"].lower())
        return {"platforms": rows, "free": free, "total": total}

    def api_list(self, req):
        path = clean_dir(req.arg("path"))
        platform, _, cwd = path.partition("/")
        system = system_for(self.app.systems, platform)

        def job(dev):
            return gamelist.names(dev, platform), dev.listdir(path), dev.free_space()

        try:
            names, entries, (free, total) = self.run("手机读取游戏…", job)
        except FileNotFoundError:
            raise ApiError(404, "找不到这个文件夹")
        show_all = bool(cwd) or req.arg("all") == "1"      # root: only games, unless asked for everything
        out = []
        for e in entries:
            if e.name.startswith(".") or e.name == "gamelist.xml":
                continue
            is_game = True
            if e.is_dir:
                if e.name in MEDIA_DIRS:
                    continue
            else:
                is_game = not system.extensions or Path(e.name).suffix.lower() in system.extensions
                if not is_game and not show_all:
                    continue
            key = f"{cwd}/{e.name}" if cwd else e.name
            title = names.get(key) or (e.name if e.is_dir or not is_game else Path(e.name).stem)
            out.append({"title": title, "name": e.name, "is_dir": e.is_dir, "size": 0 if e.is_dir else e.size,
                        "mtime": e.mtime, "game": is_game})
        out.sort(key=lambda r: (not r["is_dir"], r["name"].lower()))
        return {"path": path, "label": short_label(self.app.systems, platform), "entries": out, "all": show_all,
                "extensions": sorted(system.extensions), "free": free, "total": total}

    def _existing(self, dev, path, name):
        """The entry called name in folder path, or None. The folder itself must exist."""
        if not dev.exists(path):
            raise ApiError(404, "找不到这个文件夹")
        return next((e for e in dev.listdir(path) if e.name == name), None)

    def api_upload_check(self, req):
        path, name = clean_dir(req.arg("path")), clean_upload_name(req.arg("name"))
        size = _int(req.arg("size", "0"))

        def job(dev):
            return self._existing(dev, path, name), dev.free_space()[0]

        found, free = self.run("手机检查空间…", job)
        return {"exists": found is not None, "is_dir": bool(found and found.is_dir), "free": free,
                "fits": size <= free - SPACE_MARGIN}

    def api_upload(self, req):
        from .ui import human
        path, name = clean_dir(req.arg("path")), clean_upload_name(req.arg("name"))
        overwrite = req.arg("overwrite") == "1"
        size = req.length
        if size is None:
            raise ApiError(411, "缺少文件大小")

        def check(dev):
            return self._existing(dev, path, name), dev.free_space()[0]

        found, free = self.run("手机检查空间…", check)
        if found is not None and found.is_dir:
            raise ApiError(409, f"掌机上已经有同名的文件夹：{name}")
        if found is not None and not overwrite:
            raise ApiError(409, f"掌机上已经有这个文件：{name}", exists=True)
        if size > free - SPACE_MARGIN:
            raise ApiError(413, f"游戏卡空间不够：需要 {human(size)}，只剩 {human(free)}")
        tmp_root = self.app.settings.dest / "web-upload"
        tmp_root.mkdir(parents=True, exist_ok=True)
        if size > shutil.disk_usage(tmp_root).free - SPACE_MARGIN:
            raise ApiError(413, "电脑硬盘空间不够，放不下这个文件")
        folder = tmp_root / secrets.token_hex(8)
        folder.mkdir()
        try:
            src = folder / name
            got = 0
            with open(src, "wb") as f:
                while got < size:
                    chunk = req.rfile.read(min(1 << 20, size - got))
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
            req.body_read = True
            if got < size:
                req.close_connection = True
                raise ApiError(400, "上传中断了，请重试")
            self.log(f"开始上传 {name}（{human(size)}）到 {path}")
            self.run("手机上传：复制到掌机…", lambda dev: dev.upload([src], path), timeout=600)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        self.log(f"已上传 {name} 到 {path}")
        return {"ok": True}

    def api_delete(self, req):
        data = req.json()
        path = clean_dir(data.get("path"))
        names = data.get("names")
        if not isinstance(names, list) or not names or len(names) > 500:
            raise ApiError(400, "没有选中要删除的游戏")
        names = [clean_name(n) for n in names]
        platform, _, cwd = path.partition("/")

        def job(dev):
            if dev.game_running():
                raise RuntimeError("掌机上正在玩游戏，先退出游戏再删除")
            if not dev.exists(path):
                raise ApiError(404, "找不到这个文件夹")
            have = {e.name for e in dev.listdir(path)}
            todo = [n for n in names if n in have]
            for n in todo:
                dev.delete(f"{path}/{n}")
            below = [f"{cwd}/{n}" if cwd else n for n in todo]
            return len(todo), gamelist.remove(dev, platform, below)

        n, dropped = self.run("手机删除游戏…", job)
        self.log(f"已删除 {path} 里的 {n} 项" + (f"，并从游戏列表移除 {dropped} 条" if dropped else ""))
        return {"deleted": n}

    def api_rename(self, req):
        data = req.json()
        path, name = clean_dir(data.get("path")), clean_name(data.get("name"))
        new = clean_upload_name(data.get("new"))
        platform, _, cwd = path.partition("/")
        below = lambda n: f"{cwd}/{n}" if cwd else n

        def job(dev):
            if dev.game_running():
                raise RuntimeError("掌机上正在玩游戏，先退出游戏再改名")
            found = self._existing(dev, path, name)
            if found is None:
                raise ApiError(404, "找不到这个文件")
            if new != name and self._existing(dev, path, new) is not None:
                raise ApiError(409, f"掌机上已经有同名的文件或文件夹：{new}")
            dev.rename(f"{path}/{name}", f"{path}/{new}")
            return gamelist.rename(dev, platform, below(name), below(new))

        if new == name:
            raise ApiError(400, "名字没有变")
        changed = self.run("手机改名…", job)
        self.log(f"已把 {path} 里的 {name} 改名为 {new}" + (f"，并更新游戏列表 {changed} 条" if changed else ""))
        return {"ok": True, "updated": changed}

    def api_mkdir(self, req):
        data = req.json()
        path, name = clean_dir(data.get("path")), clean_upload_name(data.get("name"))

        def job(dev):
            if self._existing(dev, path, name) is not None:
                raise ApiError(409, f"掌机上已经有同名的文件或文件夹：{name}")
            dev.mkdir(f"{path}/{name}")

        self.run("手机新建文件夹…", job)
        self.log(f"已在 {path} 新建文件夹 {name}")
        return {"ok": True}

    def api_file(self, req):
        """Stream one file of the handheld to the phone."""
        path, name = clean_dir(req.arg("path")), clean_name(req.arg("name"))
        sent = []

        def job(dev):
            found = self._existing(dev, path, name)
            if found is None or found.is_dir:
                raise ApiError(404, "找不到这个文件")
            if found.size > FILE_DOWNLOAD_MAX:
                raise ApiError(413, "文件太大（超过 1 GB），手机下载不了，请在电脑上处理")
            fallback = re.sub(r'[^\x20-\x7e]|["\\?]', "_", name)
            src = dev.open_read(f"{path}/{name}")
            try:
                req.send_response(200)
                req.send_header("Content-Type", "application/octet-stream")
                req.send_header("Content-Length", str(found.size))
                req.send_header("Content-Disposition", f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name)}")
                req.send_header("Cache-Control", "no-store")
                req.end_headers()
                sent.append(True)
                got = 0
                while got < found.size:
                    chunk = src.read(min(1 << 20, found.size - got))
                    if not chunk:
                        break
                    req.wfile.write(chunk)
                    got += len(chunk)
                if got < found.size:
                    req.close_connection = True      # short body: let the phone see the broken download
            finally:
                src.close()
            return found.size

        try:
            self.run("手机下载文件…", job, timeout=FILE_DOWNLOAD_MAX // (2 << 20) + 60)
        except Exception:
            if not sent:
                raise
            req.close_connection = True
            return None
        self.log(f"手机下载了 {path}/{name}")
        return None

    def api_refresh(self, req):
        def job(dev):
            if dev.game_running():
                raise RuntimeError("掌机上正在玩游戏，先退出游戏")
            return dev.refresh_games()

        msg = self.run("手机让掌机重新读取游戏列表…", job)
        if msg:
            raise ApiError(409, msg)
        self.log("掌机界面已重启，游戏列表已更新")
        return {"ok": True}

    # saves

    def _saves(self):
        return {(r[0], r[1]): r for r in self.app.backup_engine.saves(deleted=True)}

    def _save(self, root, rel):
        """The (root, rel) row if the backup knows it, else ApiError. Nothing else is ever touched."""
        if not isinstance(root, str) or not isinstance(rel, str):
            raise ApiError(400, "存档不对")
        row = self._saves().get((root, rel))
        if row is None:
            raise ApiError(404, "找不到这个存档")
        return row

    def _save_label(self, root, rel):
        if root != "roms":
            return "系统卡"
        first = rel.split("/")[0]
        if "/" not in rel:
            return "其他"
        if first in ("savestates", "savefiles", "saves"):
            return "即时存档"
        if first == "bios":
            return "BIOS"
        return short_label(self.app.systems, first)

    def api_saves(self, req):
        rows = [{"root": root, "rel": rel, "name": rel.rsplit("/", 1)[-1], "platform": self._save_label(root, rel),
                 "size": size, "mtime": int(mtime), "versions": n, "gone": gone}
                for root, rel, size, mtime, n, gone in self.app.backup_engine.saves(deleted=True)]
        rows.sort(key=lambda r: r["mtime"], reverse=True)
        return {"saves": rows, "backup": self._backup_status()}

    def api_versions(self, req):
        root, rel = req.arg("root"), req.arg("rel")
        row = self._save(root, rel)
        out = []
        for label, path in self.app.backup_engine.versions(root, rel):
            st = path.stat()
            out.append({"label": label, "shown": stamp_text(label), "size": st.st_size, "mtime": int(st.st_mtime)})
        return {"root": root, "rel": rel, "name": rel.rsplit("/", 1)[-1], "gone": row[5], "versions": out}

    def _version(self, root, rel, label):
        self._save(root, rel)
        for lab, path in self.app.backup_engine.versions(root, rel):
            if lab == label:
                return path
        raise ApiError(404, "找不到这个版本")

    def api_download(self, req):
        path = self._version(req.arg("root"), req.arg("rel"), req.arg("v", "当前"))
        size = path.stat().st_size
        fallback = re.sub(r'[^\x20-\x7e]|["\\?]', "_", path.name)
        req.send_response(200)
        req.send_header("Content-Type", "application/octet-stream")
        req.send_header("Content-Length", str(size))
        req.send_header("Content-Disposition", f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(path.name)}")
        req.send_header("Cache-Control", "no-store")
        req.end_headers()
        with open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                req.wfile.write(chunk)
        self.log(f"下载存档 {req.arg('rel')}（{req.arg('v', '当前')}）")
        return None

    def api_restore(self, req):
        data = req.json()
        root, rel, label = data.get("root"), data.get("rel"), data.get("v", "当前")
        source = self._version(root, rel, label)
        engine = self.app.backup_engine
        self.run("手机恢复存档…", lambda dev: engine.restore(dev, root, rel, source), timeout=300)
        self.app.call(self.app.backup_tab.refresh)
        self.log(f"已恢复存档 {rel}（{label}）")
        return {"ok": True}

    def api_backup(self, req):
        engine = self.app.backup_engine

        def job(dev):
            try:
                return engine.sync(dev, False)
            except Exception as e:
                engine.fail(dev, e)
                raise

        self.log("立即备份")
        result = self.run("手机触发备份中…", job, timeout=300, key="web-backup")
        self.app.call(self.app.backup_tab.refresh)
        if result == BUSY:
            return {"busy": True, "result": "掌机正在玩游戏，等退出游戏后再备份"}
        return {"busy": False, "result": result["result"], "backup": self._backup_status()}

    def api_delete_saves(self, req):
        items = req.json().get("items")
        if not isinstance(items, list) or not items or len(items) > 200:
            raise ApiError(400, "没有选中存档")
        todo = []
        for item in items:
            if not isinstance(item, list) or len(item) != 2:
                raise ApiError(400, "存档不对")
            row = self._save(item[0], item[1])
            if not row[5]:
                todo.append((item[0], item[1]))
        if not todo:
            raise ApiError(400, "这些存档已经不在掌机上了")
        engine = self.app.backup_engine
        self.run("手机删除存档…", lambda dev: engine.delete(dev, todo), timeout=300)
        self.app.call(self.app.backup_tab.refresh)
        self.log(f"已从掌机删除 {len(todo)} 个存档（电脑上的备份保留）")
        return {"deleted": len(todo)}

    # button mapping

    def _keymap_path(self, value):
        """"platform/file below it" -> (platform, file); the platform folder must be a games folder."""
        path = clean_rel(value)
        platform, _, rel = path.partition("/")
        if not rel or platform in NOT_GAMES or platform.startswith((".", "@")) or any(p in MEDIA_DIRS for p in path.split("/")):
            raise ApiError(400, "路径不对")
        return platform, rel

    def _keymap_job(self, label, fn, timeout=120):
        """Run fn(device) in the worker; KeymapError texts go to the phone as they are."""
        def job(dev):
            if not self.app.settings.supports_keymap(dev.dev_cfg):
                raise ApiError(409, f"当前设备（{dev.dev_cfg.get('name', dev.os_kind)}）暂不支持键位编辑，仅 ROCKNIX 机型可用")
            try:
                return fn(dev)
            except keymap.KeymapError as e:
                raise ApiError(409, str(e))
        return self.run(label, job, timeout=timeout)

    def _keymap_title(self, dev, platform, rel):
        try:
            return gamelist.names(dev, platform).get(rel, "")
        except Exception:
            return ""

    def api_keymap_games(self, req):
        platform = clean_dir(req.arg("platform"))
        if "/" in platform:
            raise ApiError(400, "路径不对")
        games = self._keymap_job("手机读取游戏键位…", lambda dev: keymap.list_games(dev, platform, self.app.systems))
        return {"platform": platform, "label": short_label(self.app.systems, platform), "games": games}

    def api_keymap(self, req):
        platform, rel = self._keymap_path(req.arg("path"))
        def job(dev):
            if not self.app.settings.supports_keymap(dev.dev_cfg):
                return {
                    "supported": False,
                    "emulator": "",
                    "title": rel,
                    "message": f"当前设备（{dev.dev_cfg.get('name', dev.os_kind)}）暂不支持网页修改游戏键位，仅 ROCKNIX 机型可用。",
                }
            try:
                return keymap.describe(dev, platform, rel, self._keymap_title(dev, platform, rel))
            except keymap.KeymapError as e:
                raise ApiError(409, str(e))
        return self.run("手机读取游戏键位…", job, timeout=180)

    def api_keymap_template(self, req):
        data = req.json()
        platform, rel = self._keymap_path(data.get("path"))
        tid = data.get("id")
        if not isinstance(tid, str):
            raise ApiError(400, "模板不对")
        r = self._keymap_job("手机应用键位模板…", lambda dev: keymap.apply_template(
            dev, platform, rel, tid, self._keymap_title(dev, platform, rel)), timeout=180)
        self.log(f"键位：{platform}/{rel} 应用模板 {tid}")
        return r

    def api_keymap_save(self, req):
        data = req.json()
        platform, rel = self._keymap_path(data.get("path"))
        rows = data.get("rows")
        if not isinstance(rows, list):
            raise ApiError(400, "设置不对")
        r = self._keymap_job("手机保存键位…", lambda dev: keymap.save(
            dev, platform, rel, rows, data.get("options"), self._keymap_title(dev, platform, rel)), timeout=180)
        self.log(f"键位：已保存 {platform}/{rel}")
        return r

    def api_keymap_reset(self, req):
        platform, rel = self._keymap_path(req.json().get("path"))
        r = self._keymap_job("手机恢复默认键位…", lambda dev: keymap.reset(
            dev, platform, rel, self._keymap_title(dev, platform, rel)), timeout=180)
        self.log(f"键位：{platform}/{rel} 已恢复默认")
        return r

    def _template_call(self, fn):
        """My templates live on the computer: no handheld needed; KeymapError texts go to the phone as they are."""
        try:
            return fn()
        except keymap.KeymapError as e:
            raise ApiError(409, str(e))

    def api_keymap_templates(self, req):
        kind = req.arg("kind")
        if kind not in keymap.KINDS:
            raise ApiError(400, "设置不对")
        return {"kind": kind, "templates": keymap.template_list(kind)}

    def api_keymap_template_save(self, req):
        data = req.json()
        tid = data.get("id")
        if tid is not None and not isinstance(tid, str):
            raise ApiError(400, "模板不对")
        rec = self._template_call(lambda: keymap.template_save(
            data.get("kind"), data.get("rows"), data.get("options"), data.get("name"), tid))
        self.log(f"手机：{'更新' if tid else '新建'}键位模板“{rec['name']}”")
        return {"template": rec}

    def api_keymap_template_rename(self, req):
        data = req.json()
        if not isinstance(data.get("id"), str):
            raise ApiError(400, "模板不对")
        rec = self._template_call(lambda: keymap.template_rename(data["id"], data.get("name")))
        self.log(f"手机：键位模板改名为“{rec['name']}”")
        return {"template": rec}

    def api_keymap_template_delete(self, req):
        data = req.json()
        if not isinstance(data.get("id"), str):
            raise ApiError(400, "模板不对")
        old = next((r for r in keymap.template_list() if r["id"] == data["id"]), None)
        self._template_call(lambda: keymap.template_delete(data["id"]))
        self.log(f"手机：删除键位模板“{old['name'] if old else data['id']}”")
        return {"deleted": data["id"]}

    # PC game library

    def _lib_item(self, name):
        try:
            return self.app.library.item(name)
        except ValueError as e:
            raise ApiError(404, str(e))

    def _lib_source(self, name):
        lib = self.app.library
        item = self._lib_item(name)
        need = lib.can_open(item)
        if need:
            raise ApiError(409, need)
        try:
            return item, lib.source(item)
        except RuntimeError as e:
            raise ApiError(500, str(e))

    def _lib_marks(self, source):
        """{path below the platform folder: is_dir} on the handheld, or None when it cannot be read now."""
        if source.platform == "":
            return None
        lib = self.app.library
        dev = self.device()
        if not dev.online():
            return None
        cached = lib.on_card.get((dev.label, source.platform))
        if cached is not None:
            return cached
        if any(j["state"] in ("queued", "running") for j in self.lib_jobs.values()):
            return None         # a transfer is using the handheld: do not queue behind it
        try:
            return self.run("手机查看掌机上已有的游戏…", lambda d: lib.marks(d, source.platform), timeout=60)
        except Exception:
            return None

    def _lib_plan(self, data):
        """(Library item, Source or None, Plan) for the request body; the paths must exist in the listing."""
        lib = self.app.library
        try:
            platform, sub = clean_dest(data.get("platform"), data.get("sub") or "")
        except ValueError as e:
            raise ApiError(400, str(e))
        if data.get("whole"):
            item = self._lib_item(data.get("src"))
            try:
                return item, None, lib.plan_archive(item, platform, sub)
            except ValueError as e:
                raise ApiError(400, str(e))
        item, source = self._lib_source(data.get("src"))
        paths = data.get("paths")
        if not isinstance(paths, list) or not paths or len(paths) > 2000:
            raise ApiError(400, "先选要传的游戏")
        paths = [clean_rel(p) for p in paths]
        for p in paths:
            if p not in source.files and p not in source.dirs:
                raise ApiError(404, "找不到这个游戏")
        try:
            return item, source, lib.plan(source, paths, platform, sub)
        except ValueError as e:
            raise ApiError(400, str(e))

    def api_library_list(self, req):
        lib = self.app.library
        try:
            items = lib.items()
        except RuntimeError as e:
            raise ApiError(404, str(e))
        rows = []
        for it in items:
            label, games = lib.summary(it)
            rows.append({"name": it.name, "is_dir": it.is_dir, "size": it.size, "label": label, "games": games,
                         "volumes": len(it.volumes) if len(it.volumes) > 1 else 0,
                         "need": lib.can_open(it) or ""})
        return {"items": rows, "dir": str(lib.root)}

    def api_library_targets(self, req):
        return {"targets": [{"label": label, "folder": folder} for label, folder in dest_choices(self.app.systems)]}

    def api_library_browse(self, req):
        item, source = self._lib_source(req.arg("src"))
        query = (req.arg("q") or "").strip()
        path = req.arg("path")
        path = source.strip if path is None else clean_rel(path, empty=True)
        if path != "" and path not in source.dirs:
            raise ApiError(404, "找不到这个文件夹")
        marks = self._lib_marks(source)
        paths = source.search(query, 300) if query else [p for p, _ in source.children(path)]
        out = []
        for p in paths:
            rel = source.below(p)
            is_dir = source.is_dir(p)
            out.append({"path": p, "name": rel if query else posixpath.basename(p), "is_dir": is_dir,
                        "size": source.size.get(p, 0), "files": source.count.get(p, 0) if is_dir else 0,
                        "have": marks is not None and rel != "" and rel in marks})
        return {"src": item.name, "label": source.label, "platform": source.platform, "known": source.known,
                "strip": source.strip, "path": path, "query": query, "entries": out, "marks": marks is not None,
                "games": source.games()}

    def api_library_check(self, req):
        item, source, plan = self._lib_plan(req.json())

        def job(dev):
            self.app.library.check(dev, plan)
            return dev.free_space()[0]

        free = self.run("手机检查空间和同名文件…", job, timeout=120)
        clashes = plan.clashes
        return {"size": plan.size, "files": len(plan.dest_files), "free": free,
                "fits": plan.size <= free - SPACE_MARGIN, "clash_count": len(clashes), "clashes": clashes[:20]}

    def api_library_transfer(self, req):
        from .ui import human
        data = req.json()
        mode = data.get("mode")
        if mode not in ("overwrite", "skip"):
            raise ApiError(400, "要选覆盖还是跳过")
        item, source, plan = self._lib_plan(data)
        dev = self.device()
        if not dev.online():
            raise ApiError(503, OFFLINE)
        lib = self.app.library
        what = item.name + ("" if source is None else f" 的 {len(data['paths'])} 项")
        job = {"id": secrets.token_hex(6), "state": "queued", "phase": "等电脑空闲…", "done": 0,
               "total": plan.size, "speed": 0.0, "name": "", "message": "", "what": what, "cancel": False}
        with self.lock:
            if any(j["state"] in ("queued", "running") for j in self.lib_jobs.values()):
                raise ApiError(409, "已经有一个传输在进行，等它结束，或者先取消")
            for old in [k for k, j in self.lib_jobs.items() if j["state"] not in ("queued", "running")][:-5]:
                del self.lib_jobs[old]
            self.lib_jobs[job["id"]] = job

        def progress(done, total, speed, name):
            job.update(done=done, total=total, speed=speed, name=name,
                       phase="解压中" if name.startswith("解压") else "传输中")

        def work():
            if job["cancel"]:
                job.update(state="cancelled", message="已取消")
                return
            job.update(state="running", phase="准备中…")
            try:
                if mode == "skip":
                    lib.check(dev, plan)
                n = lib.run_transfer(dev, plan, mode == "skip", progress, lambda: job["cancel"], self.log)
            except Cancelled:
                job.update(state="cancelled", message="已取消，电脑上的临时文件已清理")
                self.log(f"已取消传输 {what}")
            except Exception as e:
                job.update(state="error", message=str(e))
                self.log(f"传输 {what} 出错：{e}")
            else:
                job.update(state="done", message=f"已传 {n} 个文件", done=job["total"])
                self.log(f"已把 {what} 传到掌机（{n} 个文件，{human(plan.size)}）")

        if not self.app.worker.submit(f"手机：传输 {what}…", work, key=("library",)):
            job["state"] = "error"
            raise ApiError(409, "已经有一个传输在进行，等它结束，或者先取消")
        self.log(f"开始传输 {what}（{human(plan.size)}）")
        return {"job": job["id"]}

    def _lib_job(self, jid):
        job = self.lib_jobs.get(jid) if isinstance(jid, str) else None
        if job is None:
            raise ApiError(404, "没有这个传输任务")
        return job

    def api_library_job(self, req):
        job = self._lib_job(req.arg("id"))
        return {k: v for k, v in job.items() if k != "cancel"} | {"cancelling": job["cancel"]}

    def api_library_cancel(self, req):
        job = self._lib_job(req.json().get("id"))
        job["cancel"] = True
        return {"ok": True}

    # ------------------------------------------------------------ HTTP

    def index_page(self):
        try:
            return INDEX.read_bytes()
        except OSError:
            return "<meta charset=utf-8>找不到 data/web.html".encode()

    def _handler(self):
        web = self
        routes = {
            ("GET", "/api/status"): web.api_status, ("GET", "/api/devices"): web.api_devices,
            ("POST", "/api/device"): web.api_device, ("GET", "/api/platforms"): web.api_platforms,
            ("GET", "/api/list"): web.api_list, ("GET", "/api/upload-check"): web.api_upload_check,
            ("POST", "/api/upload"): web.api_upload, ("POST", "/api/delete"): web.api_delete,
            ("POST", "/api/refresh"): web.api_refresh,
            ("POST", "/api/rename"): web.api_rename, ("POST", "/api/mkdir"): web.api_mkdir,
            ("GET", "/api/file"): web.api_file, ("GET", "/api/saves"): web.api_saves,
            ("GET", "/api/versions"): web.api_versions, ("GET", "/api/download"): web.api_download,
            ("POST", "/api/restore"): web.api_restore, ("POST", "/api/backup"): web.api_backup,
            ("POST", "/api/delete-saves"): web.api_delete_saves,
            ("GET", "/api/keymap/games"): web.api_keymap_games, ("GET", "/api/keymap"): web.api_keymap,
            ("POST", "/api/keymap/template"): web.api_keymap_template, ("POST", "/api/keymap/save"): web.api_keymap_save,
            ("POST", "/api/keymap/reset"): web.api_keymap_reset,
            ("GET", "/api/keymap/templates"): web.api_keymap_templates,
            ("POST", "/api/keymap/templates/save"): web.api_keymap_template_save,
            ("POST", "/api/keymap/templates/rename"): web.api_keymap_template_rename,
            ("POST", "/api/keymap/templates/delete"): web.api_keymap_template_delete,
            ("GET", "/api/library/list"): web.api_library_list, ("GET", "/api/library/targets"): web.api_library_targets,
            ("GET", "/api/library/browse"): web.api_library_browse, ("POST", "/api/library/check"): web.api_library_check,
            ("POST", "/api/library/transfer"): web.api_library_transfer, ("GET", "/api/library/job"): web.api_library_job,
            ("POST", "/api/library/cancel"): web.api_library_cancel,
        }

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 120

            def log_message(self, *args):
                pass

            def do_GET(self):
                self.handle_request("GET")

            def do_POST(self):
                self.handle_request("POST")

            # request helpers used by the api_* methods

            def arg(self, name, default=None):
                v = self.query.get(name)
                return v[0] if v else default

            def json(self):
                if self.length is None or self.length > (1 << 20):
                    raise ApiError(400, "请求内容不对")
                try:
                    data = json.loads(self.rfile.read(self.length) or b"{}")
                except ValueError:
                    raise ApiError(400, "请求内容不对")
                if not isinstance(data, dict):
                    raise ApiError(400, "请求内容不对")
                self.body_read = True
                return data

            def session(self):
                try:
                    return SimpleCookie(self.headers.get("Cookie", "")).get("gkd_session").value
                except Exception:
                    return None

            def send_json(self, obj, code=200, headers=()):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                for k, v in headers:
                    self.send_header(k, v)
                if self.close_connection:
                    self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def drain(self):
                """Read and drop an unread request body so the client can see our answer (up to a limit)."""
                left = self.length or 0
                if left > (64 << 20):
                    self.close_connection = True
                    return
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    left -= len(chunk)

            def handle_request(self, method):
                url = urlsplit(self.path)
                self.query = parse_qs(url.query, keep_blank_values=True)
                try:
                    self.length = int(self.headers["Content-Length"]) if self.headers.get("Content-Length") else None
                except ValueError:
                    self.length = None
                self.body_read = False
                if not is_private_ip(self.client_address[0]):
                    self.close_connection = True
                    return self.send_json({"error": "只允许家里的网络访问"}, 403)
                try:
                    self.dispatch(method, url.path)
                except ApiError as e:
                    self.fail(e.code, e.message, e.extra)
                except (ConnectionError, TimeoutError):
                    self.close_connection = True
                except Exception as e:
                    web.log(f"出错：{e}")
                    self.fail(500, f"出错了：{e}")

            def fail(self, code, message, extra=None):
                if not self.body_read and self.length:
                    self.drain()
                self.send_json({"error": message, **(extra or {})}, code)

            def dispatch(self, method, path):
                if method == "GET" and path == "/":
                    body = web.index_page()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                                     "style-src 'unsafe-inline'; connect-src 'self'; img-src data:; "
                                     "form-action 'self'; frame-ancestors 'none'")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if path == "/favicon.ico":
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "POST" and path == "/api/login":
                    token = web.login(self.client_address[0], self.json().get("pin"))
                    web.log(f"{self.client_address[0]} 登录")
                    cookie = f"gkd_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_SECONDS}"
                    return self.send_json({"ok": True}, headers=[("Set-Cookie", cookie)])
                if not path.startswith("/api/"):
                    raise ApiError(404, "没有这个页面")
                if not web.valid_session(self.session()):
                    raise ApiError(401, "请先输入 PIN")
                if method == "POST" and path == "/api/logout":
                    web.logout(self.session())
                    return self.send_json({"ok": True}, headers=[
                        ("Set-Cookie", "gkd_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")])
                fn = routes.get((method, path))
                if fn is None:
                    raise ApiError(404, "没有这个功能")
                result = fn(self)
                if result is not None:
                    self.send_json(result)

        return Handler


def _int(text):
    try:
        return max(0, int(text))
    except (TypeError, ValueError):
        raise ApiError(400, "数字不对")

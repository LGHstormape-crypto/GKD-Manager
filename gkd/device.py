"""The handheld seen two ways: over WiFi (SSH to ROCKNIX) or as its game card in a card reader.

Paths handed to a device are relative to the game card root and use "/" (e.g. "gba/01-推荐游戏").
"""
import os
import posixpath
import shlex
import shutil
import socket
import stat
import string
import subprocess
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path

from .rules import wanted

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Emulators that may hold a save open; backups wait and restores refuse while one runs.
EMULATORS = "retroarch|flycast|ppsspp|drastic|duckstation|mupen64plus|melonds|yabasanshiro|aethersx2|dolphin|pmzrun|nw"
CHUNK = 1 << 20


class Cancelled(Exception):
    pass


@dataclass
class Entry:
    name: str
    is_dir: bool
    size: int
    mtime: int


class _Progress:
    """Counts bytes for a progress callback and stops a copy when cancel() says so."""

    def __init__(self, total, callback, cancel):
        self.total = total
        self.done = 0
        self.callback = callback
        self.cancel = cancel
        self.start = time.time()
        self.last = 0.0

    def add(self, n, name):
        self.done += n
        if self.cancel and self.cancel():
            raise Cancelled()
        now = time.time()
        if self.callback and (now - self.last > 0.2 or self.done >= self.total):
            self.last = now
            speed = self.done / max(now - self.start, 0.001)
            self.callback(self.done, self.total, speed, name)


class _Reader:
    def __init__(self, f, progress, name):
        self.f, self.progress, self.name = f, progress, name

    def read(self, n=-1):
        data = self.f.read(n)
        self.progress.add(len(data), self.name)
        return data


def _local_tree(sources):
    """[(local file or dir, path relative to the destination)] for files and folders to copy."""
    items = []
    for src in map(Path, sources):
        if src.is_dir():
            items.append((src, src.name))
            for dirpath, dirnames, filenames in os.walk(src):
                base = Path(dirpath)
                for n in dirnames + filenames:
                    p = base / n
                    items.append((p, src.name + "/" + p.relative_to(src).as_posix()))
        else:
            items.append((src, src.name))
    return items


class _Stream:
    """Reads a ssh child's stdout; close() stops the child and reports a failed cat."""
    def __init__(self, proc):
        self.p = proc

    def read(self, n=-1):
        return self.p.stdout.read(n)

    def close(self):
        try:
            self.p.stdout.close()
        finally:
            self.p.kill()
            self.p.wait()
            if self.p.stderr:
                self.p.stderr.close()


class Device:
    kind = ""
    label = ""

    def game_running(self):
        return False


# ---------------------------------------------------------------- WiFi

class SSHDevice(Device):
    kind = "wifi"

    def __init__(self, settings, dev_cfg=None):
        self.s = settings
        self.dev_cfg = dev_cfg if isinstance(dev_cfg, dict) else settings.get_device()
        self.device_id = self.dev_cfg.get("id", "default")
        self.os_kind = self.dev_cfg.get("os_kind", "rocknix")
        self.host = self.dev_cfg.get("host", settings.get("host", ""))
        self.user = self.dev_cfg.get("user", settings.get("user", "root"))
        self.key_path = os.path.expanduser(self.dev_cfg.get("key", settings.get("key", "~/.ssh/gkd_ed25519")))
        self.roots = self.dev_cfg.get("roots") or settings["roots"]
        roms_root = next((r for r in self.roots if r.get("name") == "roms"), None)
        self.roms = (self.dev_cfg.get("roms_path") or (roms_root or {}).get("path") or "/storage/roms").rstrip("/") or "/"
        name = self.dev_cfg.get("name") or self.host
        self.label = f"WiFi：{name}（{self.host}）" if self.host.strip() else f"WiFi：{name}（未设置 IP）"

    def online(self):
        if not self.host.strip():          # not set up yet (设置 → 掌机 IP)
            return False
        try:
            with socket.create_connection((self.host, 22), timeout=2):
                return True
        except OSError:
            return False

    def _ssh(self, command, stdin=subprocess.DEVNULL):
        args = ["ssh"]
        if self.key_path.strip():
            args += ["-i", self.key_path.strip()]
        args += ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                 "-o", "ServerAliveInterval=5", "-o", "StrictHostKeyChecking=accept-new",
                 f"{self.user}@{self.host}", command]
        return subprocess.Popen(args, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=NO_WINDOW)

    def run(self, script, data=b""):
        """Run a shell script on the handheld. It goes in on stdin: Windows ssh cuts long command lines."""
        p = self._ssh("sh -s", stdin=subprocess.PIPE)
        out, err = p.communicate(script.encode("utf-8", errors="surrogateescape") + b"\n" + data, timeout=600)
        if p.returncode != 0:
            raise RuntimeError(f"掌机命令失败（{p.returncode}）：{err.decode(errors='replace').strip()}")
        return out.decode("utf-8", errors="surrogateescape")

    def path(self, rel):
        return posixpath.join(self.roms, rel) if rel else self.roms

    def game_running(self):
        return self.run(f"cat /proc/[0-9]*/comm 2>/dev/null | grep -q -i -E '{EMULATORS}' && echo yes; true") \
            .strip() == "yes"

    def refresh_games(self):
        if self.os_kind != "rocknix":
            return "当前系统暂不支持远程自动刷新游戏列表，请在掌机端重启前端或重新扫描。"
        # End the screensaver first (backlight on, clocks back): a restarted ES does not know its
        # predecessor's black screensaver had switched the backlight off, and the screen stays dark.
        self.run("for s in /var/run/emulationstation/scripts/screensaver-stop/*; do [ -x \"$s\" ] && \"$s\"; done; "
                 "systemctl restart essway")
        return ""

    # games

    def listdir(self, rel):
        q = shlex.quote(self.path(rel))
        out = self.run(f"find {q} -mindepth 1 -maxdepth 1 -exec stat -c '%F|%s|%Y|%n' {{}} +; true")
        entries = []
        for line in out.splitlines():
            kind, size, mtime, path = line.split("|", 3)
            entries.append(Entry(posixpath.basename(path), kind == "directory", int(size), int(mtime)))
        return entries

    def exists(self, rel):
        return self.run(f"[ -e {shlex.quote(self.path(rel))} ] && echo yes; true").strip() == "yes"

    def free_space(self):
        line = self.run(f"df -k {shlex.quote(self.roms)} | tail -1").split()
        return int(line[3]) * 1024, int(line[1]) * 1024

    def mkdir(self, rel):
        self.run(f"mkdir -p {shlex.quote(self.path(rel))}")

    def delete(self, rel):
        if not rel.strip("/"):
            raise ValueError("不能删除整张卡")
        self.run(f"rm -rf -- {shlex.quote(self.path(rel))} && sync")

    def rename(self, rel_from, rel_to):
        """Move a file or folder; refuses to replace an existing target."""
        src, dst = shlex.quote(self.path(rel_from)), shlex.quote(self.path(rel_to))
        if rel_from.lower() == rel_to.lower():      # case only: exFAT sees the same name, go via a temp name
            tmp = shlex.quote(self.path(rel_from) + ".gkdtmp")
            self.run(f"mv -n -- {src} {tmp} && mv -n -- {tmp} {dst} && sync")
            if not self.exists(rel_to):
                raise RuntimeError("改名没有成功")
            return
        if self.exists(rel_to):
            raise FileExistsError(rel_to)
        self.run(f"mv -n -- {src} {dst} && sync")
        if not self.exists(rel_to):
            raise RuntimeError("改名没有成功")

    def open_read(self, rel):
        """A binary file-like (read/close) streaming one file from the handheld."""
        p = self._ssh(f"cat {shlex.quote(self.path(rel))}")
        return _Stream(p)

    def read_bytes(self, rel):
        p = self._ssh(f"cat {shlex.quote(self.path(rel))}")
        out, err = p.communicate(timeout=120)
        if p.returncode != 0:
            raise FileNotFoundError(rel)
        return out

    def write_bytes(self, rel, data):
        q = shlex.quote(self.path(rel))
        p = self._ssh(f"mkdir -p {shlex.quote(posixpath.dirname(self.path(rel)))} && "
                      f"cat > {q}.gkdtmp && mv -f {q}.gkdtmp {q} && sync", stdin=subprocess.PIPE)
        _, err = p.communicate(data, timeout=120)
        if p.returncode != 0:
            raise RuntimeError(f"写入掌机失败：{err.decode(errors='replace').strip()}")

    def upload(self, sources, dest_rel, progress=None, cancel=None):
        """Copy local files/folders into dest_rel, streamed as one tar archive."""
        items = _local_tree(sources)
        total = sum(p.stat().st_size for p, _ in items if p.is_file())
        prog = _Progress(total, progress, cancel)
        dest = shlex.quote(self.path(dest_rel))
        p = self._ssh(f"mkdir -p {dest} && tar -xf - -C {dest} && sync", stdin=subprocess.PIPE)
        try:
            with tarfile.open(fileobj=p.stdin, mode="w|", format=tarfile.GNU_FORMAT, encoding="utf-8") as tar:
                for src, arc in items:
                    info = tar.gettarinfo(str(src), arcname=arc)
                    info.uid = info.gid = 0
                    info.uname = info.gname = "root"
                    if src.is_file():
                        with open(src, "rb") as f:
                            tar.addfile(info, _Reader(f, prog, arc))
                    else:
                        tar.addfile(info)
            p.stdin.close()
        except (Cancelled, OSError):
            p.kill()
            p.wait()
            raise
        _, err = p.communicate(timeout=600)
        if p.returncode != 0:
            raise RuntimeError(f"复制到掌机失败：{err.decode(errors='replace').strip()}")

    # saves

    def save_roots(self):
        return {r["name"]: r["path"] for r in self.roots}

    def list_saves(self, known, full):
        """(device time, {root: {rel: (size, mtime)} or None if missing}), or None while a game runs.

        A quick pass looks a few levels deep plus the root's "deep" folders and re-checks every save
        already known; a full pass walks everything (slow on a big game card)."""
        script = [f"cat /proc/[0-9]*/comm 2>/dev/null | grep -q -i -E '{EMULATORS}' && {{ echo busy; exit; }}",
                  "date +%s"]
        for root in self.roots:
            script.append(f"[ -d {shlex.quote(root['path'])} ] && echo '@@ {root['name']}'")
            if full:
                script.append(_find_cmd(root, root["path"]))
            else:
                script.append(_find_cmd(root, root["path"], root.get("quick_depth")))
                for sub in root.get("deep", []):
                    script.append(_find_cmd(root, posixpath.join(root["path"], sub)))
        paths = "".join(posixpath.join(r["path"], rel) + "\n" for r in self.roots for rel in known.get(r["name"], {}))
        script.append(f"tr '\\n' '\\0' <<'__GKD__' | xargs -0 -r stat -c '%s %Y %n' 2>/dev/null\n{paths}__GKD__")
        script.append("true")
        lines = self.run("\n".join(script)).splitlines()
        if lines and lines[0] == "busy":
            return None
        now = int(lines[0])
        roots = {r["name"]: None for r in self.roots}
        for line in lines[1:]:
            if line.startswith("@@ "):
                roots[line[3:]] = {}
                continue
            size, mtime, path = line.split(" ", 2)
            root = next((r for r in self.roots if path.startswith(r["path"] + "/")), None)
            if not root or roots[root["name"]] is None:
                continue
            rel = posixpath.relpath(path, root["path"])
            if wanted(root, rel) and int(size) <= self.s["max_size_mb"] << 20:
                roots[root["name"]][rel] = (int(size), int(mtime))
        return now, roots

    def fetch_saves(self, items, staging):
        """Copy [(root, rel)] into staging; returns {(root, rel): local file}."""
        bases = self.save_roots()
        remote = {posixpath.join(bases[r], rel): (r, rel) for r, rel in items}
        p = self._ssh("tar -cf - -T - 2>/dev/null", stdin=subprocess.PIPE)
        p.stdin.write("".join(f"{r}\n" for r in remote).encode("utf-8", errors="surrogateescape"))
        p.stdin.close()
        with tarfile.open(fileobj=p.stdout, mode="r|") as tar:
            tar.extractall(staging, filter="data")
        p.wait()
        found = {}
        for path, key in remote.items():
            local = Path(staging, *path.lstrip("/").split("/"))
            if local.exists():
                found[key] = local
        return found

    def delete_saves(self, items):
        """Delete [(root, rel)] save files on the handheld."""
        bases = self.save_roots()
        for r, _ in items:
            if r not in bases:
                raise RuntimeError(f"当前设备不支持该存档目录（{r}），请在 GKD（ROCKNIX）上操作")
        paths = "".join(posixpath.join(bases[r], rel) + "\n" for r, rel in items)
        self.run(f"tr '\\n' '\\0' <<'__GKD__' | xargs -0 -r rm -f --\n{paths}__GKD__\nsync")

    def restore_save(self, root, rel, data):
        bases = self.save_roots()
        if root not in bases:
            raise RuntimeError(f"当前设备不支持该存档目录（{root}），请在 GKD（ROCKNIX）上操作")
        base = bases[root]
        q = shlex.quote(posixpath.join(base, rel))
        p = self._ssh(f"mkdir -p {shlex.quote(posixpath.dirname(posixpath.join(base, rel)))} && "
                      f"cat > {q}.gkdtmp && mv -f {q}.gkdtmp {q} && sync", stdin=subprocess.PIPE)
        _, err = p.communicate(data, timeout=120)
        if p.returncode != 0:
            raise RuntimeError(f"写入掌机失败：{err.decode(errors='replace').strip()}")


def _find_cmd(root, path, depth=None):
    """find over one directory that only stats files the include rules can match."""
    prune = " -o ".join(f"-name {shlex.quote(n)}" for n in root.get("prune", []))
    prune = f"\\( {prune} \\) -prune -o " if prune else ""
    names = " -o ".join(f"-ipath {shlex.quote(posixpath.join(root['path'], p))}" if "/" in p
                        else f"-iname {shlex.quote(p)}" for p in root.get("include", []))
    maxdepth = f"-maxdepth {depth} " if depth else ""
    q = shlex.quote(path)
    return (f"[ -d {q} ] && nice -n 19 find {q} {maxdepth}{prune}-type f \\( {names} \\) "
            f"-exec stat -c '%s %Y %n' {{}} +")


# ---------------------------------------------------------------- card reader

CARD_MARKERS = {"bios", "gba", "nes", "psx", "snes", "gb", "gbc", "savestates", "MINIPLUS", "psp", "rpgmaker"}


def resolve_card_base(drive):
    """Return <drive>/roms when the card uses a standard/BananaOS roms/ layout, else <drive>."""
    root = Path(drive)
    roms_dir = root / "roms"
    if roms_dir.is_dir():
        try:
            sub_names = set(os.listdir(roms_dir))
        except OSError:
            sub_names = set()
        if len(sub_names & CARD_MARKERS) >= 2:
            return roms_dir
    return root


class CardDevice(Device):
    """The game card in a card reader. Only the "roms" save root lives on it."""
    kind = "card"

    def __init__(self, settings, drive, volume="", base=None):
        self.s = settings
        self.base = Path(base) if base is not None else resolve_card_base(drive)
        layout = " (roms/)" if self.base.name.lower() == "roms" and Path(drive) != self.base else ""
        self.label = f"读卡器：{drive} {volume}{layout}".strip()

    def online(self):
        return self.base.is_dir()

    def path(self, rel):
        return self.base.joinpath(*rel.split("/")) if rel else self.base

    def listdir(self, rel):
        entries = []
        with os.scandir(self.path(rel)) as it:
            for e in it:
                try:
                    st = e.stat()
                except OSError:
                    continue
                entries.append(Entry(e.name, e.is_dir(), st.st_size, int(st.st_mtime)))
        return entries

    def exists(self, rel):
        return self.path(rel).exists()

    def free_space(self):
        u = shutil.disk_usage(self.base)
        return u.free, u.total

    def mkdir(self, rel):
        self.path(rel).mkdir(parents=True, exist_ok=True)

    def delete(self, rel):
        if not rel.strip("/"):
            raise ValueError("不能删除整张卡")
        p = self.path(rel)

        def writable(func, path, _exc):
            os.chmod(path, stat.S_IWRITE)
            func(path)

        if p.is_dir():
            shutil.rmtree(p, onexc=writable)
        elif p.exists():
            os.chmod(p, stat.S_IWRITE)
            p.unlink()

    def rename(self, rel_from, rel_to):
        src, dst = self.path(rel_from), self.path(rel_to)
        if rel_from.lower() == rel_to.lower():      # case only: the card sees the same name, go via a temp name
            tmp = src.with_name(src.name + ".gkdtmp")
            os.rename(src, tmp)
            os.rename(tmp, dst)
            return
        if self.exists(rel_to):
            raise FileExistsError(rel_to)
        os.rename(src, dst)

    def open_read(self, rel):
        return open(self.path(rel), "rb")

    def read_bytes(self, rel):
        return self.path(rel).read_bytes()

    def write_bytes(self, rel, data):
        p = self.path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".gkdtmp")
        tmp.write_bytes(data)
        os.replace(tmp, p)

    def upload(self, sources, dest_rel, progress=None, cancel=None):
        items = _local_tree(sources)
        total = sum(p.stat().st_size for p, _ in items if p.is_file())
        prog = _Progress(total, progress, cancel)
        dest = self.path(dest_rel)
        for src, arc in items:
            target = dest.joinpath(*arc.split("/"))
            if src.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(src, "rb") as fi, open(target, "wb") as fo:
                while chunk := fi.read(CHUNK):
                    fo.write(chunk)
                    prog.add(len(chunk), arc)
            shutil.copystat(src, target)
        prog.add(0, "")

    # saves

    def save_roots(self):
        return {"roms": self.base}

    def list_saves(self, known, full):
        roots = {r["name"]: None for r in self.s["roots"]}
        rules = self.s.root("roms")
        files = roots["roms"] = {}
        limit = self.s["max_size_mb"] << 20
        prune = set(rules.get("prune", []))
        starts = [("", None if full else rules.get("quick_depth"))]
        if not full:
            starts += [(d, None) for d in rules.get("deep", [])]
        for start, depth in starts:
            top = self.path(start)
            if not top.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(top):
                rel_dir = Path(dirpath).relative_to(self.base).as_posix()
                level = 0 if rel_dir == "." else rel_dir.count("/") + 1
                dirnames[:] = [d for d in dirnames if d not in prune and (depth is None or level + 1 < depth)]
                for n in filenames:
                    rel = n if rel_dir == "." else f"{rel_dir}/{n}"
                    if wanted(rules, rel):
                        self._add(files, rel, limit)
        for rel in known.get("roms", {}):
            if rel not in files:
                self._add(files, rel, limit)
        return int(time.time()), roots

    def _add(self, files, rel, limit):
        try:
            st = self.path(rel).stat()
        except OSError:
            return
        if st.st_size <= limit:
            files[rel] = (st.st_size, int(st.st_mtime))

    def fetch_saves(self, items, staging):
        return {(r, rel): self.path(rel) for r, rel in items if r == "roms" and self.path(rel).exists()}

    def delete_saves(self, items):
        if any(r != "roms" for r, _ in items):
            raise RuntimeError("有存档在系统卡上，只能通过 WiFi 删除")
        for _, rel in items:
            p = self.path(rel)
            if p.exists():
                os.chmod(p, stat.S_IWRITE)
                p.unlink()

    def restore_save(self, root, rel, data):
        if root != "roms":
            raise RuntimeError("这个存档在系统卡上，只能通过 WiFi 恢复")
        self.write_bytes(rel, data)


def find_cards():
    """[(drive, volume label)] for drives that look like the handheld's game card."""
    import ctypes
    k32 = ctypes.windll.kernel32
    cards = []
    mask = k32.GetLogicalDrives()
    for i, letter in enumerate(string.ascii_uppercase):
        if not mask >> i & 1 or letter in "ABC":
            continue
        drive = f"{letter}:\\"
        if k32.GetDriveTypeW(drive) not in (2, 3):  # removable or fixed (some readers report fixed)
            continue
        try:
            names = set(os.listdir(drive))
        except OSError:
            continue
        roms_names = set()
        if (Path(drive) / "roms").is_dir():
            try:
                roms_names = set(os.listdir(Path(drive) / "roms"))
            except OSError:
                pass
        if len(names & CARD_MARKERS) < 2 and len(roms_names & CARD_MARKERS) < 2:
            continue
        buf = ctypes.create_unicode_buffer(261)
        k32.GetVolumeInformationW(drive, buf, 261, None, None, None, None, 0)
        cards.append((drive, buf.value))
    return cards

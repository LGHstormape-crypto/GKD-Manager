"""Save backup: one way (handheld -> PC), nothing is ever deleted on the PC.

dest/current/<root>/<path>                   newest copy of every save
dest/history/<root>/<path>/<label>_<name>    copies that were replaced or deleted on the handheld
dest/state.json                              size, mtime and sha256 of what is in current/
"""
import hashlib
import json
import os
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

BUSY = "busy"


def stamp(t):
    return datetime.fromtimestamp(t).strftime("%Y%m%d-%H%M%S")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path, data):
    path = Path(path)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def same_file(old, size, mtime):
    """FAT keeps local time: Windows and the handheld read the same timestamp a whole number
    of hours apart. Same size and such a shift means the file did not change."""
    shift = abs(old["mtime"] - mtime)
    return old["size"] == size and (shift == 0 or (shift % 3600 == 0 and shift <= 14 * 3600))


class Backup:
    def __init__(self, settings, log):
        self.s = settings
        self.log = log
        self.lock = threading.Lock()

    @property
    def dest(self):
        return self.s.dest

    def local(self, base, root, rel):
        return self.dest / base / root / Path(*rel.split("/"))

    def state(self):
        state = load_json(self.dest / "state.json", {})
        if "files" not in state:
            state = {"last_full": 0, "files": state}
        return state

    def status(self):
        return load_json(self.dest / "status.json", None)

    def _to_history(self, root, rel, src, label):
        folder = self.local("history", root, rel)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{label}_{src.name}"
        n = 1
        while target.exists():
            target = folder / f"{label}-{n}_{src.name}"
            n += 1
        shutil.move(src, target)
        keep = max(1, int(self.s["keep_versions"] or 1))   # 0/负数会让 [:-0] 永不清理
        for old in sorted(folder.iterdir(), key=lambda p: p.name)[:-keep]:
            old.unlink()

    def sync(self, device, full=False):
        """One backup pass. Returns a result dict, or BUSY while a game runs on the handheld."""
        with self.lock:
            self.dest.mkdir(parents=True, exist_ok=True)
            state = self.state()
            saves = state["files"]
            full = full or time.time() - state["last_full"] >= self.s["full_every_hours"] * 3600
            self.log(f"{'完整扫描' if full else '快速检查'}（{device.label}）…")
            listing = device.list_saves(saves, full)
            if listing is None:
                self.log("掌机正在玩游戏，等退出游戏后再备份")
                return BUSY
            now, remote = listing
            added = updated = deleted = skipped = 0
            todo = []
            for root in (getattr(device, "roots", None) or self.s["roots"]):
                name = root["name"]
                files = remote.get(name)
                known = saves.setdefault(name, {})
                if files is None:
                    continue
                for rel, (size, mtime) in files.items():
                    old = known.get(rel)
                    if old and same_file(old, size, mtime):
                        old["mtime"] = mtime
                        continue
                    if now - mtime < self.s["settle"]:
                        skipped += 1
                        continue
                    todo.append((name, rel, size, mtime))
                # Saves gone from the handheld; only a full pass sees every save. If most of them
                # vanished at once the card is probably not mounted, so nothing counts as deleted.
                gone = [rel for rel in known if rel not in files] if full else []
                if gone and len(gone) > max(5, len(known) // 2):
                    self.log(f"{len(gone)}/{len(known)} 个存档不见了，像是游戏卡没插好，本次不处理删除")
                    gone = []
                for rel in gone:
                    src = self.local("current", name, rel)
                    if src.exists():
                        self._to_history(name, rel, src, stamp(time.time()) + "_已删除")
                    del known[rel]
                    deleted += 1
                    self.log(f"  掌机上已删除：{name}/{rel}（旧文件移到历史版本）")

            if todo:
                self.log(f"传输 {len(todo)} 个存档…")
                staging = self.dest / "staging"
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir(parents=True)
                got = device.fetch_saves([(n, rel) for n, rel, _, _ in todo], staging)
                for name, rel, size, mtime in todo:
                    src = got.get((name, rel))
                    if src is None:
                        continue
                    digest = sha256(src)
                    known = saves[name]
                    dst = self.local("current", name, rel)
                    if known.get(rel, {}).get("sha256") == digest and dst.exists():
                        known[rel].update(size=size, mtime=mtime)
                        continue
                    if dst.exists():
                        self._to_history(name, rel, dst, stamp(known.get(rel, {}).get("mtime", dst.stat().st_mtime)))
                        updated += 1
                        self.log(f"  更新：{name}/{rel}")
                    else:
                        added += 1
                        self.log(f"  新增：{name}/{rel}")
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, dst)
                    os.utime(dst, (mtime, mtime))
                    known[rel] = {"size": size, "mtime": mtime, "sha256": digest}
                shutil.rmtree(staging, ignore_errors=True)

            if full:
                state["last_full"] = time.time()
            save_json(self.dest / "state.json", state)
            total = sum(len(v) for v in saves.values())
            result = {"time": stamp(time.time()), "device": device.label, "ok": True, "full": full,
                      "added": added, "updated": updated, "deleted": deleted, "skipped": skipped, "total": total,
                      "result": f"新增 {added}，更新 {updated}，删除 {deleted}，共 {total} 个存档"}
            save_json(self.dest / "status.json", result)
            self.log(f"备份完成：{result['result']}" + (f"（{skipped} 个正在写入，下次再取）" if skipped else ""))
            return result

    def fail(self, device, error):
        save_json(self.dest / "status.json", {"time": stamp(time.time()), "device": device.label, "ok": False,
                                              "result": str(error)})

    # browsing and restore

    def saves(self, deleted=False):
        """[(root, rel, size, mtime, number of older versions, gone)] of everything backed up.
        With deleted=True also saves that are gone from the handheld but kept in history (gone=True)."""
        rows = []
        state = self.state()["files"]
        for root, files in state.items():
            for rel, info in files.items():
                folder = self.local("history", root, rel)
                n = sum(1 for _ in folder.iterdir()) if folder.is_dir() else 0
                rows.append((root, rel, info["size"], info["mtime"], n, False))
        if deleted:
            history = self.dest / "history"
            for top in history.iterdir() if history.is_dir() else []:
                known = state.get(top.name, {})
                for dirpath, _, filenames in os.walk(top):
                    rel = Path(dirpath).relative_to(top).as_posix()
                    if not filenames or rel in known:
                        continue
                    newest = Path(dirpath, max(filenames)).stat()
                    rows.append((top.name, rel, newest.st_size, newest.st_mtime, len(filenames), True))
        return rows

    def history_usage(self, items=None):
        """(number of files, bytes) in history, for [(root, rel)] or for everything."""
        folders = [self.dest / "history"] if items is None else [self.local("history", r, rel) for r, rel in items]
        n = size = 0
        for folder in folders:
            for dirpath, _, filenames in os.walk(folder):
                for f in filenames:
                    n += 1
                    size += os.path.getsize(os.path.join(dirpath, f))
        return n, size

    def clear_history(self, items=None):
        """Delete history versions on the PC for [(root, rel)], or all of them. current/ is kept."""
        with self.lock:
            n, size = self.history_usage(items)
            history = self.dest / "history"
            if items is None:
                shutil.rmtree(history, ignore_errors=True)
            else:
                for root, rel in items:
                    folder = self.local("history", root, rel)
                    shutil.rmtree(folder, ignore_errors=True)
                    # drop the now empty parent folders
                    for parent in folder.parents:
                        if parent == history or not parent.is_relative_to(history):
                            break
                        try:
                            parent.rmdir()
                        except OSError:
                            break
            self.log(f"已删除 {n} 个历史版本，腾出 {size / 1048576:.1f} MB")
            return n, size

    def delete(self, device, items):
        """Delete [(root, rel)] saves on the handheld. The PC copy moves to history, so it can be restored."""
        if device.game_running():
            raise RuntimeError("掌机上还有模拟器在运行，先退出游戏再删除")
        if self.sync(device) == BUSY:
            raise RuntimeError("掌机上还有模拟器在运行，先退出游戏再删除")
        with self.lock:
            device.delete_saves(items)
            state = self.state()
            label = stamp(time.time()) + "_已删除"
            for root, rel in items:
                src = self.local("current", root, rel)
                if src.exists():
                    self._to_history(root, rel, src, label)
                state["files"].get(root, {}).pop(rel, None)
                self.log(f"  已从掌机删除：{root}/{rel}（电脑上的备份移到历史版本）")
            save_json(self.dest / "state.json", state)
        self.log(f"已删除 {len(items)} 个存档")

    def versions(self, root, rel):
        """[(label, file)] newest first; label "当前" is the copy in current/."""
        out = []
        cur = self.local("current", root, rel)
        if cur.exists():
            out.append(("当前", cur))
        folder = self.local("history", root, rel)
        if folder.is_dir():
            name = rel.rsplit("/", 1)[-1]
            for v in sorted(folder.iterdir(), key=lambda p: p.name, reverse=True):
                out.append((v.name[:-(len(name) + 1)], v))
        return out

    def restore(self, device, root, rel, source):
        """Write a stored copy back to the handheld, after backing up what is there now."""
        if device.game_running():
            raise RuntimeError("掌机上还有模拟器在运行，先退出游戏再恢复")
        data = Path(source).read_bytes()
        self.sync(device)
        device.restore_save(root, rel, data)
        self.log(f"已恢复到掌机：{root}/{rel}（{Path(source).name}）")

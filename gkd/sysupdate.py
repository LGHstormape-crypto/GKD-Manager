"""System update over WiFi, without taking the system card out.

An update package is a folder made by the BC-250 build (gkd-image/extract-update.sh), e.g.
update-gkd27: KERNEL, KERNEL.md5, SYSTEM, SYSTEM.md5, boot.scr,
device_trees/rk3566-gkd-mini-plus.dtb and SHA256SUMS.

How it is installed: ROCKNIX's initramfs (busybox scripts/init, check_update) looks in
/storage/.update at boot. It only accepts a .tar (or .img) whose file name contains "ROCKNIX" -
loose KERNEL/SYSTEM files are rejected as "Unsupported operating system update", deleted, and the
old system boots - with <dir>/target/{KERNEL,KERNEL.md5,SYSTEM,SYSTEM.md5} inside. It mounts the
tar with avfs (or extracts it to .update/.tmp), checks the .md5 files (a failed check deletes the
tar and boots the old system), dd's both over /flash/KERNEL and /flash/SYSTEM, then runs the NEW SYSTEM's /usr/share/bootloader/update.sh, which on RK3566 only
copies the device trees to /flash/device_trees. It never writes the bootloader region (the vendor
U-Boot stays) or boot.scr, and /storage (settings, saves) is kept. It then writes
/storage/.boot.hint=UPDATE, so the post-update steps run, and reboots.

This module uploads to /storage/.gkd-update first (resumable), checks md5 on the handheld, packs
the checked files into a tar there and only then renames the tar into /storage/.update (same
filesystem): a half-uploaded or damaged package is never installed. The uploaded files stay in
the stage until the result is checked, so a failed install can be retried without a new upload. If the power goes off while the initramfs is writing SYSTEM
(about a minute) the system card has to be rewritten with a card reader, so a charger or enough
battery is required.
"""
import hashlib
import posixpath
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from .device import CHUNK, Cancelled, _Progress

STAGE = "/storage/.gkd-update"
UPDATE = "/storage/.update"
PAYLOAD = ["KERNEL.md5", "SYSTEM.md5", "KERNEL", "SYSTEM"]
TAR_PREFIX = "ROCKNIX-GKD-"   # the initramfs only takes archives whose name contains ROCKNIX
DTB = "device_trees/rk3566-gkd-mini-plus.dtb"
MIN_BATTERY = 30          # percent, unless charging
FLASH_FREE_MIN = 5 << 20  # what the initramfs wants left on /flash after the update


class UpdateError(RuntimeError):
    pass


@dataclass
class Package:
    path: Path
    md5: dict                       # "KERNEL"/"SYSTEM" -> md5 from the .md5 files
    sha256: dict = field(default_factory=dict)   # from SHA256SUMS, by relative path
    sizes: dict = field(default_factory=dict)

    @property
    def name(self):
        return self.path.name

    @property
    def mtime(self):
        return (self.path / "SYSTEM").stat().st_mtime

    @property
    def size(self):
        return sum(self.sizes.values())

    def record(self):
        """One line kept on the handheld that says which package this is."""
        return f"{self.name.replace(' ', '_')} {self.md5['KERNEL']} {self.md5['SYSTEM']} {self.sizes['SYSTEM']}"


def read_package(path):
    path = Path(path)
    for name in PAYLOAD:
        if not (path / name).is_file():
            raise UpdateError(f"{path} 不是更新包：缺少 {name}")
    md5 = {}
    for name in ("KERNEL", "SYSTEM"):
        words = (path / f"{name}.md5").read_text(encoding="ascii", errors="replace").split()
        if len(words) != 2 or len(words[0]) != 32 or words[1] != f"target/{name}":
            raise UpdateError(f"{name}.md5 的格式不对")
        md5[name] = words[0].lower()
    sha = {}
    sums = path / "SHA256SUMS"
    if sums.is_file():
        for line in sums.read_text(encoding="ascii", errors="replace").splitlines():
            words = line.split()
            if len(words) == 2:
                sha[words[1].lstrip("*")] = words[0].lower()
    sizes = {n: (path / n).stat().st_size for n in PAYLOAD}
    return Package(path, md5, sha, sizes)


def find_packages(root):
    """Update packages under root (the folder itself or its update-* subfolders), newest first."""
    root = Path(root)
    found = []
    for d in [root] + (sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []):
        try:
            found.append(read_package(d))
        except (UpdateError, OSError):
            pass
    return sorted(found, key=lambda p: p.mtime, reverse=True)


def check_local(pkg, progress=None, cancel=None):
    """Read KERNEL and SYSTEM once and compare them with the .md5 files and SHA256SUMS."""
    names = ["KERNEL", "SYSTEM"] + [n for n in ("boot.scr", DTB) if n in pkg.sha256]
    prog = _Progress(sum((pkg.path / n).stat().st_size for n in names), progress, cancel)
    bad = []
    for name in names:
        md5, sha = hashlib.md5(), hashlib.sha256()
        with open(pkg.path / name, "rb") as f:
            while True:
                block = f.read(CHUNK * 8)
                if not block:
                    break
                md5.update(block)
                sha.update(block)
                prog.add(len(block), f"检查 {name}")
        if name in pkg.md5 and md5.hexdigest() != pkg.md5[name]:
            bad.append(name)
        elif name in pkg.sha256 and sha.hexdigest() != pkg.sha256[name]:
            bad.append(name)
    if bad:
        raise UpdateError(f"更新包损坏（{', '.join(bad)} 校验不对），请重新从 BC-250 复制")


# ------------------------------------------------------------------ handheld side

_STATE = r"""
S=%(stage)s; U=%(update)s
kv() { printf '%%s=%%s\n' "$1" "$2"; }
. /etc/os-release 2>/dev/null; kv version "${OS_VERSION:-?}"; kv build "${BUILD_DATE:-}"
kv kernel_md5 "$(md5sum /flash/KERNEL | cut -d' ' -f1)"
kv kernel_size "$(stat -c %%s /flash/KERNEL)"
kv system_size "$(stat -c %%s /flash/SYSTEM)"
kv system_mtime "$(stat -c %%Y /flash/SYSTEM)"
kv dtb_sha "$(sha256sum /flash/%(dtb)s 2>/dev/null | cut -d' ' -f1)"
kv bootscr_sha "$(sha256sum /flash/boot.scr 2>/dev/null | cut -d' ' -f1)"
kv flash_free "$(df -k /flash | tail -1 | awk '{print $4 * 1024}')"
kv storage_free "$(df -k /storage | tail -1 | awk '{print $4 * 1024}')"
for b in /sys/class/power_supply/*; do
  [ "$(cat $b/type 2>/dev/null)" = Battery ] || continue
  kv battery "$(cat $b/capacity 2>/dev/null)"; kv battery_status "$(cat $b/status 2>/dev/null)"; break
done
for f in KERNEL.md5 SYSTEM.md5 KERNEL SYSTEM; do
  [ -f $S/$f ] && kv "stage_$f" "$(stat -c %%s $S/$f)"
done
kv update_tar "$(ls $U/%(prefix)s*.tar 2>/dev/null | head -1)"
kv update_other "$(ls -A $U 2>/dev/null | grep -v -x '%(prefix)s.*[.]tar' | tr '\n' ' ')"
[ -f $S/package ] && kv stage_package "$(cat $S/package)"
[ -f $S/pending ] && kv pending "$(cat $S/pending)"
[ -f $S/current ] && kv current "$(cat $S/current)"
cat /proc/[0-9]*/comm 2>/dev/null | grep -q -i -E '%(emus)s' && kv game_running yes
true
"""


def device_state(dev):
    from .device import EMULATORS
    out = dev.run(_STATE % {"stage": STAGE, "update": UPDATE, "dtb": DTB, "emus": EMULATORS,
                            "prefix": TAR_PREFIX})
    state = {}
    for line in out.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            state[k] = v.strip()
    for k in ("kernel_size", "system_size", "system_mtime", "flash_free", "storage_free"):
        state[k] = int(state.get(k) or 0)
    state["battery"] = int(state["battery"]) if state.get("battery", "").isdigit() else None
    state["queued"] = bool(state.get("update_tar"))
    return state


def preflight(pkg, state):
    """Problems that must be fixed before uploading or installing (list of strings, empty = OK)."""
    problems = []
    status = state.get("battery_status", "")
    if state["battery"] is not None and state["battery"] < MIN_BATTERY and status not in ("Charging", "Full"):
        problems.append(f"电量只有 {state['battery']}%，请先插上充电器（更新过程中断电需要用读卡器重写系统卡）")
    if state.get("update_other"):
        problems.append(f"掌机的 /storage/.update 里有其他文件（{state['update_other'].strip()}），请先删掉")
    left = (state["flash_free"] + state["kernel_size"] + state["system_size"]
            - pkg.sizes["KERNEL"] - pkg.sizes["SYSTEM"])
    if left < FLASH_FREE_MIN:
        problems.append("系统分区放不下这个更新包，只能用读卡器更新")
    # upload + the tar packed from it + the initramfs' fallback extraction of that tar
    need = remaining_upload(pkg, state) + 2 * pkg.size + (64 << 20)
    if not state.get("queued") and state["storage_free"] < need:
        problems.append(f"系统卡的存储区剩余 {state['storage_free'] >> 20} MB，上传需要约 {need >> 20} MB")
    return problems


def warnings(pkg, state):
    """Things WiFi update leaves alone that the user should know about."""
    notes = []
    if pkg.sha256.get("boot.scr") and state.get("bootscr_sha") and pkg.sha256["boot.scr"] != state["bootscr_sha"]:
        notes.append("这个包的 boot.scr 和掌机上的不同。WiFi 更新不会替换 boot.scr，需要的话请用读卡器更新。")
    return notes


def remaining_upload(pkg, state):
    if state.get("stage_package") != pkg.record():
        return pkg.size
    return sum(max(pkg.sizes[n] - int(state.get(f"stage_{n}") or 0), 0) for n in PAYLOAD)


def upload(dev, pkg, state, progress=None, cancel=None):
    """Upload the package to STAGE (continuing a previous upload of the same package) and check it."""
    if state.get("stage_package") != pkg.record():
        dev.run(f"rm -rf {STAGE}/KERNEL* {STAGE}/SYSTEM* {STAGE}/package {STAGE}/tar {STAGE}/*.part && "
                f"mkdir -p {STAGE} && "
                f"echo {shlex.quote(pkg.record())} > {STAGE}/package && sync")
        state = {k: v for k, v in state.items() if not k.startswith("stage_")}
    prog = _Progress(remaining_upload(pkg, {**state, "stage_package": pkg.record()}), progress, cancel)
    for name in PAYLOAD:
        have = int(state.get(f"stage_{name}") or 0)
        size = pkg.sizes[name]
        if have > size:
            dev.run(f"rm -f {STAGE}/{name}")
            have = 0
        if have == size:
            continue
        p = dev._ssh(f"cat >> {STAGE}/{name}", stdin=subprocess.PIPE)
        try:
            with open(pkg.path / name, "rb") as f:
                f.seek(have)
                while True:
                    block = f.read(CHUNK)
                    if not block:
                        break
                    p.stdin.write(block)
                    prog.add(len(block), f"上传 {name}")
            p.stdin.close()
        except (Cancelled, OSError):
            p.kill()
            p.wait()
            raise
        _, err = p.communicate(timeout=600)
        if p.returncode != 0:
            raise UpdateError(f"上传 {name} 失败（可以再点一次继续）：{err.decode(errors='replace').strip()}")
    if progress:
        progress(1, 1, 0, "在掌机上校验（约 30 秒）…")
    out = dev.run(f"cd {STAGE} && sync && md5sum KERNEL SYSTEM")
    got = {w[1]: w[0] for w in (l.split() for l in out.splitlines()) if len(w) == 2}
    bad = [n for n in ("KERNEL", "SYSTEM") if got.get(n) != pkg.md5[n]]
    if bad:
        dev.run(f"rm -f {' '.join(f'{STAGE}/{n}' for n in bad)}")
        raise UpdateError(f"传输后校验不对（{', '.join(bad)}），已删掉，请重新上传")


def tar_name(pkg):
    return TAR_PREFIX + "".join(c if c.isalnum() or c in "-_." else "_" for c in pkg.name)


def queue_install(dev, pkg):
    """Pack the checked files the way the initramfs wants them (~1 min); installed at next boot."""
    n = tar_name(pkg)
    q = shlex.quote(pkg.record() + " " + str(int(time.time())))
    out = dev.run(f"""
set -e
S={STAGE}; U={UPDATE}; N={n}
grep -q -x -F {shlex.quote(pkg.record())} $S/package
mkdir -p $U
other=$(ls -A $U | grep -v -x '{TAR_PREFIX}.*[.]tar' || true)
[ -z "$other" ] || {{ echo "FOREIGN $other"; exit 3; }}
rm -f $U/{TAR_PREFIX}*.tar $S/*.part
rm -rf $S/tar && mkdir -p $S/tar/$N/target
for f in KERNEL.md5 SYSTEM.md5 KERNEL SYSTEM; do ln $S/$f $S/tar/$N/target/$f; done
tar -cf $S/$N.tar.part -C $S/tar $N
rm -rf $S/tar
[ "$(tar -tf $S/$N.tar.part | grep -c "^$N/target/[A-Z]")" = 4 ]
sync
mv -f $S/$N.tar.part $U/$N.tar
echo {q} > $S/pending
sync
echo OK
""")
    if "OK" not in out:
        raise UpdateError(f"没能交给开机更新程序：{out.strip()}")


def withdraw(dev):
    """Take a queued update back out of /storage/.update (the uploaded files stay in STAGE)."""
    dev.run(f"rm -f {UPDATE}/{TAR_PREFIX}*.tar {STAGE}/pending && sync")


def reboot(dev):
    """Reboot now; the initramfs installs the update and reboots once more."""
    try:
        dev.run("(sleep 1; systemctl reboot) >/dev/null 2>&1 &")
    except RuntimeError:
        pass  # the connection may drop while rebooting


def verify_installed(dev, pkg_record):
    """After the reboots: is the pending package now /flash/KERNEL + /flash/SYSTEM? Takes ~30 s."""
    name, kernel_md5, system_md5 = pkg_record.split()[:3]
    out = dev.run("md5sum /flash/KERNEL /flash/SYSTEM")
    got = {posixpath.basename(w[1]): w[0] for w in (l.split() for l in out.splitlines()) if len(w) == 2}
    ok = got.get("KERNEL") == kernel_md5 and got.get("SYSTEM") == system_md5
    record = shlex.quote(" ".join(pkg_record.split()[:4]) + " " + str(int(time.time())))
    if ok:
        dev.run(f"echo {record} > {STAGE}/current && rm -rf {STAGE}/pending {STAGE}/package {STAGE}/tar "
                f"{STAGE}/KERNEL* {STAGE}/SYSTEM* && sync")
    else:
        dev.run(f"rm -f {STAGE}/pending && sync")
    return ok, got


def identify(dev, packages):
    """Which local package is the handheld running? md5 of /flash/SYSTEM (~30 s)."""
    out = dev.run("md5sum /flash/KERNEL /flash/SYSTEM")
    got = {posixpath.basename(w[1]): w[0] for w in (l.split() for l in out.splitlines()) if len(w) == 2}
    for pkg in packages:
        if pkg.md5["SYSTEM"] == got.get("SYSTEM") and pkg.md5["KERNEL"] == got.get("KERNEL"):
            dev.run(f"mkdir -p {STAGE} && echo {shlex.quote(pkg.record() + ' ' + str(int(time.time())))} > {STAGE}/current; sync")
            return pkg
    return None

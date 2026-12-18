"""EmulationStation gamelist.xml of a platform folder: display names, and cleanup when games are deleted."""
import posixpath
import xml.etree.ElementTree as ET

MEDIA_TAGS = ("image", "thumbnail", "marquee", "video", "fanart", "titleshot", "boxart", "boxback",
              "cartridge", "wheel", "mix", "map", "manual", "magazine", "bezel")


def _norm(path):
    path = (path or "").strip().replace("\\", "/")
    return posixpath.normpath(path[2:] if path.startswith("./") else path)


def _load(device, platform):
    try:
        return ET.fromstring(device.read_bytes(f"{platform}/gamelist.xml"))
    except (OSError, ET.ParseError, RuntimeError):
        return None


def names(device, platform):
    """{path below the platform folder: display name}"""
    root = _load(device, platform)
    if root is None:
        return {}
    return {_norm(e.findtext("path")): (e.findtext("name") or "").strip()
            for e in root if e.tag in ("game", "folder") and e.findtext("path")}


def remove(device, platform, deleted):
    """Drop gamelist entries for deleted paths (below the platform folder) and their pictures/videos."""
    root = _load(device, platform)
    if root is None:
        return 0
    gone = [_norm(d) for d in deleted]

    def is_gone(p):
        return any(p == d or p.startswith(d + "/") for d in gone)

    dropped = [e for e in root if e.tag in ("game", "folder") and is_gone(_norm(e.findtext("path")))]
    if not dropped:
        return 0
    for e in dropped:
        root.remove(e)
    still_used = {_norm(e.findtext(t)) for e in root for t in MEDIA_TAGS if e.findtext(t)}
    for e in dropped:
        for t in MEDIA_TAGS:
            media = e.findtext(t)
            if not media or not media.startswith("./"):
                continue
            m = _norm(media)
            if m not in still_used and not m.startswith(".."):
                try:
                    device.delete(f"{platform}/{m}")
                except (OSError, RuntimeError):
                    pass
    ET.indent(root, "\t")
    device.write_bytes(f"{platform}/gamelist.xml",
                       b'<?xml version="1.0"?>\n' + ET.tostring(root, encoding="utf-8") + b"\n")
    return len(dropped)


def rename(device, platform, old, new):
    """Rewrite <path> of entries for a renamed file/folder (paths below the platform folder)."""
    root = _load(device, platform)
    if root is None:
        return 0
    old, new = _norm(old), _norm(new)
    changed = 0
    for e in root:
        if e.tag not in ("game", "folder"):
            continue
        node = e.find("path")
        if node is None or not node.text:
            continue
        p = _norm(node.text)
        if p == old:
            q = new
        elif p.startswith(old + "/"):
            q = new + p[len(old):]
        else:
            continue
        node.text = "./" + q if node.text.strip().startswith("./") else q
        changed += 1
    if changed:
        ET.indent(root, "\t")
        device.write_bytes(f"{platform}/gamelist.xml",
                           b'<?xml version="1.0"?>\n' + ET.tostring(root, encoding="utf-8") + b"\n")
    return changed

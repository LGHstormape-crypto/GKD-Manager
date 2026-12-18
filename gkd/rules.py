"""Which files count as saves."""
import fnmatch


def wanted(root, rel):
    """Rules match the path below the root ("*" also crosses "/", case does not matter):
    exclude first, then include; anything else is not a save."""
    rel = rel.lower()
    if any(fnmatch.fnmatchcase(rel, p.lower()) for p in root.get("exclude", [])):
        return False
    return any(fnmatch.fnmatchcase(rel, p.lower()) for p in root.get("include", []))
